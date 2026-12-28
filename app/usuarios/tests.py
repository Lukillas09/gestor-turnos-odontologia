from datetime import date, time, timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.templatetags.static import static
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from pacientes.models import Paciente, PacienteOdontologo
from turnos.models import (
    DisponibilidadOdontologo,
    LimitePublico,
    Odontologo,
    Turno,
)

from .login_limitado import CAMBIO_CLAVE_LIMITE, LOGIN_LIMITE_IP, LOGIN_LIMITE_USUARIO
from .roles import (
    ROL_ADMINISTRADOR,
    ROL_ODONTOLOGO,
    ROL_RECEPCIONISTA,
    limitar_pacientes_por_usuario,
    puede_borrar_pacientes,
    puede_configurar_disponibilidad,
    puede_gestionar_consultorio,
    puede_reintentar_sincronizacion_google_calendar,
    puede_reprogramar_turno,
    puede_ver_pacientes,
    puede_ver_turnos,
)


def asignar_rol(usuario, nombre_rol):
    grupo, _ = Group.objects.get_or_create(name=nombre_rol)
    usuario.groups.add(grupo)


PERFIL_TEST_STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.InMemoryStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}


class RolesTests(TestCase):
    def test_recepcionista_puede_gestionar_consultorio(self):
        usuario = get_user_model().objects.create_user(username="recepcion.roles")
        asignar_rol(usuario, ROL_RECEPCIONISTA)

        self.assertTrue(puede_gestionar_consultorio(usuario))
        self.assertTrue(puede_ver_pacientes(usuario))
        self.assertTrue(puede_borrar_pacientes(usuario))
        self.assertTrue(puede_ver_turnos(usuario))

    def test_odontologo_puede_ver_turnos_sin_gestionar(self):
        usuario = get_user_model().objects.create_user(username="odontologo.roles")
        asignar_rol(usuario, ROL_ODONTOLOGO)
        Odontologo.objects.create(usuario=usuario, matricula="MN-USU")

        self.assertFalse(puede_gestionar_consultorio(usuario))
        self.assertTrue(puede_ver_pacientes(usuario))
        self.assertFalse(puede_borrar_pacientes(usuario))
        self.assertTrue(puede_ver_turnos(usuario))

    def test_administrador_puede_configurar_disponibilidad(self):
        usuario = get_user_model().objects.create_user(username="admin.roles", is_staff=True)
        asignar_rol(usuario, ROL_ADMINISTRADOR)

        self.assertTrue(puede_configurar_disponibilidad(usuario))
        self.assertTrue(puede_ver_pacientes(usuario))
        self.assertTrue(puede_borrar_pacientes(usuario))
        self.assertTrue(puede_ver_turnos(usuario))

    def test_roles_iniciales_crean_permisos_de_disponibilidad(self):
        grupo = Group.objects.get(name=ROL_ADMINISTRADOR)

        self.assertTrue(
            grupo.permissions.filter(codename="change_disponibilidadodontologo").exists()
        )

    def test_recepcionista_puede_reintentar_sincronizacion_google_calendar(self):
        usuario = get_user_model().objects.create_user(username="recepcion.sync")
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        turno = crear_turno_para_permiso()

        self.assertTrue(puede_reintentar_sincronizacion_google_calendar(usuario, turno))

    def test_administrador_puede_reintentar_sincronizacion_google_calendar(self):
        usuario = get_user_model().objects.create_user(username="admin.sync", is_staff=True)
        asignar_rol(usuario, ROL_ADMINISTRADOR)
        turno = crear_turno_para_permiso()

        self.assertTrue(puede_reintentar_sincronizacion_google_calendar(usuario, turno))

    def test_odontologo_puede_reintentar_solo_sus_turnos(self):
        usuario = get_user_model().objects.create_user(username="odontologo.sync")
        asignar_rol(usuario, ROL_ODONTOLOGO)
        odontologo = Odontologo.objects.create(usuario=usuario, matricula="MN-SYNC-ROL")
        turno_propio = crear_turno_para_permiso(odontologo=odontologo)
        turno_ajeno = crear_turno_para_permiso(matricula="MN-SYNC-AJENO")

        self.assertTrue(puede_reintentar_sincronizacion_google_calendar(usuario, turno_propio))
        self.assertFalse(puede_reintentar_sincronizacion_google_calendar(usuario, turno_ajeno))

    def test_odontologo_puede_reprogramar_solo_sus_turnos_activos(self):
        usuario = get_user_model().objects.create_user(username="odontologo.reprograma")
        asignar_rol(usuario, ROL_ODONTOLOGO)
        odontologo = Odontologo.objects.create(usuario=usuario, matricula="MN-REPROG")
        turno_propio = crear_turno_para_permiso(odontologo=odontologo)
        turno_ajeno = crear_turno_para_permiso(matricula="MN-REPROG-AJENO")
        turno_cancelado = crear_turno_para_permiso(matricula="MN-REPROG-CANCELADO")
        turno_cancelado.odontologo = odontologo
        turno_cancelado.estado = Turno.Estado.CANCELADO
        turno_cancelado.save()

        self.assertTrue(puede_reprogramar_turno(usuario, turno_propio))
        self.assertFalse(puede_reprogramar_turno(usuario, turno_ajeno))
        self.assertFalse(puede_reprogramar_turno(usuario, turno_cancelado))

    def test_odontologo_no_ve_pacientes_archivados_aunque_siga_asociado(self):
        usuario = get_user_model().objects.create_user(username="odontologo.archivado")
        asignar_rol(usuario, ROL_ODONTOLOGO)
        odontologo = Odontologo.objects.create(usuario=usuario, matricula="MN-ARCH")
        paciente_activo = Paciente.objects.create(
            nombre="Paciente",
            apellido="Activo",
            documento="70000101",
        )
        paciente_archivado = Paciente.objects.create(
            nombre="Paciente",
            apellido="Archivado",
            documento="70000102",
        )
        PacienteOdontologo.objects.create(paciente=paciente_activo, odontologo=odontologo)
        PacienteOdontologo.objects.create(paciente=paciente_archivado, odontologo=odontologo)
        paciente_archivado.archivar_en_memoria(usuario, "Archivo administrativo de prueba")
        paciente_archivado.save()

        visibles = limitar_pacientes_por_usuario(Paciente.objects.all(), usuario)

        self.assertIn(paciente_activo, visibles)
        self.assertNotIn(paciente_archivado, visibles)


