from datetime import date, datetime, time, timedelta
from io import StringIO
from secrets import token_urlsafe
from types import SimpleNamespace
from unittest.mock import patch

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import Group
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.models.deletion import ProtectedError
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from consultorio.models import ConfiguracionConsultorio
from pacientes.models import Paciente, PacienteOdontologo
from pacientes.normalizacion import MENSAJE_DNI_INVALIDO
from turnos.excepciones import (
    TurnosAfectadosPorExcepcionError,
    crear_excepcion_agenda,
    obtener_horarios_publicos_disponibles,
    obtener_horarios_publicos_por_dia,
    validar_intervalo_reserva_publica,
)
from turnos.forms import (
    ConfirmacionTurnoForm,
    RevisionYConfirmacionTurnoPublicoForm,
    SolicitudTurnoPublicaForm,
    TurnoForm,
    TurnoReprogramacionForm,
)
from turnos.forms.fields import HorarioDisponibleChoiceField, convertir_a_hora
from turnos.google_calendar_sync import ResultadoSincronizacionGoogleCalendar
from turnos.models import (
    AccionPublicaTurno,
    BloqueoAgendaOdontologo,
    DesafioAccesoPublicoTurnos,
    DisponibilidadOdontologo,
    ExcepcionAgenda,
    GoogleCalendarConexion,
    LimitePublico,
    Odontologo,
    SolicitudTurnoPublica,
    TipoTurno,
    TipoTurnoOdontologo,
    Turno,
)
from turnos.notifications import (
    notificar_recordatorio_turno,
    notificar_turno_confirmado,
)
from turnos.public_access.exceptions import ProteccionPublicaNoDisponible
from turnos.public_access.tokens import (
    PUBLIC_ACCESS_PENDING_CHALLENGE_KEY,
    PUBLIC_ACCESS_SESSION_KEY,
    PUBLIC_ACTION_TOKENS_SESSION_KEY,
    hash_valor_publico,
)
from turnos.selectors import (
    obtener_bloques_agenda_del_dia,
    obtener_horarios_disponibles,
    obtener_inicio_semana,
    obtener_turnos_de_la_semana,
    obtener_turnos_del_dia,
)
from turnos.services import (
    confirmar_turno_con_duracion,
    enviar_recordatorios_email,
    obtener_turnos_para_recordatorio,
    reprogramar_turno,
)
from turnos.solicitudes_publicas.proteccion import SESSION_IDEMPOTENCY_KEY
from turnos.solicitudes_publicas.services import (
    crear_solicitud_publica_de_turno,
    obtener_solicitud_duplicada_exacta,
    revisar_solicitud_publica,
)
from usuarios.roles import ROL_ADMINISTRADOR, ROL_ODONTOLOGO, ROL_RECEPCIONISTA


def asignar_rol(usuario, nombre_rol):
    grupo, _ = Group.objects.get_or_create(name=nombre_rol)
    usuario.groups.add(grupo)


def crear_disponibilidad_laboral(odontologo, hora_inicio=time(9, 0), hora_fin=time(18, 0)):
    disponibilidades = []

    for dia_semana in range(5):
        disponibilidades.append(
            DisponibilidadOdontologo.objects.create(
                odontologo=odontologo,
                dia_semana=dia_semana,
                hora_inicio=hora_inicio,
                hora_fin=hora_fin,
            )
        )

    return disponibilidades


def obtener_fecha_laboral_futura():
    fecha = timezone.localdate() + timedelta(days=1)

    while fecha.weekday() >= 5:
        fecha += timedelta(days=1)

    return fecha


def crear_idempotency_token_para_cliente(client):
    token = token_urlsafe(32)
    token_hash = hash_valor_publico(token, "booking_idempotency")
    session = client.session
    tokens = session.get(SESSION_IDEMPOTENCY_KEY, {})
    tokens[token_hash] = int(timezone.now().timestamp())
    session[SESSION_IDEMPOTENCY_KEY] = tokens
    session.save()
    return token


class TurnoModelTests(TestCase):
    def setUp(self):
        usuario = get_user_model().objects.create_user(
            username="dra.gomez",
            first_name="Ana",
            last_name="Gomez",
        )
        self.odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-12345",
            hora_inicio_atencion=time(9, 0),
            hora_fin_atencion=time(18, 0),
        )
        crear_disponibilidad_laboral(self.odontologo)
        self.paciente = Paciente.objects.create(
            nombre="Lucas",
            apellido="Perez",
            documento="12345678",
        )

    def test_no_permite_turnos_solapados(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 6),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        turno_solapado = Turno(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 6),
            hora_inicio=time(10, 15),
            duracion_minutos=30,
        )

        with self.assertRaises(ValidationError):
            turno_solapado.full_clean()

    def test_guardar_turno_crea_bloqueo_de_agenda(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 6),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        self.assertTrue(
            BloqueoAgendaOdontologo.objects.filter(
                odontologo=self.odontologo,
                fecha=date(2026, 5, 6),
            ).exists()
        )

    def test_reprogramar_turno_bloquea_fecha_original_y_nueva(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 6),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        reprogramar_turno(
            turno,
            {
                "fecha": date(2026, 5, 7),
                "hora_inicio": time(11, 0),
                "duracion_minutos": 30,
            },
        )

        fechas_bloqueadas = set(
            BloqueoAgendaOdontologo.objects.filter(
                odontologo=self.odontologo,
            ).values_list("fecha", flat=True)
        )

        self.assertIn(date(2026, 5, 6), fechas_bloqueadas)
        self.assertIn(date(2026, 5, 7), fechas_bloqueadas)

    def test_permite_reusar_horario_de_turno_cancelado(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 6),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CANCELADO,
        )

        turno_nuevo = Turno(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 6),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        turno_nuevo.full_clean()

    def test_estado_realizado_no_esta_disponible(self):
        valores_estado = [valor for valor, _etiqueta in Turno.Estado.choices]

        self.assertNotIn("realizado", valores_estado)

    def test_no_permite_turnos_fuera_del_horario_de_atencion(self):
        turno_fuera_de_horario = Turno(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 6),
            hora_inicio=time(17, 45),
            duracion_minutos=30,
        )

        with self.assertRaises(ValidationError):
            turno_fuera_de_horario.full_clean()

    def test_no_permite_turnos_en_dias_no_laborables(self):
        turno_dia_no_laborable = Turno(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 9),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        with self.assertRaises(ValidationError):
            turno_dia_no_laborable.full_clean()

    def test_no_permite_turnos_para_odontologo_inactivo(self):
        self.odontologo.activo = False
        self.odontologo.save()

        turno = Turno(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 6),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        with self.assertRaises(ValidationError):
            turno.full_clean()

    def test_foto_perfil_url_no_rompe_si_storage_falla(self):
        self.odontologo.foto_url = "https://example.com/foto-fallback.jpg"
        self.odontologo.foto_perfil.name = "odontologos/1/perfil/foto.jpg"

        with patch.object(
            self.odontologo.foto_perfil.storage,
            "url",
            side_effect=RuntimeError("Storage no disponible"),
        ):
            with self.assertLogs("turnos.models", level="WARNING"):
                url = self.odontologo.foto_perfil_url

        self.assertEqual(url, "https://example.com/foto-fallback.jpg")


