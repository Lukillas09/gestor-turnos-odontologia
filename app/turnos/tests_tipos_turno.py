import re
from datetime import datetime, time, timedelta
from io import StringIO
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.db.models.deletion import ProtectedError
from django.test import (
    TestCase,
)
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from consultorio.models import ConfiguracionConsultorio
from pacientes.models import Paciente
from turnos.excepciones import (
    buscar_proximo_horario_publico,
    obtener_horarios_publicos_disponibles,
    obtener_horarios_publicos_por_dia,
    obtener_rango_reserva_publica,
)
from turnos.forms import (
    ConfirmacionTurnoForm,
    SolicitudTurnoPublicaForm,
    TurnoForm,
    TurnoReprogramacionAccesoPublicoForm,
)
from turnos.integrations.google_calendar import construir_evento_desde_turno
from turnos.models import (
    AccionPublicaTurno,
    ConfiguracionAgendaInteligente,
    DisponibilidadOdontologo,
    ExcepcionAgenda,
    Odontologo,
    TipoTurno,
    TipoTurnoOdontologo,
    Turno,
)
from turnos.notifications import _renderizar_email_turno
from turnos.public_access.services import reprogramar_turno_publico_seguro
from turnos.public_access.tokens import hash_token_accion
from turnos.services import cancelar_turno, reprogramar_turno
from turnos.solicitudes_publicas.services import crear_solicitud_publica_de_turno
from turnos.tests import crear_idempotency_token_para_cliente


def crear_usuario_odontologo(sufijo, *, activo=True):
    usuario = get_user_model().objects.create_user(
        username=f"odontologo.smart.{sufijo}",
        password="clave-pruebas",
        first_name="Paula",
        last_name=f"Smart {sufijo}",
        email=f"odontologo.{sufijo}@example.test",
    )
    odontologo = Odontologo.objects.create(
        usuario=usuario,
        matricula=f"SMART-{sufijo}",
        activo=activo,
    )
    return usuario, odontologo


def crear_paciente(sufijo):
    return Paciente.objects.create(
        nombre="Paciente",
        apellido=f"Smart {sufijo}",
        documento=f"77{sufijo:06d}",
        telefono="2604000000",
        email=f"paciente.{sufijo}@example.test",
    )


def crear_tipo(nombre="Control", slug="control-smart"):
    return TipoTurno.objects.create(
        nombre=nombre,
        slug=slug,
        descripcion_publica="Servicio programado.",
        icono=TipoTurno.Icono.CONTROL,
        activo=True,
        visible_publicamente=True,
    )