class LoginInternoTests(TestCase):
    def test_login_usa_shell_propio_y_enlace_publico_real(self):
        response = self.client.get(reverse("login"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "registration/login.html")
        self.assertContains(response, 'class="internal-login-body"')
        self.assertContains(response, 'class="internal-login-topbar"')
        self.assertContains(response, f'href="{static("css/tokens.css")}"')
        self.assertContains(response, f'href="{static("css/login.css")}"')
        self.assertContains(response, 'class="trazo"')
        self.assertContains(response, "Volver a turnos online")
        self.assertContains(response, f'href="{reverse("landing_publica")}"')
        self.assertNotContains(response, 'class="public-topbar"')
        self.assertNotContains(response, 'class="app-sidebar"')

    def test_login_conserva_formulario_csrf_next_y_toggle_password(self):
        destino = reverse("perfil")

        response = self.client.get(reverse("login"), {"next": destino})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, f'name="next" value="{destino}"')
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'placeholder="Ingresá tu usuario"')
        self.assertContains(response, 'name="password"')
        self.assertContains(response, 'placeholder="Ingresá tu contraseña"')
        self.assertContains(response, "data-password-toggle")

    def test_login_invalido_muestra_error_accesible(self):
        response = self.client.post(
            reverse("login"),
            {"username": "usuario.inexistente", "password": "incorrecta"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="form-error-summary internal-login-error"')
        self.assertContains(response, 'role="alert"')

    def test_login_valido_redirige_al_inicio(self):
        get_user_model().objects.create_user(
            username="recepcion.login",
            password="clave-segura-login",
        )

        response = self.client.post(
            reverse("login"),
            {"username": "recepcion.login", "password": "clave-segura-login"},
        )

        self.assertRedirects(response, reverse("inicio"))


class LimiteIntentosLoginTests(TestCase):
    AVISO = "demasiados intentos de ingreso"

    @classmethod
    def setUpTestData(cls):
        cls.usuario = get_user_model().objects.create_superuser(
            username="ana.limite", password="clave-correcta-123"
        )

    def setUp(self):
        # Hora fija: los intentos de un test no pueden caer en dos ventanas distintas.
        self.ahora = timezone.now().replace(minute=1, second=0, microsecond=0)
        reloj = patch(
            "turnos.public_access.rate_limit.timezone.now", side_effect=lambda: self.ahora
        )
        reloj.start()
        self.addCleanup(reloj.stop)

    def ingresar(self, url="login", username="ana.limite", password="incorrecta", ip="10.0.0.1"):
        return self.client.post(
            reverse(url), {"username": username, "password": password}, REMOTE_ADDR=ip
        )

    def assert_sin_sesion(self):
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_frena_al_usuario_aunque_cambie_de_ip_y_acierte_la_clave(self):
        for intento in range(LOGIN_LIMITE_USUARIO):
            response = self.ingresar(ip=f"10.0.1.{intento}")
            self.assertNotContains(response, self.AVISO)

        response = self.ingresar(password="clave-correcta-123", ip="10.0.2.1")

        self.assertContains(response, self.AVISO)
        self.assert_sin_sesion()

    def test_el_admin_comparte_el_mismo_limite(self):
        for _ in range(LOGIN_LIMITE_USUARIO):
            self.ingresar(url="admin:login")

        for url in ("admin:login", "login"):
            with self.subTest(url=url):
                response = self.ingresar(url=url, password="clave-correcta-123")
                self.assertContains(response, self.AVISO)
                self.assert_sin_sesion()

    def test_frena_a_la_ip_sin_seguir_bloqueando_usuarios(self):
        for intento in range(LOGIN_LIMITE_IP):
            self.ingresar(username=f"otro-{intento}")

        for _ in range(LOGIN_LIMITE_USUARIO + 1):
            self.assertContains(self.ingresar(), self.AVISO)

        response = self.ingresar(password="clave-correcta-123", ip="10.0.0.2")
        self.assertRedirects(response, reverse("inicio"))

    def test_responde_igual_si_el_usuario_no_existe(self):
        for _ in range(LOGIN_LIMITE_USUARIO):
            self.ingresar(username="no-existe")

        self.assertContains(self.ingresar(username="no-existe"), self.AVISO)

    def test_vuelve_a_permitir_cuando_pasa_la_ventana(self):
        for _ in range(LOGIN_LIMITE_USUARIO + 1):
            self.ingresar()

        self.ahora += timedelta(minutes=15)
        response = self.ingresar(password="clave-correcta-123")

        self.assertRedirects(response, reverse("inicio"))

    def test_no_guarda_usuario_ni_ip_en_texto_plano(self):
        self.ingresar()

        guardado = " ".join(LimitePublico.objects.values_list("sujeto_hash", flat=True))
        self.assertEqual(LimitePublico.objects.count(), 2)
        self.assertNotIn("ana.limite", guardado)
        self.assertNotIn("10.0.0.1", guardado)

    def test_si_no_puede_contar_no_deja_entrar(self):
        with patch(
            "turnos.public_access.rate_limit._incrementar_contador_transaccional",
            side_effect=DatabaseError,
        ):
            response = self.ingresar(password="clave-correcta-123")

        self.assertContains(response, "No pudimos completar la operación")
        self.assert_sin_sesion()


class CambiarClaveTests(TestCase):
    ACTUAL = "clave-actual-123"
    NUEVA = "otra-clave-segura-456"

    def setUp(self):
        self.usuario = get_user_model().objects.create_superuser(
            username="ana.clave", password=self.ACTUAL
        )
        self.client.force_login(self.usuario)
        # Hora fija: los intentos de un test no pueden caer en dos ventanas distintas.
        ahora = timezone.now().replace(minute=1, second=0, microsecond=0)
        reloj = patch("turnos.public_access.rate_limit.timezone.now", return_value=ahora)
        reloj.start()
        self.addCleanup(reloj.stop)

    def cambiar(self, url="cambiar_clave", actual=ACTUAL, nueva=NUEVA, repetida=None):
        return self.client.post(
            reverse(url),
            {
                "old_password": actual,
                "new_password1": nueva,
                "new_password2": nueva if repetida is None else repetida,
            },
        )

    def assert_clave(self, clave):
        self.usuario.refresh_from_db()
        self.assertTrue(self.usuario.check_password(clave))

    def test_requiere_login(self):
        self.client.logout()

        for response in (self.client.get(reverse("cambiar_clave")), self.cambiar()):
            self.assertRedirects(response, f"{reverse('login')}?next={reverse('cambiar_clave')}")
        self.assert_clave(self.ACTUAL)

    def test_cambia_la_clave_conserva_esta_sesion_y_cierra_las_demas(self):
        otra_sesion = self.client_class()
        otra_sesion.force_login(self.usuario)
        self.assertContains(self.client.get(reverse("perfil")), reverse("cambiar_clave"))

        response = self.cambiar()

        self.assertRedirects(response, reverse("perfil"))
        self.assertContains(self.client.get(reverse("perfil")), "ana.clave")
        self.assertEqual(otra_sesion.get(reverse("perfil")).status_code, 302)
        self.assert_clave(self.NUEVA)

    def test_rechaza_datos_invalidos_sin_cambiarla(self):
        for campo, datos in (
            ("old_password", {"actual": "incorrecta"}),
            ("new_password2", {"repetida": "distinta-789-abc"}),
            ("new_password2", {"nueva": "12345678"}),
            ("new_password2", {"nueva": "ana.clave"}),
        ):
            with self.subTest(datos=datos):
                response = self.cambiar(**datos)
                self.assertEqual(response.status_code, 200)
                self.assertIn(campo, response.context["form"].errors)
                self.assertNotContains(response, "distinta-789-abc")
                self.assert_clave(self.ACTUAL)

    def test_limita_los_intentos_y_el_admin_comparte_el_limite(self):
        for _ in range(CAMBIO_CLAVE_LIMITE):
            self.assertNotContains(self.cambiar(actual="incorrecta"), "demasiados intentos")

        for url in ("cambiar_clave", "admin:password_change"):
            with self.subTest(url=url):
                self.assertContains(self.cambiar(url=url), "demasiados intentos")
                self.assert_clave(self.ACTUAL)

    def test_si_no_puede_contar_no_la_cambia(self):
        with patch(
            "turnos.public_access.rate_limit._incrementar_contador_transaccional",
            side_effect=DatabaseError,
        ):
            self.assertContains(self.cambiar(), "No pudimos completar la operación")

        self.assert_clave(self.ACTUAL)


class PerfilUsuarioTests(TestCase):
    def test_perfil_requiere_login(self):
        response = self.client.get(reverse("perfil"))

        self.assertRedirects(response, f"{reverse('login')}?next={reverse('perfil')}")

    def test_panel_interno_muestra_acceso_al_perfil(self):
        usuario = get_user_model().objects.create_user(username="recepcion.perfil")
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        self.client.force_login(usuario)

        response = self.client.get(reverse("inicio"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("perfil"))
        self.assertContains(response, "recepcion.perfil")

    @override_settings(STORAGES=PERFIL_TEST_STORAGES)
    def test_odontologo_actualiza_datos_y_foto_desde_perfil(self):
        usuario = get_user_model().objects.create_user(
            username="odontologo.perfil",
            first_name="Lucas",
            last_name="Martinez",
            email="lucas@example.com",
        )
        asignar_rol(usuario, ROL_ODONTOLOGO)
        odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="MN-PERFIL",
            especialidad="Odontologia general",
        )
        jpg = BytesIO()
        Image.new("RGB", (1000, 2000), "white").save(jpg, "JPEG")
        foto = SimpleUploadedFile(
            "perfil.jpg",
            jpg.getvalue(),
            content_type="image/jpeg",
        )
        self.client.force_login(usuario)

        response = self.client.post(
            reverse("perfil"),
            {
                "first_name": "Lucia",
                "last_name": "Perez",
                "email": "lucia@example.com",
                "celular": "3415550000",
                "especialidad": "Ortodoncia",
                "matricula": "MN-PERFIL-2",
                "duracion_turno_minutos": "45",
                "foto_posicion_x": "35",
                "foto_posicion_y": "70",
                "foto_perfil": foto,
            },
        )

        self.assertRedirects(response, reverse("perfil"))
        usuario.refresh_from_db()
        odontologo.refresh_from_db()
        self.assertEqual(usuario.first_name, "Lucia")
        self.assertEqual(usuario.last_name, "Perez")
        self.assertEqual(usuario.email, "lucia@example.com")
        self.assertEqual(odontologo.especialidad, "Ortodoncia")
        self.assertEqual(odontologo.celular, "3415550000")
        self.assertEqual(odontologo.matricula, "MN-PERFIL-2")
        self.assertEqual(odontologo.duracion_turno_minutos, 45)
        self.assertEqual(odontologo.foto_posicion_x, 35)
        self.assertEqual(odontologo.foto_posicion_y, 70)
        self.assertTrue(odontologo.foto_perfil.name.startswith("odontologos/"))
        self.assertTrue(odontologo.foto_perfil.name.endswith("_perfil.webp"))
        with odontologo.foto_perfil.open() as archivo, Image.open(archivo) as imagen:
            self.assertEqual(imagen.size, (400, 800))

        danada = SimpleUploadedFile("otra.jpg", jpg.getvalue()[:300], content_type="image/jpeg")
        response = self.client.post(
            reverse("perfil"),
            {
                "matricula": "MN-PERFIL-2",
                "duracion_turno_minutos": "45",
                "foto_perfil": danada,
            },
        )

        self.assertContains(response, "No pudimos leer la imagen")

        for minutos in ("7", "300"):
            response = self.client.post(
                reverse("perfil"),
                {"matricula": "MN-PERFIL-2", "duracion_turno_minutos": minutos},
            )
            self.assertIn("duracion_turno_minutos", response.context["form"].errors)

        nombre = odontologo.foto_perfil.name
        odontologo.refresh_from_db()
        self.assertEqual(odontologo.foto_perfil.name, nombre)


class MenuDelPanelTests(TestCase):
    def _entrar(self, *roles, odontologo=False, **campos):
        usuario = get_user_model().objects.create_user(username="menu.panel", **campos)
        for rol in roles:
            asignar_rol(usuario, rol)
        if odontologo:
            Odontologo.objects.create(usuario=usuario, matricula="MN-MENU")
        self.client.force_login(usuario)

    def _menu(self, url=None):
        """Textos del menú lateral, con la entrada activa entre corchetes."""
        html = self.client.get(url or reverse("inicio")).content.decode()
        lateral = html[html.index('<nav class="app-sidebar-nav">') :]
        lateral = lateral[: lateral.index("</nav>")]
        return [
            f"[{texto}]" if 'aria-current="page"' in enlace else texto
            for enlace in lateral.split("<a ")[1:]
            for texto in [
                enlace.split('app-sidebar-link-text">')[1].split("<")[0],
            ]
        ]

    def test_cada_rol_ve_solo_sus_entradas(self):
        casos = (
            ("recepcion", (ROL_RECEPCIONISTA,), False, ["Solicitudes"]),
            ("odontologo", (ROL_ODONTOLOGO,), True, []),
            ("administrador", (ROL_ADMINISTRADOR,), False, []),
        )
        for nombre, roles, odontologo, extra in casos:
            with self.subTest(rol=nombre):
                get_user_model().objects.filter(username="menu.panel").delete()
                self._entrar(*roles, odontologo=odontologo)

                menu = self._menu()

                self.assertEqual(menu[:3], ["[Hoy]", "Agenda", "Pacientes"])
                self.assertEqual([x for x in menu if x == "Solicitudes"], extra)
                self.assertIn("Servicios", menu)
                self.assertIn("Bloqueos", menu)
                self.assertEqual("Google Calendar" in menu, odontologo)
                Odontologo.objects.all().delete()

    def test_marca_una_sola_seccion_por_pantalla(self):
        self._entrar(is_superuser=True, is_staff=True)
        casos = (
            (reverse("inicio"), "Hoy"),
            (reverse("turnos:agenda_dia"), "Agenda"),
            (reverse("turnos:agenda_semana"), "Agenda"),
            (reverse("turnos:lista"), "Agenda"),
            (reverse("turnos:crear"), "Agenda"),
            (reverse("turnos:lista") + "?datos_por_revisar=on", "Solicitudes"),
            (reverse("turnos:alertas_administrativas"), "Solicitudes"),
            (reverse("pacientes:lista"), "Pacientes"),
            (reverse("turnos:excepciones"), "Bloqueos"),
            (reverse("turnos:excepcion_crear"), "Bloqueos"),
            (reverse("turnos:configuracion_servicios"), "Servicios"),
            (reverse("consultorio:configuracion"), "Perfil del consultorio"),
        )
        for url, seccion in casos:
            with self.subTest(url=url):
                activas = [x for x in self._menu(url) if x.startswith("[")]

                self.assertEqual(activas, [f"[{seccion}]"])


class InicioDashboardTests(TestCase):
    def test_inicio_requiere_login(self):
        response = self.client.get(reverse("inicio"))

        self.assertRedirects(response, f"{reverse('login')}?next={reverse('inicio')}")

    def test_recepcionista_ve_dashboard_interno(self):
        usuario = get_user_model().objects.create_user(username="recepcion.dashboard")
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        self.client.force_login(usuario)

        response = self.client.get(reverse("inicio"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1>Hoy</h1>", html=True)
        self.assertContains(response, "Turnos de hoy")
        self.assertContains(response, "Turnos de la semana")
        self.assertContains(response, "Pendientes")
        self.assertContains(response, 'class="internal-dashboard"')
        self.assertContains(response, "internal-dashboard-footer")
        self.assertContains(response, f'href="{static("css/tokens.css")}"')
        self.assertContains(response, f'href="{static("css/internal-shell.css")}"')
        self.assertContains(response, 'class="trazo"')
        self.assertContains(response, 'class="app-sidebar"')
        self.assertNotContains(response, "--primary:")
        self.assertContains(response, 'class="app-topbar"')
        self.assertNotContains(response, "Accesos rápidos")

    def test_dashboard_muestra_solo_resumen_y_turnos_de_hoy(self):
        usuario = get_user_model().objects.create_user(username="recepcion.operativa")
        asignar_rol(usuario, ROL_RECEPCIONISTA)
        odontologo = crear_odontologo_dashboard()
        paciente = Paciente.objects.create(
            nombre="Ana",
            apellido="Control",
            documento="70000201",
        )
        hoy = timezone.localdate()
        crear_disponibilidad_para_fecha(odontologo, hoy)
        crear_disponibilidad_para_fecha(odontologo, hoy + timedelta(days=1))
        crear_disponibilidad_para_fecha(odontologo, hoy + timedelta(days=2))
        turno_hoy = Turno.objects.create(
            paciente=paciente,
            odontologo=odontologo,
            fecha=hoy,
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Consulta dashboard",
        )
        Turno.objects.create(
            paciente=paciente,
            odontologo=odontologo,
            fecha=hoy + timedelta(days=1),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            recordatorio_email_enviado_en=timezone.now(),
        )
        Turno.objects.create(
            paciente=paciente,
            odontologo=odontologo,
            fecha=hoy + timedelta(days=2),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            recordatorio_email_ultimo_error="SMTP temporal",
        )
        self.client.force_login(usuario)

        response = self.client.get(reverse("inicio"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1>Hoy</h1>", html=True)
        self.assertContains(response, "Turnos de hoy")
        self.assertContains(response, "Turnos de la semana")
        self.assertContains(response, "Pendientes")
        self.assertContains(response, "Consulta dashboard")
        self.assertContains(response, reverse("turnos:detalle", kwargs={"pk": turno_hoy.pk}))
        self.assertContains(response, f"{reverse('turnos:agenda_dia')}?fecha={hoy.isoformat()}")
        self.assertContains(response, f"{reverse('turnos:lista')}?estado=pendiente")
        self.assertNotContains(response, "Historias clínicas")
        self.assertNotContains(response, "Recordatorios")
        self.assertNotContains(response, "Próximos controles")
        self.assertNotContains(response, "Estado operativo")
        self.assertNotContains(response, "Accesos rápidos")

    def test_dashboard_odontologo_ve_solo_sus_turnos_y_links_filtrados(self):
        usuario_odontologo = get_user_model().objects.create_user(
            username="odontologo.dashboard",
            first_name="Odo",
            last_name="Propio",
        )
        asignar_rol(usuario_odontologo, ROL_ODONTOLOGO)
        odontologo = Odontologo.objects.create(
            usuario=usuario_odontologo,
            matricula="MN-DASH-PROPIO",
        )
        otro_odontologo = crear_odontologo_dashboard(
            username="dr.dashboard.ajeno",
            matricula="MN-DASH-AJENO",
        )
        paciente = Paciente.objects.create(
            nombre="Paciente",
            apellido="Propio",
            documento="70000202",
        )
        paciente_ajeno = Paciente.objects.create(
            nombre="Paciente",
            apellido="Ajeno",
            documento="70000203",
        )
        hoy = timezone.localdate()
        crear_disponibilidad_para_fecha(odontologo, hoy)
        crear_disponibilidad_para_fecha(otro_odontologo, hoy)
        crear_disponibilidad_para_fecha(odontologo, hoy + timedelta(days=1))
        crear_disponibilidad_para_fecha(otro_odontologo, hoy + timedelta(days=1))
        turno_propio = Turno.objects.create(
            paciente=paciente,
            odontologo=odontologo,
            fecha=hoy,
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Control propio",
        )
        Turno.objects.create(
            paciente=paciente,
            odontologo=odontologo,
            fecha=hoy + timedelta(days=1),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control semana propio",
        )
        Turno.objects.create(
            paciente=paciente_ajeno,
            odontologo=otro_odontologo,
            fecha=hoy,
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Control ajeno",
        )
        Turno.objects.create(
            paciente=paciente_ajeno,
            odontologo=otro_odontologo,
            fecha=hoy + timedelta(days=1),
            hora_inicio=time(10, 0),
            duracion_minutos=30,
            estado=Turno.Estado.CONFIRMADO,
            motivo="Control semana ajeno",
        )
        self.client.force_login(usuario_odontologo)

        response = self.client.get(reverse("inicio"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1>Hoy</h1>", html=True)
        self.assertContains(response, "dashboard-primary-action", count=1)
        self.assertContains(response, "Ver agenda")
        self.assertNotContains(response, "Nuevo turno")
        self.assertContains(response, "Control propio")
        self.assertContains(response, reverse("turnos:detalle", kwargs={"pk": turno_propio.pk}))
        self.assertContains(
            response,
            f"{reverse('turnos:agenda_dia')}?fecha={hoy.isoformat()}&amp;odontologo={odontologo.pk}",
        )
        self.assertContains(
            response,
            f"{reverse('turnos:agenda_semana')}?fecha={hoy.isoformat()}&amp;odontologo={odontologo.pk}",
        )
        self.assertContains(
            response,
            f"{reverse('turnos:lista')}?estado=pendiente&amp;odontologo={odontologo.pk}",
        )
        self.assertNotContains(response, "Control ajeno")
        self.assertNotContains(response, "Control semana ajeno")
        self.assertNotContains(response, "Paciente Ajeno")


def crear_turno_para_permiso(odontologo=None, matricula="MN-SYNC-PERMISO"):
    if odontologo is None:
        usuario = get_user_model().objects.create_user(username=f"usuario.{matricula.lower()}")
        odontologo = Odontologo.objects.create(usuario=usuario, matricula=matricula)

    DisponibilidadOdontologo.objects.get_or_create(
        odontologo=odontologo,
        dia_semana=DisponibilidadOdontologo.DiaSemana.VIERNES,
        defaults={
            "hora_inicio": time(9, 0),
            "hora_fin": time(18, 0),
        },
    )
    paciente = Paciente.objects.create(
        nombre="Paciente",
        apellido=matricula,
    )
    return Turno.objects.create(
        paciente=paciente,
        odontologo=odontologo,
        fecha=date(2026, 5, 8),
        hora_inicio=time(10, 0),
        duracion_minutos=30,
    )


def crear_odontologo_dashboard(username="dr.dashboard", matricula="MN-DASH"):
    usuario = get_user_model().objects.create_user(
        username=username,
        first_name="Lucas",
        last_name="Martinez",
    )
    return Odontologo.objects.create(usuario=usuario, matricula=matricula)


def crear_disponibilidad_para_fecha(odontologo, fecha):
    DisponibilidadOdontologo.objects.get_or_create(
        odontologo=odontologo,
        dia_semana=fecha.weekday(),
        defaults={
            "hora_inicio": time(9, 0),
            "hora_fin": time(18, 0),
        },
    )