class TurnoViewsTests(TestCase):
    def setUp(self):
        usuario = get_user_model().objects.create_user(
            username="dra.lopez",
            first_name="Maria",
            last_name="Lopez",
        )
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        self.client.force_login(usuario)
        self.odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-54321",
            hora_inicio_atencion=time(9, 0),
            hora_fin_atencion=time(18, 0),
        )
        crear_disponibilidad_laboral(self.odontologo)
        self.paciente = Paciente.objects.create(
            nombre="Julia",
            apellido="Diaz",
            documento="30123456",
        )

    def test_listado_muestra_turnos(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        response = self.client.get(reverse("turnos:lista"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Diaz")
        self.assertContains(response, "10:00")
        self.assertContains(response, 'class="clinical-turnos"')
        self.assertContains(response, "data-clinical-filter-panel")

    def test_listado_filtra_por_estado(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 9),
            hora_inicio=time(11, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CANCELADO,
        )

        response = self.client.get(reverse("turnos:lista"), {"estado": Turno.Estado.CANCELADO})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cancelado")
        self.assertContains(response, "09/05/2026")
        self.assertNotContains(response, "08/05/2026")

    def test_creacion_pide_buscar_horarios_por_odontologo_y_fecha(self):
        response = self.client.get(reverse("turnos:crear"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Buscar horarios")
        self.assertContains(response, "Elegir odontólogo y fecha")

    def test_creacion_muestra_solo_horarios_disponibles(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 30),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        response = self.client.get(
            reverse("turnos:crear"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": "2026-05-08",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="2026-05-08"', count=2)
        self.assertContains(response, 'value="09:00"')
        self.assertContains(response, 'value="10:00"')
        self.assertNotContains(response, 'value="09:30"')

    def test_creacion_indica_cuando_no_hay_horarios_disponibles(self):
        response = self.client.get(
            reverse("turnos:crear"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": "2026-05-09",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sin horarios disponibles")

    def test_horarios_disponibles_json_devuelve_horarios_libres(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 30),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        response = self.client.get(
            reverse("turnos:horarios_disponibles"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": "2026-05-08",
                "duracion_minutos": 30,
            },
        )

        self.assertEqual(response.status_code, 200)
        horarios = [horario["value"] for horario in response.json()["horarios"]]
        self.assertIn("09:00", horarios)
        self.assertIn("10:00", horarios)
        self.assertNotIn("09:30", horarios)

    def test_horarios_disponibles_json_indica_si_faltan_datos(self):
        response = self.client.get(reverse("turnos:horarios_disponibles"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["horarios"], [])
        self.assertEqual(
            response.json()["mensaje"],
            "Elegí odontólogo y fecha para ver horarios disponibles.",
        )

    def test_horarios_disponibles_json_trata_fecha_inexistente_como_faltante(self):
        response = self.client.get(
            reverse("turnos:horarios_disponibles"),
            {"odontologo": self.odontologo.pk, "fecha": "2026-02-30"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["horarios"], [])

    def test_creacion_de_turno_valido(self):
        response = self.client.post(
            reverse("turnos:crear"),
            {
                "paciente": self.paciente.pk,
                "odontologo": self.odontologo.pk,
                "fecha": "2026-05-08",
                "hora_inicio": "10:00",
                "duracion_minutos": 30,
                "motivo": "Control",
                "notas": "",
            },
        )

        self.assertRedirects(response, reverse("turnos:lista"))
        turno = Turno.objects.get(motivo="Control")
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)
        self.assertTrue(
            PacienteOdontologo.objects.filter(
                paciente=self.paciente,
                odontologo=self.odontologo,
                activo=True,
            ).exists()
        )

    def test_creacion_rechaza_turno_solapado(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        response = self.client.post(
            reverse("turnos:crear"),
            {
                "paciente": self.paciente.pk,
                "odontologo": self.odontologo.pk,
                "fecha": "2026-05-08",
                "hora_inicio": "10:15",
                "duracion_minutos": 30,
                "motivo": "Limpieza",
                "notas": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Turno.objects.filter(motivo="Limpieza").exists())
        self.assertIn("hora_inicio", response.context["form"].errors)

    def test_creacion_rechaza_turno_fuera_de_horario(self):
        response = self.client.post(
            reverse("turnos:crear"),
            {
                "paciente": self.paciente.pk,
                "odontologo": self.odontologo.pk,
                "fecha": "2026-05-08",
                "hora_inicio": "17:45",
                "duracion_minutos": 30,
                "motivo": "Control fuera de horario",
                "notas": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Turno.objects.filter(motivo="Control fuera de horario").exists())
        self.assertIn("hora_inicio", response.context["form"].errors)

    def test_detalle_muestra_datos_del_turno(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Control",
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Diaz")
        self.assertContains(response, "Control")
        self.assertContains(response, "10:00")
        self.assertNotContains(response, "Estado y sincronizaci")
        self.assertNotContains(response, "Reintentar sincronizaci")

    def test_detalle_no_muestra_estado_tecnico_de_google_calendar(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            google_calendar_event_id="evento-google-123",
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Estado y sincronizaci")
        self.assertNotContains(response, "Sincronizado con Google Calendar")
        self.assertNotContains(response, "evento-google-123")

    def test_detalle_no_muestra_turno_no_sincronizado_con_google_calendar(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "No sincronizado con Google Calendar")

    def test_detalle_no_muestra_ultimo_error_google_calendar(self):
        GoogleCalendarConexion.objects.create(
            odontologo=self.odontologo,
            refresh_token="refresh-token",
            ultimo_error="HTTP 401 invalid_grant access_token=secreto-tecnico",
        )
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Último error de sincronización")
        self.assertNotContains(response, "No se pudo autorizar la conexión con Google Calendar")
        self.assertNotContains(response, "Reintentar sincronización")
        self.assertNotContains(response, "invalid_grant")
        self.assertNotContains(response, "access_token")
        self.assertNotContains(response, "secreto-tecnico")

    def test_detalle_no_muestra_boton_reintentar_sincronizacion(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Reintentar sincronización")
        self.assertNotContains(
            response, reverse("turnos:reintentar_google_calendar", kwargs={"pk": turno.pk})
        )

    def test_reintentar_sincronizacion_muestra_mensaje_de_exito(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        with patch(
            "turnos.views.reintentar_sincronizacion_google_calendar",
            return_value=ResultadoSincronizacionGoogleCalendar(
                realizada=True,
                accion="crear",
                event_id="evento-creado",
            ),
        ) as sincronizar_mock:
            response = self.client.post(
                reverse("turnos:reintentar_google_calendar", kwargs={"pk": turno.pk}),
                follow=True,
            )

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertContains(response, "Turno sincronizado con Google Calendar correctamente.")
        sincronizar_mock.assert_called_once()

    def test_reintentar_sincronizacion_muestra_mensaje_de_error(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        with patch(
            "turnos.views.reintentar_sincronizacion_google_calendar",
            return_value=ResultadoSincronizacionGoogleCalendar(
                realizada=False,
                accion="crear",
                mensaje="HTTP 401 invalid_grant access_token=secreto-tecnico",
            ),
        ):
            response = self.client.post(
                reverse("turnos:reintentar_google_calendar", kwargs={"pk": turno.pk}),
                follow=True,
            )

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertContains(response, "No se pudo sincronizar con Google Calendar")
        self.assertContains(response, "No se pudo autorizar la conexión con Google Calendar")
        self.assertNotContains(response, "invalid_grant")
        self.assertNotContains(response, "access_token")
        self.assertNotContains(response, "secreto-tecnico")

    def test_detalle_muestra_boton_confirmar_si_el_turno_esta_pendiente(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Confirmar turno")
        self.assertContains(response, 'class="button button-success"')

    def test_detalle_ordena_acciones_del_turno_pendiente(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        contenido = response.content.decode()

        self.assertLess(contenido.index("Confirmar turno"), contenido.index("Reprogramar"))
        self.assertLess(contenido.index("Reprogramar"), contenido.index("Cancelar turno"))
        self.assertLess(contenido.index("Cancelar turno"), contenido.index("Editar turno"))

    def test_detalle_no_muestra_boton_confirmar_si_el_turno_no_esta_pendiente(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Confirmar turno")

    def test_detalle_de_turno_cancelado_oculta_acciones_de_gestion(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CANCELADO,
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Confirmar turno")
        self.assertNotContains(response, "Reprogramar")
        self.assertNotContains(response, "Cancelar turno")
        self.assertNotContains(response, "Editar turno")

    def test_confirmacion_pide_duracion_real(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Solicitud publica",
        )

        response = self.client.get(reverse("turnos:confirmar", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Confirmar turno pendiente")
        self.assertContains(response, "Duraci")
        self.assertContains(response, "Duración personalizada")
        self.assertContains(response, "120 minutos")

    def test_confirmacion_cambia_estado_y_actualiza_duracion_sin_modificar_fecha_ni_horario(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Solicitud publica",
        )

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
            {"duracion_rapida": 60},
        )

        turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)
        self.assertEqual(turno.fecha, date(2026, 5, 8))
        self.assertEqual(turno.hora_inicio, time(10, 0))
        self.assertEqual(turno.duracion_minutos, 60)

    def test_confirmacion_falla_si_la_duracion_se_superpone_con_turno_confirmado(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Solicitud larga",
        )
        turno_conflictivo = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control confirmado",
        )

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.client.post(
                reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
                {"duracion_rapida": 120},
            )

        turno.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(turno.estado, Turno.Estado.PENDIENTE)
        self.assertEqual(turno.duracion_minutos, 30)
        self.assertEqual(callbacks, [])
        self.assertContains(response, "se superpone")
        self.assertContains(response, "Control confirmado")
        self.assertContains(
            response,
            reverse("turnos:reprogramar", kwargs={"pk": turno.pk}),
        )
        self.assertContains(
            response,
            reverse("turnos:reprogramar", kwargs={"pk": turno_conflictivo.pk}),
        )

    def test_confirmacion_falla_si_la_duracion_se_superpone_con_turno_pendiente(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
            {"duracion_rapida": 120},
        )

        turno.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(turno.estado, Turno.Estado.PENDIENTE)
        self.assertContains(response, "se superpone")

    def test_confirmacion_ignora_turnos_cancelados(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CANCELADO,
        )

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
            {"duracion_rapida": 120},
        )

        turno.refresh_from_db()
        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)
        self.assertEqual(turno.duracion_minutos, 120)

    def test_confirmacion_con_duracion_personalizada_actualiza_turno(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
            {
                "duracion_rapida": 30,
                "duracion_personalizada": 75,
            },
        )

        turno.refresh_from_db()
        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)
        self.assertEqual(turno.duracion_minutos, 75)

    def test_confirmacion_rechaza_duracion_personalizada_invalida(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
            {
                "duracion_rapida": 30,
                "duracion_personalizada": 361,
            },
        )

        turno.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(turno.estado, Turno.Estado.PENDIENTE)
        self.assertContains(response, "La duración no puede superar las 6 horas.")

    def test_confirmacion_con_duracion_personalizada_muestra_conflicto(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Solicitud personalizada",
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control conflictivo",
        )

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
            {
                "duracion_rapida": 30,
                "duracion_personalizada": 75,
            },
        )

        turno.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(turno.estado, Turno.Estado.PENDIENTE)
        self.assertEqual(turno.duracion_minutos, 30)
        self.assertContains(response, "se superpone")
        self.assertContains(response, "Control conflictivo")

    def test_edicion_actualiza_turno(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Control",
        )

        response = self.client.post(
            reverse("turnos:editar", kwargs={"pk": turno.pk}),
            {
                "paciente": self.paciente.pk,
                "odontologo": self.odontologo.pk,
                "fecha": "2026-05-08",
                "hora_inicio": "11:00",
                "duracion_minutos": 45,
                "motivo": "Limpieza",
                "estado": Turno.Estado.CONFIRMADO,
                "notas": "Reprogramado",
            },
        )

        turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(turno.hora_inicio, time(11, 0))
        self.assertEqual(turno.duracion_minutos, 45)
        self.assertEqual(turno.motivo, "Limpieza")
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)
        self.assertEqual(turno.notas, "Reprogramado")

    def test_edicion_rechaza_turno_solapado(self):
        turno_existente = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(11, 0),
            duracion_minutos=30,
        )

        response = self.client.post(
            reverse("turnos:editar", kwargs={"pk": turno.pk}),
            {
                "paciente": self.paciente.pk,
                "odontologo": self.odontologo.pk,
                "fecha": "2026-05-08",
                "hora_inicio": "10:15",
                "duracion_minutos": 30,
                "motivo": "",
                "estado": Turno.Estado.PENDIENTE,
                "notas": "",
            },
        )

        turno.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertIn("hora_inicio", response.context["form"].errors)
        self.assertEqual(turno.hora_inicio, time(11, 0))
        self.assertEqual(Turno.objects.count(), 2)
        self.assertEqual(turno_existente.hora_inicio, time(10, 0))

    def test_detalle_muestra_boton_reprogramar_turno(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": turno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Reprogramar")
        self.assertContains(response, reverse("turnos:reprogramar", kwargs={"pk": turno.pk}))

    def test_reprogramacion_actualiza_fecha_hora_y_duracion(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        response = self.client.post(
            reverse("turnos:reprogramar", kwargs={"pk": turno.pk}),
            {
                "fecha": "2026-05-08",
                "hora_inicio": "11:30",
                "duracion_minutos": 45,
            },
        )

        turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(turno.fecha, date(2026, 5, 8))
        self.assertEqual(turno.hora_inicio, time(11, 30))
        self.assertEqual(turno.duracion_minutos, 45)

    def test_reprogramacion_rechaza_turno_solapado(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(11, 0),
            duracion_minutos=30,
        )

        response = self.client.post(
            reverse("turnos:reprogramar", kwargs={"pk": turno.pk}),
            {
                "fecha": "2026-05-08",
                "hora_inicio": "10:00",
                "duracion_minutos": 30,
            },
        )

        turno.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertIn("hora_inicio", response.context["form"].errors)
        self.assertEqual(turno.hora_inicio, time(11, 0))

    def test_cancelacion_cambia_estado_sin_borrar_turno(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        response = self.client.post(reverse("turnos:cancelar", kwargs={"pk": turno.pk}))

        turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(turno.estado, Turno.Estado.CANCELADO)
        self.assertEqual(Turno.objects.count(), 1)

    def test_nuevo_turno_no_lista_a_los_pacientes_y_elige_al_de_la_ficha(self):
        url = reverse("turnos:crear")

        sin_elegir = self.client.get(url)
        elegido = self.client.get(url, {"paciente": self.paciente.pk})

        self.assertNotContains(sin_elegir, str(self.paciente))
        self.assertEqual(elegido.context["form"].paciente_elegido, self.paciente)
        self.assertContains(elegido, str(self.paciente))
        # La búsqueda de horarios lo conserva y no muestra errores antes de usarse.
        self.assertContains(elegido, f'name="paciente" value="{self.paciente.pk}"', count=2)
        self.assertNotContains(elegido, "field-error")

        busqueda_vacia = self.client.get(url, {"paciente": "", "odontologo": "", "fecha": ""})
        self.assertContains(busqueda_vacia, "Este campo es obligatorio.", count=2)

    def test_nuevo_turno_ignora_un_paciente_archivado_o_invalido(self):
        archivado = Paciente.objects.create(
            nombre="Zoe",
            apellido="Archivada",
            documento="20111222",
            activo=False,
            archivado_en=timezone.now(),
            motivo_archivado="Prueba",
        )

        for valor in (archivado.pk, 999999, "abc", ""):
            with self.subTest(valor=valor):
                response = self.client.get(reverse("turnos:crear"), {"paciente": valor})
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.context["form"].paciente_elegido)
                self.assertNotContains(response, "Archivada")

    def test_nuevo_turno_con_error_conserva_al_paciente_elegido(self):
        response = self.client.post(reverse("turnos:crear"), {"paciente": self.paciente.pk})

        self.assertEqual(response.context["form"].paciente_elegido, self.paciente)
        self.assertContains(response, str(self.paciente))

    def test_cancelar_pide_confirmacion_antes_de_cambiar_el_turno(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )
        url = reverse("turnos:cancelar", kwargs={"pk": turno.pk})
        url_detalle = reverse("turnos:detalle", kwargs={"pk": turno.pk})
        url_agenda = f"{reverse('turnos:agenda_dia')}?fecha=2026-05-08"

        for pagina in (url_detalle, url_agenda):
            with self.subTest(pagina=pagina):
                response = self.client.get(pagina)
                self.assertContains(response, f'href="{url}"')
                self.assertNotContains(response, f'action="{url}"')

        response = self.client.get(url)
        turno.refresh_from_db()

        self.assertContains(response, "¿Cancelar este turno?")
        self.assertContains(response, str(self.paciente))
        self.assertContains(response, "10:00 a 10:30")
        self.assertNotEqual(turno.estado, Turno.Estado.CANCELADO)

        self.client.post(url)
        self.assertRedirects(self.client.get(url), url_detalle)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="turnos@example.com",
    TURNOS_PUBLIC_REDIS_REQUIRED=False,
    TURNSTILE_ENABLED=False,
)
class SolicitudTurnoPublicaTests(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox.clear()
        usuario = get_user_model().objects.create_user(
            username="dra.publica",
            first_name="Paula",
            last_name="Publica",
        )
        self.odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-PUB",
            duracion_turno_minutos=30,
            foto_url="https://example.com/paula.jpg",
        )
        crear_disponibilidad_laboral(self.odontologo)
        self.fecha_turno = obtener_fecha_laboral_futura()

    def test_landing_publica_carga_sin_login(self):
        response = self.client.get(reverse("landing_publica"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Reservá tu turno odontológico")
        self.assertContains(response, reverse("turnos:solicitud_publica"))
        self.assertContains(response, reverse("turnos:acceso_publico_solicitar"))
        self.assertContains(response, reverse("login"))

    def test_landing_publica_mantiene_shell_publico_con_usuario_autenticado(self):
        self.client.force_login(self.odontologo.usuario)

        response = self.client.get(reverse("landing_publica"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["usar_shell_publico"])
        self.assertContains(response, '<body class="public-shell-body">')
        self.assertContains(response, 'class="topbar public-topbar"')
        self.assertContains(response, 'id="main-content" class="page"')
        self.assertNotContains(response, 'class="app-sidebar"')
        self.assertNotContains(response, 'class="app-topbar"')
        self.assertNotContains(response, 'class="mobile-navigation"')

        response_interna = self.client.get(reverse("inicio"))

        self.assertEqual(response_interna.status_code, 200)
        self.assertContains(response_interna, '<body class="app-shell-body internal-shell">')
        self.assertContains(response_interna, 'class="app-sidebar"')
        self.assertContains(response_interna, 'class="app-topbar"')
        self.assertContains(response_interna, 'class="mobile-navigation"')

    def test_shell_publico_v3_header_footer_y_fuente_compartida(self):
        response = self.client.get(reverse("landing_publica"))

        self.assertEqual(response.status_code, 200)
        contenido = response.content.decode()
        header = contenido.split('id="main-content"')[0]
        self.assertContains(response, f'href="{static("css/public-fonts.css")}"')
        self.assertNotContains(response, "fonts.googleapis.com")
        self.assertIn("Odontología · Turnos online", header)
        self.assertIn("Reservar turno", header)
        self.assertIn('href="#equipo"', header)
        self.assertContains(response, 'id="equipo"')
        self.assertNotIn("Reprogramar / Cancelar", header)
        self.assertNotIn(reverse("login"), header)
        self.assertContains(response, 'class="public-footer"')
        self.assertContains(response, "Acceso para personal del consultorio")
        self.assertContains(response, f'href="{reverse("login")}"', count=1)

        response = self.client.get(reverse("login"))

        self.assertContains(response, static("css/public-fonts.css"))
        self.assertNotContains(response, 'class="public-footer"')

        self.client.force_login(self.odontologo.usuario)
        response = self.client.get(reverse("inicio"))

        self.assertContains(response, static("css/public-fonts.css"))
        self.assertNotContains(response, 'class="public-footer"')

    def test_trazo_se_dibuja_en_la_portada_y_cede_ante_un_logo_propio(self):
        portada = self.client.get(reverse("landing_publica"))
        reserva = self.client.get(reverse("turnos:solicitud_publica"))

        self.assertContains(portada, 'class="trazo trazo-dibujo"', count=1)
        self.assertContains(reserva, 'class="trazo"', count=2)
        self.assertNotContains(reserva, "trazo-dibujo")

        configuracion = SimpleNamespace(logo_url="/media/logo-propio.png", nombre_visible="Prueba")
        for plantilla in ("includes/public_topbar.html", "includes/public_footer.html"):
            html = render_to_string(plantilla, {"configuracion_consultorio": configuracion})
            self.assertIn("/media/logo-propio.png", html)
            self.assertNotIn("trazo", html)
        with patch.object(ConfiguracionConsultorio, "logo_url", "/media/logo-propio.png"):
            self.assertNotContains(self.client.get(reverse("landing_publica")), "trazo")

    def test_privacidad_es_publica_y_respeta_los_datos_ocultos(self):
        configuracion = self._configurar_contacto_publico()
        configuracion.direccion = "Av. Siempre Viva 742"
        configuracion.telefono = "2604000001"
        configuracion.email = "consultorio@example.com"
        configuracion.save()
        datos_contacto = ("Av. Siempre Viva 742", "2604000001", "consultorio@example.com")
        url = reverse("privacidad")

        self.assertContains(self.client.get(reverse("landing_publica")), f'href="{url}"')
        response = self.client.get(url)
        self.assertContains(
            response,
            "LA AGENCIA DE ACCESO A LA INFORMACIÓN PÚBLICA, en su carácter de Órgano de Control "
            "de la Ley N° 25.326, tiene la atribución de atender las denuncias y reclamos que "
            "interpongan quienes resulten afectados en sus derechos por incumplimiento de las "
            "normas vigentes en materia de protección de datos personales",
        )
        self.assertNotContains(response, "Cloudflare")
        for dato in (configuracion.nombre_comercial, *datos_contacto):
            self.assertContains(response, dato)

        for campo in ("direccion", "telefono", "whatsapp", "email"):
            setattr(configuracion, f"mostrar_{campo}", False)
        configuracion.save()
        with override_settings(TURNSTILE_ENABLED=True):
            response = self.client.get(url)
        self.assertContains(response, "Cloudflare")
        for dato in datos_contacto:
            self.assertNotContains(response, dato)

    def test_landing_v3_muestra_secciones_y_contacto_abierto(self):
        configuracion = self._configurar_contacto_publico()
        configuracion.direccion = "Av. Siempre Viva 742"
        configuracion.localidad = "San Rafael"
        configuracion.mostrar_direccion = True
        configuracion.save()

        response = self.client.get(reverse("landing_publica"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Elegí el profesional")
        self.assertContains(response, "Enviá y esperá la confirmación")
        self.assertContains(response, 'id="equipo"')
        self.assertContains(response, "Consultalo, cambialo o cancelalo")
        self.assertNotContains(response, "y sin complicaciones")
        self.assertNotContains(response, "¿Qué necesitás?")
        self.assertContains(response, 'class="public-home-section public-home-info"')
        self.assertNotContains(response, "public-contact-details")
        self.assertContains(response, "Lunes a viernes de 9 a 18")
        self.assertContains(response, 'href="tel:261 555 0101"', count=1)
        self.assertContains(response, "https://www.google.com/maps/search/?api=1&amp;query=Av.")
        self.assertContains(response, "https://www.google.com/maps/dir/?api=1&amp;destination=Av.")
        self.assertContains(
            response,
            'src="https://www.google.com/maps?q=Av.%20Siempre%20Viva%20742%2C%20San%20Rafael&amp;',
        )
        self.assertContains(response, "&middot; San Rafael")
        self.assertContains(response, "¿Listo para tu próxima visita?")
        self.assertContains(response, 'class="public-home-sticky-cta"')
        self.assertNotContains(response, "un día antes")
        self.assertNotContains(response, "Recordatorios")

        configuracion.mostrar_direccion = False
        configuracion.save()

        response = self.client.get(reverse("landing_publica"))

        self.assertNotContains(response, "google.com/maps")

        self.assertNotContains(response, "Cómo llegar")
        self.assertNotContains(response, "Av. Siempre Viva")
        self.assertNotContains(response, "&middot; San Rafael")

    def _datos_solicitud_publica(self, **overrides):
        datos = {
            "nombre": "Lucia",
            "apellido": "Paz",
            "documento": "38111222",
            "telefono": "1155667788",
            "email": "lucia@example.com",
            "odontologo": self.odontologo.pk,
            "fecha": self.fecha_turno.isoformat(),
            "hora_inicio": "10:00",
            "motivo": "Consulta inicial",
            "idempotency_token": self._crear_idempotency_token(),
        }
        datos.update(overrides)
        return datos

    def _crear_idempotency_token(self):
        return crear_idempotency_token_para_cliente(self.client)

    def _configurar_contacto_publico(self):
        return ConfiguracionConsultorio.objects.update_or_create(
            pk=1,
            defaults={
                "telefono": "261 555 0101",
                "whatsapp": "5492615550101",
                "email": "turnos-publico@example.com",
                "horario_atencion": "Lunes a viernes de 9 a 18",
                "politica_cancelacion": "Politica visible solo en tarjetas publicas.",
                "mostrar_telefono": True,
                "mostrar_whatsapp": True,
                "mostrar_email": True,
                "mostrar_horario_atencion": True,
            },
        )[0]

    def _crear_turno_existente(self, estado, hora_inicio=time(10, 0)):
        paciente = Paciente.objects.create(
            nombre="Mario",
            apellido="Rojas",
            documento=f"400{Turno.Estado.values.index(estado)}{hora_inicio:%H%M}",
        )
        return Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            fecha=self.fecha_turno,
            hora_inicio=hora_inicio,
            duracion_minutos=30,
            estado=estado,
        )

    def _crear_usuario_recepcion(self, username="recepcion.publica"):
        usuario = get_user_model().objects.create_user(
            username=username,
            first_name="Rocio",
            last_name="Recepcion",
        )
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        return usuario

    def _crear_solicitud_existente_con_diferencias(self, hora_inicio="11:00"):
        paciente = Paciente.objects.create(
            nombre="Viejo",
            apellido="Nombre",
            documento="39111222",
            telefono="1100000000",
            email="contacto-original@example.com",
        )

        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            {
                "nombre": "Nadia",
                "apellido": "Suarez",
                "documento": "39.111.222",
                "telefono": "1199999999",
                "email": "nadia@example.com",
                "odontologo": self.odontologo.pk,
                "fecha": self.fecha_turno.isoformat(),
                "hora_inicio": hora_inicio,
                "motivo": "Control",
                "idempotency_token": self._crear_idempotency_token(),
            },
        )

        return SolicitudTurnoPublica.objects.get(paciente=paciente), paciente

    def test_formulario_publico_exige_email_para_paciente_nuevo(self):
        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="80111222",
                email="",
                motivo="Sin email nuevo",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("email", response.context["form"].errors)
        self.assertContains(
            response,
            "Ingresá un email para poder consultar y administrar tu turno.",
        )
        self.assertFalse(Paciente.objects.filter(documento="80111222").exists())
        self.assertFalse(Turno.objects.filter(motivo="Sin email nuevo").exists())
        self.assertFalse(
            SolicitudTurnoPublica.objects.filter(documento_enviado="80111222").exists()
        )
        self.assertEqual(
            LimitePublico.objects.filter(
                ambito__in=["reserva_creacion_ip", "reserva_creacion_dni"]
            ).count(),
            2,
        )

    def test_formulario_publico_permite_paciente_nuevo_con_email_valido(self):
        form = SolicitudTurnoPublicaForm(data=self._datos_solicitud_publica(documento="80111223"))

        self.assertTrue(form.is_valid(), form.errors)

    def test_formulario_publico_permite_paciente_existente_con_email_y_campo_vacio(self):
        Paciente.objects.create(
            nombre="Lucia",
            apellido="Paz",
            documento="80111224",
            telefono="1155667788",
            email="registrado@example.com",
        )

        form = SolicitudTurnoPublicaForm(
            data=self._datos_solicitud_publica(
                documento="80.111.224",
                email="",
                hora_inicio="11:00",
            )
        )

        self.assertTrue(form.is_valid(), form.errors)

    def test_formulario_publico_exige_email_para_paciente_existente_activo_sin_email(self):
        Paciente.objects.create(
            nombre="Sin",
            apellido="Email",
            documento="80111225",
            telefono="1155667788",
            email="",
        )

        form = SolicitudTurnoPublicaForm(
            data=self._datos_solicitud_publica(
                documento="80.111.225",
                email="",
                hora_inicio="11:30",
            )
        )

        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)
        self.assertIn(
            "Ingresá un email para poder consultar y administrar tu turno.",
            form.errors["email"],
        )

    def test_formulario_publico_rechaza_email_invalido(self):
        form = SolicitudTurnoPublicaForm(
            data=self._datos_solicitud_publica(
                documento="80111226",
                email="email-invalido",
                hora_inicio="12:00",
            )
        )

        self.assertFalse(form.is_valid())
        self.assertIn("Ingresá un email válido.", form.errors["email"])

    @override_settings(
        TURNOS_PUBLIC_BOOKING_IP_LIMIT=1,
        TURNOS_PUBLIC_BOOKING_DNI_LIMIT=0,
        TURNOS_PUBLIC_BOOKING_TURNSTILE_AFTER_ATTEMPTS=1,
    )
    def test_rate_limit_por_ip_bloquea_sin_crear_registros(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="84111222", hora_inicio="10:00"),
            REMOTE_ADDR="203.0.113.10",
        )

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84111223",
                hora_inicio="10:30",
                motivo="Bloqueado por IP",
            ),
            REMOTE_ADDR="203.0.113.10",
        )

        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response.headers)
        self.assertFalse(Turno.objects.filter(motivo="Bloqueado por IP").exists())
        self.assertFalse(
            SolicitudTurnoPublica.objects.filter(documento_enviado="84111223").exists()
        )
        self.assertFalse(Paciente.objects.filter(documento="84111223").exists())
        self.assertContains(
            response,
            "No pudimos registrar otra solicitud en este momento",
            status_code=429,
        )

    @override_settings(
        TURNOS_PUBLIC_BOOKING_IP_LIMIT=1,
        TURNOS_PUBLIC_BOOKING_DNI_LIMIT=0,
        TURNOS_PUBLIC_BOOKING_TURNSTILE_AFTER_ATTEMPTS=1,
    )
    def test_rate_limit_por_ip_separa_direcciones(self):
        response_1 = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="84111224", hora_inicio="10:00"),
            REMOTE_ADDR="203.0.113.11",
        )
        response_2 = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="84111225", hora_inicio="10:30"),
            REMOTE_ADDR="203.0.113.12",
        )

        self.assertRedirects(response_1, reverse("turnos:solicitud_publica_ok"))
        self.assertRedirects(response_2, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(Turno.objects.count(), 2)

    @override_settings(
        TURNOS_PUBLIC_BOOKING_IP_LIMIT=0,
        TURNOS_PUBLIC_BOOKING_DNI_LIMIT=1,
        TURNOS_PUBLIC_BOOKING_TURNSTILE_AFTER_ATTEMPTS=1,
    )
    def test_rate_limit_por_dni_normalizado_funciona_aunque_cambie_ip(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="84.111.226", hora_inicio="10:00"),
            REMOTE_ADDR="203.0.113.13",
        )

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84 111 226",
                hora_inicio="10:30",
                motivo="Bloqueado por DNI",
            ),
            REMOTE_ADDR="203.0.113.14",
        )

        self.assertEqual(response.status_code, 429)
        self.assertFalse(Turno.objects.filter(motivo="Bloqueado por DNI").exists())
        self.assertNotContains(response, "límite por DNI", status_code=429)

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
        TURNOS_PUBLIC_BOOKING_IP_LIMIT=5,
        TURNOS_PUBLIC_BOOKING_DNI_LIMIT=5,
        TURNOS_PUBLIC_BOOKING_TURNSTILE_AFTER_ATTEMPTS=1,
    )
    def test_turnstile_aparece_despues_del_umbral_y_falla_cerrado(self):
        response_inicial = self.client.get(
            reverse("turnos:solicitud_publica_datos"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": self.fecha_turno.isoformat(),
                "hora_inicio": "10:00",
            },
        )
        self.assertFalse(response_inicial.context["turnstile_requerido"])
        self.assertNotContains(response_inicial, "TURNSTILE_SECRET_KEY")

        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="84111227", hora_inicio="10:00"),
        )

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84111228",
                hora_inicio="10:30",
                motivo="Sin Turnstile",
            ),
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "cf-turnstile", status_code=400)
        self.assertContains(
            response,
            "Completá la verificación de seguridad para continuar.",
            status_code=400,
        )
        self.assertFalse(Turno.objects.filter(motivo="Sin Turnstile").exists())

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
        TURNOS_PUBLIC_BOOKING_IP_LIMIT=5,
        TURNOS_PUBLIC_BOOKING_DNI_LIMIT=5,
        TURNOS_PUBLIC_BOOKING_TURNSTILE_AFTER_ATTEMPTS=1,
    )
    def test_turnstile_valido_permite_continuar_sin_saltar_limites_duros(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="84111229", hora_inicio="10:00"),
        )

        with patch("turnos.solicitudes_publicas.proteccion.validar_turnstile") as validar:
            validar.return_value = SimpleNamespace(valido=True, requerido=True, error="")
            response = self.client.post(
                reverse("turnos:solicitud_publica_datos"),
                {
                    **self._datos_solicitud_publica(
                        documento="84111230",
                        hora_inicio="10:30",
                        motivo="Turnstile valido",
                    ),
                    "cf-turnstile-response": "token",
                },
            )

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertTrue(Turno.objects.filter(motivo="Turnstile valido").exists())
        validar.assert_called()

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
        TURNOS_PUBLIC_BOOKING_IP_LIMIT=1,
        TURNOS_PUBLIC_BOOKING_DNI_LIMIT=0,
        TURNOS_PUBLIC_BOOKING_TURNSTILE_AFTER_ATTEMPTS=0,
    )
    def test_turnstile_valido_no_evade_limite_duro(self):
        with patch("turnos.solicitudes_publicas.proteccion.validar_turnstile") as validar:
            validar.return_value = SimpleNamespace(valido=True, requerido=True, error="")
            self.client.post(
                reverse("turnos:solicitud_publica_datos"),
                {
                    **self._datos_solicitud_publica(documento="84111231", hora_inicio="10:00"),
                    "cf-turnstile-response": "token-1",
                },
            )
            response = self.client.post(
                reverse("turnos:solicitud_publica_datos"),
                {
                    **self._datos_solicitud_publica(
                        documento="84111232",
                        hora_inicio="10:30",
                        motivo="Turnstile no evita limite",
                    ),
                    "cf-turnstile-response": "token-2",
                },
            )

        self.assertEqual(response.status_code, 429)
        self.assertFalse(Turno.objects.filter(motivo="Turnstile no evita limite").exists())

    def test_doble_post_con_mismo_token_no_crea_duplicado_ni_reenvia_email(self):
        token = self._crear_idempotency_token()
        datos = self._datos_solicitud_publica(
            documento="84111233",
            idempotency_token=token,
            motivo="Doble click",
        )

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response_1 = self.client.post(reverse("turnos:solicitud_publica_datos"), datos)
            response_2 = self.client.post(reverse("turnos:solicitud_publica_datos"), datos)

        self.assertRedirects(response_1, reverse("turnos:solicitud_publica_ok"))
        self.assertRedirects(response_2, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(Turno.objects.filter(motivo="Doble click").count(), 1)
        self.assertEqual(
            SolicitudTurnoPublica.objects.filter(documento_enviado="84111233").count(), 1
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_token_de_otra_sesion_es_rechazado(self):
        otro_cliente = Client()
        token = self._crear_idempotency_token()
        datos = self._datos_solicitud_publica(
            documento="84111234",
            idempotency_token=token,
            motivo="Token otra sesion",
        )

        response = otro_cliente.post(reverse("turnos:solicitud_publica_datos"), datos)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Turno.objects.filter(motivo="Token otra sesion").exists())

    def test_duplicado_exacto_desde_otra_sesion_no_crea_otra_solicitud(self):
        datos = self._datos_solicitud_publica(
            documento="84111235",
            motivo="Duplicado exacto",
        )
        self.client.post(reverse("turnos:solicitud_publica_datos"), datos)

        otro_cliente = Client()
        datos_duplicados = {
            **datos,
            "idempotency_token": crear_idempotency_token_para_cliente(otro_cliente),
        }
        response = otro_cliente.post(reverse("turnos:solicitud_publica_datos"), datos_duplicados)

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(Turno.objects.filter(motivo="Duplicado exacto").count(), 1)
        self.assertEqual(
            SolicitudTurnoPublica.objects.filter(documento_enviado="84111235").count(), 1
        )

    def test_vista_delega_la_deteccion_de_duplicado_exacto_al_servicio(self):
        datos = self._datos_solicitud_publica(
            documento="84111245",
            motivo="Delegacion compartida",
        )

        with patch(
            "turnos.views.public_booking.obtener_solicitud_duplicada_exacta",
            return_value=object(),
        ) as obtener_duplicado:
            response = self.client.post(reverse("turnos:solicitud_publica_datos"), datos)

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        obtener_duplicado.assert_called_once()
        self.assertEqual(obtener_duplicado.call_args.args[0]["documento"], "84111245")
        self.assertFalse(Turno.objects.filter(motivo="Delegacion compartida").exists())

    def test_identidad_exacta_normaliza_la_fotografia_enviada(self):
        datos = self._datos_solicitud_publica(
            documento="84111246",
            telefono="11 5566-7788",
            motivo="Duplicado normalizado",
        )
        self.client.post(reverse("turnos:solicitud_publica_datos"), datos)
        solicitud = SolicitudTurnoPublica.objects.get(documento_enviado="84111246")

        duplicada = obtener_solicitud_duplicada_exacta(
            {
                "nombre": "  LUCIA ",
                "apellido": "paz",
                "documento": "84.111.246",
                "telefono": "(11) 5566 7788",
                "email": " LUCIA@EXAMPLE.COM ",
                "odontologo": str(self.odontologo.pk),
                "fecha": self.fecha_turno.isoformat(),
                "hora_inicio": "10:00",
                "motivo": "  duplicado   NORMALIZADO ",
            }
        )

        self.assertEqual(duplicada, solicitud)

    def test_mismo_dni_y_horario_con_motivo_distinto_no_se_deduplica(self):
        datos = self._datos_solicitud_publica(
            documento="84111247",
            motivo="Primera intencion",
        )
        self.client.post(reverse("turnos:solicitud_publica_datos"), datos)

        otro_cliente = Client()
        response = otro_cliente.post(
            reverse("turnos:solicitud_publica_datos"),
            {
                **datos,
                "motivo": "Intencion diferente",
                "idempotency_token": crear_idempotency_token_para_cliente(otro_cliente),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "Ese horario ya no está disponible. Volvé a buscar horarios.",
        )
        self.assertEqual(Turno.objects.filter(fecha=self.fecha_turno).count(), 1)
        self.assertEqual(SolicitudTurnoPublica.objects.count(), 1)

    def test_turno_cancelado_permite_solicitar_nuevamente_mismo_horario(self):
        datos = self._datos_solicitud_publica(
            documento="84111236",
            motivo="Reintento cancelado",
        )
        self.client.post(reverse("turnos:solicitud_publica_datos"), datos)
        turno = Turno.objects.get(motivo="Reintento cancelado")
        turno.estado = Turno.Estado.CANCELADO
        turno.save(update_fields=["estado", "actualizado_en"])

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84111236",
                motivo="Reintento cancelado",
                hora_inicio="10:00",
            ),
        )

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(Turno.objects.filter(motivo="Reintento cancelado").count(), 2)

    def test_alerta_de_paciente_archivado_muestra_el_turno_pedido(self):
        paciente = Paciente.objects.create(
            nombre="Archivado", apellido="Con horario", documento="84111250"
        )
        paciente.archivar_en_memoria(None, "Archivo previo")
        paciente.save()
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="84111250", hora_inicio="12:30"),
        )
        alerta = SolicitudTurnoPublica.objects.get(paciente=paciente)
        self.assertEqual(alerta.odontologo_solicitado, self.odontologo)
        self.assertEqual(alerta.fecha_solicitada, self.fecha_turno)
        self.assertEqual(alerta.hora_solicitada, time(12, 30))

        self.client.force_login(self._crear_usuario_recepcion(username="recepcion.alerta"))
        pantallas = (
            reverse("turnos:alertas_administrativas"),
            reverse("turnos:solicitud_publica_revision", args=[alerta.pk]),
        )
        for url in pantallas:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, f"{self.fecha_turno:%d/%m/%Y}")
                self.assertContains(response, "12:30")
                self.assertContains(response, self.odontologo.nombre_completo)

        # Las alertas anteriores a estos campos se siguen abriendo.
        SolicitudTurnoPublica.objects.update(
            odontologo_solicitado=None, fecha_solicitada=None, hora_solicitada=None
        )
        for url in pantallas:
            with self.subTest(url=url, sin_horario=True):
                response = self.client.get(url)
                self.assertContains(response, "Paciente archivado")
                self.assertNotContains(response, "Pidió el")
                self.assertNotContains(response, "Turno que pidió")

    def test_paciente_archivado_repetido_no_crea_alertas_ilimitadas(self):
        paciente = Paciente.objects.create(
            nombre="Archivado",
            apellido="Duplicado",
            documento="84111237",
            email="archivado-duplicado@example.com",
        )
        paciente.archivar_en_memoria(None, "Archivo previo")
        paciente.save()

        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84.111.237",
                email="nuevo@example.com",
                motivo="Alerta duplicada",
            ),
        )
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84.111.237",
                email="nuevo@example.com",
                motivo="Alerta duplicada",
            ),
        )

        self.assertEqual(
            SolicitudTurnoPublica.objects.filter(paciente=paciente, turno__isnull=True).count(), 1
        )
        self.assertFalse(Turno.objects.filter(paciente=paciente).exists())

    @override_settings(
        TURNOS_PUBLIC_BOOKING_MAX_PENDING_PER_DNI=2,
        TURNOS_PUBLIC_BOOKING_DNI_LIMIT=0,
        TURNOS_PUBLIC_BOOKING_IP_LIMIT=0,
    )
    def test_maximo_de_pendientes_por_dni_bloquea_tercera_solicitud(self):
        for hora in ("10:00", "10:30"):
            response = self.client.post(
                reverse("turnos:solicitud_publica_datos"),
                self._datos_solicitud_publica(
                    documento="84.111.238",
                    hora_inicio=hora,
                    motivo=f"Pendiente {hora}",
                ),
            )
            self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84 111 238",
                hora_inicio="11:00",
                motivo="Pendiente bloqueada",
            ),
        )

        self.assertEqual(response.status_code, 429)
        self.assertFalse(Turno.objects.filter(motivo="Pendiente bloqueada").exists())
        self.assertContains(
            response,
            "No pudimos registrar otra solicitud en este momento",
            status_code=429,
        )

    @override_settings(
        TURNOS_PUBLIC_BOOKING_MAX_PENDING_PER_DNI=1,
        TURNOS_PUBLIC_BOOKING_DNI_LIMIT=0,
        TURNOS_PUBLIC_BOOKING_IP_LIMIT=0,
    )
    def test_maximo_no_cuenta_turnos_confirmados_cancelados_pasados_ni_internos(self):
        paciente = Paciente.objects.create(
            nombre="Limite",
            apellido="No Cuenta",
            documento="84111239",
            email="limite@example.com",
        )
        Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            fecha=self.fecha_turno,
            hora_inicio=time(11, 30),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Interno pendiente",
        )

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84.111.239",
                hora_inicio="10:00",
                motivo="Pendiente publica permitida",
            ),
        )
        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))

        turno = Turno.objects.get(motivo="Pendiente publica permitida")
        turno.estado = Turno.Estado.CONFIRMADO
        turno.save(update_fields=["estado", "actualizado_en"])

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="84.111.239",
                hora_inicio="10:30",
                motivo="Pendiente publica tras confirmado",
            ),
        )

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))

    def test_fallo_de_cache_devuelve_503_sin_crear_registros(self):
        with patch(
            "turnos.solicitudes_publicas.proteccion.incrementar_limite",
            side_effect=ProteccionPublicaNoDisponible(),
        ):
            response = self.client.post(
                reverse("turnos:solicitud_publica_datos"),
                self._datos_solicitud_publica(
                    documento="84111240",
                    motivo="Cache caido",
                ),
            )

        self.assertEqual(response.status_code, 503)
        self.assertFalse(Turno.objects.filter(motivo="Cache caido").exists())
        self.assertContains(
            response,
            "No pudimos registrar la solicitud en este momento",
            status_code=503,
        )

    def test_rate_limit_no_guarda_ip_ni_dni_en_texto_plano(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="84.111.241"),
            REMOTE_ADDR="203.0.113.15",
        )
        limites = list(LimitePublico.objects.values_list("sujeto_hash", flat=True))

        self.assertTrue(limites)
        self.assertNotIn("84111241", limites)
        self.assertNotIn("203.0.113.15", limites)

    def test_formulario_publico_inicia_sin_odontologo_seleccionado(self):
        self._configurar_contacto_publico()
        Odontologo.objects.create(
            usuario=get_user_model().objects.create_user(username="segundo.profesional"),
            matricula="MP-SEGUNDO",
        )

        response = self.client.get(reverse("turnos:solicitud_publica"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Elegí tu turno")
        self.assertContains(response, "Día y horario")
        self.assertContains(response, 'role="radiogroup" aria-labelledby="professional-title"')
        self.assertContains(response, 'role="radio"')
        self.assertContains(response, "<dd data-public-slot-label>Sin elegir</dd>", html=False)
        self.assertContains(response, "Es una solicitud: el consultorio la revisa")
        self.assertNotContains(response, "public-benefits")
        self.assertNotContains(response, "public-more-slots")
        self.assertContains(response, "Paso 1 de 3")
        self.assertContains(response, "public-progress is-advancing")
        self.assertContains(response, 'aria-current="step"')
        self.assertContains(response, "Seleccionar odontólogo")
        self.assertContains(response, "Elegí un odontólogo para ver los horarios disponibles.")
        self.assertContains(response, "data-public-calendar")
        self.assertContains(response, "data-public-slot-continue")
        self.assertContains(response, "Escribinos por WhatsApp")
        self.assertNotContains(response, "consultorio-public-card")
        self.assertNotContains(response, "turnos-publico@example.com")
        self.assertNotContains(response, "Politica visible solo en tarjetas publicas.")
        self.assertIsNone(response.context["odontologo"])
        self.assertEqual(response.context["horarios_manana"], [])
        self.assertEqual(response.context["horarios_tarde"], [])
        self.assertContains(response, 'data-public-professional="')
        self.assertContains(response, 'src="https://example.com/paula.jpg"')

    def test_formulario_publico_muestra_horarios_disponibles(self):
        paciente = Paciente.objects.create(
            nombre="Rita",
            apellido="Moreno",
            documento="37111222",
        )
        Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            fecha=self.fecha_turno,
            hora_inicio=time(9, 30),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        response = self.client.get(
            reverse("turnos:solicitud_publica"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": self.fecha_turno.isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'value="{self.fecha_turno.isoformat()}"')
        self.assertContains(response, "09:00")
        self.assertContains(response, "10:00")
        self.assertContains(response, reverse("turnos:solicitud_publica_datos"))
        self.assertContains(response, "Ver horarios")
        self.assertNotContains(response, "None horario")
        self.assertNotContains(response, "09:30")

    def test_solicitud_publica_de_paciente_archivado_no_crea_turno(self):
        paciente = Paciente.objects.create(
            nombre="Archivado",
            apellido="Publico",
            documento="66111222",
            email="archivado@example.com",
        )
        paciente.archivar_en_memoria(None, "Archivo administrativo previo")
        paciente.save()

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="66.111.222",
                nombre="Archivado",
                apellido="Publico",
                email="nuevo@example.com",
                hora_inicio="10:00",
            ),
        )

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        paciente.refresh_from_db()
        solicitud = SolicitudTurnoPublica.objects.get(paciente=paciente)
        self.assertIsNone(solicitud.turno_id)
        self.assertEqual(paciente.email, "archivado@example.com")
        self.assertEqual(solicitud.email_enviado, "nuevo@example.com")
        self.assertTrue(solicitud.requiere_revision)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.PENDIENTE,
        )
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(Turno.objects.filter(paciente=paciente).exists())
        self.assertFalse(
            PacienteOdontologo.objects.filter(
                paciente=paciente,
                odontologo=self.odontologo,
                activo=True,
            ).exists()
        )

    def test_endpoint_publico_horarios_devuelve_disponibilidad(self):
        paciente = Paciente.objects.create(
            nombre="Rita",
            apellido="Moreno",
            documento="37111222",
        )
        Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            fecha=self.fecha_turno,
            hora_inicio=time(9, 30),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        response = self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": self.fecha_turno.isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        horarios = [
            horario["label"]
            for bloque in ("horarios_manana", "horarios_tarde")
            for horario in data[bloque]
        ]

        self.assertTrue(data["ok"])
        self.assertEqual(data["odontologo"]["nombre"], "Paula Publica")
        self.assertEqual(data["odontologo"]["duracion"], 30)
        self.assertEqual(data["fecha"]["iso"], self.fecha_turno.isoformat())
        self.assertTrue(data["dias_cercanos"])
        self.assertTrue(all(dia["cantidad"] is None for dia in data["dias_cercanos"]))
        self.assertTrue(
            any(dia["fecha"] == self.fecha_turno.isoformat() for dia in data["dias_cercanos"])
        )
        self.assertIn("09:00", horarios)
        self.assertIn("10:00", horarios)
        self.assertNotIn("09:30", horarios)
        self.assertTrue(
            any(
                reverse("turnos:solicitud_publica_datos") in horario["url"]
                and "hora_inicio=10%3A00" in horario["url"]
                for bloque in ("horarios_manana", "horarios_tarde")
                for horario in data[bloque]
            )
        )

    @override_settings(TURNOS_PUBLIC_BOOKING_NEARBY_DAYS_LIMIT=14)
    def test_endpoint_publico_horarios_calcula_los_dias_cercanos_en_bloque(self):
        ConfiguracionConsultorio.objects.update_or_create(
            pk=1,
            defaults={
                "ventana_reserva_publica_dias": 90,
                "permitir_reserva_publica_mismo_dia": True,
                "anticipacion_minima_reserva_publica_minutos": 0,
            },
        )

        with patch(
            "turnos.views.public_booking.obtener_horarios_publicos_por_dia",
            wraps=obtener_horarios_publicos_por_dia,
        ) as calcular_horarios:
            response = self.client.get(
                reverse("turnos:solicitud_publica_horarios"),
                {
                    "odontologo": self.odontologo.pk,
                    "fecha": self.fecha_turno.isoformat(),
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(calcular_horarios.call_count, 1)

    @override_settings(TURNOS_PUBLIC_BOOKING_NEARBY_DAYS_LIMIT=7)
    def test_endpoint_publico_horarios_respeta_limite_de_dias_cercanos_con_ventana_amplia(
        self,
    ):
        ConfiguracionConsultorio.objects.update_or_create(
            pk=1,
            defaults={
                "ventana_reserva_publica_dias": 90,
                "permitir_reserva_publica_mismo_dia": True,
                "anticipacion_minima_reserva_publica_minutos": 0,
            },
        )

        for dia_semana in (5, 6):
            DisponibilidadOdontologo.objects.create(
                odontologo=self.odontologo,
                dia_semana=dia_semana,
                hora_inicio=time(9, 0),
                hora_fin=time(18, 0),
            )

        response = self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": self.fecha_turno.isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertLessEqual(len(data["dias_cercanos"]), 7)
        self.assertTrue(all(dia["cantidad"] is None for dia in data["dias_cercanos"]))

    def test_endpoint_publico_horarios_devuelve_json_controlado_si_falla_calculo(self):
        with patch(
            (
                "turnos.views.public_booking."
                "SolicitudTurnoPublicaDisponibilidadMixin._crear_disponibilidad_publica"
            ),
            side_effect=RuntimeError("fallo simulado"),
        ):
            response = self.client.get(
                reverse("turnos:solicitud_publica_horarios"),
                {
                    "odontologo": self.odontologo.pk,
                    "fecha": self.fecha_turno.isoformat(),
                },
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response["Content-Type"], "application/json")
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["codigo"], "error_horarios")
        self.assertNotIn("<html", response.content.decode().lower())

    def test_endpoint_publico_horarios_maneja_odontologo_faltante(self):
        response = self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {"fecha": self.fecha_turno.isoformat()},
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["codigo"], "sin_odontologo")
        self.assertEqual(
            data["mensaje"],
            "Elegí un odontólogo para ver los horarios disponibles.",
        )

    def test_endpoint_publico_horarios_maneja_fecha_invalida(self):
        response = self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": "fecha-rara",
            },
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["codigo"], "fecha_invalida")
        self.assertEqual(data["mensaje"], "Ingresá una fecha válida.")

    def test_endpoint_publico_horarios_maneja_fecha_inexistente(self):
        response = self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {"odontologo": self.odontologo.pk, "fecha": "2026-02-30"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["codigo"], "fecha_invalida")

    def test_datos_publicos_redirigen_si_fecha_u_hora_no_existen(self):
        casos = (
            ("2026-02-30", "10:00"),
            (self.fecha_turno.isoformat(), "25:00"),
        )

        for fecha, hora in casos:
            with self.subTest(fecha=fecha, hora=hora):
                response = self.client.get(
                    reverse("turnos:solicitud_publica_datos"),
                    {"odontologo": self.odontologo.pk, "fecha": fecha, "hora_inicio": hora},
                )

                self.assertRedirects(
                    response,
                    reverse("turnos:solicitud_publica"),
                    fetch_redirect_response=False,
                )

    def test_campo_de_horario_rechaza_hora_inexistente_sin_error_interno(self):
        campo = HorarioDisponibleChoiceField(
            choices=[("10:00", "10:00")],
            coerce=convertir_a_hora,
        )

        self.assertEqual(campo.clean("10:00"), time(10, 0))

        with self.assertRaises(forms.ValidationError):
            campo.clean("25:00")

    def test_reservar_horario_abre_formulario_de_datos(self):
        self._configurar_contacto_publico()

        response = self.client.get(
            reverse("turnos:solicitud_publica_datos"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": self.fecha_turno.isoformat(),
                "hora_inicio": "10:00",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Completá tus datos")
        self.assertContains(response, "Paso 2 de 3")
        self.assertContains(response, 'aria-label="Progreso de la solicitud"')
        self.assertContains(response, "Paula Publica")
        self.assertContains(response, "10:00 a 10:30")
        self.assertContains(response, 'Cambiar<span class="sr-only"> horario</span>')
        url_seleccion = (
            f"{reverse('turnos:solicitud_publica')}"
            f"?odontologo={self.odontologo.pk}&amp;fecha={self.fecha_turno.isoformat()}"
        )
        self.assertContains(response, f'class="public-progress-label" href="{url_seleccion}"')
        # Stepper, "Volver" y "Cambiar" vuelven a la misma selección.
        self.assertContains(response, f'href="{url_seleccion}"', count=3)
        self.assertContains(response, "public-progress is-advancing")
        html = response.content.decode()
        self.assertLess(html.index("public-patient-summary"), html.index("public-patient-form"))
        self.assertContains(response, "Si ya no está disponible, te avisamos para que elijas otro.")
        self.assertNotContains(response, "te mostramos otras opciones")
        self.assertContains(response, 'id="id_telefono-help"')
        self.assertContains(response, "Incluí el código de área.")
        self.assertContains(response, '<span class="field-label-note">(opcional)</span>')
        self.assertContains(response, "Conexión segura · </span>Tus datos están protegidos")
        self.assertContains(response, "Enviar solicitud")
        self.assertContains(response, "Tus datos de contacto")
        self.assertContains(
            response,
            "Lo usamos para enviarte códigos de acceso",
        )
        self.assertContains(
            response,
            "Usamos estos datos para gestionar tu turno y tu registro como paciente.",
        )
        self.assertContains(response, f'href="{reverse("privacidad")}" target="_blank"')
        self.assertContains(
            response,
            "Si ya sos paciente, tus datos registrados no se modifican automáticamente.",
        )
        self.assertContains(response, "Necesario si es tu primera solicitud")
        self.assertNotContains(response, "o dejá el campo vacío")
        self.assertContains(response, 'name="hora_inicio" value="10:00"')
        self.assertNotContains(response, 'name="hora_inicio" value="10:00:00"')
        self.assertNotContains(response, "Fecha de nacimiento")
        self.assertNotContains(response, "Sexo / género")
        self.assertNotContains(response, "Domicilio")
        self.assertNotContains(response, "Localidad")
        self.assertNotContains(response, "Obra social")
        self.assertNotContains(response, "Número de afiliado")
        self.assertNotContains(response, "Contacto de emergencia")

        self.assertNotContains(response, "consultorio-public-card")
        self.assertNotContains(response, "261 555 0101")
        self.assertNotContains(response, "turnos-publico@example.com")
        self.assertNotContains(response, "Politica visible solo en tarjetas publicas.")

    def test_formulario_publico_no_permite_buscar_fecha_pasada(self):
        fecha_pasada = timezone.localdate() - timedelta(days=1)

        response = self.client.get(
            reverse("turnos:solicitud_publica"),
            {
                "odontologo": self.odontologo.pk,
                "fecha": fecha_pasada.isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "La fecha no puede ser anterior a hoy.")

    def test_solicitud_publica_crea_paciente_y_turno_pendiente(self):
        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(),
        )

        turno = Turno.objects.get(motivo="Consulta inicial")

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(turno.estado, Turno.Estado.PENDIENTE)
        self.assertEqual(turno.paciente.documento, "38111222")
        self.assertEqual(turno.paciente.telefono, "1155667788")
        self.assertEqual(turno.paciente.email, "lucia@example.com")
        self.assertIsNone(turno.paciente.email_verificado_en)
        self.assertIsNone(turno.paciente.telefono_verificado_en)
        self.assertEqual(
            turno.paciente.estado_validacion_datos,
            Paciente.EstadoValidacionDatos.PENDIENTE,
        )
        self.assertEqual(turno.paciente.origen_alta, Paciente.OrigenAlta.SOLICITUD_PUBLICA)
        self.assertIsNone(turno.paciente.fecha_nacimiento)
        self.assertEqual(turno.paciente.genero, "")
        self.assertEqual(turno.paciente.domicilio, "")
        self.assertEqual(turno.paciente.localidad, "")
        self.assertEqual(turno.paciente.obra_social, "")
        self.assertEqual(turno.paciente.numero_afiliado, "")
        self.assertEqual(turno.paciente.contacto_emergencia, "")
        self.assertEqual(turno.hora_inicio, time(10, 0))
        self.assertEqual(turno.duracion_minutos, 30)
        self.assertTrue(
            PacienteOdontologo.objects.filter(
                paciente=turno.paciente,
                odontologo=self.odontologo,
                activo=True,
            ).exists()
        )
        solicitud = turno.solicitud_publica
        self.assertFalse(solicitud.paciente_existente)
        self.assertTrue(solicitud.requiere_revision)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.PENDIENTE,
        )
        self.assertEqual(solicitud.documento_enviado, "38111222")
        self.assertEqual(solicitud.nombre_enviado, "Lucia")
        self.assertEqual(solicitud.apellido_enviado, "Paz")
        self.assertEqual(solicitud.telefono_enviado, "1155667788")
        self.assertEqual(solicitud.email_enviado, "lucia@example.com")
        self.assertEqual(solicitud.motivo_enviado, "Consulta inicial")

    def test_solicitud_publica_termina_en_la_pantalla_de_recibida(self):
        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="38111999",
                email="banner@example.com",
                motivo="Consulta con banner",
            ),
            follow=True,
        )

        self.assertEqual(response.redirect_chain, [(reverse("turnos:solicitud_publica_ok"), 302)])
        self.assertContains(response, "Tu solicitud está en revisión")
        self.assertContains(response, "Todavía no tenés un turno.")
        self.assertContains(response, "no vayas sin esa confirmación")
        self.assertNotContains(response, "Recibimos")
        # Repite lo enviado, pero no promete recordatorios.
        self.assertContains(response, "public-received-turno")
        self.assertNotContains(response, "Recordatorio")
        self.assertContains(response, reverse("turnos:solicitud_publica"))
        self.assertContains(response, reverse("turnos:acceso_publico_solicitar"))

        portada = self.client.get(reverse("landing_publica"))

        self.assertNotContains(portada, "Tu solicitud está en revisión")

    def test_solicitud_publica_acepta_hora_enviada_con_segundos(self):
        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="38111223",
                hora_inicio="09:00:00",
                motivo="Consulta con segundos",
            ),
        )

        turno = Turno.objects.get(motivo="Consulta con segundos")

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(turno.estado, Turno.Estado.PENDIENTE)
        self.assertEqual(turno.hora_inicio, time(9, 0))

    def test_confirmacion_publica_muestra_datos_del_turno(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(),
        )

        response = self.client.get(reverse("turnos:solicitud_publica_ok"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Paula Publica")
        self.assertContains(response, date_format(self.fecha_turno, "j \\d\\e F"))
        self.assertContains(response, "10:00 a 10:30")
        self.assertContains(response, 'class="public-status-chip is-pendiente"')
        self.assertContains(response, "Pendiente de confirmación")
        self.assertContains(response, 'aria-current="step"')
        self.assertContains(
            response,
            "Guardá el email que ingresaste. Cuando el contacto quede habilitado",
        )
        self.assertNotContains(response, "Paz, Lucia")
        self.assertNotContains(response, "Consulta inicial")

    def test_linea_de_avance_no_se_repite_al_volver_con_errores(self):
        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"), self._datos_solicitud_publica(nombre="")
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Paso 2 de 3")
        self.assertNotContains(response, "is-advancing")

    def test_solicitud_recibida_con_logo_propio_no_dibuja_el_trazo(self):
        self._simular_envio_sin_detalle()
        with patch.object(ConfiguracionConsultorio, "logo_url", "/media/logo-propio.png"):
            response = self.client.get(reverse("turnos:solicitud_publica_ok"))

        self.assertNotContains(response, "public-received-trazo")
        self.assertContains(response, "public-received-icon")

    def _simular_envio_sin_detalle(self):
        session = self.client.session
        session["solicitud_turno_publica_enviada"] = None
        session.save()

    def test_confirmacion_publica_sin_haber_enviado_nada_vuelve_al_inicio(self):
        response = self.client.get(reverse("turnos:solicitud_publica_ok"))

        self.assertRedirects(response, reverse("turnos:solicitud_publica"))

    def test_confirmacion_publica_sin_turno_en_sesion_es_neutral(self):
        self._simular_envio_sin_detalle()
        response = self.client.get(reverse("turnos:solicitud_publica_ok"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Tu solicitud está en revisión")
        self.assertContains(response, "Todavía no tenés un turno.")
        self.assertNotContains(response, "public-received-turno")
        self.assertNotContains(response, "por WhatsApp")
        self.assertContains(response, "public-received-trazo")

        self._configurar_contacto_publico()
        response = self.client.get(reverse("turnos:solicitud_publica_ok"))

        self.assertContains(response, "por WhatsApp")
        self.assertContains(response, 'href="tel:261 555 0101"')

    def test_solicitud_publica_reutiliza_paciente_sin_reemplazar_datos(self):
        paciente = Paciente.objects.create(
            nombre="Viejo",
            apellido="Nombre",
            documento="39111222",
            telefono="1100000000",
            email="contacto-original@example.com",
            fecha_nacimiento=date(1990, 4, 15),
            obra_social="OSDE",
            contacto_emergencia="Rosa 3415550000",
        )
        actualizado_en_original = paciente.actualizado_en

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("turnos:solicitud_publica_datos"),
                {
                    "nombre": "Nadia",
                    "apellido": "Suarez",
                    "documento": "39.111.222",
                    "telefono": "1199999999",
                    "email": "nadia@example.com",
                    "odontologo": self.odontologo.pk,
                    "fecha": self.fecha_turno.isoformat(),
                    "hora_inicio": "11:00",
                    "motivo": "Control",
                    "idempotency_token": self._crear_idempotency_token(),
                },
            )

        paciente.refresh_from_db()
        turno = Turno.objects.get(motivo="Control")
        solicitud = turno.solicitud_publica

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(Paciente.objects.filter(documento="39111222").count(), 1)
        self.assertEqual(turno.paciente, paciente)
        self.assertEqual(paciente.nombre, "Viejo")
        self.assertEqual(paciente.apellido, "Nombre")
        self.assertEqual(paciente.telefono, "1100000000")
        self.assertEqual(paciente.email, "contacto-original@example.com")
        self.assertEqual(paciente.fecha_nacimiento, date(1990, 4, 15))
        self.assertEqual(paciente.obra_social, "OSDE")
        self.assertEqual(paciente.contacto_emergencia, "Rosa 3415550000")
        self.assertEqual(paciente.actualizado_en, actualizado_en_original)
        self.assertTrue(solicitud.paciente_existente)
        self.assertTrue(solicitud.requiere_revision)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.PENDIENTE,
        )
        self.assertEqual(solicitud.documento_enviado, "39111222")
        self.assertEqual(solicitud.nombre_enviado, "Nadia")
        self.assertEqual(solicitud.apellido_enviado, "Suarez")
        self.assertEqual(solicitud.telefono_enviado, "1199999999")
        self.assertEqual(solicitud.email_enviado, "nadia@example.com")
        self.assertEqual(
            set(solicitud.diferencias_detectadas),
            {"nombre", "apellido", "telefono", "email"},
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["contacto-original@example.com"])
        self.assertNotEqual(mail.outbox[0].to, ["nadia@example.com"])
        solicitud.refresh_from_db()
        self.assertIsNotNone(solicitud.notificacion_contacto_existente_en)

    def test_solicitud_publica_existente_con_email_vacio_conserva_email_y_no_marca_diferencia(self):
        paciente = Paciente.objects.create(
            nombre="Lucia",
            apellido="Paz",
            documento="39111223",
            telefono="1155667788",
            email="registrado@example.com",
        )

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="39.111.223",
                email="",
                hora_inicio="11:30",
                motivo="Email persistido",
            ),
        )

        paciente.refresh_from_db()
        turno = Turno.objects.get(motivo="Email persistido")
        solicitud = turno.solicitud_publica

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(turno.paciente, paciente)
        self.assertEqual(paciente.email, "registrado@example.com")
        self.assertEqual(solicitud.email_enviado, "")
        self.assertNotIn("email", solicitud.diferencias_detectadas)
        self.assertFalse(solicitud.requiere_revision)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.SIN_DIFERENCIAS,
        )

    def test_solicitud_publica_no_alerta_por_diferencias_solo_de_formato(self):
        paciente = Paciente.objects.create(
            nombre="Juan Carlos",
            apellido="Perez",
            documento="30123456",
            telefono="2604000000",
            email="paciente@email.com",
        )

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                nombre="  JUAN   CARLOS ",
                apellido="perez",
                documento="30.123.456",
                telefono="260 400-0000",
                email="PACIENTE@EMAIL.COM",
                hora_inicio="12:00",
                motivo="Formato equivalente",
            ),
        )

        paciente.refresh_from_db()
        turno = Turno.objects.get(motivo="Formato equivalente")
        solicitud = turno.solicitud_publica

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(turno.paciente, paciente)
        self.assertEqual(paciente.nombre, "Juan Carlos")
        self.assertEqual(paciente.telefono, "2604000000")
        self.assertEqual(solicitud.diferencias_detectadas, {})
        self.assertFalse(solicitud.requiere_revision)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.SIN_DIFERENCIAS,
        )
        self.assertNotIn("email", solicitud.diferencias_detectadas)
        self.assertEqual(solicitud.nombre_enviado, "JUAN   CARLOS")
        self.assertEqual(solicitud.documento_enviado, "30123456")

    def test_solicitud_publica_existente_sin_email_no_usa_email_enviado(self):
        paciente = Paciente.objects.create(
            nombre="Sin",
            apellido="Contacto",
            documento="40111222",
            telefono="",
            email="",
        )

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("turnos:solicitud_publica_datos"),
                self._datos_solicitud_publica(
                    nombre="Sin",
                    apellido="Contacto",
                    documento="40.111.222",
                    email="externo@example.com",
                    hora_inicio="12:30",
                    motivo="Sin contacto almacenado",
                ),
            )

        turno = Turno.objects.get(motivo="Sin contacto almacenado")
        solicitud = turno.solicitud_publica

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(turno.paciente, paciente)
        paciente.refresh_from_db()
        self.assertEqual(paciente.email, "")
        self.assertEqual(solicitud.email_enviado, "externo@example.com")
        self.assertIn("email", solicitud.diferencias_detectadas)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(solicitud.requiere_revision)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.PENDIENTE,
        )
        self.assertIn("sin email", solicitud.notificacion_contacto_existente_error.lower())

    def test_servicio_rechaza_paciente_nuevo_sin_email_sin_crear_registros(self):
        datos = self._datos_solicitud_publica(
            documento="81111222",
            email="",
            motivo="Servicio sin email",
        )
        datos.update(
            {
                "odontologo": self.odontologo,
                "fecha": self.fecha_turno,
                "hora_inicio": time(13, 0),
            }
        )

        with self.assertRaises(ValidationError) as contexto:
            crear_solicitud_publica_de_turno(datos)

        self.assertIn("email", contexto.exception.message_dict)
        self.assertFalse(Paciente.objects.filter(documento="81111222").exists())
        self.assertFalse(Turno.objects.filter(motivo="Servicio sin email").exists())
        self.assertFalse(
            SolicitudTurnoPublica.objects.filter(documento_enviado="81111222").exists()
        )

    def test_servicio_crea_paciente_nuevo_con_email_sin_verificar(self):
        datos = self._datos_solicitud_publica(
            documento="81111223",
            email="servicio@example.com",
            motivo="Servicio con email",
        )
        datos.update(
            {
                "odontologo": self.odontologo,
                "fecha": self.fecha_turno,
                "hora_inicio": time(13, 30),
            }
        )

        resultado = crear_solicitud_publica_de_turno(datos)
        paciente = resultado.paciente

        self.assertTrue(resultado.paciente_creado)
        self.assertEqual(paciente.email, "servicio@example.com")
        self.assertIsNone(paciente.email_verificado_en)
        self.assertEqual(paciente.origen_alta, Paciente.OrigenAlta.SOLICITUD_PUBLICA)
        self.assertEqual(
            paciente.estado_validacion_datos,
            Paciente.EstadoValidacionDatos.PENDIENTE,
        )
        self.assertIsNotNone(resultado.turno)
        self.assertEqual(resultado.solicitud.email_enviado, "servicio@example.com")

    def test_servicio_rechaza_paciente_existente_activo_sin_email_y_email_vacio(self):
        Paciente.objects.create(
            nombre="Sin",
            apellido="Email",
            documento="81111224",
            email="",
        )
        datos = self._datos_solicitud_publica(
            documento="81.111.224",
            email="",
            motivo="Existente sin email",
        )
        datos.update(
            {
                "odontologo": self.odontologo,
                "fecha": self.fecha_turno,
                "hora_inicio": time(14, 0),
            }
        )

        with self.assertRaises(ValidationError) as contexto:
            crear_solicitud_publica_de_turno(datos)

        self.assertIn("email", contexto.exception.message_dict)
        self.assertFalse(Turno.objects.filter(motivo="Existente sin email").exists())

    def test_solicitud_publica_rechaza_dni_invalido_sin_crear_paciente(self):
        for documento in ("123456", "123456789", "AB123456", "3012345O"):
            with self.subTest(documento=documento):
                response = self.client.post(
                    reverse("turnos:solicitud_publica_datos"),
                    self._datos_solicitud_publica(documento=documento, hora_inicio="12:00"),
                )
                self.assertContains(response, MENSAJE_DNI_INVALIDO)

        self.assertFalse(Paciente.objects.exists())
        self.assertFalse(Turno.objects.exists())

    def test_solicitud_publica_con_cero_inicial_reutiliza_al_paciente(self):
        paciente = Paciente.objects.create(
            nombre="Elsa", apellido="Mayor", documento="5123456", email="elsa@example.test"
        )

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(documento="05.123.456", hora_inicio="12:00"),
        )

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(Turno.objects.get().paciente, paciente)

    def test_acceso_publico_avisa_si_el_dni_tiene_un_formato_invalido(self):
        response = self.client.post(
            reverse("turnos:acceso_publico_solicitar"), {"documento": "123456"}
        )

        self.assertContains(response, MENSAJE_DNI_INVALIDO)

    def test_solicitud_publica_normaliza_dni_y_no_duplica_paciente(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="30.123.456",
                hora_inicio="12:00",
                motivo="Primer DNI normalizado",
            ),
        )
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="30-123-456",
                hora_inicio="12:30",
                motivo="Segundo DNI normalizado",
            ),
        )

        paciente = Paciente.objects.get(documento="30123456")

        self.assertEqual(Paciente.objects.filter(documento="30123456").count(), 1)
        self.assertEqual(
            SolicitudTurnoPublica.objects.filter(paciente=paciente).count(),
            2,
        )
        self.assertEqual(
            Turno.objects.filter(paciente=paciente, motivo__contains="DNI normalizado").count(),
            2,
        )

    def test_solicitud_publica_rollback_no_deja_paciente_ni_email(self):
        datos = self._datos_solicitud_publica(
            documento="48111222",
            motivo="Rollback publico",
        )
        datos.update(
            {
                "odontologo": self.odontologo,
                "fecha": self.fecha_turno,
                "hora_inicio": time(13, 0),
            }
        )

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with patch(
                "turnos.solicitudes_publicas.services.Turno.objects.create",
                side_effect=ValidationError("Fallo controlado"),
            ):
                with self.assertRaises(ValidationError):
                    crear_solicitud_publica_de_turno(datos)

        self.assertFalse(Paciente.objects.filter(documento="48111222").exists())
        self.assertFalse(Turno.objects.filter(motivo="Rollback publico").exists())
        self.assertFalse(
            SolicitudTurnoPublica.objects.filter(documento_enviado="48111222").exists()
        )
        self.assertEqual(callbacks, [])
        self.assertEqual(len(mail.outbox), 0)

    def test_fotografia_no_cambia_si_luego_se_modifica_el_paciente(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="50111222",
                motivo="Fotografia estable",
            ),
        )
        solicitud = SolicitudTurnoPublica.objects.get(documento_enviado="50111222")
        paciente = solicitud.paciente

        paciente.nombre = "Nombre Interno"
        paciente.email = "interno@example.com"
        paciente.save(update_fields=["nombre", "email", "actualizado_en"])
        solicitud.refresh_from_db()

        self.assertEqual(solicitud.nombre_enviado, "Lucia")
        self.assertEqual(solicitud.email_enviado, "lucia@example.com")

    def test_solicitud_publica_rechaza_horario_no_disponible(self):
        self._crear_turno_existente(Turno.Estado.PENDIENTE)

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                nombre="Clara",
                apellido="Luna",
                documento="41111222",
                email="",
                motivo="Horario ocupado",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Turno.objects.filter(motivo="Horario ocupado").exists())
        self.assertIn("hora_inicio", response.context["form"].errors)

    def test_solicitud_publica_rechaza_horario_ocupado_por_turno_confirmado(self):
        self._crear_turno_existente(Turno.Estado.CONFIRMADO)

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="41111223",
                motivo="Horario confirmado ocupado",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Turno.objects.filter(motivo="Horario confirmado ocupado").exists())
        self.assertIn("hora_inicio", response.context["form"].errors)

    def test_solicitud_publica_permite_horario_de_turno_cancelado(self):
        self._crear_turno_existente(Turno.Estado.CANCELADO)

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="41111224",
                motivo="Horario cancelado reutilizable",
            ),
        )

        turno = Turno.objects.get(motivo="Horario cancelado reutilizable")

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(turno.hora_inicio, time(10, 0))

    def test_solicitud_publica_rechaza_fecha_pasada(self):
        fecha_pasada = timezone.localdate() - timedelta(days=1)

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                nombre="Clara",
                apellido="Luna",
                documento="42111222",
                email="",
                fecha=fecha_pasada.isoformat(),
                motivo="Fecha pasada",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Turno.objects.filter(motivo="Fecha pasada").exists())
        self.assertIn("fecha", response.context["form"].errors)
        self.assertContains(response, "La fecha no puede ser anterior a hoy.")

    def test_solicitud_publica_muestra_mensajes_de_error_claros(self):
        response = self.client.post(reverse("turnos:solicitud_publica_datos"), {})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ingresá tu nombre.")
        self.assertContains(response, "Ingresá tu apellido.")
        self.assertContains(response, "Ingresá tu teléfono.")
        self.assertIn("documento", response.context["form"].errors)
        self.assertContains(response, "Elegí un odontólogo.")
        self.assertContains(response, "Elegí una fecha.")
        self.assertContains(response, "Elegí un horario disponible.")

    def test_ruta_antigua_de_solicitudes_redirige_a_turnos_por_revisar(self):
        solicitud, _ = self._crear_solicitud_existente_con_diferencias()
        self.client.force_login(self._crear_usuario_recepcion())

        response = self.client.get(reverse("turnos:solicitudes_publicas"))

        self.assertRedirects(response, f"{reverse('turnos:lista')}?datos_por_revisar=on")
        self.assertEqual(solicitud.turno.estado, Turno.Estado.PENDIENTE)

    def test_ruta_antigua_de_solicitudes_redirige_a_alertas_si_hay_solicitud_sin_turno(self):
        paciente = Paciente.objects.create(
            nombre="Archivado",
            apellido="Ruta",
            documento="69111222",
            email="archivado-ruta@example.com",
        )
        paciente.archivar_en_memoria(None, "Archivo previo")
        paciente.save()
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="69.111.222",
                nombre="Archivado",
                apellido="Ruta",
                email="nuevo-ruta@example.com",
                hora_inicio="13:30",
                motivo="Alerta ruta",
            ),
        )
        self.client.force_login(self._crear_usuario_recepcion(username="recepcion.ruta"))

        response = self.client.get(reverse("turnos:solicitudes_publicas"))

        self.assertRedirects(response, reverse("turnos:alertas_administrativas"))

    def test_odontologo_no_puede_ver_bandeja_de_solicitudes_publicas(self):
        solicitud, _ = self._crear_solicitud_existente_con_diferencias()
        self.client.force_login(self.odontologo.usuario)

        response = self.client.get(reverse("turnos:solicitudes_publicas"))
        response_revision = self.client.get(
            reverse("turnos:solicitud_publica_revision", kwargs={"pk": solicitud.id})
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response_revision.status_code, 403)

    def test_revision_solicitud_publica_requiere_csrf_en_post(self):
        solicitud, _ = self._crear_solicitud_existente_con_diferencias()
        usuario = self._crear_usuario_recepcion()
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(usuario)

        response = csrf_client.post(
            reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id}),
            {
                "duracion_rapida": "30",
                "accion_revision": "conservar",
            },
        )

        solicitud.refresh_from_db()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.PENDIENTE,
        )

    def test_revision_paciente_nuevo_usa_flujo_integrado_de_confirmacion(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="53111222",
                hora_inicio="12:00",
                motivo="Paciente nuevo UX",
            ),
        )
        solicitud = SolicitudTurnoPublica.objects.get(documento_enviado="53111222")
        self.client.force_login(self._crear_usuario_recepcion())

        response = self.client.get(
            reverse("turnos:solicitud_publica_revision", kwargs={"pk": solicitud.id})
        )

        self.assertRedirects(
            response, reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id})
        )

        response = self.client.get(reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Revisar y confirmar turno")
        self.assertContains(response, "El paciente nuevo se validará")
        self.assertContains(response, "Datos enviados desde la web")
        self.assertContains(response, "Turno solicitado")
        self.assertNotContains(response, "Diferencias informadas")
        self.assertNotContains(response, "Actualizar este campo")
        self.assertNotContains(response, 'name="campos"')
        self.assertNotIn("campos", response.context["form"].fields)

    def test_formulario_revision_paciente_nuevo_no_contiene_campo_campos(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="54111222",
                hora_inicio="12:00",
                motivo="Formulario sin campos",
            ),
        )
        solicitud = SolicitudTurnoPublica.objects.get(documento_enviado="54111222")

        form = RevisionYConfirmacionTurnoPublicoForm(solicitud=solicitud)

        self.assertNotIn("campos", form.fields)
        self.assertEqual(
            [choice[0] for choice in form.fields["accion_revision"].choices],
            ["validar_paciente"],
        )

    def test_confirmacion_integrada_muestra_comparacion_y_seleccion_de_campos(self):
        solicitud, _ = self._crear_solicitud_existente_con_diferencias()
        self.client.force_login(self._crear_usuario_recepcion())

        response = self.client.get(reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Revisar y confirmar turno")
        self.assertContains(response, "Datos enviados desde la web")
        self.assertContains(response, "Diferente")
        self.assertContains(response, 'name="campos"')
        self.assertContains(response, 'value="telefono"')
        self.assertContains(response, "Actualizar campos seleccionados")
        self.assertContains(response, 'type="radio"')
        self.assertContains(response, "Campos a actualizar")

    def test_recepcion_aplica_unicamente_campos_seleccionados(self):
        solicitud, paciente = self._crear_solicitud_existente_con_diferencias()
        usuario = self._crear_usuario_recepcion()
        self.client.force_login(usuario)

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id}),
            {
                "duracion_rapida": "30",
                "accion_revision": "aplicar_campos",
                "campos": ["telefono"],
                "observaciones": "Validado por llamada.",
            },
        )

        paciente.refresh_from_db()
        solicitud.refresh_from_db()
        solicitud.turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": solicitud.turno_id}))
        self.assertEqual(paciente.nombre, "Viejo")
        self.assertEqual(paciente.apellido, "Nombre")
        self.assertEqual(paciente.telefono, "1199999999")
        self.assertEqual(paciente.email, "contacto-original@example.com")
        self.assertEqual(solicitud.turno.estado, Turno.Estado.CONFIRMADO)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.CAMBIOS_APLICADOS,
        )
        self.assertEqual(solicitud.campos_actualizados, ["telefono"])
        self.assertIn("email", solicitud.campos_descartados)
        self.assertEqual(solicitud.revisada_por, usuario)
        self.assertIsNotNone(solicitud.revisada_en)
        self.assertEqual(solicitud.observaciones_revision, "Validado por llamada.")

    def test_recepcion_aplica_email_propuesto_y_lo_deja_sin_verificar(self):
        solicitud, paciente = self._crear_solicitud_existente_con_diferencias(hora_inicio="11:30")
        paciente.email_verificado_en = timezone.now()
        paciente.save(update_fields=["email_verificado_en", "actualizado_en"])
        usuario = self._crear_usuario_recepcion(username="recepcion.email")
        self.client.force_login(usuario)

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id}),
            {
                "duracion_rapida": "30",
                "accion_revision": "aplicar_campos",
                "campos": ["email"],
                "observaciones": "Email aplicado por recepcion.",
            },
        )

        paciente.refresh_from_db()
        solicitud.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": solicitud.turno_id}))
        self.assertEqual(paciente.email, "nadia@example.com")
        self.assertIsNone(paciente.email_verificado_en)
        self.assertEqual(solicitud.campos_actualizados, ["email"])
        self.assertEqual(solicitud.revisada_por, usuario)

    def test_recepcion_puede_conservar_datos_actuales(self):
        solicitud, paciente = self._crear_solicitud_existente_con_diferencias()
        verificado_en = timezone.now()
        paciente.email_verificado_en = verificado_en
        paciente.save(update_fields=["email_verificado_en", "actualizado_en"])
        usuario = self._crear_usuario_recepcion(username="recepcion.conservar")
        self.client.force_login(usuario)

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id}),
            {
                "duracion_rapida": "30",
                "accion_revision": "conservar",
                "observaciones": "No se aplican cambios.",
            },
        )

        paciente.refresh_from_db()
        solicitud.refresh_from_db()
        solicitud.turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": solicitud.turno_id}))
        self.assertEqual(paciente.telefono, "1100000000")
        self.assertEqual(paciente.email, "contacto-original@example.com")
        self.assertEqual(paciente.email_verificado_en, verificado_en)
        self.assertEqual(solicitud.turno.estado, Turno.Estado.CONFIRMADO)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.REVISADA_SIN_CAMBIOS,
        )
        self.assertEqual(solicitud.campos_actualizados, [])
        self.assertIn("email", solicitud.campos_descartados)
        self.assertFalse(solicitud.requiere_revision)

    def test_recepcion_no_borra_verificacion_si_email_aplicado_coincide_normalizado(self):
        verificado_en = timezone.now()
        paciente = Paciente.objects.create(
            nombre="Igual",
            apellido="Email",
            documento="82111222",
            telefono="1155667788",
            email="paciente@example.com",
            email_verificado_en=verificado_en,
        )
        turno = Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            fecha=self.fecha_turno,
            hora_inicio=time(14, 30),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )
        solicitud = SolicitudTurnoPublica.objects.create(
            paciente=paciente,
            turno=turno,
            paciente_existente=True,
            requiere_revision=True,
            documento_enviado=paciente.documento,
            nombre_enviado=paciente.nombre,
            apellido_enviado=paciente.apellido,
            telefono_enviado=paciente.telefono,
            email_enviado=" PACIENTE@example.com ",
            diferencias_detectadas={
                "email": {
                    "actual": "paciente@example.com",
                    "enviado": " PACIENTE@example.com ",
                }
            },
            estado_revision=SolicitudTurnoPublica.EstadoRevision.PENDIENTE,
        )
        actualizado_en_original = paciente.actualizado_en
        usuario = self._crear_usuario_recepcion(username="recepcion.email.igual")

        revisar_solicitud_publica(
            solicitud_id=solicitud.id,
            usuario=usuario,
            accion="aplicar_campos",
            campos_a_actualizar={"email"},
        )

        paciente.refresh_from_db()
        solicitud.refresh_from_db()

        self.assertEqual(paciente.email, "paciente@example.com")
        self.assertEqual(paciente.email_verificado_en, verificado_en)
        self.assertEqual(paciente.actualizado_en, actualizado_en_original)
        self.assertEqual(solicitud.campos_actualizados, [])
        self.assertEqual(solicitud.campos_descartados, ["email"])

    def test_recepcion_puede_mantener_pendiente_para_revisar_mas_tarde(self):
        paciente = Paciente.objects.create(
            nombre="Archivado",
            apellido="Pendiente",
            documento="67111222",
            email="archivado-pendiente@example.com",
        )
        paciente.archivar_en_memoria(None, "Archivo previo")
        paciente.save()
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="67.111.222",
                nombre="Archivado",
                apellido="Pendiente",
                email="nuevo-pendiente@example.com",
                hora_inicio="12:30",
                motivo="Alerta pendiente",
            ),
        )
        solicitud = SolicitudTurnoPublica.objects.get(paciente=paciente)
        usuario = self._crear_usuario_recepcion(username="recepcion.pendiente")
        self.client.force_login(usuario)

        response = self.client.post(
            reverse("turnos:solicitud_publica_revision", kwargs={"pk": solicitud.id}),
            {
                "accion": "mantener_pendiente",
                "observaciones": "Falta llamar al paciente.",
            },
            follow=True,
        )

        paciente.refresh_from_db()
        solicitud.refresh_from_db()

        self.assertEqual(
            response.redirect_chain, [(reverse("turnos:alertas_administrativas"), 302)]
        )
        self.assertContains(
            response,
            "La solicitud permanece pendiente para revisarla más adelante.",
        )
        self.assertEqual(paciente.nombre, "Archivado")
        self.assertFalse(paciente.activo)
        self.assertIsNone(solicitud.turno_id)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.PENDIENTE,
        )
        self.assertTrue(solicitud.requiere_revision)
        self.assertIsNone(solicitud.revisada_por)
        self.assertIsNone(solicitud.revisada_en)
        self.assertEqual(solicitud.observaciones_revision, "Falta llamar al paciente.")

    def test_recepcion_rechaza_solicitud_y_cancela_turno_sin_eliminar_paciente(self):
        solicitud, paciente = self._crear_solicitud_existente_con_diferencias()
        turno = solicitud.turno
        usuario = self._crear_usuario_recepcion(username="recepcion.rechazar")
        self.client.force_login(usuario)

        response = self.client.post(
            reverse("turnos:rechazar_solicitud_publica", kwargs={"pk": turno.pk}),
            {
                "motivo": "Solicitud no validada por recepcion.",
            },
        )

        solicitud.refresh_from_db()
        turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertTrue(Paciente.objects.filter(pk=paciente.pk).exists())
        self.assertTrue(Turno.objects.filter(pk=turno.pk).exists())
        self.assertEqual(turno.estado, Turno.Estado.CANCELADO)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.RECHAZADA,
        )
        self.assertFalse(solicitud.requiere_revision)
        self.assertEqual(solicitud.revisada_por, usuario)

    def test_revision_no_puede_procesarse_dos_veces(self):
        solicitud, paciente = self._crear_solicitud_existente_con_diferencias()
        self.client.force_login(self._crear_usuario_recepcion())
        url = reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id})

        self.client.post(
            url,
            {
                "duracion_rapida": "30",
                "accion_revision": "conservar",
            },
        )
        response = self.client.post(
            url,
            {
                "duracion_rapida": "30",
            },
        )

        paciente.refresh_from_db()
        solicitud.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(paciente.email, "contacto-original@example.com")
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.REVISADA_SIN_CAMBIOS,
        )
        self.assertContains(response, "Solo se pueden confirmar turnos pendientes.")

    def test_recepcion_valida_paciente_nuevo_desde_revision(self):
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="52111222",
                hora_inicio="12:00",
                motivo="Validacion nueva",
            ),
        )
        solicitud = SolicitudTurnoPublica.objects.get(documento_enviado="52111222")
        paciente = solicitud.paciente
        usuario = self._crear_usuario_recepcion(username="recepcion.validar")
        self.client.force_login(usuario)

        response = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": solicitud.turno_id}),
            {
                "duracion_rapida": "30",
                "accion_revision": "validar_paciente",
            },
        )

        paciente.refresh_from_db()
        solicitud.refresh_from_db()
        solicitud.turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": solicitud.turno_id}))
        self.assertEqual(
            paciente.estado_validacion_datos,
            Paciente.EstadoValidacionDatos.VALIDADO,
        )
        self.assertEqual(paciente.validado_por, usuario)
        self.assertIsNotNone(paciente.validado_en)
        self.assertEqual(
            solicitud.estado_revision,
            SolicitudTurnoPublica.EstadoRevision.REVISADA_SIN_CAMBIOS,
        )
        self.assertEqual(solicitud.turno.estado, Turno.Estado.CONFIRMADO)

    def test_turno_publico_aparece_en_listado_y_agendas_con_datos_por_revisar(self):
        solicitud, _ = self._crear_solicitud_existente_con_diferencias()
        usuario = self._crear_usuario_recepcion(username="recepcion.listado")
        self.client.force_login(usuario)

        response = self.client.get(reverse("turnos:lista"), {"datos_por_revisar": "on"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Solicitud web")
        self.assertContains(response, "Datos por revisar")
        self.assertContains(response, reverse("turnos:detalle", kwargs={"pk": solicitud.turno_id}))

        response_dia = self.client.get(
            reverse("turnos:agenda_dia"),
            {"fecha": self.fecha_turno.isoformat()},
        )
        response_semana = self.client.get(
            reverse("turnos:agenda_semana"),
            {"fecha": self.fecha_turno.isoformat()},
        )

        self.assertContains(response_dia, "Datos por revisar")
        self.assertContains(response_semana, "Datos por revisar")

    def test_detalle_turno_muestra_solicitud_web_y_mensaje_sin_permiso_de_revision(self):
        solicitud, _ = self._crear_solicitud_existente_con_diferencias()
        asignar_rol(self.odontologo.usuario, ROL_ODONTOLOGO)
        self.client.force_login(self.odontologo.usuario)

        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": solicitud.turno_id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Solicitud realizada desde la web")
        self.assertContains(response, "Datos por revisar")
        self.assertContains(
            response, "Este turno requiere revisión administrativa antes de confirmarse."
        )
        self.assertNotContains(response, "Revisar y confirmar turno")

    def test_inicio_separa_datos_por_revisar_de_alertas_administrativas(self):
        self._crear_solicitud_existente_con_diferencias()
        paciente = Paciente.objects.create(
            nombre="Archivado",
            apellido="Inicio",
            documento="68111222",
            email="archivado-inicio@example.com",
        )
        paciente.archivar_en_memoria(None, "Archivo previo")
        paciente.save()
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="68.111.222",
                nombre="Archivado",
                apellido="Inicio",
                email="nuevo-inicio@example.com",
                hora_inicio="13:00",
                motivo="Alerta inicio",
            ),
        )
        self.client.force_login(self._crear_usuario_recepcion(username="recepcion.inicio"))

        response = self.client.get(reverse("inicio"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Datos por revisar")
        self.assertContains(response, "Alertas administrativas")
        self.assertContains(response, reverse("turnos:alertas_administrativas"))

    def test_solicitudes_llega_a_las_dos_listas_aunque_haya_alertas(self):
        self.client.force_login(self._crear_usuario_recepcion(username="recepcion.solicitudes"))
        url_revisar = f"{reverse('turnos:lista')}?datos_por_revisar=on"
        url_alertas = reverse("turnos:alertas_administrativas")

        for url in (url_revisar, url_alertas):
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assertContains(response, "<h1>Solicitudes</h1>", html=True)
                self.assertContains(response, f'href="{url_revisar}"')
                self.assertContains(response, f'href="{url_alertas}"')

        # Aplicar otro filtro no puede sacar a la persona de Solicitudes.
        self.assertContains(
            self.client.get(url_revisar),
            '<input type="hidden" name="datos_por_revisar" value="on">',
            html=True,
        )

    def test_datos_por_revisar_es_un_filtro_para_quien_no_revisa_solicitudes(self):
        asignar_rol(self.odontologo.usuario, ROL_ODONTOLOGO)
        self.client.force_login(self.odontologo.usuario)

        response = self.client.get(reverse("turnos:lista"), {"datos_por_revisar": "on"})

        self.assertContains(response, "<h1>Agenda</h1>", html=True)
        self.assertContains(response, "1 activo")
        self.assertContains(response, 'type="checkbox" name="datos_por_revisar"')
        self.assertNotContains(response, reverse("turnos:alertas_administrativas"))

    def test_admin_solicitud_publica_mantiene_fotografia_readonly(self):
        from django.contrib.admin.sites import AdminSite

        from turnos.admin import SolicitudTurnoPublicaAdmin

        admin_model = SolicitudTurnoPublicaAdmin(SolicitudTurnoPublica, AdminSite())
        readonly = set(admin_model.get_readonly_fields(None))

        self.assertTrue(
            {
                "documento_enviado",
                "nombre_enviado",
                "apellido_enviado",
                "telefono_enviado",
                "email_enviado",
                "motivo_enviado",
            }.issubset(readonly)
        )

    def _crear_paciente_publico(self, documento="38111222", email="lucia@example.com"):
        return Paciente.objects.create(
            nombre="Lucia",
            apellido="Paz",
            documento=documento,
            telefono="1155667788",
            email=email,
        )

    def _crear_turno_publico(
        self, paciente, estado=Turno.Estado.PENDIENTE, hora_inicio=time(9, 0), motivo="Control"
    ):
        return Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            fecha=self.fecha_turno,
            hora_inicio=hora_inicio,
            duracion_minutos=30,
            estado=estado,
            motivo=motivo,
        )

    def _solicitar_y_validar_acceso_publico(self, paciente, codigo="123456"):
        mail.outbox.clear()

        with (
            patch("turnos.public_access.services.generar_codigo_otp", return_value=codigo),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
                follow=True,
            )

        self.assertEqual(
            response.redirect_chain, [(reverse("turnos:acceso_publico_verificar"), 302)]
        )
        desafio = DesafioAccesoPublicoTurnos.objects.get(paciente=paciente)

        self.assertTrue(check_password(codigo, desafio.codigo_hash))
        self.assertNotIn(codigo, desafio.codigo_hash)
        self.assertEqual(len(mail.outbox), 1)

        response = self.client.post(
            reverse("turnos:acceso_publico_verificar"),
            {"codigo": codigo},
        )

        self.assertRedirects(response, reverse("turnos:mis_turnos_publico"))
        desafio.refresh_from_db()
        paciente.refresh_from_db()

        self.assertIsNotNone(desafio.validado_en)
        self.assertIsNotNone(paciente.email_verificado_en)
        self.assertIn(PUBLIC_ACCESS_SESSION_KEY, self.client.session)
        self.assertNotIn(PUBLIC_ACCESS_PENDING_CHALLENGE_KEY, self.client.session)
        return desafio

    def _generar_permiso_publico(self, turno, tipo_accion):
        self.client.get(reverse("turnos:mis_turnos_publico"))
        accion = AccionPublicaTurno.objects.get(
            turno=turno,
            tipo_accion=tipo_accion,
            utilizado_en__isnull=True,
            revocado_en__isnull=True,
        )
        token = self.client.session[PUBLIC_ACTION_TOKENS_SESSION_KEY][str(accion.id)]
        return accion, token

    def test_solicitar_acceso_publico_no_enumera_pacientes(self):
        paciente = self._crear_paciente_publico()
        self._crear_turno_publico(paciente, motivo="Motivo privado")

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            with self.captureOnCommitCallbacks(execute=True):
                response_real = self.client.post(
                    reverse("turnos:acceso_publico_solicitar"),
                    {"documento": paciente.documento},
                    follow=True,
                )
            response_ficticia = self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": "99999999"},
                follow=True,
            )

        self.assertEqual(response_real.status_code, 200)
        self.assertEqual(response_ficticia.status_code, 200)
        self.assertContains(response_real, "Revis")
        self.assertContains(response_ficticia, "Revis")
        self.assertNotContains(response_real, paciente.email)
        self.assertNotContains(response_real, paciente.telefono)
        self.assertNotContains(response_real, "Motivo privado")
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(
            DesafioAccesoPublicoTurnos.objects.filter(
                paciente__isnull=True,
                canal=DesafioAccesoPublicoTurnos.Canal.FICTICIO,
            ).exists()
        )

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
        TURNSTILE_REQUIRED_AFTER_ATTEMPTS=0,
    )
    def test_acceso_publico_sin_completar_turnstile_no_dice_que_se_envio_un_codigo(self):
        with patch("turnos.public_access.views.validar_turnstile") as validar_turnstile:
            validar_turnstile.return_value = SimpleNamespace(valido=False)
            response = self.client.post(
                reverse("turnos:acceso_publico_solicitar"), {"documento": "39111000"}
            )

        self.assertContains(response, "Completá la verificación de seguridad para continuar.")
        self.assertNotContains(response, "recibirás un código")
        self.assertContains(response, "cf-turnstile")
        self.assertFalse(DesafioAccesoPublicoTurnos.objects.exists())

    @override_settings(
        TURNOS_PUBLIC_ACCESS_REQUEST_LIMIT=1,
        TURNOS_PUBLIC_RESEND_LIMIT=1,
        TURNOS_PUBLIC_RESEND_SECONDS=0,
    )
    def test_personas_en_la_misma_conexion_reciben_y_reenvian_su_codigo(self):
        for numero in range(3):
            paciente = self._crear_paciente_publico(
                documento=f"3911100{numero}", email=f"persona{numero}@example.com"
            )
            persona = Client()
            for url, datos in (
                ("turnos:acceso_publico_solicitar", {"documento": paciente.documento}),
                ("turnos:acceso_publico_verificar", {"accion": "reenviar"}),
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    persona.post(reverse(url), datos)

        self.assertEqual(
            [email.to[0] for email in mail.outbox],
            [f"persona{numero}@example.com" for numero in range(3) for _ in range(2)],
        )

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
        TURNSTILE_REQUIRED_AFTER_ATTEMPTS=0,
    )
    def test_solicitar_acceso_publico_valida_turnstile_si_corresponde(self):
        paciente = self._crear_paciente_publico()

        with (
            patch("turnos.public_access.views.validar_turnstile") as validar_turnstile,
            patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"),
        ):
            validar_turnstile.return_value = SimpleNamespace(valido=True)
            response = self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {
                    "documento": paciente.documento,
                    "cf-turnstile-response": "turnstile-token",
                },
            )

        self.assertRedirects(response, reverse("turnos:acceso_publico_verificar"))
        validar_turnstile.assert_called_once_with("turnstile-token", "127.0.0.1")
        self.assertTrue(DesafioAccesoPublicoTurnos.objects.filter(paciente=paciente).exists())

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
        TURNSTILE_REQUIRED_AFTER_ATTEMPTS=99,
    )
    def test_solicitar_acceso_publico_no_exige_turnstile_antes_del_umbral(self):
        paciente = self._crear_paciente_publico()

        with (
            patch("turnos.public_access.views.validar_turnstile") as validar_turnstile,
            patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"),
        ):
            response = self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )

        self.assertRedirects(response, reverse("turnos:acceso_publico_verificar"))
        validar_turnstile.assert_not_called()

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
        TURNSTILE_REQUIRED_AFTER_ATTEMPTS=0,
    )
    def test_solicitar_acceso_publico_rechaza_turnstile_invalido(self):
        paciente = self._crear_paciente_publico()

        with patch("turnos.public_access.views.validar_turnstile") as validar_turnstile:
            validar_turnstile.return_value = SimpleNamespace(valido=False)
            response = self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {
                    "documento": paciente.documento,
                    "cf-turnstile-response": "turnstile-token",
                },
            )

        self.assertEqual(response.status_code, 200)
        validar_turnstile.assert_called_once_with("turnstile-token", "127.0.0.1")
        self.assertFalse(DesafioAccesoPublicoTurnos.objects.exists())

    def test_mis_turnos_destaca_el_primer_turno_futuro(self):
        paciente = self._crear_paciente_publico()
        pasado = Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            # Siempre pasado y laboral, sea cual sea el día en que corre el test.
            fecha=obtener_fecha_laboral_futura() - timedelta(days=7),
            hora_inicio=time(9, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control pasado",
        )
        futuro = self._crear_turno_publico(paciente, hora_inicio=time(9, 0))
        siguiente = self._crear_turno_publico(paciente, hora_inicio=time(11, 0))

        self._solicitar_y_validar_acceso_publico(paciente)
        response = self.client.get(reverse("turnos:mis_turnos_publico"))

        self.assertEqual(response.context["proximo_turno"]["turno"], futuro)
        self.assertEqual(
            [item["turno"] for item in response.context["turnos_siguientes"]], [siguiente]
        )
        self.assertEqual([item["turno"] for item in response.context["turnos_pasados"]], [pasado])
        self.assertContains(response, "Tu próximo turno")
        self.assertContains(response, "Más adelante")
        # Los pasados van plegados y el acceso se avisa una sola vez.
        self.assertContains(response, '<details class="public-mine-past">')
        self.assertContains(response, "Turnos pasados (1)")
        self.assertContains(response, "Tu acceso es temporal", count=1)
        self.assertNotContains(response, "Acceso verificado")
        self.assertContains(response, 'class="public-status-chip is-pendiente"')
        self.assertContains(response, 'class="public-status-chip is-confirmado"')
        self.assertContains(response, reverse("turnos:acceso_publico_cerrar"))

    def test_verificar_muestra_la_misma_espera_de_reenvio_para_cualquier_dni(self):
        paciente = self._crear_paciente_publico()
        respuestas = []
        for documento in (paciente.documento, "30999888"):
            cliente = Client()
            cliente.post(reverse("turnos:acceso_publico_solicitar"), {"documento": documento})
            respuestas.append(cliente.get(reverse("turnos:acceso_publico_verificar")))

        for response in respuestas:
            self.assertEqual(response.status_code, 200)
            # Es el mismo setting que aplica el cooldown en reenviar_codigo_acceso_publico.
            self.assertContains(
                response, "Entre un envío y otro tiene que pasar al menos 1 minuto."
            )
            self.assertContains(response, "Nunca te vamos a pedir este código")
            self.assertNotContains(response, "Reenviar en")

        for segundos, esperado in ((90, "al menos 90 segundos."), (0, None)):
            with override_settings(TURNOS_PUBLIC_RESEND_SECONDS=segundos):
                cliente = Client()
                cliente.post(reverse("turnos:acceso_publico_solicitar"), {"documento": "30999777"})
                response = cliente.get(reverse("turnos:acceso_publico_verificar"))
            if esperado:
                self.assertContains(response, esperado)
            else:
                self.assertNotContains(response, "Entre un envío y otro")

    def test_mis_turnos_publico_requiere_sesion_verificada(self):
        response = self.client.get(reverse("turnos:mis_turnos_publico"))

        self.assertRedirects(response, reverse("turnos:acceso_publico_solicitar"))

    def test_codigo_correcto_habilita_sesion_y_lista_solo_turnos_activos_propios(self):
        paciente = self._crear_paciente_publico()
        otro_paciente = self._crear_paciente_publico(documento="39111222", email="otro@example.com")
        self._crear_turno_publico(
            paciente, hora_inicio=time(9, 0), motivo="Motivo pendiente privado"
        )
        self._crear_turno_publico(
            paciente,
            estado=Turno.Estado.CONFIRMADO,
            hora_inicio=time(10, 0),
            motivo="Motivo confirmado privado",
        )
        self._crear_turno_publico(
            paciente,
            estado=Turno.Estado.CANCELADO,
            hora_inicio=time(11, 0),
            motivo="Motivo cancelado privado",
        )
        self._crear_turno_publico(
            otro_paciente, hora_inicio=time(12, 0), motivo="Turno ajeno privado"
        )

        self._solicitar_y_validar_acceso_publico(paciente)
        response = self.client.get(reverse("turnos:mis_turnos_publico"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "09:00 a 09:30")
        self.assertContains(response, "10:00 a 10:30")
        self.assertNotContains(response, "11:00 a 11:30")
        self.assertNotContains(response, "12:00 a 12:30")
        self.assertNotContains(response, "Motivo pendiente privado")
        self.assertNotContains(response, "Motivo confirmado privado")

    @override_settings(TURNOS_PUBLIC_OTP_ATTEMPTS=1)
    def test_codigo_incorrecto_invalida_desafio_al_superar_intentos(self):
        paciente = self._crear_paciente_publico()

        with (
            patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )

        response = self.client.post(
            reverse("turnos:acceso_publico_verificar"),
            {"codigo": "000000"},
        )
        desafio = DesafioAccesoPublicoTurnos.objects.get(paciente=paciente)

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(desafio.invalidado_en)
        self.assertNotIn(PUBLIC_ACCESS_SESSION_KEY, self.client.session)

    def test_desafio_ficticio_no_concede_acceso(self):
        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": "99999999"},
            )

        response = self.client.post(
            reverse("turnos:acceso_publico_verificar"),
            {"codigo": "123456"},
        )
        desafio = DesafioAccesoPublicoTurnos.objects.get(paciente__isnull=True)

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(desafio.invalidado_en)
        self.assertNotIn(PUBLIC_ACCESS_SESSION_KEY, self.client.session)

    def test_paciente_sin_email_persistido_genera_desafio_ficticio_y_no_envia_otp(self):
        paciente = self._crear_paciente_publico(documento="83111222", email="")

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            response = self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(DesafioAccesoPublicoTurnos.objects.filter(paciente=paciente).exists())
        self.assertTrue(
            DesafioAccesoPublicoTurnos.objects.filter(
                paciente__isnull=True,
                canal=DesafioAccesoPublicoTurnos.Canal.FICTICIO,
            ).exists()
        )

    def test_email_solo_propuesto_en_solicitud_no_habilita_otp(self):
        paciente = self._crear_paciente_publico(documento="83111223", email="")
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="83.111.223",
                email="propuesto@example.com",
                hora_inicio="15:00",
                motivo="Email propuesto",
            ),
        )
        paciente.refresh_from_db()
        mail.outbox.clear()

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )

        self.assertEqual(paciente.email, "")
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(DesafioAccesoPublicoTurnos.objects.filter(paciente__isnull=True).exists())

    def test_otp_usa_email_persistido_despues_de_aplicar_email_propuesto(self):
        paciente = self._crear_paciente_publico(documento="83111224", email="")
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="83.111.224",
                email="aplicado@example.com",
                hora_inicio="15:30",
                motivo="Email aplicado",
            ),
        )
        solicitud = SolicitudTurnoPublica.objects.get(paciente=paciente)
        usuario = self._crear_usuario_recepcion(username="recepcion.otp")

        revisar_solicitud_publica(
            solicitud_id=solicitud.id,
            usuario=usuario,
            accion="aplicar_campos",
            campos_a_actualizar={"email"},
        )
        paciente.refresh_from_db()

        self.assertEqual(paciente.email, "aplicado@example.com")
        self.assertIsNone(paciente.email_verificado_en)

        self._solicitar_y_validar_acceso_publico(paciente, codigo="654321")
        paciente.refresh_from_db()

        self.assertEqual(mail.outbox[0].to, ["aplicado@example.com"])
        self.assertIsNotNone(paciente.email_verificado_en)

    def test_otp_de_paciente_existente_ignora_email_publico_diferente(self):
        paciente = self._crear_paciente_publico(
            documento="83111225",
            email="persistido@example.com",
        )
        self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud_publica(
                documento="83.111.225",
                email="propuesto-distinto@example.com",
                hora_inicio="16:00",
                motivo="Email distinto OTP",
            ),
        )
        mail.outbox.clear()

        with (
            patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["persistido@example.com"])
        self.assertNotEqual(mail.outbox[0].to, ["propuesto-distinto@example.com"])

    def test_codigo_vencido_no_valida(self):
        paciente = self._crear_paciente_publico()

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )

        desafio = DesafioAccesoPublicoTurnos.objects.get(paciente=paciente)
        desafio.expira_en = timezone.now() - timedelta(seconds=1)
        desafio.save(update_fields=["expira_en"])

        response = self.client.post(
            reverse("turnos:acceso_publico_verificar"),
            {"codigo": "123456"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(PUBLIC_ACCESS_SESSION_KEY, self.client.session)

    def test_codigo_utilizado_no_puede_reutilizarse(self):
        paciente = self._crear_paciente_publico()
        desafio = self._solicitar_y_validar_acceso_publico(paciente)
        self.client.post(reverse("turnos:acceso_publico_cerrar"))
        session = self.client.session
        session[PUBLIC_ACCESS_PENDING_CHALLENGE_KEY] = str(desafio.id)
        session.save()

        response = self.client.post(
            reverse("turnos:acceso_publico_verificar"),
            {"codigo": "123456"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(PUBLIC_ACCESS_SESSION_KEY, self.client.session)

    def test_solicitar_codigo_nuevo_invalida_desafio_anterior(self):
        paciente = self._crear_paciente_publico()

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )
            primer_desafio = DesafioAccesoPublicoTurnos.objects.get(paciente=paciente)
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )

        primer_desafio.refresh_from_db()
        desafios_activos = DesafioAccesoPublicoTurnos.objects.filter(
            paciente=paciente,
            invalidado_en__isnull=True,
            validado_en__isnull=True,
        )

        self.assertIsNotNone(primer_desafio.invalidado_en)
        self.assertEqual(desafios_activos.count(), 1)

    def test_reenvio_respeta_cooldown(self):
        paciente = self._crear_paciente_publico()

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(
                    reverse("turnos:acceso_publico_solicitar"),
                    {"documento": paciente.documento},
                )
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("turnos:acceso_publico_verificar"),
                    {"accion": "reenviar"},
                )

        desafio = DesafioAccesoPublicoTurnos.objects.get(paciente=paciente)

        self.assertRedirects(response, reverse("turnos:acceso_publico_verificar"))
        self.assertEqual(desafio.cantidad_envios, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_cerrar_acceso_elimina_sesion_publica(self):
        paciente = self._crear_paciente_publico()
        self._crear_turno_publico(paciente)
        self._solicitar_y_validar_acceso_publico(paciente)

        response = self.client.post(reverse("turnos:acceso_publico_cerrar"))

        self.assertRedirects(response, reverse("turnos:acceso_publico_solicitar"))
        self.assertNotIn(PUBLIC_ACCESS_SESSION_KEY, self.client.session)
        self.assertRedirects(
            self.client.get(reverse("turnos:mis_turnos_publico")),
            reverse("turnos:acceso_publico_solicitar"),
        )

    def test_cancelacion_publica_segura_requiere_post_y_permiso_unico(self):
        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(
            paciente,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control",
        )
        self._solicitar_y_validar_acceso_publico(paciente)
        accion, token = self._generar_permiso_publico(
            turno,
            AccionPublicaTurno.TipoAccion.CANCELAR,
        )
        url = reverse("turnos:mis_turnos_cancelar", kwargs={"accion_id": accion.id})

        self.assertEqual(self.client.get(url).status_code, 405)

        response = self.client.post(
            url,
            {
                "accion_token": token,
                "motivo_cancelacion": "No puedo asistir.",
            },
        )
        turno.refresh_from_db()
        accion.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:mis_turnos_publico"))
        self.assertEqual(turno.estado, Turno.Estado.CANCELADO)
        self.assertEqual(turno.motivo_cancelacion_paciente, "No puedo asistir.")
        self.assertIsNotNone(accion.utilizado_en)

        response = self.client.post(
            url,
            {
                "accion_token": token,
                "motivo_cancelacion": "Segundo intento",
            },
        )
        turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:mis_turnos_publico"))
        self.assertEqual(turno.motivo_cancelacion_paciente, "No puedo asistir.")

    @override_settings(
        TURNOS_PUBLIC_ACTION_LIMIT=1,
        TURNOS_PUBLIC_ACTION_WINDOW_SECONDS=600,
    )
    def test_cancelacion_consume_limite_antes_de_validar_formulario(self):
        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(paciente, estado=Turno.Estado.CONFIRMADO)
        self._solicitar_y_validar_acceso_publico(paciente)
        accion, token = self._generar_permiso_publico(
            turno,
            AccionPublicaTurno.TipoAccion.CANCELAR,
        )
        url = reverse("turnos:mis_turnos_cancelar", kwargs={"accion_id": accion.id})

        primera = self.client.post(url, {"accion_token": "", "motivo_cancelacion": ""})
        segunda = self.client.post(
            url,
            {
                "accion_token": token,
                "motivo_cancelacion": "No puedo asistir.",
            },
        )

        turno.refresh_from_db()
        limite = LimitePublico.objects.get(ambito="cancelar")
        self.assertRedirects(primera, reverse("turnos:mis_turnos_publico"))
        self.assertEqual(segunda.status_code, 429)
        self.assertIn("Retry-After", segunda.headers)
        self.assertEqual(limite.contador, 2)
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)

    def test_permiso_publico_no_autoriza_turno_de_otro_paciente(self):
        paciente = self._crear_paciente_publico()
        otro_paciente = self._crear_paciente_publico(documento="39111222", email="otro@example.com")
        turno = self._crear_turno_publico(paciente, estado=Turno.Estado.CONFIRMADO)
        self._crear_turno_publico(otro_paciente, hora_inicio=time(12, 0))

        self._solicitar_y_validar_acceso_publico(paciente)
        accion, token = self._generar_permiso_publico(
            turno,
            AccionPublicaTurno.TipoAccion.CANCELAR,
        )
        self.client.post(reverse("turnos:acceso_publico_cerrar"))
        self._solicitar_y_validar_acceso_publico(otro_paciente)

        response = self.client.post(
            reverse("turnos:mis_turnos_cancelar", kwargs={"accion_id": accion.id}),
            {
                "accion_token": token,
                "motivo_cancelacion": "Intento ajeno",
            },
        )
        turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:mis_turnos_publico"))
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)
        self.assertEqual(turno.motivo_cancelacion_paciente, "")

    def test_reprogramacion_publica_segura_valida_disponibilidad_y_rota_version(self):
        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(paciente, estado=Turno.Estado.PENDIENTE)
        version_anterior = turno.version_publica
        self._crear_turno_publico(
            self._crear_paciente_publico(documento="40111222", email="ocupado@example.com"),
            estado=Turno.Estado.CONFIRMADO,
            hora_inicio=time(10, 0),
            motivo="Horario ocupado",
        )
        self._solicitar_y_validar_acceso_publico(paciente)
        accion, token = self._generar_permiso_publico(
            turno,
            AccionPublicaTurno.TipoAccion.REPROGRAMAR,
        )
        url = reverse("turnos:mis_turnos_reprogramar", kwargs={"accion_id": accion.id})
        horarios_url = reverse(
            "turnos:mis_turnos_reprogramar_horarios",
            kwargs={"accion_id": accion.id},
        )

        pagina = self.client.get(url)
        self.assertEqual(pagina.status_code, 200)
        self.assertContains(pagina, horarios_url)
        self.assertNotContains(pagina, f'data-turno-id="{turno.pk}"')
        self.assertNotContains(pagina, f"turno_id={turno.pk}")

        response_horarios = self.client.get(
            horarios_url,
            {"fecha": self.fecha_turno.isoformat()},
        )
        disponibilidad = response_horarios.json()
        horarios = [
            horario["label"]
            for horario in disponibilidad["horarios_manana"] + disponibilidad["horarios_tarde"]
        ]

        self.assertEqual(response_horarios.status_code, 200)
        self.assertIn("09:00", horarios)
        self.assertIn("12:00", horarios)
        self.assertNotIn("10:00", horarios)
        self.assertIn(
            self.fecha_turno.isoformat(),
            [dia["fecha"] for dia in disponibilidad["dias_cercanos"] if dia["seleccionado"]],
        )

        response = self.client.post(
            url,
            {
                "accion_token": token,
                "fecha": self.fecha_turno.isoformat(),
                "hora_inicio": "10:00",
            },
        )
        turno.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ese horario ya no está disponible. Elegí otro horario.")
        self.assertEqual(turno.hora_inicio, time(9, 0))

        # Con otra fecha rechazada, la pantalla sigue mostrando el turno que está guardado.
        response = self.client.post(
            url,
            {
                "accion_token": token,
                "fecha": (self.fecha_turno + timedelta(days=1)).isoformat(),
                "hora_inicio": "03:00",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["turno"].fecha, self.fecha_turno)

        response = self.client.post(
            url,
            {
                "accion_token": token,
                "fecha": self.fecha_turno.isoformat(),
                "hora_inicio": "12:00",
            },
        )
        turno.refresh_from_db()
        accion.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:mis_turnos_publico"))
        self.assertEqual(turno.hora_inicio, time(12, 0))
        self.assertNotEqual(turno.version_publica, version_anterior)
        self.assertIsNotNone(accion.utilizado_en)

    def test_reprogramacion_publica_lista_los_horarios_en_orden_cronologico(self):
        from turnos.models import TipoTurno

        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(paciente, estado=Turno.Estado.PENDIENTE)
        tipo = TipoTurno.objects.create(
            nombre="Control",
            slug="control-reprogramacion",
            icono=TipoTurno.Icono.CONTROL,
            visible_publicamente=True,
        )
        Turno.objects.filter(pk=turno.pk).update(
            tipo_turno=tipo,
            tipo_turno_nombre_snapshot="Control",
            duracion_atencion_minutos=30,
            margen_posterior_minutos_snapshot=0,
            algoritmo_horario_version="smart-v2",
        )
        self._solicitar_y_validar_acceso_publico(paciente)
        accion, _token = self._generar_permiso_publico(
            turno,
            AccionPublicaTurno.TipoAccion.REPROGRAMAR,
        )

        response = self.client.get(
            reverse("turnos:mis_turnos_reprogramar_horarios", kwargs={"accion_id": accion.id}),
            {"fecha": self.fecha_turno.isoformat()},
        )
        contenido = response.json()
        horarios = contenido["horarios_manana"] + contenido["horarios_tarde"]
        valores = [horario["label"] for horario in horarios]

        self.assertEqual(response.status_code, 200)
        # Sin grupos de recomendados/alternativos ni puntajes, y sin datos del turno.
        self.assertEqual(
            set(contenido),
            {
                "ok",
                "mensaje",
                "odontologo",
                "fecha",
                "dias_cercanos",
                "dias_sin_horarios",
                "avisos_cierre",
                "horarios_manana",
                "horarios_tarde",
                "proximo_disponible",
            },
        )
        self.assertTrue(valores)
        self.assertEqual(valores, sorted(valores))
        self.assertTrue(all(set(horario) == {"label", "url"} for horario in horarios))

        pagina = self.client.get(
            reverse("turnos:mis_turnos_reprogramar", kwargs={"accion_id": accion.id})
        )
        opciones = [
            valor
            for valor, _etiqueta in pagina.context["form"].fields["hora_inicio"].choices
            if valor
        ]
        self.assertEqual(opciones, sorted(opciones))
        self.assertNotContains(pagina, "Ver más horarios")

    def test_reprogramacion_publica_apaga_dias_cerrados_y_ofrece_el_proximo(self):
        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(paciente, estado=Turno.Estado.PENDIENTE)
        ExcepcionAgenda.objects.create(
            odontologo=self.odontologo,
            fecha_desde=self.fecha_turno,
            fecha_hasta=self.fecha_turno,
            tipo=ExcepcionAgenda.Tipo.OTRO,
            motivo="Motivo interno",
            mensaje_publico="Cerrado por mantenimiento.",
        )
        self._solicitar_y_validar_acceso_publico(paciente)
        accion, _token = self._generar_permiso_publico(
            turno, AccionPublicaTurno.TipoAccion.REPROGRAMAR
        )
        url = reverse("turnos:mis_turnos_reprogramar_horarios", kwargs={"accion_id": accion.id})

        response = self.client.get(url, {"fecha": self.fecha_turno.isoformat()})
        contenido = response.json()

        self.assertTrue(contenido["ok"])
        self.assertEqual(contenido["horarios_manana"] + contenido["horarios_tarde"], [])
        self.assertIn(self.fecha_turno.isoformat(), contenido["dias_sin_horarios"])
        self.assertGreater(
            contenido["proximo_disponible"]["fecha"]["iso"], self.fecha_turno.isoformat()
        )
        self.assertEqual(
            [aviso["mensaje"] for aviso in contenido["avisos_cierre"]],
            ["Cerrado por mantenimiento."],
        )
        self.assertNotContains(response, "Motivo interno")

        fuera = self.client.get(url, {"fecha": "2020-01-01"}).json()
        self.assertFalse(fuera["ok"])
        self.assertTrue(fuera["mensaje"])

    def test_reprogramacion_de_un_pedido_pasado_arranca_en_la_ventana(self):
        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(paciente, estado=Turno.Estado.PENDIENTE)
        Turno.objects.filter(pk=turno.pk).update(fecha=timezone.localdate() - timedelta(days=3))
        turno.refresh_from_db()
        self._solicitar_y_validar_acceso_publico(paciente)
        accion, _token = self._generar_permiso_publico(
            turno, AccionPublicaTurno.TipoAccion.REPROGRAMAR
        )

        pagina = self.client.get(
            reverse("turnos:mis_turnos_reprogramar", kwargs={"accion_id": accion.id})
        )

        campo = pagina.context["form"]["fecha"]
        self.assertEqual(campo.value().isoformat(), campo.field.widget.attrs["min"])

    @override_settings(
        TURNOS_PUBLIC_ACTION_LIMIT=1,
        TURNOS_PUBLIC_ACTION_WINDOW_SECONDS=600,
    )
    def test_reprogramacion_consume_limite_antes_de_validar_formulario(self):
        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(paciente, estado=Turno.Estado.PENDIENTE)
        self._solicitar_y_validar_acceso_publico(paciente)
        accion, token = self._generar_permiso_publico(
            turno,
            AccionPublicaTurno.TipoAccion.REPROGRAMAR,
        )
        url = reverse("turnos:mis_turnos_reprogramar", kwargs={"accion_id": accion.id})

        primera = self.client.post(url, {"accion_token": token})
        segunda = self.client.post(
            url,
            {
                "accion_token": token,
                "fecha": self.fecha_turno.isoformat(),
                "hora_inicio": "12:00",
            },
        )

        turno.refresh_from_db()
        limite = LimitePublico.objects.get(ambito="reprogramar")
        self.assertEqual(primera.status_code, 200)
        self.assertEqual(segunda.status_code, 429)
        self.assertIn("Retry-After", segunda.headers)
        self.assertEqual(limite.contador, 2)
        self.assertEqual(turno.hora_inicio, time(9, 0))

    def test_permiso_publico_caduca_si_el_turno_cambia(self):
        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(paciente, estado=Turno.Estado.PENDIENTE)
        self._solicitar_y_validar_acceso_publico(paciente)
        accion, token = self._generar_permiso_publico(
            turno,
            AccionPublicaTurno.TipoAccion.CANCELAR,
        )

        turno.hora_inicio = time(12, 0)
        turno.save(update_fields=["hora_inicio", "actualizado_en"])

        response = self.client.post(
            reverse("turnos:mis_turnos_cancelar", kwargs={"accion_id": accion.id}),
            {
                "accion_token": token,
                "motivo_cancelacion": "Token viejo",
            },
        )
        turno.refresh_from_db()

        self.assertRedirects(response, reverse("turnos:mis_turnos_publico"))
        self.assertEqual(turno.estado, Turno.Estado.PENDIENTE)
        self.assertEqual(turno.motivo_cancelacion_paciente, "")

    @override_settings(
        TURNOS_PUBLIC_ACCESS_REQUEST_LIMIT=1,
        TURNOS_PUBLIC_ACCESS_REQUEST_WINDOW_SECONDS=600,
    )
    def test_fallo_db_en_rate_limit_otp_devuelve_503_neutral(self):
        paciente = self._crear_paciente_publico()

        with patch(
            "turnos.public_access.services.incrementar_limite",
            side_effect=ProteccionPublicaNoDisponible(),
        ):
            response = self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn("Retry-After", response.headers)
        self.assertContains(
            response,
            "No pudimos completar la operación en este momento",
            status_code=503,
        )
        self.assertFalse(DesafioAccesoPublicoTurnos.objects.exists())

    @override_settings(
        TURNOS_PUBLIC_ACCESS_REQUEST_LIMIT=1,
        TURNOS_PUBLIC_ACCESS_REQUEST_WINDOW_SECONDS=600,
    )
    def test_solicitud_acceso_publico_aplica_rate_limit_con_hashes(self):
        paciente = self._crear_paciente_publico()

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(
                    reverse("turnos:acceso_publico_solicitar"),
                    {"documento": paciente.documento},
                )
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": paciente.documento},
            )

        dni_hash = hash_valor_publico(paciente.documento, "dni")
        limite = LimitePublico.objects.get(ambito="solicitud_dni", sujeto_hash=dni_hash)

        self.assertEqual(limite.contador, 2)
        self.assertNotEqual(limite.sujeto_hash, paciente.documento)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(TURNOS_PUBLIC_ACCESS_REQUEST_LIMIT=1, TURNOS_PUBLIC_RESEND_SECONDS=0)
    def test_pedido_limitado_no_anula_el_codigo_que_ya_recibio_el_paciente(self):
        paciente = self._crear_paciente_publico()
        url = reverse("turnos:acceso_publico_solicitar")
        verificar = reverse("turnos:acceso_publico_verificar")
        otra_persona = Client()

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(url, {"documento": paciente.documento})
                # Piden de más tanto el paciente como alguien que conoce su DNI.
                for cliente in (self.client, otra_persona):
                    self.assertRedirects(
                        cliente.post(url, {"documento": paciente.documento}), verificar
                    )
                otra_persona.post(verificar, {"accion": "reenviar"})

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(otra_persona.post(verificar, {"codigo": "123456"}).status_code, 200)
        self.assertRedirects(
            self.client.post(verificar, {"codigo": "123456"}),
            reverse("turnos:mis_turnos_publico"),
        )

    @override_settings(
        TURNOS_PUBLIC_ACCESS_IP_LIMIT=1,
        TURNOS_PUBLIC_ACCESS_REQUEST_WINDOW_SECONDS=600,
    )
    def test_solicitud_acceso_publico_aplica_rate_limit_por_ip(self):
        paciente = self._crear_paciente_publico()
        otro_paciente = self._crear_paciente_publico(documento="39111222", email="otro@example.com")

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(
                    reverse("turnos:acceso_publico_solicitar"),
                    {"documento": paciente.documento},
                    REMOTE_ADDR="203.0.113.10",
                )
            self.client.post(
                reverse("turnos:acceso_publico_solicitar"),
                {"documento": otro_paciente.documento},
                REMOTE_ADDR="203.0.113.10",
            )

        ip_hash = hash_valor_publico("203.0.113.10", "ip")
        limite = LimitePublico.objects.get(ambito="solicitud_ip", sujeto_hash=ip_hash)

        self.assertEqual(limite.contador, 2)
        self.assertNotEqual(limite.sujeto_hash, "203.0.113.10")
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SECRET_KEY="secret-key",
        TURNSTILE_VERIFY_URL="https://turnstile.example.test/siteverify",
        TURNSTILE_TIMEOUT_SECONDS=1,
    )
    def test_turnstile_timeout_falla_de_forma_segura(self):
        from turnos.integrations.turnstile import validar_turnstile

        with patch("turnos.integrations.turnstile.urlopen", side_effect=TimeoutError):
            resultado = validar_turnstile("turnstile-token", "203.0.113.10")

        self.assertFalse(resultado.valido)
        self.assertTrue(resultado.requerido)
        self.assertEqual(resultado.error, "TimeoutError")

    def test_comando_limpieza_elimina_desafios_y_acciones_inactivas(self):
        paciente = self._crear_paciente_publico()
        turno = self._crear_turno_publico(paciente)
        ahora = timezone.now()
        desafio_expirado = DesafioAccesoPublicoTurnos.objects.create(
            paciente=paciente,
            codigo_hash="hash",
            expira_en=ahora - timedelta(minutes=1),
        )
        desafio_activo = DesafioAccesoPublicoTurnos.objects.create(
            paciente=paciente,
            codigo_hash="hash",
            expira_en=ahora + timedelta(minutes=5),
        )
        accion_expirada = AccionPublicaTurno.objects.create(
            paciente=paciente,
            turno=turno,
            tipo_accion=AccionPublicaTurno.TipoAccion.CANCELAR,
            token_hash="hash",
            version_turno=turno.version_publica,
            expira_en=ahora - timedelta(minutes=1),
        )
        accion_usada = AccionPublicaTurno.objects.create(
            paciente=paciente,
            turno=turno,
            tipo_accion=AccionPublicaTurno.TipoAccion.REPROGRAMAR,
            token_hash="hash",
            version_turno=turno.version_publica,
            expira_en=ahora + timedelta(minutes=5),
            utilizado_en=ahora,
        )
        accion_activa = AccionPublicaTurno.objects.create(
            paciente=paciente,
            turno=turno,
            tipo_accion=AccionPublicaTurno.TipoAccion.CANCELAR,
            token_hash="hash",
            version_turno=turno.version_publica,
            expira_en=ahora + timedelta(minutes=5),
        )
        salida = StringIO()

        call_command("limpiar_desafios_acceso_publico", stdout=salida)

        self.assertFalse(DesafioAccesoPublicoTurnos.objects.filter(pk=desafio_expirado.pk).exists())
        self.assertTrue(DesafioAccesoPublicoTurnos.objects.filter(pk=desafio_activo.pk).exists())
        self.assertFalse(AccionPublicaTurno.objects.filter(pk=accion_expirada.pk).exists())
        self.assertFalse(AccionPublicaTurno.objects.filter(pk=accion_usada.pk).exists())
        self.assertTrue(AccionPublicaTurno.objects.filter(pk=accion_activa.pk).exists())
        self.assertIn("acciones eliminadas", salida.getvalue())


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="turnos@example.com",
)
class TurnoEmailNotificationTests(TestCase):
    def setUp(self):
        usuario = get_user_model().objects.create_user(
            username="recepcion.email",
            first_name="Rocio",
            last_name="Email",
        )
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        self.client.force_login(usuario)
        self.odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-EMAIL",
            duracion_turno_minutos=30,
        )
        crear_disponibilidad_laboral(self.odontologo)
        self.fecha_turno = obtener_fecha_laboral_futura()
        self.paciente = Paciente.objects.create(
            nombre="Paula",
            apellido="Correo",
            documento="45111222",
            email="paula@example.com",
        )

    def test_solicitud_publica_envia_email_al_paciente(self):
        self.client.logout()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("turnos:solicitud_publica_datos"),
                {
                    "nombre": "Lucia",
                    "apellido": "Mail",
                    "documento": "46111222",
                    "telefono": "1155667788",
                    "email": "lucia@example.com",
                    "odontologo": self.odontologo.pk,
                    "fecha": self.fecha_turno.isoformat(),
                    "hora_inicio": "10:00",
                    "motivo": "Consulta inicial",
                    "idempotency_token": crear_idempotency_token_para_cliente(self.client),
                },
            )

        self.assertRedirects(response, reverse("turnos:solicitud_publica_ok"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["lucia@example.com"])
        self.assertIn("Recibimos tu solicitud de turno", mail.outbox[0].subject)
        self.assertIn("Pendiente", mail.outbox[0].body)

    def test_confirmar_turno_envia_email_al_paciente(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Control",
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
                {"duracion_rapida": 30},
            )

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["paula@example.com"])
        self.assertIn("Tu turno fue confirmado", mail.outbox[0].subject)
        self.assertIn("Confirmado", mail.outbox[0].body)

    def test_cancelar_turno_envia_email_al_paciente(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control",
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("turnos:cancelar", kwargs={"pk": turno.pk}))

        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["paula@example.com"])
        self.assertIn("Tu turno fue cancelado", mail.outbox[0].subject)
        self.assertIn("Cancelado", mail.outbox[0].body)

    def test_reprogramar_turno_actualiza_google_calendar_y_envia_email(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control",
        )

        with patch("turnos.google_calendar_sync.sincronizar_turno_actualizado") as sincronizar_mock:
            with self.captureOnCommitCallbacks(execute=True):
                reprogramar_turno(
                    turno,
                    {
                        "fecha": date(2026, 5, 8),
                        "hora_inicio": time(11, 0),
                        "duracion_minutos": 30,
                    },
                )

        turno.refresh_from_db()
        self.assertEqual(turno.hora_inicio, time(11, 0))
        sincronizar_mock.assert_called_once()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["paula@example.com"])
        self.assertIn("Tu turno fue reprogramado", mail.outbox[0].subject)
        self.assertIn("Nuevo horario: 11:00", mail.outbox[0].body)

    def test_recordatorio_turno_envia_email_al_paciente(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control",
        )

        resultado = notificar_recordatorio_turno(turno)

        self.assertTrue(resultado.enviada)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["paula@example.com"])
        self.assertIn("Recordatorio de tu turno", mail.outbox[0].subject)
        self.assertIn("Te recordamos que tenes un turno confirmado.", mail.outbox[0].body)

    def test_recordatorios_se_envian_solo_a_turnos_confirmados_proximos(self):
        ahora = timezone.make_aware(
            datetime(2026, 5, 7, 10, 0),
            timezone.get_current_timezone(),
        )
        turno_proximo = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Recordatorio esperado",
        )
        turno_pendiente = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 30),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )
        turno_fuera_de_ventana = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(11, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )
        paciente_sin_email = Paciente.objects.create(
            nombre="Sin",
            apellido="Email",
            documento="47111222",
        )
        turno_sin_email = Turno.objects.create(
            paciente=paciente_sin_email,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(11, 30),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        turnos_para_recordatorio = obtener_turnos_para_recordatorio(
            horas_anticipacion=24,
            ahora=ahora,
        )
        resultado = enviar_recordatorios_email(
            horas_anticipacion=24,
            ahora=ahora,
        )

        turno_proximo.refresh_from_db()
        turno_pendiente.refresh_from_db()
        turno_fuera_de_ventana.refresh_from_db()
        turno_sin_email.refresh_from_db()

        self.assertEqual(turnos_para_recordatorio, [turno_proximo])
        self.assertEqual(resultado.encontrados, 1)
        self.assertEqual(resultado.enviados, 1)
        self.assertEqual(resultado.fallidos, 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["paula@example.com"])
        self.assertIsNotNone(turno_proximo.recordatorio_email_enviado_en)
        self.assertIsNone(turno_pendiente.recordatorio_email_enviado_en)
        self.assertIsNone(turno_fuera_de_ventana.recordatorio_email_enviado_en)
        self.assertIsNone(turno_sin_email.recordatorio_email_enviado_en)

    def test_recordatorios_no_se_envian_dos_veces(self):
        ahora = timezone.make_aware(
            datetime(2026, 5, 7, 10, 0),
            timezone.get_current_timezone(),
        )
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        primer_resultado = enviar_recordatorios_email(
            horas_anticipacion=24,
            ahora=ahora,
        )
        segundo_resultado = enviar_recordatorios_email(
            horas_anticipacion=24,
            ahora=ahora,
        )

        turno.refresh_from_db()

        self.assertEqual(primer_resultado.enviados, 1)
        self.assertEqual(segundo_resultado.encontrados, 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIsNotNone(turno.recordatorio_email_enviado_en)

    def test_no_envia_email_si_el_paciente_no_tiene_email(self):
        self.paciente.email = ""
        self.paciente.save(update_fields=["email", "actualizado_en"])
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
                {"duracion_rapida": 30},
            )

        self.assertEqual(mail.outbox, [])

    def test_error_smtp_no_interrumpe_confirmacion_del_turno(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )

        with self.assertLogs("turnos.notifications", level="WARNING"):
            with patch("turnos.notifications.send_mail", side_effect=OSError("SMTP caido")):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(
                        reverse("turnos:confirmar", kwargs={"pk": turno.pk}),
                        {"duracion_rapida": 30},
                    )

        turno.refresh_from_db()
        self.assertRedirects(response, reverse("turnos:detalle", kwargs={"pk": turno.pk}))
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)

    def test_notificacion_puede_fallar_fuerte_para_pruebas_reales(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        with self.assertLogs("turnos.notifications", level="WARNING"):
            with patch("turnos.notifications.send_mail", side_effect=OSError("SMTP caido")):
                with self.assertRaises(OSError):
                    notificar_turno_confirmado(turno, fail_silently=False)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="turnos@example.com",
)
class EmailManagementCommandTests(TestCase):
    def test_probar_email_envia_mensaje_de_prueba(self):
        salida = StringIO()

        call_command("probar_email", "destino@example.com", stdout=salida)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["destino@example.com"])
        self.assertIn("Email de prueba", mail.outbox[0].subject)
        self.assertIn("configuración de email", mail.outbox[0].body)
        self.assertIn("Email de prueba enviado a destino@example.com.", salida.getvalue())

    def test_probar_email_rechaza_destinatario_invalido(self):
        with self.assertRaises(CommandError):
            call_command("probar_email", "email-invalido")

    def test_probar_notificaciones_email_envia_los_tres_mensajes(self):
        salida = StringIO()

        call_command("probar_notificaciones_email", "destino@example.com", stdout=salida)

        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(mail.outbox[0].to, ["destino@example.com"])
        self.assertEqual(mail.outbox[1].to, ["destino@example.com"])
        self.assertEqual(mail.outbox[2].to, ["destino@example.com"])
        self.assertIn("Recibimos tu solicitud de turno", mail.outbox[0].subject)
        self.assertIn("Tu turno fue confirmado", mail.outbox[1].subject)
        self.assertIn("Tu turno fue cancelado", mail.outbox[2].subject)
        self.assertIn("Se enviaron 3 notificaciones a destino@example.com.", salida.getvalue())

    def test_probar_notificaciones_email_rechaza_destinatario_invalido(self):
        with self.assertRaises(CommandError):
            call_command("probar_notificaciones_email", "email-invalido")

    def test_enviar_recordatorios_email_envia_turnos_confirmados_proximos(self):
        usuario = get_user_model().objects.create_user(
            username="dra.recordatorios",
            first_name="Rita",
            last_name="Recordatorios",
        )
        odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-REC",
            duracion_turno_minutos=30,
        )
        crear_disponibilidad_laboral(odontologo)
        paciente = Paciente.objects.create(
            nombre="Paciente",
            apellido="Recordatorio",
            documento="48111222",
            email="paciente@example.com",
        )
        turno = Turno.objects.create(
            paciente=paciente,
            odontologo=odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )
        ahora = timezone.make_aware(
            datetime(2026, 5, 7, 10, 0),
            timezone.get_current_timezone(),
        )
        salida = StringIO()

        with patch("turnos.services.timezone.now", return_value=ahora):
            call_command("enviar_recordatorios_email", "--horas", "24", stdout=salida)

        turno.refresh_from_db()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["paciente@example.com"])
        self.assertIn("Recordatorio de tu turno", mail.outbox[0].subject)
        self.assertIsNotNone(turno.recordatorio_email_enviado_en)
        self.assertIn("Recordatorios encontrados: 1. Enviados: 1. Fallidos: 0.", salida.getvalue())

    def test_enviar_recordatorios_email_rechaza_horas_invalidas(self):
        with self.assertRaises(CommandError):
            call_command("enviar_recordatorios_email", "--horas", "0")

    def test_enviar_recordatorios_email_puede_fallar_si_hay_errores(self):
        usuario = get_user_model().objects.create_user(
            username="dra.recordatorios.error",
            first_name="Rita",
            last_name="Error",
        )
        odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-REC-ERR",
            duracion_turno_minutos=30,
        )
        crear_disponibilidad_laboral(odontologo)
        paciente = Paciente.objects.create(
            nombre="Paciente",
            apellido="Error",
            documento="49111222",
            email="paciente-error@example.com",
        )
        Turno.objects.create(
            paciente=paciente,
            odontologo=odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )
        ahora = timezone.make_aware(
            datetime(2026, 5, 7, 10, 0),
            timezone.get_current_timezone(),
        )

        salida = StringIO()

        with patch("turnos.services.timezone.now", return_value=ahora):
            with self.assertLogs("turnos.notifications", level="WARNING"):
                with patch("turnos.notifications.send_mail", side_effect=OSError("SMTP caido")):
                    with self.assertRaises(CommandError):
                        call_command(
                            "enviar_recordatorios_email",
                            "--horas",
                            "24",
                            "--fallar-si-hay-errores",
                            stdout=salida,
                        )


