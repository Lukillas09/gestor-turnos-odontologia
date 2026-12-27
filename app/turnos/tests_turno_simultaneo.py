from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from pacientes.models import Paciente
from turnos.models import (
    AccionPublicaTurno,
    DisponibilidadOdontologo,
    Odontologo,
    SolicitudTurnoPublica,
    Turno,
)
from turnos.public_access.services import reprogramar_turno_publico_seguro
from turnos.public_access.tokens import hash_token_accion
from turnos.solicitudes_publicas.services import (
    MENSAJE_HORARIO_NO_REGISTRADO,
    crear_solicitud_publica_de_turno,
)
from turnos.tests import crear_idempotency_token_para_cliente
from usuarios.roles import ROL_RECEPCIONISTA


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class TurnoSimultaneoDelPacienteTests(TestCase):
    def setUp(self):
        self.fecha = timezone.localdate() + timedelta(days=7)
        self.odontologo_a = self._crear_odontologo("a")
        self.odontologo_b = self._crear_odontologo("b")
        self.paciente = Paciente.objects.create(
            nombre="Julia", apellido="Díaz", documento="40999111", email="julia@example.test"
        )
        self.turno_a = self._crear_turno(
            self.odontologo_a,
            time(10, 0),
            duracion_minutos=60,
            duracion_atencion_minutos=30,
            margen_posterior_minutos_snapshot=30,
        )

    def _crear_odontologo(self, sufijo):
        usuario = get_user_model().objects.create_user(
            username=f"simultaneo.{sufijo}", first_name="Profesional", last_name=sufijo.upper()
        )
        odontologo = Odontologo.objects.create(usuario=usuario, matricula=f"SIM-{sufijo}")
        DisponibilidadOdontologo.objects.create(
            odontologo=odontologo,
            dia_semana=self.fecha.weekday(),
            hora_inicio=time(8, 0),
            hora_fin=time(18, 0),
        )
        return odontologo

    def _crear_turno(self, odontologo, hora_inicio, **campos):
        campos.setdefault("estado", Turno.Estado.PENDIENTE)
        campos.setdefault("duracion_minutos", 30)
        return Turno.objects.create(
            paciente=self.paciente,
            odontologo=odontologo,
            fecha=self.fecha,
            hora_inicio=hora_inicio,
            **campos,
        )

    def _datos_publicos(self, hora_inicio, odontologo=None):
        return {
            "nombre": "Julia",
            "apellido": "Díaz",
            "telefono": "1100000000",
            "documento": self.paciente.documento,
            "email": self.paciente.email,
            "odontologo": odontologo or self.odontologo_b,
            "fecha": self.fecha,
            "hora_inicio": hora_inicio,
            "motivo": "",
        }

    def _entrar_como_recepcion(self):
        usuario = get_user_model().objects.create_user(username="simultaneo.recepcion")
        usuario.groups.add(Group.objects.get_or_create(name=ROL_RECEPCIONISTA)[0])
        self.client.force_login(usuario)

    def _datos_panel(self, **cambios):
        return {
            "paciente": self.paciente.pk,
            "odontologo": self.odontologo_b.pk,
            "fecha": self.fecha.isoformat(),
            "hora_inicio": "10:00",
            "duracion_minutos": 30,
            "motivo": "Control",
            "notas": "",
            **cambios,
        }

    def test_reserva_web_rechaza_con_mensaje_neutral_y_no_guarda_nada(self):
        datos = self._datos_publicos(time(10, 0))
        datos.update(
            odontologo=self.odontologo_b.pk,
            fecha=self.fecha.isoformat(),
            hora_inicio="10:00",
            idempotency_token=crear_idempotency_token_para_cliente(self.client),
        )

        response = self.client.post(reverse("turnos:solicitud_publica_datos"), datos)

        self.assertContains(response, MENSAJE_HORARIO_NO_REGISTRADO)
        self.assertEqual(Turno.objects.count(), 1)
        self.assertFalse(SolicitudTurnoPublica.objects.exists())

    def test_reserva_web_permite_turnos_seguidos_y_no_cuenta_el_margen(self):
        for hora in (time(9, 30), time(10, 30)):
            with self.subTest(hora=hora):
                self.assertIsNotNone(
                    crear_solicitud_publica_de_turno(self._datos_publicos(hora)).turno
                )

    def test_reserva_web_ignora_turnos_cancelados(self):
        Turno.objects.filter(pk=self.turno_a.pk).update(estado=Turno.Estado.CANCELADO)

        self.assertIsNotNone(
            crear_solicitud_publica_de_turno(self._datos_publicos(time(10, 0))).turno
        )

    def test_reserva_web_repetida_sigue_reutilizando_la_solicitud(self):
        datos = self._datos_publicos(time(14, 0))
        primera = crear_solicitud_publica_de_turno(datos)

        repetida = crear_solicitud_publica_de_turno(datos)

        self.assertTrue(repetida.duplicada)
        self.assertEqual(repetida.solicitud, primera.solicitud)

    def test_paciente_archivado_conserva_la_respuesta_neutral(self):
        Paciente.objects.filter(pk=self.paciente.pk).update(
            activo=False, archivado_en=timezone.now(), motivo_archivado="Prueba"
        )

        resultado = crear_solicitud_publica_de_turno(self._datos_publicos(time(10, 0)))

        self.assertIsNone(resultado.turno)
        self.assertIsNotNone(resultado.solicitud)

    def test_reprogramacion_web_se_rechaza_y_conserva_el_permiso(self):
        turno = self._crear_turno(self.odontologo_b, time(12, 0))
        accion = AccionPublicaTurno.objects.create(
            turno=turno,
            paciente=self.paciente,
            tipo_accion=AccionPublicaTurno.TipoAccion.REPROGRAMAR,
            token_hash=hash_token_accion("token-simultaneo"),
            version_turno=turno.version_publica,
            expira_en=timezone.now() + timedelta(minutes=10),
        )

        def reprogramar(hora):
            return reprogramar_turno_publico_seguro(
                accion.pk,
                "token-simultaneo",
                self.paciente.pk,
                {"fecha": self.fecha, "hora_inicio": hora},
            )

        with self.assertRaisesMessage(ValidationError, "Ya tenés otro turno a esa hora"):
            reprogramar(time(10, 0))

        turno.refresh_from_db()
        self.assertEqual(turno.hora_inicio, time(12, 0))
        self.assertTrue(reprogramar(time(12, 30))[0])

    def test_panel_avisa_al_crear_y_permite_guardar_igual(self):
        self._entrar_como_recepcion()
        url = reverse("turnos:crear")

        aviso = self.client.post(url, self._datos_panel())

        self.assertContains(aviso, "ya tiene otro turno de 10:00 a 10:30")
        self.assertContains(aviso, "Guardar igual")
        self.assertContains(aviso, "data-horarios-enviado")
        self.assertContains(
            aviso,
            f'<input type="hidden" name="confirmar_turno_simultaneo" value="{self.turno_a.pk}">',
            html=True,
        )
        self.assertEqual(Turno.objects.count(), 1)

        otro = self.client.post(url, self._datos_panel(confirmar_turno_simultaneo="999999"))
        self.assertContains(otro, "Guardar igual")
        self.assertEqual(Turno.objects.count(), 1)

        guardado = self.client.post(
            url, self._datos_panel(confirmar_turno_simultaneo=self.turno_a.pk)
        )
        self.assertRedirects(guardado, reverse("turnos:lista"))
        self.assertEqual(Turno.objects.count(), 2)

    def test_panel_avisa_antes_de_reprogramar_y_de_enviar_el_email(self):
        self._entrar_como_recepcion()
        turno = self._crear_turno(self.odontologo_b, time(12, 0))
        url = reverse("turnos:reprogramar", kwargs={"pk": turno.pk})
        datos = {"fecha": self.fecha.isoformat(), "hora_inicio": "10:00", "duracion_minutos": 30}

        with self.captureOnCommitCallbacks(execute=True):
            aviso = self.client.post(url, datos)

        turno.refresh_from_db()
        self.assertContains(aviso, "Guardar igual")
        self.assertEqual(turno.hora_inicio, time(12, 0))
        self.assertEqual(mail.outbox, [])

        datos["confirmar_turno_simultaneo"] = self.turno_a.pk
        self.assertEqual(self.client.post(url, datos).status_code, 302)
        turno.refresh_from_db()
        self.assertEqual(turno.hora_inicio, time(10, 0))

    def test_panel_no_avisa_al_editar_notas_ni_al_cancelar(self):
        self._entrar_como_recepcion()
        turno = self._crear_turno(self.odontologo_b, time(10, 0))
        url = reverse("turnos:editar", kwargs={"pk": turno.pk})

        for cambios in ({"notas": "Trae estudios"}, {"estado": Turno.Estado.CANCELADO}):
            with self.subTest(cambios=cambios):
                datos = self._datos_panel(**{"estado": turno.estado, **cambios})
                self.assertEqual(self.client.post(url, datos).status_code, 302)

    def test_panel_avisa_al_editar_el_horario(self):
        self._entrar_como_recepcion()
        turno = self._crear_turno(self.odontologo_b, time(12, 0))

        response = self.client.post(
            reverse("turnos:editar", kwargs={"pk": turno.pk}),
            self._datos_panel(hora_inicio="10:15", estado=turno.estado),
        )

        self.assertContains(response, "Guardar igual")

    def test_confirmar_avisa_y_no_bloquea(self):
        self._entrar_como_recepcion()
        turno = self._crear_turno(self.odontologo_b, time(10, 0))
        url = reverse("turnos:confirmar", kwargs={"pk": turno.pk})

        self.assertContains(self.client.get(url), "El paciente ya tiene otro turno a esa hora")

        response = self.client.post(url, {"duracion_rapida": 30}, follow=True)
        self.assertContains(response, "El paciente tiene otro turno ese día de 10:00 a 10:30")
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)

    def test_confirmar_con_mas_duracion_avisa_la_coincidencia_nueva(self):
        self._entrar_como_recepcion()
        turno = self._crear_turno(self.odontologo_b, time(9, 30))
        url = reverse("turnos:confirmar", kwargs={"pk": turno.pk})

        self.assertNotContains(self.client.get(url), "otro turno a esa hora")

        response = self.client.post(url, {"duracion_rapida": 60}, follow=True)
        self.assertContains(response, "El paciente tiene otro turno ese día")

    def test_revision_de_solicitud_web_tambien_avisa(self):
        self._entrar_como_recepcion()
        turno = self._crear_turno(self.odontologo_b, time(10, 0))
        SolicitudTurnoPublica.objects.create(
            paciente=self.paciente,
            turno=turno,
            paciente_existente=True,
            requiere_revision=True,
            estado_revision=SolicitudTurnoPublica.EstadoRevision.PENDIENTE,
            nombre_enviado="Julia",
            apellido_enviado="Díaz",
            documento_enviado=self.paciente.documento,
        )

        response = self.client.get(reverse("turnos:confirmar", kwargs={"pk": turno.pk}))

        self.assertTemplateUsed(response, "turnos/turno_revision_confirm.html")
        self.assertContains(response, "El paciente ya tiene otro turno a esa hora")