class TiposTurnoFlujoPublicoTests(TestCase):
    def setUp(self):
        self.usuario, self.odontologo = crear_usuario_odontologo("principal")
        self.otro_usuario, self.otro_odontologo = crear_usuario_odontologo("otro")
        self.fecha = timezone.localdate() + timedelta(days=7)
        self.disponibilidad = DisponibilidadOdontologo.objects.create(
            odontologo=self.odontologo,
            dia_semana=self.fecha.weekday(),
            hora_inicio=time(9, 0),
            hora_fin=time(13, 0),
        )
        DisponibilidadOdontologo.objects.create(
            odontologo=self.otro_odontologo,
            dia_semana=self.fecha.weekday(),
            hora_inicio=time(9, 0),
            hora_fin=time(13, 0),
        )
        self.tipo = crear_tipo()
        self.configuracion_tipo = TipoTurnoOdontologo.objects.create(
            odontologo=self.odontologo,
            tipo_turno=self.tipo,
            duracion_atencion_minutos=45,
            margen_posterior_minutos=15,
            reserva_publica=True,
        )

    def horas_libres(self, duracion=30):
        return obtener_horarios_publicos_disponibles(
            odontologo=self.odontologo, fecha=self.fecha, duracion_minutos=duracion
        )

    def datos_publicos(self, **cambios):
        datos = {
            "nombre": "Lucía",
            "apellido": "Paciente",
            "telefono": "2604000000",
            "documento": "88111222",
            "email": "lucia.smart@example.test",
            "odontologo": self.odontologo,
            "tipo_turno": self.tipo,
            "fecha": self.fecha,
            "hora_inicio": time(9, 0),
            "motivo": "Comentario opcional",
        }
        datos.update(cambios)
        return datos

    def test_validaciones_de_modelos(self):
        with self.assertRaises(ValidationError):
            TipoTurno(
                nombre="<b>Control</b>",
                slug="html",
                visible_publicamente=True,
            ).full_clean()
        for duracion, margen in ((9, 0), (22, 0), (240, 5), (30, 7)):
            with self.subTest(duracion=duracion, margen=margen):
                with self.assertRaises(ValidationError):
                    TipoTurnoOdontologo(
                        odontologo=self.odontologo,
                        tipo_turno=self.tipo,
                        duracion_atencion_minutos=duracion,
                        margen_posterior_minutos=margen,
                    ).full_clean()
        with self.assertRaises(ValidationError):
            ConfiguracionAgendaInteligente(
                odontologo=self.otro_odontologo,
                intervalo_inicio_minutos=17,
            ).full_clean()

    def test_tipo_usado_no_se_elimina_y_configuracion_es_unica(self):
        with self.assertRaises(ProtectedError):
            self.tipo.delete()
        with self.assertRaises((ValidationError, IntegrityError)):
            TipoTurnoOdontologo.objects.create(
                odontologo=self.odontologo,
                tipo_turno=self.tipo,
                duracion_atencion_minutos=30,
            )

    def test_endpoint_tipos_solo_expone_configuracion_publica(self):
        oculto = crear_tipo("Interno", "interno-smart")
        oculto.visible_publicamente = False
        oculto.save()
        TipoTurnoOdontologo.objects.create(
            odontologo=self.odontologo,
            tipo_turno=oculto,
            duracion_atencion_minutos=30,
        )
        response = self.client.get(
            reverse("turnos:solicitud_publica_tipos"),
            {"odontologo": self.odontologo.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["nombre"] for item in response.json()["tipos"]], ["Control"])

    def test_profesional_sin_servicios_recibe_estado_vacio(self):
        response = self.client.get(
            reverse("turnos:solicitud_publica_tipos"),
            {"odontologo": self.otro_odontologo.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tipos"], [])

    def test_tipo_o_configuracion_desactivados_no_se_publican(self):
        self.configuracion_tipo.reserva_publica = False
        self.configuracion_tipo.activo = False
        self.configuracion_tipo.save()
        response = self.client.get(
            reverse("turnos:solicitud_publica_tipos"),
            {"odontologo": self.odontologo.pk},
        )
        self.assertEqual(response.json()["tipos"], [])
        horarios = self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {
                "odontologo": self.odontologo.pk,
                "tipo_turno": self.tipo.pk,
                "fecha": self.fecha.isoformat(),
            },
        )
        self.assertEqual(horarios.json()["codigo"], "tipo_turno_invalido")

    def test_tipo_preseleccionado_no_habilitado_se_ignora_y_el_servidor_lo_valida(self):
        tipo_otro = crear_tipo("Ortodoncia", "ortodoncia-presel")
        TipoTurnoOdontologo.objects.create(
            odontologo=self.otro_odontologo,
            tipo_turno=tipo_otro,
            duracion_atencion_minutos=30,
            reserva_publica=True,
        )

        # La preselección no es una búsqueda: renderiza sin errores.
        response = self.client.get(
            reverse("turnos:solicitud_publica"), {"tipo_turno": tipo_otro.pk}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["busqueda_form"].is_bound)
        self.assertNotContains(response, "field-error")

        # El profesional elegido no lo ofrece: el endpoint de motivos no lo devuelve,
        # así que el cliente no tiene qué preseleccionar.
        tipos = self.client.get(
            reverse("turnos:solicitud_publica_tipos"), {"odontologo": self.odontologo.pk}
        ).json()["tipos"]
        self.assertNotIn(tipo_otro.pk, [tipo["tipo_turno_id"] for tipo in tipos])

        # Si igual llega como búsqueda completa, el formulario del servidor lo rechaza.
        response = self.client.get(
            reverse("turnos:solicitud_publica"),
            {
                "odontologo": self.odontologo.pk,
                "tipo_turno": tipo_otro.pk,
                "fecha": self.fecha.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("tipo_turno", response.context["busqueda_form"].errors)
        self.assertNotContains(response, "data-public-slot=")

        reserva = {
            "odontologo": self.odontologo.pk,
            "tipo_turno": tipo_otro.pk,
            "fecha": self.fecha.isoformat(),
            "hora_inicio": "09:00",
        }
        response = self.client.get(reverse("turnos:solicitud_publica_datos"), reserva)
        self.assertRedirects(response, reverse("turnos:solicitud_publica"))

        # Y al enviar, la validación final tampoco lo acepta ni crea el turno.
        datos = {
            **reserva,
            "nombre": "Lucía",
            "apellido": "Paciente",
            "telefono": "2604000000",
            "documento": "88111333",
            "email": "lucia.presel@example.test",
            "motivo": "",
            "idempotency_token": crear_idempotency_token_para_cliente(self.client),
        }
        response = self.client.post(reverse("turnos:solicitud_publica_datos"), datos)
        self.assertEqual(response.status_code, 200)
        self.assertIn("tipo_turno", response.context["form"].errors)
        self.assertFalse(Turno.objects.filter(paciente__documento="88111333").exists())

    def test_seleccion_renderiza_grupos_de_horarios_sin_javascript(self):
        response = self.client.get(
            reverse("turnos:solicitud_publica"),
            {
                "odontologo": self.odontologo.pk,
                "tipo_turno": self.tipo.pk,
                "fecha": self.fecha.isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-slot-group="manana"')
        # Dos profesionales y un motivo; quedan marcados el profesional y el motivo elegidos.
        self.assertContains(response, 'role="radio"', count=3)
        self.assertContains(response, 'aria-checked="true"', count=2)

    def test_paso_datos_vuelve_a_la_seleccion_conservando_tipo_de_turno(self):
        horarios = self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {
                "odontologo": self.odontologo.pk,
                "tipo_turno": self.tipo.pk,
                "fecha": self.fecha.isoformat(),
            },
        ).json()
        opcion = [
            opcion
            for franja in ("horarios_manana", "horarios_tarde")
            for opcion in horarios[franja]
        ][0]

        response = self.client.get(opcion["url"])

        self.assertEqual(response.status_code, 200)
        parametros = urlencode(
            {
                "odontologo": self.odontologo.pk,
                "fecha": self.fecha.isoformat(),
                "tipo_turno": self.tipo.pk,
            }
        )
        url_seleccion = escape(f"{reverse('turnos:solicitud_publica')}?{parametros}")
        self.assertContains(response, f'class="public-progress-label" href="{url_seleccion}"')
        self.assertContains(response, f'href="{url_seleccion}"', count=3)

    def test_enlace_solo_con_motivo_abre_la_seleccion_sin_errores(self):
        for valor in (self.tipo.pk, "abc", 999999):
            with self.subTest(valor=valor):
                response = self.client.get(
                    reverse("turnos:solicitud_publica"), {"tipo_turno": valor}
                )
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["busqueda_form"].is_bound)
                self.assertNotContains(response, "field-error")

    def test_reserva_completa_muestra_el_fin_de_la_atencion_sin_el_margen(self):
        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            {
                **self.datos_publicos(),
                "odontologo": self.odontologo.pk,
                "tipo_turno": self.tipo.pk,
                "fecha": self.fecha.isoformat(),
                "hora_inicio": "10:00",
                "idempotency_token": crear_idempotency_token_para_cliente(self.client),
            },
        )

        self.assertRedirects(
            response, reverse("turnos:solicitud_publica_ok"), fetch_redirect_response=False
        )
        self.assertEqual(Turno.objects.get().duracion_minutos, 60)
        final = self.client.get(reverse("turnos:solicitud_publica_ok"))
        self.assertContains(final, f"10:00 a 10:45 · {self.tipo.nombre}")

    def test_formulario_rechaza_tipo_de_otro_odontologo(self):
        tipo_otro = crear_tipo("Consulta", "consulta-otro-smart")
        TipoTurnoOdontologo.objects.create(
            odontologo=self.otro_odontologo,
            tipo_turno=tipo_otro,
            duracion_atencion_minutos=30,
            reserva_publica=True,
        )
        datos = self.datos_publicos(tipo_turno=tipo_otro.pk)
        datos["odontologo"] = self.odontologo.pk
        datos["fecha"] = self.fecha.isoformat()
        datos["hora_inicio"] = "09:00"
        form = SolicitudTurnoPublicaForm(data=datos)
        self.assertFalse(form.is_valid())
        self.assertIn("tipo_turno", form.errors)

    def test_formulario_exige_el_motivo_a_quien_lo_publica(self):
        datos = self.datos_publicos()
        datos.pop("tipo_turno")
        datos["odontologo"] = self.odontologo.pk
        datos["fecha"] = self.fecha.isoformat()
        datos["hora_inicio"] = "09:00"
        form = SolicitudTurnoPublicaForm(data=datos)
        self.assertFalse(form.is_valid())
        self.assertIn("tipo_turno", form.errors)

    def test_creacion_deriva_duracion_y_guarda_snapshots(self):
        datos = self.datos_publicos(duracion_minutos=5, margen_posterior=0, puntaje=99999)
        with self.captureOnCommitCallbacks(execute=False):
            resultado = crear_solicitud_publica_de_turno(datos)
        turno = resultado.turno
        solicitud = resultado.solicitud
        self.assertEqual(turno.duracion_atencion_minutos, 45)
        self.assertEqual(turno.margen_posterior_minutos_snapshot, 15)
        self.assertEqual(turno.duracion_minutos, 60)
        self.assertEqual(turno.tipo_turno, self.tipo)
        self.assertEqual(turno.tipo_turno_nombre_snapshot, "Control")
        self.assertEqual(turno.clasificacion_horario, Turno.ClasificacionHorario.LEGACY)
        self.assertEqual(solicitud.duracion_bloqueada_snapshot, 60)
        self.assertEqual(solicitud.tipo_turno_nombre_snapshot, "Control")
        self.assertIsNone(turno.puntaje_horario)

    def test_cambiar_configuracion_no_modifica_snapshots_existentes(self):
        with self.captureOnCommitCallbacks(execute=False):
            turno = crear_solicitud_publica_de_turno(self.datos_publicos()).turno
        self.configuracion_tipo.duracion_atencion_minutos = 90
        self.configuracion_tipo.margen_posterior_minutos = 0
        self.configuracion_tipo.save()
        turno.refresh_from_db()
        self.assertEqual(turno.duracion_atencion_minutos, 45)
        self.assertEqual(turno.margen_posterior_minutos_snapshot, 15)
        self.assertEqual(turno.duracion_minutos, 60)

    def test_mismo_tipo_global_usa_duracion_de_cada_odontologo(self):
        TipoTurnoOdontologo.objects.create(
            odontologo=self.otro_odontologo,
            tipo_turno=self.tipo,
            duracion_atencion_minutos=20,
            reserva_publica=True,
        )
        with self.captureOnCommitCallbacks(execute=False):
            turno = crear_solicitud_publica_de_turno(self.datos_publicos()).turno
            otro = crear_solicitud_publica_de_turno(
                self.datos_publicos(
                    documento="88111223",
                    email="otro.motivo@example.test",
                    odontologo=self.otro_odontologo,
                )
            ).turno
        self.assertEqual(turno.tipo_turno_id, otro.tipo_turno_id)
        self.assertEqual((turno.duracion_atencion_minutos, turno.duracion_minutos), (45, 60))
        self.assertEqual((otro.duracion_atencion_minutos, otro.duracion_minutos), (20, 30))

    def test_edicion_interna_conserva_snapshot_vigente_y_desactivado(self):
        paciente = crear_paciente(6)
        turno = Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            tipo_turno=self.tipo,
            tipo_turno_nombre_snapshot="Control",
            fecha=self.fecha,
            hora_inicio=time(9, 0),
            duracion_minutos=60,
            duracion_atencion_minutos=45,
            margen_posterior_minutos_snapshot=15,
            clasificacion_horario=Turno.ClasificacionHorario.RECOMENDADO,
            estado=Turno.Estado.CONFIRMADO,
        )
        self.configuracion_tipo.duracion_atencion_minutos = 90
        self.configuracion_tipo.margen_posterior_minutos = 0
        self.configuracion_tipo.save()

        def editar(notas):
            form = TurnoForm(
                data={
                    "paciente": paciente.pk,
                    "odontologo": self.odontologo.pk,
                    "tipo_turno": self.tipo.pk,
                    "fecha": self.fecha.isoformat(),
                    "hora_inicio": "09:00",
                    "duracion_minutos": 60,
                    "motivo": "Control",
                    "estado": Turno.Estado.CONFIRMADO,
                    "notas": notas,
                },
                instance=turno,
            )
            self.assertTrue(form.is_valid(), form.errors)
            return form.save()

        turno = editar("Configuración vigente distinta")
        self.configuracion_tipo.reserva_publica = False
        self.configuracion_tipo.activo = False
        self.configuracion_tipo.save()
        turno = editar("Servicio desactivado")
        self.assertEqual(turno.duracion_minutos, 60)
        self.assertEqual(turno.duracion_atencion_minutos, 45)
        self.assertEqual(turno.margen_posterior_minutos_snapshot, 15)
        self.assertEqual(turno.tipo_turno_nombre_snapshot, "Control")

    def test_alta_interna_admite_tipo_configurado_o_duracion_manual(self):
        paciente = crear_paciente(7)
        form_tipo = TurnoForm(
            data={
                "paciente": paciente.pk,
                "odontologo": self.odontologo.pk,
                "tipo_turno": self.tipo.pk,
                "fecha": self.fecha.isoformat(),
                "hora_inicio": "09:00",
                "duracion_minutos": 5,
                "motivo": "Control interno",
                "estado": Turno.Estado.CONFIRMADO,
                "notas": "",
            }
        )
        self.assertTrue(form_tipo.is_valid(), form_tipo.errors)
        turno_tipo = form_tipo.save()
        self.assertEqual(turno_tipo.duracion_minutos, 60)
        self.assertEqual(turno_tipo.duracion_atencion_minutos, 45)
        self.assertEqual(turno_tipo.margen_posterior_minutos_snapshot, 15)
        self.assertEqual(turno_tipo.clasificacion_horario, Turno.ClasificacionHorario.INTERNO)

        form_manual = TurnoForm(
            data={
                "paciente": paciente.pk,
                "odontologo": self.odontologo.pk,
                "tipo_turno": "",
                "fecha": self.fecha.isoformat(),
                "hora_inicio": "11:00",
                "duracion_minutos": 35,
                "motivo": "Tratamiento interno",
                "estado": Turno.Estado.CONFIRMADO,
                "notas": "",
            }
        )
        self.assertTrue(form_manual.is_valid(), form_manual.errors)
        turno_manual = form_manual.save()
        self.assertIsNone(turno_manual.tipo_turno)
        self.assertIsNone(turno_manual.duracion_atencion_minutos)
        self.assertEqual(turno_manual.duracion_minutos, 35)
        self.assertEqual(turno_manual.clasificacion_horario, Turno.ClasificacionHorario.INTERNO)

    def test_cancelar_libera_todos_los_modulos(self):
        with self.captureOnCommitCallbacks(execute=False):
            turno = crear_solicitud_publica_de_turno(self.datos_publicos()).turno
        self.assertEqual(self.horas_libres(60)[0], time(10, 0))
        cancelar_turno(turno)
        self.assertEqual(self.horas_libres(60)[0], time(9, 0))

    def test_turnos_y_excepciones_ocupan_la_agenda(self):
        for indice, (hora, estado) in enumerate(
            (
                (time(9, 0), Turno.Estado.PENDIENTE),
                (time(10, 0), Turno.Estado.CONFIRMADO),
                (time(11, 0), Turno.Estado.CANCELADO),
            ),
            start=10,
        ):
            Turno.objects.create(
                paciente=crear_paciente(indice),
                odontologo=self.odontologo,
                fecha=self.fecha,
                hora_inicio=hora,
                duracion_minutos=30,
                estado=estado,
            )
        ExcepcionAgenda.objects.create(
            tipo=ExcepcionAgenda.Tipo.BLOQUEO_PARCIAL,
            odontologo=self.odontologo,
            fecha_desde=self.fecha,
            fecha_hasta=self.fecha,
            todo_el_dia=False,
            hora_inicio=time(12, 0),
            hora_fin=time(12, 30),
            motivo="Bloqueo operativo",
        )
        self.assertEqual(
            self.horas_libres(),
            [time(9, 30), time(10, 30), time(11, 0), time(11, 30), time(12, 30)],
        )

        ExcepcionAgenda.objects.create(
            tipo=ExcepcionAgenda.Tipo.FERIADO,
            fecha_desde=self.fecha,
            fecha_hasta=self.fecha,
            todo_el_dia=True,
            motivo="Cierre completo",
        )
        self.assertEqual(self.horas_libres(), [])

    def crear_turno_de_la_agenda_inteligente(self):
        """Turno creado por el motor anterior: fuera de la grilla y con margen propio."""
        return Turno.objects.create(
            paciente=crear_paciente(43),
            odontologo=self.odontologo,
            tipo_turno=self.tipo,
            tipo_turno_nombre_snapshot="Control",
            fecha=self.fecha,
            hora_inicio=time(10, 10),
            duracion_minutos=55,
            duracion_atencion_minutos=45,
            margen_posterior_minutos_snapshot=10,
            algoritmo_horario_version="smart-v2",
            clasificacion_horario=Turno.ClasificacionHorario.RECOMENDADO,
            puntaje_horario=1990,
            estado=Turno.Estado.PENDIENTE,
        )

    def test_turno_de_la_agenda_inteligente_bloquea_y_se_reprograma_en_la_web(self):
        turno = self.crear_turno_de_la_agenda_inteligente()
        # Ocupa de 10:10 a 11:05: bloquea los tres módulos que toca.
        self.assertEqual(
            self.horas_libres(),
            [time(9, 0), time(9, 30), time(11, 30), time(12, 0), time(12, 30)],
        )
        form = TurnoReprogramacionAccesoPublicoForm(
            instance=turno, initial={"fecha": self.fecha}, accion_token="token-prueba"
        )
        opciones = [valor for valor, _etiqueta in form.fields["hora_inicio"].choices if valor]
        self.assertEqual(opciones, sorted(opciones))
        self.assertIn("10:10", opciones)

        token = "token-reprogramacion-anterior"
        accion = AccionPublicaTurno.objects.create(
            turno=turno,
            paciente=turno.paciente,
            tipo_accion=AccionPublicaTurno.TipoAccion.REPROGRAMAR,
            token_hash=hash_token_accion(token),
            version_turno=turno.version_publica,
            expira_en=timezone.now() + timedelta(minutes=10),
        )
        with self.captureOnCommitCallbacks(execute=False):
            valida, _turno = reprogramar_turno_publico_seguro(
                accion.id,
                token,
                turno.paciente_id,
                {"fecha": self.fecha, "hora_inicio": time(11, 30)},
            )

        self.assertTrue(valida)
        turno.refresh_from_db()
        self.assertEqual(turno.hora_inicio, time(11, 30))
        self.assertEqual(
            (
                turno.duracion_minutos,
                turno.duracion_atencion_minutos,
                turno.margen_posterior_minutos_snapshot,
            ),
            (55, 45, 10),
        )

    def test_turno_de_la_agenda_inteligente_conserva_su_margen_al_cambiar_la_duracion(self):
        turno = self.crear_turno_de_la_agenda_inteligente()
        with self.captureOnCommitCallbacks(execute=False):
            reprogramar_turno(
                turno,
                {"fecha": self.fecha, "hora_inicio": time(10, 0), "duracion_minutos": 90},
            )
        turno.refresh_from_db()
        self.assertEqual(turno.duracion_atencion_minutos, 80)
        self.assertEqual(turno.margen_posterior_minutos_snapshot, 10)
        self.assertEqual(turno.clasificacion_horario, Turno.ClasificacionHorario.INTERNO)

    def test_reprogramacion_form_usa_snapshot_y_no_configuracion_nueva(self):
        paciente = crear_paciente(2)
        turno = Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            tipo_turno=self.tipo,
            tipo_turno_nombre_snapshot="Control",
            fecha=self.fecha,
            hora_inicio=time(9, 0),
            duracion_minutos=60,
            duracion_atencion_minutos=45,
            margen_posterior_minutos_snapshot=15,
            estado=Turno.Estado.PENDIENTE,
        )
        self.configuracion_tipo.duracion_atencion_minutos = 90
        self.configuracion_tipo.margen_posterior_minutos = 0
        self.configuracion_tipo.save()
        form = TurnoReprogramacionAccesoPublicoForm(
            instance=turno,
            initial={"fecha": self.fecha},
            accion_token="token-prueba",
        )
        self.assertIn("09:00", {value for value, _label in form.fields["hora_inicio"].choices})
        reprogramar_turno(
            turno,
            {"fecha": self.fecha, "hora_inicio": time(11, 0), "duracion_minutos": 60},
        )
        turno.refresh_from_db()
        self.assertEqual(turno.duracion_atencion_minutos, 45)
        self.assertEqual(turno.margen_posterior_minutos_snapshot, 15)

    def test_reprogramacion_interna_explicita_actualiza_snapshot_consistente(self):
        paciente = crear_paciente(30)
        turno = Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            tipo_turno=self.tipo,
            tipo_turno_nombre_snapshot="Control",
            fecha=self.fecha,
            hora_inicio=time(9, 0),
            duracion_minutos=60,
            duracion_atencion_minutos=45,
            margen_posterior_minutos_snapshot=15,
            clasificacion_horario=Turno.ClasificacionHorario.RECOMENDADO,
            estado=Turno.Estado.CONFIRMADO,
        )
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            reprogramar_turno(
                turno,
                {"fecha": self.fecha, "hora_inicio": time(10, 30), "duracion_minutos": 75},
            )
        self.assertEqual(len(callbacks), 1)
        turno.refresh_from_db()
        self.assertEqual(turno.duracion_minutos, 75)
        self.assertEqual(turno.duracion_atencion_minutos, 60)
        self.assertEqual(turno.margen_posterior_minutos_snapshot, 15)
        self.assertEqual(turno.clasificacion_horario, Turno.ClasificacionHorario.INTERNO)

    def test_reprogramacion_publica_segura_conserva_snapshots(self):
        with self.captureOnCommitCallbacks(execute=False):
            turno = crear_solicitud_publica_de_turno(self.datos_publicos()).turno
        token = "token-reprogramacion-smart"
        accion = AccionPublicaTurno.objects.create(
            turno=turno,
            paciente=turno.paciente,
            tipo_accion=AccionPublicaTurno.TipoAccion.REPROGRAMAR,
            token_hash=hash_token_accion(token),
            version_turno=turno.version_publica,
            expira_en=timezone.now() + timedelta(minutes=10),
        )
        self.configuracion_tipo.duracion_atencion_minutos = 90
        self.configuracion_tipo.margen_posterior_minutos = 0
        self.configuracion_tipo.save()
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            valida, reprogramado = reprogramar_turno_publico_seguro(
                accion.id,
                token,
                turno.paciente_id,
                {"fecha": self.fecha, "hora_inicio": time(11, 0)},
            )
        self.assertEqual(len(callbacks), 1)
        self.assertTrue(valida)
        self.assertEqual(reprogramado.duracion_minutos, 60)
        self.assertEqual(reprogramado.duracion_atencion_minutos, 45)
        self.assertEqual(reprogramado.margen_posterior_minutos_snapshot, 15)
        self.assertEqual(reprogramado.tipo_turno_nombre_snapshot, "Control")

    def test_confirmacion_exige_aceptar_cambio_de_duracion(self):
        sin_confirmar = ConfirmacionTurnoForm(
            data={"duracion_personalizada": 75},
            duracion_original=60,
            requiere_confirmacion_cambio=True,
        )
        self.assertFalse(sin_confirmar.is_valid())
        self.assertIn("confirmar_cambio_duracion", sin_confirmar.errors)
        confirmada = ConfirmacionTurnoForm(
            data={"duracion_personalizada": 75, "confirmar_cambio_duracion": "on"},
            duracion_original=60,
            requiere_confirmacion_cambio=True,
        )
        self.assertTrue(confirmada.is_valid(), confirmada.errors)

    def test_email_y_calendar_separan_duracion_visible_y_bloqueada(self):
        with self.captureOnCommitCallbacks(execute=False):
            turno = crear_solicitud_publica_de_turno(self.datos_publicos()).turno
        email = _renderizar_email_turno(turno, "turnos/emails/turno_confirmado.txt")
        evento = construir_evento_desde_turno(turno)
        self.assertIn("Motivo: Control", email)
        self.assertIn("Duración aproximada: 45 minutos", email)
        self.assertNotIn("Margen operativo", email)
        inicio = datetime.fromisoformat(evento.inicio)
        fin = datetime.fromisoformat(evento.fin)
        self.assertEqual(int((fin - inicio).total_seconds() // 60), 60)

    def test_sin_motivos_publicados_usa_un_modulo(self):
        TipoTurnoOdontologo.objects.update(reserva_publica=False)
        datos = self.datos_publicos()
        datos.pop("tipo_turno")
        datos["hora_inicio"] = time(9, 0)
        with self.captureOnCommitCallbacks(execute=False):
            turno = crear_solicitud_publica_de_turno(datos).turno
        self.assertEqual(turno.duracion_minutos, 30)
        self.assertIsNone(turno.tipo_turno)


class ReservaConMotivoUiPublicaTests(TestCase):
    """Render sin JavaScript, JSON y próximo disponible."""

    def setUp(self):
        _usuario, self.odontologo = crear_usuario_odontologo("uipublica")
        self.hoy = timezone.localdate()
        self.fecha = self.hoy + timedelta(days=3)
        for dia_semana in range(7):
            DisponibilidadOdontologo.objects.create(
                odontologo=self.odontologo,
                dia_semana=dia_semana,
                hora_inicio=time(9, 0),
                hora_fin=time(13, 0),
            )
        self.tipo = crear_tipo("Control", "control-uipublica")
        self.configuracion_tipo = TipoTurnoOdontologo.objects.create(
            odontologo=self.odontologo,
            tipo_turno=self.tipo,
            duracion_atencion_minutos=30,
            reserva_publica=True,
        )

    def test_portada_enlaza_el_motivo_con_su_unico_profesional(self):
        crear_tipo("Interno", "interno-uipublica")

        response = self.client.get(reverse("landing_publica"))

        self.assertContains(
            response, f"?odontologo={self.odontologo.pk}&amp;tipo_turno={self.tipo.pk}&amp;fecha="
        )
        self.assertContains(response, "30 minutos")
        self.assertNotContains(response, "Interno")

    def test_portada_muestra_rango_y_no_elige_profesional_si_hay_varios(self):
        _usuario, otro = crear_usuario_odontologo("uipublicaotro")
        TipoTurnoOdontologo.objects.create(
            odontologo=otro,
            tipo_turno=self.tipo,
            duracion_atencion_minutos=45,
            reserva_publica=True,
        )

        response = self.client.get(reverse("landing_publica"))

        self.assertContains(response, "30 a 45 minutos")
        self.assertNotContains(response, "&amp;tipo_turno=")

    def parametros(self, fecha):
        return {
            "odontologo": self.odontologo.pk,
            "tipo_turno": self.tipo.pk,
            "fecha": fecha.isoformat(),
        }

    def consultar_json(self, fecha):
        return self.client.get(
            reverse("turnos:solicitud_publica_horarios"), self.parametros(fecha)
        ).json()

    def consultar_html(self, fecha):
        return self.client.get(reverse("turnos:solicitud_publica"), self.parametros(fecha))

    def bloquear_dias(self, desde, hasta):
        ExcepcionAgenda.objects.create(
            tipo=ExcepcionAgenda.Tipo.FERIADO,
            odontologo=self.odontologo,
            fecha_desde=desde,
            fecha_hasta=hasta,
            todo_el_dia=True,
            motivo="Cierre",
        )

    def crear_turno(self, fecha, hora, duracion, estado=Turno.Estado.CONFIRMADO):
        return Turno.objects.create(
            paciente=crear_paciente(60 + Turno.objects.count()),
            odontologo=self.odontologo,
            fecha=fecha,
            hora_inicio=hora,
            duracion_minutos=duracion,
            estado=estado,
        )

    def franjas_desde_html(self, html):
        franjas = {}
        for grupo, bloque in re.findall(r'data-slot-group="(\w+)">(.*?)</section>', html, re.S):
            franjas[grupo] = re.findall(r'data-public-slot="([0-9:]+)"', bloque)
        return franjas

    def test_render_sin_javascript_y_json_describen_los_mismos_horarios(self):
        json_horarios = self.consultar_json(self.fecha)
        html = self.consultar_html(self.fecha).content.decode()

        esperado = {
            franja: [opcion["label"] for opcion in json_horarios[f"horarios_{franja}"]]
            for franja in ("manana", "tarde")
            if json_horarios[f"horarios_{franja}"]
        }
        self.assertTrue(esperado)
        self.assertEqual(self.franjas_desde_html(html), esperado)

    def test_dia_vacio_ofrece_el_proximo_disponible_en_json_y_sin_javascript(self):
        self.bloquear_dias(self.fecha, self.fecha)

        contenido = self.consultar_json(self.fecha)
        proximo = contenido["proximo_disponible"]
        siguiente = self.fecha + timedelta(days=1)

        self.assertEqual(contenido["horarios_manana"], [])
        self.assertEqual(contenido["horarios_tarde"], [])
        self.assertEqual(proximo["fecha"]["iso"], siguiente.isoformat())
        self.assertEqual(proximo["hora"], "09:00")
        self.assertIn("hora_inicio=09%3A00", proximo["url"])
        self.assertIn(f"fecha={siguiente.isoformat()}", proximo["url"])
        self.assertEqual(contenido["mensaje"], "No hay horarios disponibles para esa fecha.")

        response = self.consultar_html(self.fecha)
        self.assertContains(response, "data-public-next-available")
        self.assertContains(response, f'href="{escape(proximo["url"])}"')
        self.assertContains(response, "Próximo disponible:")
        self.assertNotContains(response, "data-public-slot=")

    def test_sin_disponibilidad_posterior_muestra_un_mensaje_neutral(self):
        self.bloquear_dias(self.hoy, self.hoy + timedelta(days=120))
        mensaje = "No encontramos horarios disponibles después de esta fecha"

        contenido = self.consultar_json(self.fecha)

        self.assertIsNone(contenido["proximo_disponible"])
        self.assertIn(mensaje, contenido["mensaje"])
        response = self.consultar_html(self.fecha)
        self.assertContains(response, mensaje)
        self.assertNotContains(response, "data-public-next-available")

    def test_el_mensaje_no_afirma_que_toda_la_ventana_esta_vacia(self):
        # Hay horarios antes de la fecha elegida, pero ninguno después: la búsqueda solo mira
        # hacia adelante, así que el texto no puede decir que no hay nada en toda la ventana.
        elegida = self.hoy + timedelta(days=10)
        self.bloquear_dias(elegida, self.hoy + timedelta(days=120))

        contenido = self.consultar_json(elegida)

        self.assertTrue(self.consultar_json(self.hoy + timedelta(days=5))["horarios_manana"])
        self.assertIsNone(contenido["proximo_disponible"])
        self.assertIn("después de esta fecha", contenido["mensaje"])
        self.assertNotIn("próximos", contenido["mensaje"])
        self.assertContains(self.consultar_html(elegida), "después de esta fecha")

    def test_dias_sin_horarios_cubren_toda_la_ventana_en_html_y_json(self):
        ConfiguracionConsultorio.objects.update_or_create(
            pk=1, defaults={"ventana_reserva_publica_dias": 60}
        )
        lejano = self.hoy + timedelta(days=40)
        self.bloquear_dias(lejano, lejano)
        # El primer día se queda sin horarios al pasar el cierre: se bloquea para no depender de la
        # hora. De noche, la anticipación mínima hace que ese primer día sea mañana.
        primero = obtener_rango_reserva_publica().fecha_minima
        self.bloquear_dias(primero, primero)
        esperados = [primero.isoformat(), lejano.isoformat()]

        dias = self.consultar_json(self.fecha)["dias_sin_horarios"]

        self.assertEqual(dias, esperados)
        self.assertContains(
            self.consultar_html(self.fecha), f'data-days-without-slots="{" ".join(esperados)}"'
        )

    def test_aviso_de_cierre_muestra_solo_el_mensaje_publico_del_profesional(self):
        _usuario, otro = crear_usuario_odontologo("uiotro")
        base = {
            "tipo": ExcepcionAgenda.Tipo.AUSENCIA_PERSONAL,
            "fecha_desde": self.fecha,
            "fecha_hasta": self.fecha,
            "motivo": "Motivo interno reservado",
        }
        ExcepcionAgenda.objects.create(**base, mensaje_publico="Cerrado <por> feriado")
        ExcepcionAgenda.objects.create(
            **base,
            odontologo=self.odontologo,
            todo_el_dia=False,
            hora_inicio=time(9, 0),
            hora_fin=time(11, 0),
            mensaje_publico="Atiende más tarde",
        )
        ExcepcionAgenda.objects.create(**base, odontologo=self.odontologo)
        ExcepcionAgenda.objects.create(**base, odontologo=otro, mensaje_publico="Aviso ajeno")
        ExcepcionAgenda.objects.create(**base, activo=False, mensaje_publico="Aviso viejo")

        contenido = self.consultar_json(self.fecha)
        html = self.consultar_html(self.fecha).content.decode()

        self.assertEqual(
            {aviso["mensaje"] for aviso in contenido["avisos_cierre"]},
            {"Cerrado <por> feriado", "Atiende más tarde"},
        )
        self.assertTrue(
            any("de 09:00 a 11:00" in aviso["periodo"] for aviso in contenido["avisos_cierre"])
        )
        self.assertIn("Cerrado &lt;por&gt; feriado", html)
        for texto in ("Motivo interno", "Ausencia personal", "Aviso ajeno", "Aviso viejo"):
            self.assertNotIn(texto, html)
            self.assertNotIn(texto, str(contenido))

    def test_un_dia_con_horarios_no_busca_el_proximo_disponible(self):
        with patch("turnos.views.public_booking.buscar_proximo_horario_publico") as buscar:
            contenido = self.consultar_json(self.fecha)
            self.consultar_html(self.fecha)
        buscar.assert_not_called()
        self.assertIsNone(contenido["proximo_disponible"])

        self.bloquear_dias(self.fecha, self.fecha)
        with patch(
            "turnos.views.public_booking.buscar_proximo_horario_publico", return_value=None
        ) as buscar:
            self.consultar_json(self.fecha)
        buscar.assert_called_once()

    def test_busqueda_del_proximo_disponible_usa_consultas_constantes(self):
        # Toda la ventana está bloqueada: la búsqueda recorre todos los días en memoria.
        self.bloquear_dias(self.hoy, self.hoy + timedelta(days=200))
        consultas = {}
        for ventana_dias in (14, 60):
            ConfiguracionConsultorio.objects.update_or_create(
                pk=1, defaults={"ventana_reserva_publica_dias": ventana_dias}
            )
            with CaptureQueriesContext(connection) as capturadas:
                encontrado = buscar_proximo_horario_publico(self.odontologo, self.hoy, 30)
            self.assertIsNone(encontrado)
            consultas[ventana_dias] = len(capturadas)

        self.assertEqual(consultas[14], consultas[60])
        self.assertLessEqual(consultas[14], 8)

    def test_calculo_por_rango_equivale_al_calculo_dia_por_dia(self):
        # "Ahora" fijo a las 10:00: la anticipación mínima recorta la mañana del primer día.
        ahora = timezone.make_aware(datetime.combine(self.hoy, time(10, 0)))
        self.crear_turno(self.hoy + timedelta(days=1), time(9, 0), 80)
        self.crear_turno(
            self.hoy + timedelta(days=5), time(9, 0), 60, estado=Turno.Estado.CANCELADO
        )
        ExcepcionAgenda.objects.create(
            tipo=ExcepcionAgenda.Tipo.BLOQUEO_PARCIAL,
            odontologo=self.odontologo,
            fecha_desde=self.hoy + timedelta(days=2),
            fecha_hasta=self.hoy + timedelta(days=2),
            todo_el_dia=False,
            hora_inicio=time(10, 0),
            hora_fin=time(10, 45),
            motivo="Bloqueo parcial",
        )
        self.bloquear_dias(self.hoy + timedelta(days=3), self.hoy + timedelta(days=3))
        rango = obtener_rango_reserva_publica(ahora)
        fechas = [rango.fecha_minima + timedelta(days=dias) for dias in range(8)]

        por_rango = obtener_horarios_publicos_por_dia(
            odontologo=self.odontologo, fechas=fechas, duracion_minutos=60, ahora=ahora
        )

        for fecha in fechas:
            with self.subTest(fecha=fecha.isoformat()):
                self.assertEqual(
                    por_rango.get(fecha, []),
                    obtener_horarios_publicos_disponibles(
                        odontologo=self.odontologo,
                        fecha=fecha,
                        duracion_minutos=60,
                        ahora=ahora,
                    ),
                )
        self.assertNotIn(time(9, 0), por_rango.get(self.hoy, []))


class ConfiguracionServiciosPermisosTests(TestCase):
    def setUp(self):
        self.usuario, self.odontologo = crear_usuario_odontologo("permisos")
        self.otro_usuario, self.otro_odontologo = crear_usuario_odontologo("ajeno")
        self.tipo = crear_tipo("Consulta", "consulta-permisos")
        self.configuracion = TipoTurnoOdontologo.objects.create(
            odontologo=self.odontologo,
            tipo_turno=self.tipo,
            duracion_atencion_minutos=30,
        )
        odontologos, _ = Group.objects.get_or_create(name="Odontologo")
        self.usuario.groups.add(odontologos)
        self.otro_usuario.groups.add(odontologos)

    def test_odontologo_edita_solo_sus_servicios(self):
        self.client.force_login(self.usuario)
        self.assertEqual(
            self.client.get(reverse("turnos:configuracion_servicios")).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                reverse("turnos:servicio_odontologo_editar", args=[self.configuracion.pk])
            ).status_code,
            200,
        )
        ajena = TipoTurnoOdontologo.objects.create(
            odontologo=self.otro_odontologo,
            tipo_turno=self.tipo,
            duracion_atencion_minutos=30,
        )
        self.assertEqual(
            self.client.get(
                reverse("turnos:servicio_odontologo_editar", args=[ajena.pk])
            ).status_code,
            403,
        )

    def test_recepcion_ve_pero_no_modifica(self):
        recepcion = get_user_model().objects.create_user("recepcion.smart", password="clave")
        grupo, _ = Group.objects.get_or_create(name="Recepcionista")
        recepcion.groups.add(grupo)
        self.client.force_login(recepcion)
        self.assertEqual(
            self.client.get(reverse("turnos:configuracion_servicios")).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                reverse("turnos:servicio_odontologo_editar", args=[self.configuracion.pk])
            ).status_code,
            403,
        )

    def test_administrador_gestiona_catalogo(self):
        administrador = get_user_model().objects.create_user("admin.smart", password="clave")
        grupo, _ = Group.objects.get_or_create(name="Administrador")
        administrador.groups.add(grupo)
        self.client.force_login(administrador)
        response = self.client.post(
            reverse("turnos:tipo_turno_crear"),
            {
                "nombre": "Primera revisión",
                "slug": "primera-revision",
                "descripcion_publica": "Evaluación inicial.",
                "icono": "info",
                "orden_publico": 40,
                "activo": "on",
                "visible_publicamente": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(TipoTurno.objects.filter(slug="primera-revision").exists())

    def crear_usuario_con_rol(self, username, rol):
        usuario = get_user_model().objects.create_user(username, password="clave")
        grupo, _ = Group.objects.get_or_create(name=rol)
        usuario.groups.add(grupo)
        return usuario

    def test_odontologo_no_edita_ni_crea_servicios_de_otro(self):
        ajena = TipoTurnoOdontologo.objects.create(
            odontologo=self.otro_odontologo,
            tipo_turno=self.tipo,
            duracion_atencion_minutos=30,
        )
        self.client.force_login(self.usuario)

        for url in (
            reverse("turnos:servicio_odontologo_editar", args=[ajena.pk]),
            reverse("turnos:servicio_odontologo_crear", args=[self.otro_odontologo.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(
                    self.client.post(url, {"duracion_atencion_minutos": 90}).status_code,
                    403,
                )
        ajena.refresh_from_db()
        self.assertEqual(ajena.duracion_atencion_minutos, 30)

    def test_recepcion_no_puede_editar_la_configuracion(self):
        recepcion = self.crear_usuario_con_rol("recepcion.config", "Recepcionista")
        self.client.force_login(recepcion)
        url = reverse("turnos:servicio_odontologo_editar", args=[self.configuracion.pk])

        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {"duracion_atencion_minutos": 90}).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("turnos:configuracion_servicios")).status_code, 200
        )
        self.configuracion.refresh_from_db()
        self.assertEqual(self.configuracion.duracion_atencion_minutos, 30)

    def test_odontologo_edita_solo_la_duracion_y_la_reserva_online_de_su_servicio(self):
        TipoTurnoOdontologo.objects.filter(pk=self.configuracion.pk).update(
            margen_posterior_minutos=10
        )
        self.client.force_login(self.usuario)
        url = reverse("turnos:servicio_odontologo_editar", args=[self.configuracion.pk])

        response = self.client.get(url)
        self.assertEqual(
            set(response.context["form"].fields),
            {"tipo_turno", "duracion_atencion_minutos", "reserva_publica"},
        )
        # `activo` y el margen no se aceptan por POST manual: ni se cambian ni se apagan
        # por omisión.
        response = self.client.post(
            url,
            {
                "tipo_turno": self.tipo.pk,
                "duracion_atencion_minutos": 45,
                "reserva_publica": "on",
                "margen_posterior_minutos": 30,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.configuracion.refresh_from_db()
        self.assertEqual(self.configuracion.duracion_atencion_minutos, 45)
        self.assertEqual(self.configuracion.margen_posterior_minutos, 10)
        self.assertTrue(self.configuracion.activo)
        self.assertTrue(self.configuracion.reserva_publica)

    def test_servicio_nuevo_del_odontologo_queda_sin_margen_operativo(self):
        otro_tipo = crear_tipo("Limpieza", "limpieza-permisos")
        self.client.force_login(self.usuario)

        response = self.client.post(
            reverse("turnos:servicio_odontologo_crear", args=[self.odontologo.pk]),
            {
                "tipo_turno": otro_tipo.pk,
                "duracion_atencion_minutos": 20,
                "reserva_publica": "on",
                "margen_posterior_minutos": 30,
                "activo": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        creado = TipoTurnoOdontologo.objects.get(odontologo=self.odontologo, tipo_turno=otro_tipo)
        self.assertEqual(creado.duracion_atencion_minutos, 20)
        self.assertEqual(creado.margen_posterior_minutos, 0)
        self.assertTrue(creado.activo)

    def test_administracion_ve_el_margen_y_el_estado_de_los_servicios(self):
        administrador = self.crear_usuario_con_rol("admin.servicio", "Administrador")
        self.client.force_login(administrador)

        response = self.client.get(
            reverse("turnos:servicio_odontologo_editar", args=[self.configuracion.pk])
        )

        self.assertEqual(
            set(response.context["form"].fields),
            {
                "tipo_turno",
                "duracion_atencion_minutos",
                "margen_posterior_minutos",
                "activo",
                "reserva_publica",
            },
        )

    def test_pantalla_de_configuracion_es_simple_para_el_odontologo(self):
        url = reverse("turnos:configuracion_servicios")

        self.client.force_login(self.usuario)
        simple = self.client.get(url)
        self.assertContains(simple, "1 módulo online")
        self.assertNotContains(simple, "Total bloqueado")

        administrador = self.crear_usuario_con_rol("admin.pantalla", "Administrador")
        self.client.force_login(administrador)
        tecnica = self.client.get(url, {"odontologo": self.odontologo.pk})
        self.assertContains(tecnica, "Total bloqueado")
        self.assertNotContains(tecnica, "inteligente")


class CrearTiposTurnoInicialesCommandTests(TestCase):
    def test_comando_inicial_es_idempotente_y_dry_run_no_escribe(self):
        call_command("crear_tipos_turno_iniciales", "--dry-run", verbosity=0)
        self.assertEqual(TipoTurno.objects.count(), 0)
        call_command("crear_tipos_turno_iniciales", verbosity=0)
        call_command("crear_tipos_turno_iniciales", verbosity=0)
        self.assertEqual(TipoTurno.objects.count(), 5)
        self.assertFalse(TipoTurno.objects.filter(visible_publicamente=True).exists())

    def test_publicar_usa_el_modulo_y_respeta_lo_configurado(self):
        _usuario, ana = crear_usuario_odontologo("comando.ana")
        _usuario, beto = crear_usuario_odontologo("comando.beto")
        Odontologo.objects.filter(pk=beto.pk).update(duracion_turno_minutos=150)
        oculto = crear_tipo("Consulta", "consulta")
        TipoTurno.objects.filter(pk=oculto.pk).update(visible_publicamente=False)
        TipoTurnoOdontologo.objects.create(
            odontologo=ana, tipo_turno=oculto, duracion_atencion_minutos=20
        )

        for opciones in (["--dry-run"], [], []):
            salida = StringIO()
            call_command("crear_tipos_turno_iniciales", "--publicar", *opciones, stdout=salida)
            if opciones:
                self.assertEqual(TipoTurno.objects.count(), 1)

        self.assertIn("0 publicados", salida.getvalue())
        self.assertEqual(
            dict(
                TipoTurnoOdontologo.objects.filter(
                    odontologo=ana, reserva_publica=True
                ).values_list("tipo_turno__slug", "duracion_atencion_minutos")
            ),
            {
                "control": 30,
                "dolor-o-molestia": 30,
                "limpieza": 60,
                "tratamiento-ya-indicado": 60,
            },
        )
        # Dos módulos de 150 superan el máximo de 240: se informa y se sigue con el resto.
        self.assertEqual(beto.configuraciones_tipos_turno.count(), 2)
        oculto.refresh_from_db()
        self.assertFalse(oculto.visible_publicamente)


class ConsultasDeReservaPublicaTests(TestCase):
    """En producción cada consulta cuesta un viaje largo hasta la base."""

    def setUp(self):
        self.fecha = timezone.localdate() + timedelta(days=7)
        self.tipo = crear_tipo()
        for nombre in ("uno", "dos", "tres"):
            _usuario, self.odontologo = crear_usuario_odontologo(nombre)
            DisponibilidadOdontologo.objects.create(
                odontologo=self.odontologo,
                dia_semana=self.fecha.weekday(),
                hora_inicio=time(9, 0),
                hora_fin=time(13, 0),
            )
            TipoTurnoOdontologo.objects.create(
                odontologo=self.odontologo,
                tipo_turno=self.tipo,
                duracion_atencion_minutos=30,
                reserva_publica=True,
            )

    def test_las_paginas_no_repiten_consultas(self):
        eleccion = {
            "odontologo": self.odontologo.pk,
            "tipo_turno": self.tipo.pk,
            "fecha": self.fecha.isoformat(),
        }
        casos = (
            ("turnos:solicitud_publica", {}, 5),
            ("turnos:solicitud_publica", eleccion, 15),
            ("turnos:solicitud_publica_horarios", eleccion, 7),
            ("turnos:solicitud_publica_datos", {**eleccion, "hora_inicio": "09:00"}, 15),
        )
        for vista, datos, maximo in casos:
            with self.subTest(vista=vista, datos=bool(datos)):
                with CaptureQueriesContext(connection) as capturadas:
                    response = self.client.get(reverse(vista), datos)
                self.assertEqual(response.status_code, 200)
                self.assertLessEqual(len(capturadas), maximo)