class HorariosDisponiblesTests(TestCase):
    def setUp(self):
        usuario = get_user_model().objects.create_user(
            username="dr.romero",
            first_name="Pablo",
            last_name="Romero",
        )
        self.odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-99999",
            duracion_turno_minutos=30,
            hora_inicio_atencion=time(9, 0),
            hora_fin_atencion=time(11, 0),
        )
        DisponibilidadOdontologo.objects.create(
            odontologo=self.odontologo,
            dia_semana=DisponibilidadOdontologo.DiaSemana.VIERNES,
            hora_inicio=time(9, 0),
            hora_fin=time(11, 0),
        )
        self.paciente = Paciente.objects.create(
            nombre="Tomas",
            apellido="Silva",
            documento="33111222",
        )

    def test_calcula_horarios_disponibles_del_dia(self):
        horarios = obtener_horarios_disponibles(self.odontologo, date(2026, 5, 8))

        self.assertEqual(
            horarios,
            [time(9, 0), time(9, 30), time(10, 0), time(10, 30)],
        )

    def test_turnos_activos_bloquean_horarios_disponibles(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 30),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        horarios = obtener_horarios_disponibles(self.odontologo, date(2026, 5, 8))

        self.assertEqual(horarios, [time(9, 0), time(10, 0), time(10, 30)])

    def test_turnos_cancelados_no_bloquean_horarios_disponibles(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 30),
            duracion_minutos=30,
            estado=Turno.Estado.CANCELADO,
        )

        horarios = obtener_horarios_disponibles(self.odontologo, date(2026, 5, 8))

        self.assertIn(time(9, 30), horarios)

    def test_puede_excluir_turno_actual_al_calcular_horarios(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(9, 30),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        horarios = obtener_horarios_disponibles(
            self.odontologo,
            date(2026, 5, 8),
            turno_excluido=turno,
        )

        self.assertIn(time(9, 30), horarios)

    def test_dia_sin_disponibilidad_no_tiene_horarios(self):
        horarios = obtener_horarios_disponibles(self.odontologo, date(2026, 5, 9))

        self.assertEqual(horarios, [])


class ExcepcionAgendaTests(TestCase):
    def setUp(self):
        self.usuario_recepcion = get_user_model().objects.create_user(
            username="recepcion.excepciones"
        )
        asignar_rol(self.usuario_recepcion, ROL_RECEPCIONISTA)
        self.usuario_odontologo = get_user_model().objects.create_user(
            username="dra.excepciones",
            first_name="Ana",
            last_name="Agenda",
        )
        asignar_rol(self.usuario_odontologo, ROL_ODONTOLOGO)
        self.odontologo = Odontologo.objects.create(
            usuario=self.usuario_odontologo,
            matricula="MN-EXC",
        )
        crear_disponibilidad_laboral(self.odontologo)
        self.fecha = obtener_fecha_laboral_futura()
        self.paciente = Paciente.objects.create(
            nombre="Julia",
            apellido="Ramos",
            documento="90111222",
        )

    def test_excepcion_parcial_requiere_horarios_validos(self):
        excepcion = ExcepcionAgenda(
            tipo=ExcepcionAgenda.Tipo.BLOQUEO_PARCIAL,
            odontologo=self.odontologo,
            fecha_desde=self.fecha,
            fecha_hasta=self.fecha,
            todo_el_dia=False,
            motivo="Capacitación",
        )

        with self.assertRaises(ValidationError):
            excepcion.full_clean()

    def test_no_permite_duplicado_activo_equivalente(self):
        self._crear_excepcion(todo_el_dia=True)

        with self.assertRaises(ValidationError):
            self._crear_excepcion(todo_el_dia=True)

    def test_excepcion_no_se_borra_para_conservar_auditoria(self):
        excepcion = self._crear_excepcion(todo_el_dia=True)

        with self.assertRaises(ProtectedError):
            excepcion.delete()

    def test_excepcion_de_dia_completo_quita_horarios_disponibles(self):
        self._crear_excepcion(todo_el_dia=True)

        horarios = obtener_horarios_disponibles(self.odontologo, self.fecha)

        self.assertEqual(horarios, [])

    def test_excepcion_parcial_quita_solo_horarios_superpuestos(self):
        self._crear_excepcion(
            todo_el_dia=False,
            hora_inicio=time(10, 0),
            hora_fin=time(11, 0),
        )

        horarios = obtener_horarios_disponibles(self.odontologo, self.fecha)

        self.assertIn(time(9, 0), horarios)
        self.assertNotIn(time(10, 0), horarios)
        self.assertNotIn(time(10, 30), horarios)
        self.assertIn(time(11, 0), horarios)

    def test_excepcion_global_bloquea_a_todos_los_odontologos(self):
        self._crear_excepcion(odontologo=None, todo_el_dia=True)

        horarios = obtener_horarios_disponibles(self.odontologo, self.fecha)

        self.assertEqual(horarios, [])

    def test_turno_nuevo_no_puede_crearse_en_excepcion(self):
        self._crear_excepcion(todo_el_dia=True)

        with self.assertRaises(ValidationError):
            Turno.objects.create(
                paciente=self.paciente,
                odontologo=self.odontologo,
                fecha=self.fecha,
                hora_inicio=time(10, 0),
                duracion_minutos=30,
            )

    def test_crear_excepcion_con_turnos_afectados_requiere_confirmacion(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=self.fecha,
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        with self.assertRaises(TurnosAfectadosPorExcepcionError):
            crear_excepcion_agenda(
                {
                    "tipo": ExcepcionAgenda.Tipo.CAPACITACION,
                    "odontologo": self.odontologo,
                    "fecha_desde": self.fecha,
                    "fecha_hasta": self.fecha,
                    "todo_el_dia": True,
                    "hora_inicio": None,
                    "hora_fin": None,
                    "motivo": "Capacitación",
                    "mensaje_publico": "",
                },
                usuario=self.usuario_recepcion,
            )

        self.assertFalse(ExcepcionAgenda.objects.filter(motivo="Capacitación").exists())

    def test_crear_excepcion_con_confirmacion_deja_turno_afectado_intacto(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=self.fecha,
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
        )

        excepcion = crear_excepcion_agenda(
            {
                "tipo": ExcepcionAgenda.Tipo.CAPACITACION,
                "odontologo": self.odontologo,
                "fecha_desde": self.fecha,
                "fecha_hasta": self.fecha,
                "todo_el_dia": True,
                "hora_inicio": None,
                "hora_fin": None,
                "motivo": "Capacitación",
                "mensaje_publico": "",
            },
            usuario=self.usuario_recepcion,
            confirmar_afectados=True,
        )
        turno.refresh_from_db()

        self.assertTrue(excepcion.activo)
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)

    def test_ventana_publica_limita_fecha_reservable(self):
        ConfiguracionConsultorio.objects.update(
            ventana_reserva_publica_dias=1,
            permitir_reserva_publica_mismo_dia=True,
            anticipacion_minima_reserva_publica_minutos=0,
        )

        with self.assertRaises(ValidationError):
            validar_intervalo_reserva_publica(
                timezone.localdate() + timedelta(days=2),
                time(10, 0),
                30,
            )

    def test_horarios_publicos_respetan_anticipacion_minima(self):
        ConfiguracionConsultorio.objects.update(
            ventana_reserva_publica_dias=14,
            permitir_reserva_publica_mismo_dia=True,
            anticipacion_minima_reserva_publica_minutos=24 * 60,
        )
        hoy = timezone.localdate()
        DisponibilidadOdontologo.objects.get_or_create(
            odontologo=self.odontologo,
            dia_semana=hoy.weekday(),
            defaults={"hora_inicio": time(9, 0), "hora_fin": time(18, 0)},
        )

        horarios = obtener_horarios_publicos_disponibles(
            self.odontologo,
            hoy,
            duracion_minutos=30,
        )

        self.assertEqual(horarios, [])

    def test_vista_excepciones_requiere_login(self):
        url = reverse("turnos:excepciones")

        response = self.client.get(url)

        self.assertRedirects(response, f"{reverse('login')}?next={url}")

    def test_usuario_sin_permiso_recibe_403(self):
        usuario = get_user_model().objects.create_user(username="sin.excepciones")
        self.client.force_login(usuario)

        response = self.client.get(reverse("turnos:excepciones"))

        self.assertEqual(response.status_code, 403)

    def test_odontologo_crea_excepcion_solo_para_su_agenda(self):
        self.client.force_login(self.usuario_odontologo)

        response = self.client.post(
            reverse("turnos:excepcion_crear"),
            {
                "tipo": ExcepcionAgenda.Tipo.AUSENCIA_PERSONAL,
                "fecha_desde": self.fecha.isoformat(),
                "fecha_hasta": self.fecha.isoformat(),
                "todo_el_dia": "on",
                "motivo": "Ausencia",
                "mensaje_publico": "",
            },
        )

        self.assertRedirects(response, reverse("turnos:excepciones"))
        excepcion = ExcepcionAgenda.objects.get(motivo="Ausencia")
        self.assertEqual(excepcion.odontologo, self.odontologo)

    def test_odontologo_no_puede_editar_excepcion_global(self):
        excepcion = self._crear_excepcion(odontologo=None, todo_el_dia=True)
        self.client.force_login(self.usuario_odontologo)

        response = self.client.get(reverse("turnos:excepcion_editar", kwargs={"pk": excepcion.pk}))

        self.assertEqual(response.status_code, 403)

    def test_lista_solo_ofrece_editar_los_bloqueos_que_cada_uno_puede_modificar(self):
        propio = self._crear_excepcion(odontologo=self.odontologo, todo_el_dia=True)
        general = self._crear_excepcion(odontologo=None, todo_el_dia=True)

        for usuario, puede_general in (
            (self.usuario_odontologo, False),
            (self.usuario_recepcion, True),
        ):
            with self.subTest(usuario=usuario.username):
                self.client.force_login(usuario)
                response = self.client.get(reverse("turnos:excepciones"))

                self.assertEqual(set(response.context["excepciones"]), {propio, general})
                for excepcion, visible in ((propio, True), (general, puede_general)):
                    for accion in ("excepcion_editar", "excepcion_desactivar"):
                        url = reverse(f"turnos:{accion}", args=[excepcion.pk])
                        (self.assertContains if visible else self.assertNotContains)(response, url)

    def test_recepcionista_puede_crear_excepcion_global(self):
        self.client.force_login(self.usuario_recepcion)

        response = self.client.post(
            reverse("turnos:excepcion_crear"),
            {
                "tipo": ExcepcionAgenda.Tipo.CIERRE_CONSULTORIO,
                "odontologo": "",
                "fecha_desde": self.fecha.isoformat(),
                "fecha_hasta": self.fecha.isoformat(),
                "todo_el_dia": "on",
                "motivo": "Cierre operativo",
                "mensaje_publico": "Consultorio cerrado",
            },
        )

        self.assertRedirects(response, reverse("turnos:excepciones"))
        self.assertTrue(ExcepcionAgenda.objects.filter(odontologo__isnull=True).exists())

    def _crear_excepcion(self, odontologo="propio", **overrides):
        datos = {
            "tipo": ExcepcionAgenda.Tipo.CAPACITACION,
            "odontologo": self.odontologo if odontologo == "propio" else odontologo,
            "fecha_desde": self.fecha,
            "fecha_hasta": self.fecha,
            "todo_el_dia": True,
            "hora_inicio": None,
            "hora_fin": None,
            "motivo": "Capacitación",
            "mensaje_publico": "",
        }
        datos.update(overrides)
        return ExcepcionAgenda.objects.create(**datos)


class TurnoAccessTests(TestCase):
    def assert_requiere_login(self, url):
        self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")

    def test_listado_requiere_login(self):
        self.assert_requiere_login(reverse("turnos:lista"))

    def test_creacion_requiere_login(self):
        self.assert_requiere_login(reverse("turnos:crear"))

    def test_detalle_requiere_login(self):
        self.assert_requiere_login(reverse("turnos:detalle", kwargs={"pk": 1}))

    def test_edicion_requiere_login(self):
        self.assert_requiere_login(reverse("turnos:editar", kwargs={"pk": 1}))

    def test_reprogramacion_requiere_login(self):
        self.assert_requiere_login(reverse("turnos:reprogramar", kwargs={"pk": 1}))

    def test_agenda_diaria_requiere_login(self):
        self.assert_requiere_login(reverse("turnos:agenda_dia"))

    def test_agenda_semanal_requiere_login(self):
        self.assert_requiere_login(reverse("turnos:agenda_semana"))

    def test_cancelacion_requiere_login(self):
        url = reverse("turnos:cancelar", kwargs={"pk": 1})

        self.assertRedirects(self.client.post(url), f"{reverse('login')}?next={url}")

    def test_confirmacion_requiere_login(self):
        url = reverse("turnos:confirmar", kwargs={"pk": 1})

        self.assertRedirects(self.client.post(url), f"{reverse('login')}?next={url}")

    def test_reintentar_sincronizacion_requiere_login(self):
        url = reverse("turnos:reintentar_google_calendar", kwargs={"pk": 1})

        self.assertRedirects(self.client.post(url), f"{reverse('login')}?next={url}")


class TurnoRoleTests(TestCase):
    def setUp(self):
        usuario_odontologo = get_user_model().objects.create_user(
            username="dr.roles",
            first_name="Ramon",
            last_name="Roles",
        )
        asignar_rol(usuario_odontologo, ROL_ODONTOLOGO)
        self.odontologo = Odontologo.objects.create(
            usuario=usuario_odontologo,
            matricula="MN-ROL",
        )
        crear_disponibilidad_laboral(self.odontologo)

        otro_usuario = get_user_model().objects.create_user(
            username="dra.otra",
            first_name="Laura",
            last_name="Otra",
        )
        self.otro_odontologo = Odontologo.objects.create(
            usuario=otro_usuario,
            matricula="MN-OTRA",
        )
        crear_disponibilidad_laboral(self.otro_odontologo)

        self.paciente = Paciente.objects.create(
            nombre="Marta",
            apellido="Ruiz",
            documento="36111222",
        )
        self.turno_propio = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Turno propio",
        )
        self.turno_ajeno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.otro_odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Turno ajeno",
        )
        self.paciente_no_asociado = Paciente.objects.create(
            nombre="Noelia",
            apellido="Externa",
            documento="36111223",
        )
        self.turno_no_asociado = Turno.objects.create(
            paciente=self.paciente_no_asociado,
            odontologo=self.otro_odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(11, 0),
            duracion_minutos=30,
            motivo="Turno no asociado",
        )
        self.client.force_login(usuario_odontologo)

    def test_odontologo_lista_turnos_de_pacientes_asociados(self):
        response = self.client.get(reverse("turnos:lista"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Roles")
        self.assertContains(response, "Otra")
        self.assertContains(response, "Turno ajeno")
        self.assertNotContains(response, "Turno no asociado")
        self.assertEqual(response.context["resumen_turnos"]["total"], 2)
        self.assertNotContains(response, "Nuevo turno")
        self.assertNotContains(response, "Editar")

    def test_odontologo_puede_ver_detalle_de_turno_propio(self):
        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": self.turno_propio.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Turno propio")
        self.assertNotContains(response, "Reintentar sincronización")
        self.assertContains(response, "Reprogramar")
        self.assertNotContains(response, "Cancelar turno")

    def test_odontologo_puede_ver_turno_de_paciente_asociado_solo_lectura(self):
        response = self.client.get(reverse("turnos:detalle", kwargs={"pk": self.turno_ajeno.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Turno ajeno")
        self.assertNotContains(response, "Reprogramar")
        self.assertNotContains(response, "Reintentar sincronización")

    def test_odontologo_no_puede_ver_turno_no_asociado(self):
        response = self.client.get(
            reverse("turnos:detalle", kwargs={"pk": self.turno_no_asociado.pk})
        )

        self.assertEqual(response.status_code, 404)

    def test_odontologo_puede_reintentar_sincronizacion_de_turno_propio(self):
        with patch(
            "turnos.views.reintentar_sincronizacion_google_calendar",
            return_value=ResultadoSincronizacionGoogleCalendar(
                realizada=True,
                accion="actualizar",
            ),
        ) as sincronizar_mock:
            response = self.client.post(
                reverse(
                    "turnos:reintentar_google_calendar",
                    kwargs={"pk": self.turno_propio.pk},
                )
            )

        self.assertRedirects(
            response,
            reverse("turnos:detalle", kwargs={"pk": self.turno_propio.pk}),
        )
        sincronizar_mock.assert_called_once()

    def test_odontologo_no_puede_reintentar_sincronizacion_de_turno_ajeno(self):
        with patch("turnos.views.reintentar_sincronizacion_google_calendar") as sincronizar_mock:
            response = self.client.post(
                reverse(
                    "turnos:reintentar_google_calendar",
                    kwargs={"pk": self.turno_ajeno.pk},
                )
            )

        self.assertEqual(response.status_code, 403)
        sincronizar_mock.assert_not_called()

    def test_odontologo_puede_reprogramar_turno_propio(self):
        response = self.client.post(
            reverse("turnos:reprogramar", kwargs={"pk": self.turno_propio.pk}),
            {
                "fecha": "2026-05-08",
                "hora_inicio": "11:00",
                "duracion_minutos": 30,
            },
        )

        self.turno_propio.refresh_from_db()

        self.assertRedirects(
            response,
            reverse("turnos:detalle", kwargs={"pk": self.turno_propio.pk}),
        )
        self.assertEqual(self.turno_propio.hora_inicio, time(11, 0))

    def test_odontologo_no_puede_reprogramar_turno_ajeno(self):
        response = self.client.post(
            reverse("turnos:reprogramar", kwargs={"pk": self.turno_ajeno.pk}),
            {
                "fecha": "2026-05-08",
                "hora_inicio": "11:00",
                "duracion_minutos": 30,
            },
        )

        self.assertEqual(response.status_code, 403)

    def test_administrador_puede_reintentar_sin_boton_visible_en_detalle(self):
        usuario_admin = get_user_model().objects.create_user(
            username="admin.turnos",
            is_staff=True,
        )
        asignar_rol(usuario_admin, ROL_ADMINISTRADOR)
        self.client.force_login(usuario_admin)

        response_detalle = self.client.get(
            reverse("turnos:detalle", kwargs={"pk": self.turno_propio.pk})
        )

        self.assertEqual(response_detalle.status_code, 200)
        self.assertNotContains(response_detalle, "Reintentar sincronización")
        self.assertNotContains(response_detalle, "Reprogramar")
        self.assertNotContains(response_detalle, "Editar")
        self.assertNotContains(response_detalle, "Cancelar turno")

        with patch(
            "turnos.views.reintentar_sincronizacion_google_calendar",
            return_value=ResultadoSincronizacionGoogleCalendar(
                realizada=True,
                accion="actualizar",
            ),
        ) as sincronizar_mock:
            response_reintentar = self.client.post(
                reverse(
                    "turnos:reintentar_google_calendar",
                    kwargs={"pk": self.turno_propio.pk},
                )
            )

        self.assertRedirects(
            response_reintentar,
            reverse("turnos:detalle", kwargs={"pk": self.turno_propio.pk}),
        )
        sincronizar_mock.assert_called_once()

    def test_odontologo_no_puede_crear_editar_ni_cancelar_turnos(self):
        response_crear = self.client.get(reverse("turnos:crear"))
        response_editar = self.client.get(
            reverse("turnos:editar", kwargs={"pk": self.turno_propio.pk})
        )
        response_confirmar = self.client.post(
            reverse("turnos:confirmar", kwargs={"pk": self.turno_propio.pk})
        )
        url_cancelar = reverse("turnos:cancelar", kwargs={"pk": self.turno_propio.pk})
        response_ver_cancelar = self.client.get(url_cancelar)
        response_cancelar = self.client.post(url_cancelar)

        self.turno_propio.refresh_from_db()

        self.assertEqual(response_crear.status_code, 403)
        self.assertEqual(response_editar.status_code, 403)
        self.assertEqual(response_confirmar.status_code, 200)
        self.assertEqual(response_ver_cancelar.status_code, 403)
        self.assertEqual(response_cancelar.status_code, 403)
        self.assertEqual(self.turno_propio.estado, Turno.Estado.PENDIENTE)

    def test_agenda_de_odontologo_queda_filtrada_a_su_perfil(self):
        response = self.client.get(reverse("turnos:agenda_dia"), {"fecha": "2026-05-08"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Turno propio")
        self.assertNotContains(response, "Turno ajeno")


class AgendaSelectorsTests(TestCase):
    def setUp(self):
        usuario = get_user_model().objects.create_user(
            username="dra.agenda",
            first_name="Clara",
            last_name="Molina",
        )
        self.odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-11111",
        )
        crear_disponibilidad_laboral(self.odontologo)
        self.paciente = Paciente.objects.create(
            nombre="Nora",
            apellido="Vega",
            documento="34111222",
        )

    def test_obtiene_turnos_del_dia(self):
        turno_del_dia = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 11),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        turnos = obtener_turnos_del_dia(date(2026, 5, 8))

        self.assertEqual(list(turnos), [turno_del_dia])

    def test_obtiene_inicio_de_semana(self):
        self.assertEqual(obtener_inicio_semana(date(2026, 5, 8)), date(2026, 5, 4))

    def test_obtiene_bloques_de_agenda_del_dia(self):
        turno = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )

        bloques = obtener_bloques_agenda_del_dia(date(2026, 5, 8), self.odontologo)
        bloque_de_turno = next(bloque for bloque in bloques if bloque["hora_inicio"] == time(10, 0))

        self.assertEqual(bloques[0]["hora_inicio"], time(9, 0))
        self.assertEqual(bloques[-1]["hora_fin"], time(18, 0))
        self.assertEqual(bloque_de_turno["turnos"], [turno])

    def test_obtiene_turnos_de_la_semana(self):
        turno_lunes = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 4),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
        )
        turno_viernes = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(11, 0),
            duracion_minutos=30,
        )

        dias = obtener_turnos_de_la_semana(date(2026, 5, 8))

        self.assertEqual(dias[0]["turnos"], [turno_lunes])
        self.assertEqual(dias[4]["turnos"], [turno_viernes])


class AgendaViewsTests(TestCase):
    def setUp(self):
        usuario = get_user_model().objects.create_user(
            username="dra.vistas",
            first_name="Ines",
            last_name="Costa",
        )
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        self.client.force_login(usuario)
        self.odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-22222",
        )
        crear_disponibilidad_laboral(self.odontologo)
        self.paciente = Paciente.objects.create(
            nombre="Pedro",
            apellido="Luna",
            documento="35111222",
            telefono="1122334455",
            email="pedro@example.com",
        )

    def test_agenda_diaria_muestra_turnos_de_fecha_seleccionada(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Control diario",
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 11),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Fuera del dia",
        )

        response = self.client.get(reverse("turnos:agenda_dia"), {"fecha": "2026-05-08"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Control diario")
        self.assertContains(response, "10:00 a 10:30")
        self.assertContains(response, "1122334455")
        self.assertContains(response, "Contacto")
        self.assertContains(response, "status-pendiente")
        self.assertContains(response, "clinical-agenda-day")
        self.assertContains(response, f"{reverse('turnos:agenda_semana')}?fecha=2026-05-08")
        self.assertContains(response, "data-clinical-filter-panel")
        self.assertNotContains(response, "Fuera del dia")

    def test_agenda_diaria_busca_por_paciente_contacto_o_motivo(self):
        otro_paciente = Paciente.objects.create(
            nombre="Sofia",
            apellido="Rios",
            documento="35999888",
            telefono="1199990000",
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Control visible",
        )
        Turno.objects.create(
            paciente=otro_paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(11, 0),
            duracion_minutos=30,
            motivo="Urgencia filtrada",
        )

        response = self.client.get(
            reverse("turnos:agenda_dia"),
            {"fecha": "2026-05-08", "buscar": "112233"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Control visible")
        self.assertContains(response, 'Filtro activo: "112233"')
        self.assertNotContains(response, "Urgencia filtrada")

    def test_agenda_diaria_filtra_por_odontologo(self):
        otro_usuario = get_user_model().objects.create_user(
            username="dr.otro",
            first_name="Mateo",
            last_name="Ruiz",
        )
        otro_odontologo = Odontologo.objects.create(
            usuario=otro_usuario,
            matricula="MN-33333",
        )
        crear_disponibilidad_laboral(otro_odontologo)
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Turno visible",
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=otro_odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Turno filtrado",
        )

        response = self.client.get(
            reverse("turnos:agenda_dia"),
            {"fecha": "2026-05-08", "odontologo": self.odontologo.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Turno visible")
        self.assertNotContains(response, "Turno filtrado")

    def test_agenda_diaria_agrupa_por_odontologo_y_muestra_acciones_rapidas(self):
        turno_pendiente = Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Control con acciones",
            estado=Turno.Estado.PENDIENTE,
        )

        response = self.client.get(reverse("turnos:agenda_dia"), {"fecha": "2026-05-08"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(self.odontologo))
        self.assertContains(response, "1 turno")
        self.assertContains(response, "Pendiente")
        self.assertContains(
            response, reverse("turnos:confirmar", kwargs={"pk": turno_pendiente.pk})
        )
        self.assertContains(
            response, reverse("turnos:reprogramar", kwargs={"pk": turno_pendiente.pk})
        )
        self.assertContains(response, reverse("turnos:cancelar", kwargs={"pk": turno_pendiente.pk}))

    def test_agenda_semanal_muestra_turnos_de_la_semana(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 4),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Inicio de semana",
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 11),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Fuera de la semana",
        )

        response = self.client.get(reverse("turnos:agenda_semana"), {"fecha": "2026-05-08"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Inicio de semana")
        self.assertContains(response, "1122334455")
        self.assertContains(response, "status-pendiente")
        self.assertContains(response, "clinical-agenda-week")
        self.assertContains(response, f"{reverse('turnos:agenda_dia')}?fecha=2026-05-04")
        self.assertContains(response, "data-clinical-filter-panel")
        self.assertNotContains(response, "Fuera de la semana")

    def test_agenda_semanal_busca_por_motivo(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 4),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Ortodoncia visible",
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 5),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Limpieza filtrada",
        )

        response = self.client.get(
            reverse("turnos:agenda_semana"),
            {"fecha": "2026-05-08", "buscar": "Ortodoncia"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ortodoncia visible")
        self.assertContains(response, 'Filtro activo: "Ortodoncia"')
        self.assertNotContains(response, "Limpieza filtrada")

    def test_agenda_semanal_filtra_por_odontologo(self):
        otro_usuario = get_user_model().objects.create_user(
            username="dra.semana",
            first_name="Paula",
            last_name="Ibarra",
        )
        otro_odontologo = Odontologo.objects.create(
            usuario=otro_usuario,
            matricula="MN-44444",
        )
        crear_disponibilidad_laboral(otro_odontologo)
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Semana visible",
        )
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=otro_odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Semana filtrada",
        )

        response = self.client.get(
            reverse("turnos:agenda_semana"),
            {"fecha": "2026-05-08", "odontologo": self.odontologo.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Semana visible")
        self.assertNotContains(response, "Semana filtrada")

    def test_agenda_semanal_muestra_bloques_por_odontologo(self):
        Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            fecha=date(2026, 5, 8),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            motivo="Semana por odontólogo",
            estado=Turno.Estado.CONFIRMADO,
        )

        response = self.client.get(reverse("turnos:agenda_semana"), {"fecha": "2026-05-08"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(self.odontologo))
        self.assertContains(response, "1 turno")
        self.assertContains(response, "Confirmado")
        self.assertContains(response, "Semana por odontólogo")

    def test_odontologo_inactivo_no_tiene_horarios_disponibles(self):
        self.odontologo.activo = False
        self.odontologo.save()

        horarios = obtener_horarios_disponibles(self.odontologo, date(2026, 5, 8))

        self.assertEqual(horarios, [])


class AgendaPorModulosTests(TestCase):
    """Clásica por módulos: la grilla sale de la duración que cada odontólogo define."""

    def setUp(self):
        ConfiguracionConsultorio.objects.update_or_create(
            pk=1,
            defaults={
                "ventana_reserva_publica_dias": 60,
                "permitir_reserva_publica_mismo_dia": True,
                "anticipacion_minima_reserva_publica_minutos": 0,
            },
        )
        self.ana = self._crear_odontologo("ana.modulos", "MP-MOD-1")
        self.fecha = obtener_fecha_laboral_futura()
        self.paciente = Paciente.objects.create(
            nombre="Mora",
            apellido="Modulo",
            documento="35111999",
            email="mora@example.com",
        )

    def _crear_odontologo(self, username, matricula, modulo=30):
        odontologo = Odontologo.objects.create(
            usuario=get_user_model().objects.create_user(username=username, first_name=username),
            matricula=matricula,
            duracion_turno_minutos=modulo,
        )
        crear_disponibilidad_laboral(odontologo, time(9, 0), time(12, 0))
        return odontologo

    def _cambiar_modulo(self, minutos):
        self.ana.duracion_turno_minutos = minutos
        self.ana.save()

    def _crear_turno(self, hora, duracion=30, estado=Turno.Estado.CONFIRMADO, fecha=None):
        return Turno.objects.create(
            paciente=self.paciente,
            odontologo=self.ana,
            fecha=fecha or self.fecha,
            hora_inicio=hora,
            duracion_minutos=duracion,
            estado=estado,
        )

    def _consultar_horarios(self, fecha=None):
        data = self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {"odontologo": self.ana.pk, "fecha": (fecha or self.fecha).isoformat()},
        ).json()
        etiquetas = [
            opcion["label"]
            for franja in ("horarios_manana", "horarios_tarde")
            for opcion in data[franja]
        ]
        return data, etiquetas

    def _datos_solicitud(self, **overrides):
        return {
            "nombre": "Lucia",
            "apellido": "Paz",
            "documento": "38111777",
            "telefono": "1155667788",
            "email": "lucia@example.com",
            "odontologo": self.ana.pk,
            "fecha": self.fecha.isoformat(),
            "hora_inicio": "09:45",
            "motivo": "",
            "idempotency_token": crear_idempotency_token_para_cliente(self.client),
            **overrides,
        }

    def _entrar_a_mis_turnos(self):
        session = self.client.session
        session[PUBLIC_ACCESS_SESSION_KEY] = {"paciente_id": self.paciente.pk}
        session.save()
        return self.client.get(reverse("turnos:mis_turnos_publico"))

    def test_vacaciones_de_otro_odontologo_no_quitan_horarios(self):
        beto = self._crear_odontologo("beto.modulos", "MP-MOD-2")
        ExcepcionAgenda.objects.create(
            tipo=ExcepcionAgenda.Tipo.VACACIONES,
            odontologo=beto,
            fecha_desde=self.fecha,
            fecha_hasta=self.fecha,
            motivo="Vacaciones",
        )

        self.assertEqual(len(obtener_horarios_disponibles(self.ana, self.fecha)), 6)
        self.assertEqual(len(self._consultar_horarios()[1]), 6)
        self.assertEqual(obtener_horarios_disponibles(beto, self.fecha), [])

    def test_web_y_panel_usan_el_modulo_del_odontologo(self):
        for modulo, esperados in (
            (45, ["09:00", "09:45", "10:30", "11:15"]),
            (60, ["09:00", "10:00", "11:00"]),
        ):
            with self.subTest(modulo=modulo):
                self._cambiar_modulo(modulo)
                data, etiquetas = self._consultar_horarios()

                self.assertEqual(etiquetas, esperados)
                self.assertEqual(data["odontologo"]["duracion"], modulo)
                self.assertEqual(
                    [f"{h:%H:%M}" for h in obtener_horarios_disponibles(self.ana, self.fecha)],
                    esperados,
                )

    def test_turno_largo_o_fuera_de_grilla_respeta_los_modulos(self):
        self._crear_turno(time(9, 10), 20)

        self.assertEqual(
            obtener_horarios_disponibles(self.ana, self.fecha, duracion_minutos=90),
            [time(9, 30), time(10, 0), time(10, 30)],
        )

    def test_reprogramar_conserva_la_hora_actual_fuera_de_grilla_si_sigue_libre(self):
        turno = self._crear_turno(time(9, 45), 45)

        formulario = TurnoReprogramacionForm(instance=turno)
        self.assertIn(("09:45", "09:45"), formulario.fields["hora_inicio"].choices)

        self._crear_turno(time(10, 30))
        opciones = obtener_horarios_disponibles(
            self.ana, self.fecha, duracion_minutos=60, turno_excluido=turno
        )
        self.assertNotIn(time(9, 45), opciones)
        otro_dia = obtener_horarios_disponibles(
            self.ana, self.fecha + timedelta(days=7), turno_excluido=turno
        )
        self.assertNotIn(time(9, 45), otro_dia)

    def test_solicitud_guarda_el_modulo_y_rechaza_horas_fuera_de_grilla(self):
        self._cambiar_modulo(45)
        url = reverse("turnos:solicitud_publica_datos")

        self.assertEqual(
            self.client.post(url, self._datos_solicitud(hora_inicio="09:30")).status_code, 200
        )
        self.assertFalse(Turno.objects.exists())

        self.client.post(url, self._datos_solicitud())
        turno = Turno.objects.get()
        self.assertEqual((turno.hora_inicio, turno.duracion_minutos), (time(9, 45), 45))
        self.assertEqual(turno.duracion_atencion_minutos, 45)
        self.assertEqual(turno.solicitud_publica.duracion_bloqueada_snapshot, 45)

    def test_confirmacion_ofrece_multiplos_del_modulo(self):
        formulario = ConfirmacionTurnoForm(modulo_minutos=20, duracion_original=40)
        self.assertEqual(
            [valor for valor, _ in formulario.fields["duracion_rapida"].choices],
            [20, 40, 60, 80],
        )
        self.assertEqual(formulario.initial, {"duracion_rapida": 40})

    def test_confirmar_turno_fuera_de_modulo_conserva_o_cambia_la_duracion(self):
        usuario = get_user_model().objects.create_user(username="recepcion.modulos")
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        self.client.force_login(usuario)

        for elegida in (None, 60):
            with self.subTest(elegida=elegida):
                Turno.objects.all().delete()
                turno = self._crear_turno(time(9, 0), 45, Turno.Estado.PENDIENTE)
                url = reverse("turnos:confirmar", args=[turno.pk])
                form = self.client.get(url).context["form"]
                self.assertIn((45, "45 minutos"), form.fields["duracion_rapida"].choices)

                # Lo que envía el navegador: el valor inicial de cada campo, salvo lo elegido.
                datos = {
                    "duracion_rapida": elegida or form["duracion_rapida"].value(),
                    "duracion_personalizada": form["duracion_personalizada"].value() or "",
                }
                self.assertEqual(self.client.post(url, datos).status_code, 302)

                turno.refresh_from_db()
                self.assertEqual(turno.duracion_minutos, elegida or 45)
                self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)

    def test_dia_completo_no_se_ofrece_y_muestra_el_proximo_disponible(self):
        self._crear_turno(time(9, 0), 180)

        data, etiquetas = self._consultar_horarios()

        self.assertEqual(etiquetas, [])
        dias = [dia["fecha"] for dia in data["dias_cercanos"]]
        self.assertTrue(dias)
        self.assertNotIn(self.fecha.isoformat(), dias)
        self.assertGreater(data["proximo_disponible"]["fecha"]["iso"], self.fecha.isoformat())
        self.assertEqual(data["proximo_disponible"]["hora"], "09:00")

    def test_sin_lugar_en_toda_la_ventana_lo_informa(self):
        DisponibilidadOdontologo.objects.all().delete()

        data, etiquetas = self._consultar_horarios()

        self.assertEqual((etiquetas, data["dias_cercanos"]), ([], []))
        self.assertIsNone(data["proximo_disponible"])
        self.assertIn("No encontramos horarios disponibles", data["mensaje"])

    def test_consultas_no_crecen_con_los_turnos(self):
        with CaptureQueriesContext(connection) as sin_turnos:
            self._consultar_horarios()
        for hora in (9, 10, 11):
            self._crear_turno(time(hora, 0), fecha=self.fecha)
        with CaptureQueriesContext(connection) as con_turnos:
            self._consultar_horarios()

        self.assertEqual(len(con_turnos), len(sin_turnos))
        self.assertLessEqual(len(con_turnos), 15)

    def test_profesional_unico_abre_en_su_primer_dia_con_lugar(self):
        url = reverse("turnos:solicitud_publica")

        response = self.client.get(url)
        self.assertEqual(response.context["odontologo"], self.ana)
        self.assertTrue(response.context["horarios_manana"])

        self._crear_odontologo("beto.modulos", "MP-MOD-2")
        response = self.client.get(url)
        self.assertIsNone(response.context["odontologo"])

    def _publicar_motivo(self, nombre, minutos, margen=0, odontologo=None):
        tipo, _ = TipoTurno.objects.get_or_create(
            slug=nombre.lower(),
            defaults={
                "nombre": nombre,
                "visible_publicamente": True,
                "descripcion_publica": f"Sobre {nombre}.",
            },
        )
        TipoTurnoOdontologo.objects.create(
            odontologo=odontologo or self.ana,
            tipo_turno=tipo,
            duracion_atencion_minutos=minutos,
            margen_posterior_minutos=margen,
            reserva_publica=True,
        )
        return tipo

    def _consultar_con_motivo(self, tipo):
        return self.client.get(
            reverse("turnos:solicitud_publica_horarios"),
            {
                "odontologo": self.ana.pk,
                "fecha": self.fecha.isoformat(),
                "tipo_turno": getattr(tipo, "pk", tipo),
            },
        ).json()

    def test_motivo_redondea_a_modulos_enteros(self):
        tipo = self._publicar_motivo("Limpieza", 40)
        for modulo, minutos, margen, modulos in (
            (30, 30, 0, 1),
            (30, 40, 0, 2),
            (30, 60, 0, 2),
            (30, 60, 5, 3),
            (45, 60, 0, 2),
        ):
            with self.subTest(modulo=modulo, minutos=minutos, margen=margen):
                configuracion = TipoTurnoOdontologo(
                    odontologo=Odontologo(duracion_turno_minutos=modulo),
                    tipo_turno=tipo,
                    duracion_atencion_minutos=minutos,
                    margen_posterior_minutos=margen,
                )
                self.assertEqual(configuracion.cantidad_modulos, modulos)

    def test_motivo_largo_solo_ofrece_horarios_donde_entra_completo(self):
        control = self._publicar_motivo("Control", 30)
        limpieza = self._publicar_motivo("Limpieza", 40)
        self._crear_turno(time(10, 0))

        def horas(data):
            return [opcion["label"] for opcion in data["horarios_manana"]]

        corto = self._consultar_con_motivo(control)
        largo = self._consultar_con_motivo(limpieza)
        self.assertEqual(horas(corto), ["09:00", "09:30", "10:30", "11:00", "11:30"])
        self.assertEqual(horas(largo), ["09:00", "10:30", "11:00"])
        self.assertEqual(largo["tipo_turno"]["duracion_aproximada"], 40)
        self.assertIn(f"tipo_turno={limpieza.pk}", largo["horarios_manana"][0]["url"])
        self.assertIn(f"tipo_turno={limpieza.pk}", largo["dias_cercanos"][0]["url"])

    def test_motivo_es_obligatorio_solo_para_quien_lo_publica(self):
        beto = self._crear_odontologo("beto.modulos", "MP-MOD-2")
        ajeno = self._publicar_motivo("Limpieza", 60, odontologo=beto)

        self.assertTrue(self._consultar_horarios()[0]["ok"])
        self.assertEqual(self._consultar_con_motivo(ajeno)["codigo"], "tipo_turno_invalido")

        self._publicar_motivo("Control", 30)
        self.assertEqual(self._consultar_con_motivo("")["codigo"], "sin_tipo_turno")
        self.assertEqual(self._consultar_con_motivo("abc")["codigo"], "tipo_turno_invalido")

        url = reverse("turnos:solicitud_publica_datos")
        for tipo in ("", ajeno.pk):
            response = self.client.post(
                url, self._datos_solicitud(hora_inicio="09:00", tipo_turno=tipo)
            )
            self.assertIn("tipo_turno", response.context["form"].errors)
        self.assertFalse(Turno.objects.exists())

    def test_solicitud_con_motivo_bloquea_modulos_enteros(self):
        limpieza = self._publicar_motivo("Limpieza", 40)
        control = self._publicar_motivo("Control", 30)
        url = reverse("turnos:solicitud_publica_datos")
        datos = self._datos_solicitud(
            hora_inicio="10:00", tipo_turno=limpieza.pk, motivo="Sensibilidad"
        )

        final = self.client.post(url, datos, follow=True)

        turno = Turno.objects.get()
        self.assertEqual(turno.tipo_turno, limpieza)
        self.assertEqual(turno.motivo, "Limpieza - Sensibilidad")
        self.assertEqual(
            (
                turno.duracion_minutos,
                turno.duracion_atencion_minutos,
                turno.margen_posterior_minutos_snapshot,
            ),
            (60, 40, 20),
        )
        solicitud = turno.solicitud_publica
        self.assertEqual(solicitud.tipo_turno_nombre_snapshot, "Limpieza")
        self.assertEqual(solicitud.duracion_bloqueada_snapshot, 60)
        # El paciente ve hasta cuándo lo atienden, no el resto del módulo.
        self.assertContains(final, "10:00 a 10:40 · Limpieza")

        # Repetir lo mismo no duplica; el mismo horario con otro motivo no es lo mismo.
        for tipo, codigo in ((limpieza, 302), (control, 200)):
            datos["tipo_turno"] = tipo.pk
            datos["idempotency_token"] = crear_idempotency_token_para_cliente(self.client)
            self.assertEqual(self.client.post(url, datos).status_code, codigo)
        self.assertEqual(Turno.objects.count(), 1)

    def test_motivo_despublicado_antes_de_enviar_no_reserva(self):
        limpieza = self._publicar_motivo("Limpieza", 60)
        datos = {
            **self._datos_solicitud(),
            "odontologo": self.ana,
            "fecha": self.fecha,
            "hora_inicio": time(10, 0),
            "tipo_turno": limpieza,
        }
        TipoTurnoOdontologo.objects.update(reserva_publica=False)

        with self.assertRaises(ValidationError) as contexto:
            crear_solicitud_publica_de_turno(datos)

        self.assertIn("tipo_turno", contexto.exception.message_dict)
        self.assertFalse(Turno.objects.exists())

    def test_seleccion_conserva_al_profesional_y_pide_el_motivo(self):
        beto = self._crear_odontologo("beto.modulos", "MP-MOD-2")
        limpieza = self._publicar_motivo("Limpieza", 60)
        url = reverse("turnos:solicitud_publica")
        parametros = {"odontologo": self.ana.pk, "fecha": self.fecha.isoformat()}

        response = self.client.get(url, parametros)
        self.assertEqual(response.context["odontologo"], self.ana)
        self.assertContains(response, "Sobre Limpieza.")
        self.assertContains(response, "Elegí el motivo de la visita</h3>")
        self.assertEqual(response.context["horarios_manana"], [])

        response = self.client.get(url, {**parametros, "tipo_turno": limpieza.pk})
        self.assertEqual(len(response.context["horarios_manana"]), 5)

        # Sin JavaScript puede llegar el motivo elegido antes para otro profesional.
        response = self.client.get(
            url, {**parametros, "odontologo": beto.pk, "tipo_turno": limpieza.pk}
        )
        self.assertFalse(response.context["mostrar_motivos"])
        self.assertEqual(len(response.context["horarios_manana"]), 6)

    def test_profesional_unico_con_motivos_abre_pidiendo_el_motivo(self):
        self._publicar_motivo("Limpieza", 60)

        response = self.client.get(reverse("turnos:solicitud_publica"))

        self.assertEqual(response.context["odontologo"], self.ana)
        self.assertTrue(response.context["mostrar_motivos"])
        self.assertContains(response, "Elegí el motivo de la visita</h3>")

    def test_editar_o_reprogramar_adentro_conserva_los_modulos_del_motivo(self):
        limpieza = self._publicar_motivo("Limpieza", 40)
        turno = crear_solicitud_publica_de_turno(
            {
                **self._datos_solicitud(),
                "odontologo": self.ana,
                "fecha": self.fecha,
                "hora_inicio": time(9, 0),
                "tipo_turno": limpieza,
            }
        ).turno
        formulario = TurnoForm(instance=turno)
        datos = {nombre: formulario[nombre].value() for nombre in formulario.fields}

        editado = TurnoForm({**datos, "notas": "Trae estudios"}, instance=turno)
        self.assertTrue(editado.is_valid(), editado.errors)
        editado.save()
        reprogramar_turno(turno, {"fecha": self.fecha, "hora_inicio": time(10, 0)})

        turno.refresh_from_db()
        self.assertEqual((turno.hora_inicio, turno.notas), (time(10, 0), "Trae estudios"))
        self.assertEqual(
            (
                turno.duracion_minutos,
                turno.duracion_atencion_minutos,
                turno.margen_posterior_minutos_snapshot,
            ),
            (60, 40, 20),
        )

        # Otro profesional: rigen su duración y su margen, no lo que sobraba del bloque.
        beto = self._crear_odontologo("beto.modulos", "MP-MOD-2")
        self._publicar_motivo("Limpieza", 30, margen=10, odontologo=beto)
        datos["hora_inicio"] = time(10, 0)
        derivado = TurnoForm({**datos, "odontologo": beto.pk}, instance=turno)
        self.assertTrue(derivado.is_valid(), derivado.errors)
        derivado.save()
        turno.refresh_from_db()
        self.assertEqual(
            (
                turno.duracion_minutos,
                turno.duracion_atencion_minutos,
                turno.margen_posterior_minutos_snapshot,
            ),
            (40, 30, 10),
        )

    def test_cambiar_la_duracion_de_un_turno_web_desde_el_panel(self):
        self._publicar_motivo("Limpieza", 40)
        administrador = get_user_model().objects.create_superuser("admin.modulos", password="x")
        self.client.force_login(administrador)
        for indice, ruta in enumerate(("turnos:editar", "turnos:reprogramar")):
            with self.subTest(ruta=ruta):
                turno = crear_solicitud_publica_de_turno(
                    {
                        **self._datos_solicitud(),
                        "documento": f"4011122{indice}",
                        "email": f"panel{indice}@example.test",
                        "odontologo": self.ana,
                        "fecha": self.fecha,
                        "hora_inicio": time(9 + indice, 0),
                        "tipo_turno": TipoTurno.objects.get(slug="limpieza"),
                    }
                ).turno
                formulario = TurnoForm(instance=turno)
                datos = {nombre: formulario[nombre].value() for nombre in formulario.fields}
                datos.update(
                    duracion_minutos=30,
                    fecha=self.fecha.isoformat(),
                    hora_inicio=f"{9 + indice:02d}:00",
                )

                response = self.client.post(reverse(ruta, args=[turno.pk]), datos)

                self.assertEqual(response.status_code, 302)
                turno.refresh_from_db()
                self.assertEqual(
                    (
                        turno.duracion_minutos,
                        turno.duracion_atencion_minutos,
                        turno.margen_posterior_minutos_snapshot,
                    ),
                    (30, 30, 0),
                )

    def test_motivo_retirado_al_enviar_deja_volver_a_elegir(self):
        limpieza = self._publicar_motivo("Limpieza", 60)
        TipoTurnoOdontologo.objects.update(reserva_publica=False)

        response = self.client.post(
            reverse("turnos:solicitud_publica_datos"),
            self._datos_solicitud(hora_inicio="09:00", tipo_turno=limpieza.pk),
        )

        self.assertIn("tipo_turno", response.context["form"].errors)
        self.assertContains(response, 'class="public-patient-back"')
        self.assertNotIn("tipo_turno", response.context["url_seleccion"])

    def test_volver_desde_los_datos_conserva_el_motivo(self):
        limpieza = self._publicar_motivo("Limpieza", 60)
        url = reverse("turnos:solicitud_publica_datos")
        parametros = {
            "odontologo": self.ana.pk,
            "fecha": self.fecha.isoformat(),
            "hora_inicio": "10:00",
            "tipo_turno": limpieza.pk,
        }

        libre = self.client.get(url, parametros)
        self.assertIn(f"tipo_turno={limpieza.pk}", libre.context["url_seleccion"])

    def test_cambiar_la_duracion_no_arrastra_el_sobrante_del_modulo(self):
        limpieza = self._publicar_motivo("Limpieza", 40)
        for documento, duracion, atencion in (("40111222", 60, 40), ("40111223", 30, 30)):
            with self.subTest(duracion=duracion):
                turno = crear_solicitud_publica_de_turno(
                    {
                        **self._datos_solicitud(),
                        "documento": documento,
                        "email": f"{documento}@example.test",
                        "odontologo": self.ana,
                        "fecha": self.fecha,
                        "hora_inicio": time(9, 0) if duracion == 60 else time(10, 0),
                        "tipo_turno": limpieza,
                    }
                ).turno

                self.assertTrue(confirmar_turno_con_duracion(turno, duracion).confirmado)

                turno.refresh_from_db()
                self.assertEqual(turno.duracion_minutos, duracion)
                self.assertEqual(turno.duracion_atencion_minutos, atencion)

    def test_sin_motivos_publicados_la_seleccion_no_los_menciona(self):
        response = self.client.get(reverse("turnos:solicitud_publica"))

        self.assertNotContains(response, "data-public-service-step")
        self.assertNotContains(response, "data-types-url")

    def test_pantalla_final_es_igual_para_paciente_archivado_y_duplicado(self):
        url = reverse("turnos:solicitud_publica_datos")
        final = reverse("turnos:solicitud_publica_ok")
        datos = self._datos_solicitud(hora_inicio="10:00")
        nueva = self.client.post(url, datos, follow=True)
        self.assertRedirects(nueva, final)
        self.assertEqual(nueva.context["pedido"]["hora_inicio"], "10:00")
        self.assertContains(nueva, "10:00 a 10:30")

        duplicada = self.client.post(
            url,
            {**datos, "idempotency_token": crear_idempotency_token_para_cliente(self.client)},
            follow=True,
        )
        self.assertEqual(duplicada.context["pedido"], nueva.context["pedido"])
        self.assertEqual(Turno.objects.count(), 1)

        Turno.objects.all().delete()
        Paciente.objects.filter(pk=self.paciente.pk).update(
            activo=False, archivado_en=timezone.now(), motivo_archivado="Prueba"
        )
        archivada = self.client.post(
            url,
            self._datos_solicitud(documento=self.paciente.documento, hora_inicio="10:00"),
            follow=True,
        )
        self.assertFalse(Turno.objects.exists())
        self.assertEqual(archivada.context["pedido"], nueva.context["pedido"])
        paginas = [
            respuesta.content.decode().split('class="public-received-page"')[1].split("</main>")[0]
            for respuesta in (nueva, duplicada, archivada)
        ]
        self.assertEqual(len(set(paginas)), 1)

    def test_reenvio_con_otro_horario_muestra_lo_registrado(self):
        url = reverse("turnos:solicitud_publica_datos")
        datos = self._datos_solicitud(hora_inicio="10:00")
        self.client.post(url, datos)

        response = self.client.post(url, {**datos, "hora_inicio": "11:00"}, follow=True)

        self.assertEqual(Turno.objects.get().hora_inicio, time(10, 0))
        self.assertEqual(response.context["pedido"]["hora_inicio"], "10:00")

    def test_turno_pasado_se_lista_pero_no_se_puede_cancelar(self):
        turno = self._crear_turno(time(9, 0))
        item = self._entrar_a_mis_turnos().context["proximo_turno"]
        # El permiso se emitió cuando el turno era futuro y después pasó la hora.
        Turno.objects.filter(pk=turno.pk).update(fecha=timezone.localdate() - timedelta(days=1))

        self.client.post(
            reverse("turnos:mis_turnos_cancelar", args=[item["cancelar_accion"].id]),
            {"accion_token": item["cancelar_token"], "motivo_cancelacion": ""},
        )

        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.Estado.CONFIRMADO)
        [item] = self._entrar_a_mis_turnos().context["turnos_pasados"]
        self.assertEqual(item["turno"], turno)
        self.assertIsNone(item["cancelar_accion"])


class ValoresExtremosTests(TestCase):
    """Valores que no salen de los controles normales, pero se pueden escribir en la dirección."""

    def setUp(self):
        usuario = get_user_model().objects.create_user(username="extremos")
        self.odontologo = Odontologo.objects.create(usuario=usuario, matricula="MN-EXTREMOS")
        crear_disponibilidad_laboral(self.odontologo, time(9), time(10))
        self.client.force_login(get_user_model().objects.create_superuser(username="admin"))
        self.fecha = date(2030, 1, 7)  # lunes

    def test_agenda_con_fechas_del_borde_del_calendario_muestra_hoy(self):
        for vista in ("turnos:agenda_dia", "turnos:agenda_semana"):
            for fecha in ("0001-01-01", "9999-12-31"):
                with self.subTest(vista=vista, fecha=fecha):
                    response = self.client.get(reverse(vista), {"fecha": fecha})
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("fecha", response.context["filtros_form"].errors)

    def test_duracion_gigante_no_ofrece_horarios(self):
        for duracion in (61, 10**12, 10**30):
            with self.subTest(duracion):
                horarios = obtener_horarios_disponibles(
                    self.odontologo, self.fecha, duracion_minutos=duracion
                )
                self.assertEqual(horarios, [])

        self.assertEqual(
            obtener_horarios_disponibles(self.odontologo, self.fecha, duracion_minutos=60),
            [time(9)],
        )

    def test_modulo_del_odontologo_usa_los_mismos_limites_que_los_motivos(self):
        for minutos, valido in ((10, True), (240, True), (0, False), (7, False), (300, False)):
            with self.subTest(minutos):
                self.odontologo.duracion_turno_minutos = minutos
                if valido:
                    self.odontologo.full_clean()
                else:
                    with self.assertRaises(ValidationError) as error:
                        self.odontologo.full_clean()
                    self.assertEqual(list(error.exception.error_dict), ["duracion_turno_minutos"])

    def test_solicitud_publica_exige_nombre_y_telefono_con_sentido(self):
        validos = (
            ("nombre", "María José"),
            ("nombre", "Jose\u0301"),
            ("apellido", "O'Connor-D’Angelo Jr."),
            ("apellido", "Ñandú"),
            ("telefono", "+54 9 (260) 400-0000"),
            ("telefono", "2604 15-000000"),
        )
        invalidos = (
            ("nombre", "12345"),
            ("nombre", "😀"),
            ("nombre", "..."),
            ("apellido", '=HYPERLINK("http://example.com")'),
            ("apellido", "<b>Pérez</b>"),
            ("telefono", "no tengo"),
            ("telefono", "1234"),
            ("telefono", "1" * 16),
        )

        for casos, con_error in ((validos, False), (invalidos, True)):
            for campo, valor in casos:
                with self.subTest(campo=campo, valor=valor):
                    form = SolicitudTurnoPublicaForm({campo: valor})
                    self.assertEqual(campo in form.errors, con_error)
