import os
from datetime import time, timedelta
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import sync_playwright

from consultorio.services import obtener_o_crear_configuracion_consultorio
from pacientes.models import Paciente
from turnos.models import (
    DisponibilidadOdontologo,
    ExcepcionAgenda,
    Odontologo,
    SolicitudTurnoPublica,
    TipoTurno,
    TipoTurnoOdontologo,
    Turno,
)

SCREENSHOT_DIR = Path(
    os.environ.get(
        "UI_SCREENSHOT_DIR",
        Path(__file__).resolve().parents[3] / "docs" / "screenshots",
    )
)
RESPONSIVE_VIEWPORTS = (
    (320, 568),
    (360, 800),
    (390, 844),
    (393, 852),
    (430, 932),
    (768, 1024),
    (1440, 900),
)


def _fecha_laboral_futura():
    fecha = timezone.localdate() + timedelta(days=1)
    while fecha.weekday() >= 5:
        fecha += timedelta(days=1)
    return fecha


def _crear_disponibilidad(odontologo):
    for dia_semana in range(5):
        DisponibilidadOdontologo.objects.create(
            odontologo=odontologo,
            dia_semana=dia_semana,
            hora_inicio=time(9, 0),
            hora_fin=time(18, 0),
        )


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    MEDIA_STORAGE_BACKEND="django.core.files.storage.FileSystemStorage",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
    TURNOS_PUBLIC_REDIS_REQUIRED=False,
    TURNSTILE_ENABLED=False,
)
class PublicBookingSmokeE2ETests(StaticLiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()

    def setUp(self):
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 900})
        self.page = self.context.new_page()
        self.page.set_default_timeout(10_000)
        self.page.set_default_navigation_timeout(15_000)

        configuracion = obtener_o_crear_configuracion_consultorio()
        configuracion.ventana_reserva_publica_dias = 60
        configuracion.save(update_fields=["ventana_reserva_publica_dias"])
        User = get_user_model()
        usuario = User.objects.create_user(
            username="dra.publica.e2e",
            password="clave-segura-e2e",
            first_name="Dra",
            last_name="Publica",
        )
        self.usuario = usuario
        self.odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula="E2E-PUB",
            especialidad="Odontologia general",
        )
        _crear_disponibilidad(self.odontologo)
        self.fecha = _fecha_laboral_futura()

    def tearDown(self):
        self.context.close()

    def _elegir_fecha(self, fecha):
        # El cambio de fecha consulta horarios con debounce. Si la fecha inicial ya era esta, los
        # resultados viejos cumplen las esperas y se redibujan después, borrando la selección.
        with self.page.expect_response(
            lambda response: f"fecha={fecha.isoformat()}" in response.url
        ):
            self.page.fill("input[name='fecha']", fecha.isoformat())
            self.page.dispatch_event("input[name='fecha']", "change")

    def _capture(self, name):
        if os.environ.get("CAPTURE_UI_SCREENSHOTS") != "1":
            return
        if os.environ.get("CAPTURE_UI_FULL_PAGE") == "1":
            self.page.evaluate("window.scrollTo(0, 0)")
            # La captura completa no hace scroll: muestra lo que aparecería al bajar.
            self.page.evaluate(
                "document.querySelectorAll('.is-waiting')"
                ".forEach((bloque) => bloque.classList.remove('is-waiting'))"
            )
        self.page.mouse.move(0, 0)
        self.page.wait_for_timeout(450)
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(
            path=SCREENSHOT_DIR / name,
            animations="disabled",
            full_page=os.environ.get("CAPTURE_UI_FULL_PAGE") == "1",
        )

    def _assert_no_horizontal_overflow(self):
        scroll_width = self.page.evaluate("document.documentElement.scrollWidth")
        client_width = self.page.evaluate("document.documentElement.clientWidth")
        overflowing = self.page.evaluate("""() => Array.from(document.querySelectorAll('*'))
                .map((element) => {
                    const rect = element.getBoundingClientRect();
                    return {
                        tag: element.tagName,
                        className: element.className,
                        left: rect.left,
                        right: rect.right,
                        width: rect.width,
                    };
                })
                .filter(
                    (item) => item.left < -1
                        || item.right > document.documentElement.clientWidth + 1
                )
                .slice(0, 12)""")
        self.assertLessEqual(scroll_width, client_width + 1, overflowing)

        visible_overflow = self.page.evaluate(
            """() => Array.from(document.querySelectorAll('main *'))
                .filter((element) => {
                    const style = getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden'
                        && style.position !== 'absolute'
                        && !element.closest('.public-date-strip')
                        && !element.closest('.public-native-date')
                        && rect.width > 4
                        && (
                            rect.left < -1
                            || rect.right > document.documentElement.clientWidth + 1
                        );
                })
                .map((element) => ({
                    tag: element.tagName,
                    className: element.className,
                    rect: element.getBoundingClientRect().toJSON(),
                }))
                .slice(0, 12)"""
        )
        self.assertEqual(visible_overflow, [])

    def _assert_centered(self, selector):
        box = self.page.locator(selector).bounding_box()
        viewport = self.page.viewport_size
        self.assertIsNotNone(box)
        self.assertIsNotNone(viewport)
        margen_izquierdo = box["x"]
        margen_derecho = viewport["width"] - (box["x"] + box["width"])
        self.assertAlmostEqual(margen_izquierdo, margen_derecho, delta=2)
        self.assertGreaterEqual(margen_izquierdo, 15)

    def _login(self):
        self.page.goto(f"{self.live_server_url}{reverse('login')}")
        self.page.fill("input[name='username']", self.usuario.username)
        self.page.fill("input[name='password']", "clave-segura-e2e")
        self.page.get_by_role("button", name="Ingresar").click()
        self.page.wait_for_url(f"**{reverse('inicio')}")

    def test_calendario_apaga_los_dias_sin_horarios(self):
        ExcepcionAgenda.objects.create(
            tipo=ExcepcionAgenda.Tipo.FERIADO,
            fecha_desde=self.fecha,
            fecha_hasta=self.fecha,
            motivo="Motivo interno",
            mensaje_publico="Cerrado por feriado",
        )
        usuario = get_user_model().objects.create_user(username="dr.finde.e2e")
        otro = Odontologo.objects.create(usuario=usuario, matricula="E2E-FINDE")
        for dia_semana in (5, 6):
            DisponibilidadOdontologo.objects.create(
                odontologo=otro, dia_semana=dia_semana, hora_inicio=time(9), hora_fin=time(12)
            )
        sabado = self.fecha + timedelta(days=(5 - self.fecha.weekday()) % 7)
        dia = self.page.locator(f"[data-public-calendar-day='{sabado.isoformat()}']")
        avisos = self.page.locator("[data-public-closures]")

        self.page.goto(
            f"{self.live_server_url}{reverse('turnos:solicitud_publica')}"
            f"?odontologo={self.odontologo.pk}&fecha={self.fecha.isoformat()}"
        )
        self.page.locator("[data-public-search-form].is-enhanced").wait_for()
        self.assertEqual(dia.get_attribute("aria-disabled"), "true")
        self.assertIn("Cerrado por feriado", avisos.inner_text())
        dia.dispatch_event("click")
        self.assertEqual(self.page.input_value("input[name='fecha']"), self.fecha.isoformat())

        self.page.locator(f"[data-public-calendar-day='{self.fecha.isoformat()}']").focus()
        self.page.keyboard.press("ArrowDown")
        enfocado = self.page.evaluate("document.activeElement.dataset.publicCalendarDay")
        self.assertEqual(enfocado, (self.fecha + timedelta(days=7)).isoformat())

        with self.page.expect_response(lambda response: f"odontologo={otro.pk}" in response.url):
            self.page.locator(f"[data-public-professional='{otro.pk}']").click()
        self.page.locator(
            f"[data-public-calendar-day='{(sabado + timedelta(days=2)).isoformat()}']"
            "[aria-disabled='true']"
        ).wait_for()
        self.assertIsNone(dia.get_attribute("aria-disabled"))

    def test_flujo_publico_crea_un_turno_pendiente(self):
        self.page.goto(f"{self.live_server_url}{reverse('landing_publica')}")
        self.page.get_by_role("link", name="Reservá tu turno").first.wait_for()
        mis_turnos = self.page.get_by_role("link", name="Ver mis turnos").first
        mis_turnos.wait_for()
        self.assertIn(reverse("turnos:acceso_publico_solicitar"), mis_turnos.get_attribute("href"))
        self._capture("public-home-desktop.png")
        self.page.get_by_role("link", name="Reservá tu turno").first.click()

        self.page.locator("[data-public-search-form].is-enhanced").wait_for()
        continuar = self.page.locator("[data-public-slot-continue]")
        self.assertTrue(continuar.is_disabled())
        self.page.locator(f"[data-public-professional='{self.odontologo.pk}']").click()
        self._elegir_fecha(self.fecha)
        self.page.locator(".public-slot-button").first.wait_for()

        fecha_chip = self.fecha + timedelta(days=1)
        while fecha_chip.weekday() >= 5:
            fecha_chip += timedelta(days=1)

        dia_calendario = self.page.locator(f"[data-public-calendar-day='{fecha_chip.isoformat()}']")
        dia_calendario.click()
        self.assertEqual(dia_calendario.get_attribute("aria-pressed"), "true")
        self.assertEqual(self.page.input_value("input[name='fecha']"), fecha_chip.isoformat())
        self.page.locator(
            f"[data-public-date='{fecha_chip.isoformat()}'][aria-current='date']"
        ).wait_for(state="attached")
        self.page.locator(".public-slot-button").first.wait_for()
        self._capture("public-booking-desktop.png")
        horario = self.page.locator(".public-slot-button").first
        horario_texto = horario.inner_text().strip()
        horario.click()
        self.assertFalse(continuar.is_disabled())
        self.assertIn(horario_texto, self.page.locator("[data-public-slot-label]").inner_text())
        continuar.click()

        self.page.get_by_role("heading", name="Completá tus datos").wait_for()
        self.page.get_by_role("heading", name="Tu turno").wait_for()
        self._capture("public-data-desktop.png")

        self.page.get_by_role("button", name="Enviar solicitud").click()
        self.page.locator(".field-error").first.wait_for()
        self.assertEqual(
            self.page.locator("input[name='nombre']").get_attribute("aria-invalid"),
            "true",
        )
        self.page.fill("input[name='nombre']", "Lucia")
        self.page.fill("input[name='apellido']", "Publica")
        self.page.fill("input[name='telefono']", "1122334455")
        self.page.fill("input[name='documento']", "44111222")
        self.page.fill("input[name='email']", "lucia.publica@example.com")
        self.page.fill("[name='motivo']", "Control E2E")

        # El bloqueo del doble envío lo agrega un script diferido.
        self.page.wait_for_load_state("load")
        guard_state = self.page.evaluate("""() => {
            const form = document.querySelector('[data-public-patient-form]');
            const button = form.querySelector('[data-public-submit]');
            const first = new Event('submit', {bubbles: true, cancelable: true});
            const second = new Event('submit', {bubbles: true, cancelable: true});
            form.dispatchEvent(first);
            const secondAccepted = form.dispatchEvent(second);
            const state = {
                submitting: form.dataset.submitting,
                disabled: button.disabled,
                secondPrevented: !secondAccepted,
            };
            delete form.dataset.submitting;
            button.disabled = false;
            button.removeAttribute('aria-disabled');
            button.removeAttribute('aria-busy');
            button.classList.remove('button-loading');
            return state;
        }""")
        self.assertEqual(guard_state["submitting"], "true")
        self.assertTrue(guard_state["disabled"])
        self.assertTrue(guard_state["secondPrevented"])
        self.page.get_by_role("button", name="Enviar solicitud").click()

        self.page.wait_for_url(f"**{reverse('turnos:solicitud_publica_ok')}")
        self.page.get_by_text("Tu solicitud está en revisión").wait_for()

        self.assertEqual(Turno.objects.filter(motivo="Control E2E").count(), 1)
        turno = Turno.objects.get(motivo="Control E2E")
        self.assertEqual(turno.estado, Turno.Estado.PENDIENTE)
        self.assertEqual(SolicitudTurnoPublica.objects.filter(turno=turno).count(), 1)

    def test_flujo_publico_por_motivo_con_teclado_en_mobile_y_desktop(self):
        control = TipoTurno.objects.create(
            nombre="Control",
            slug="control-e2e",
            descripcion_publica="Revisión periódica.",
            icono=TipoTurno.Icono.CONTROL,
            orden_publico=10,
            visible_publicamente=True,
        )
        limpieza = TipoTurno.objects.create(
            nombre="Limpieza",
            slug="limpieza-e2e",
            descripcion_publica="Higiene profesional.",
            icono=TipoTurno.Icono.CLINICO,
            orden_publico=20,
            visible_publicamente=True,
        )
        TipoTurnoOdontologo.objects.create(
            odontologo=self.odontologo,
            tipo_turno=control,
            duracion_atencion_minutos=20,
            reserva_publica=True,
        )
        TipoTurnoOdontologo.objects.create(
            odontologo=self.odontologo,
            tipo_turno=limpieza,
            duracion_atencion_minutos=45,
            margen_posterior_minutos=15,
            reserva_publica=True,
        )

        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(f"{self.live_server_url}{reverse('landing_publica')}")
        self.page.get_by_role("link", name="Reservá tu turno").first.click()
        self.page.locator("[data-public-search-form].is-enhanced").wait_for()
        self.page.locator(f"[data-public-professional='{self.odontologo.pk}']").click()

        opcion_limpieza = self.page.locator(f"[data-public-service='{limpieza.pk}']")
        opcion_limpieza.wait_for()
        opcion_limpieza.focus()
        self.page.keyboard.press("Enter")
        self.assertEqual(opcion_limpieza.get_attribute("aria-checked"), "true")
        self.assertIn("45 min", opcion_limpieza.inner_text())
        self.assertEqual(
            self.page.locator("[data-summary-duration]").text_content().strip(), "45 minutos"
        )
        # La fecha inicial es la mínima (puede ser hoy): según la hora puede no tener horarios.
        self.page.locator(
            "[data-public-results] [data-slot-group], [data-public-results] .public-booking-empty"
        ).first.wait_for()

        self.page.locator("[data-public-calendar-toggle]").click()
        calendario_mes = self.page.locator("[data-public-calendar-month]")
        mes_inicial = calendario_mes.inner_text()
        self.page.locator("[data-public-calendar-next]").click()
        self.assertNotEqual(calendario_mes.inner_text(), mes_inicial)
        self.page.locator("[data-public-calendar-prev]").click()
        self.assertEqual(calendario_mes.inner_text(), mes_inicial)

        self._elegir_fecha(self.fecha)
        self.page.locator(
            f"[data-public-date='{self.fecha.isoformat()}'][aria-current='date']"
        ).wait_for()
        self.page.locator("[data-slot-group='manana'], [data-slot-group='tarde']").first.wait_for()
        self.page.wait_for_load_state("networkidle")
        horarios_limpieza = self.page.locator("[data-public-slot]").all_inner_texts()
        self.assertGreaterEqual(len(horarios_limpieza), 3)
        self.assertEqual(horarios_limpieza, sorted(horarios_limpieza))
        self._capture("public-booking-reason-mobile.png")
        # La grilla no debe desbordar en el ancho mínimo (320 px).
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.wait_for_timeout(150)
        self._assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 390, "height": 844})

        horario = self.page.locator("[data-public-slot]").first
        horario.focus()
        self.page.keyboard.press("Space")
        self.assertEqual(horario.get_attribute("aria-pressed"), "true")
        self.assertIn(
            horario.inner_text().strip(),
            self.page.locator("[data-summary-compact]").inner_text(),
        )
        self.page.locator("[data-public-slot-continue]").click()

        self.page.get_by_role("heading", name="Completá tus datos").wait_for()
        self.page.get_by_text("Limpieza", exact=True).first.wait_for()
        self.page.get_by_text("45 minutos", exact=True).wait_for()
        self.page.fill("input[name='nombre']", "Lucia")
        self.page.fill("input[name='apellido']", "Agenda")
        self.page.fill("input[name='telefono']", "1122334455")
        self.page.fill("input[name='documento']", "45111222")
        self.page.fill("input[name='email']", "lucia.agenda@example.com")
        self.page.fill("[name='motivo']", "Comentario E2E")
        self._assert_no_horizontal_overflow()
        self._capture("public-data-mobile.png")
        self.page.get_by_role("button", name="Enviar solicitud").click()

        self.page.wait_for_url(f"**{reverse('turnos:solicitud_publica_ok')}")
        self.page.get_by_text("Tu solicitud está en revisión").wait_for()
        turno = Turno.objects.get(paciente__documento="45111222")
        self.assertEqual(turno.tipo_turno, limpieza)
        self.assertEqual(turno.tipo_turno_nombre_snapshot, "Limpieza")
        self.assertEqual(turno.duracion_atencion_minutos, 45)
        self.assertEqual(turno.duracion_minutos, 60)
        self.assertEqual(turno.clasificacion_horario, Turno.ClasificacionHorario.LEGACY)

        self.page.set_viewport_size({"width": 1440, "height": 900})
        self.page.goto(f"{self.live_server_url}{reverse('turnos:solicitud_publica')}")
        self.page.locator(f"[data-public-professional='{self.odontologo.pk}']").click()
        opcion_control = self.page.locator(f"[data-public-service='{control.pk}']")
        opcion_control.wait_for()
        opcion_control.click()
        self.assertIn("20 min", opcion_control.inner_text())
        self._elegir_fecha(self.fecha)
        self.page.locator(
            f"[data-public-date='{self.fecha.isoformat()}'][aria-current='date']"
        ).wait_for(state="attached")
        self.assertTrue(self.page.locator("[data-public-calendar]").is_visible())
        self.page.locator("[data-slot-group='manana'], [data-slot-group='tarde']").first.wait_for()
        self.page.wait_for_load_state("networkidle")
        horarios_control = self.page.locator("[data-public-slot]").all_inner_texts()
        self.assertNotEqual(horarios_control, horarios_limpieza)
        self._assert_no_horizontal_overflow()
        self._capture("public-booking-reason-desktop.png")

    def test_motivo_por_modulos_se_pide_solo_a_quien_lo_publica(self):
        beto = Odontologo.objects.create(
            usuario=get_user_model().objects.create_user("beto.e2e", first_name="Beto"),
            matricula="E2E-MOD",
        )
        _crear_disponibilidad(beto)
        for orden, (nombre, minutos) in enumerate((("Control", 30), ("Limpieza", 60))):
            tipo = TipoTurno.objects.create(
                nombre=nombre,
                slug=nombre.lower(),
                visible_publicamente=True,
                orden_publico=orden,
                descripcion_publica=f"Sobre {nombre}.",
            )
            TipoTurnoOdontologo.objects.create(
                odontologo=self.odontologo,
                tipo_turno=tipo,
                duracion_atencion_minutos=minutos,
                reserva_publica=True,
            )
        page = self.page
        page.set_viewport_size({"width": 390, "height": 844})
        errores = []
        page.on("pageerror", lambda error: errores.append(str(error)))
        page.goto(
            f"{self.live_server_url}{reverse('turnos:solicitud_publica')}"
            f"?odontologo={beto.pk}&fecha={self.fecha.isoformat()}"
        )
        motivos = page.locator("[data-public-service-step]")
        duracion = page.locator("[data-summary-duration]")
        page.locator("[data-public-slot]").first.wait_for()
        self.assertFalse(motivos.is_visible())
        self.assertEqual(duracion.text_content(), "30 minutos")

        page.locator(f'[data-public-professional="{self.odontologo.pk}"]').click()
        page.get_by_role("radio", name="Limpieza").wait_for()
        self.assertEqual(page.locator("[data-public-slot]").count(), 0)
        self.assertEqual(duracion.text_content(), "Sin elegir")
        self.assertEqual(page.locator("[data-public-date-step]").text_content(), "3")

        page.get_by_role("radio", name="Limpieza").click()
        page.locator('[data-public-slot="17:00"]').wait_for()
        self.assertEqual(page.locator('[data-public-slot="17:30"]').count(), 0)
        self.assertEqual(duracion.text_content(), "60 minutos")
        self.assertFalse(
            page.evaluate(
                "document.documentElement.scrollWidth > document.documentElement.clientWidth"
            )
        )

        # Volver a quien no publica motivos retira el paso y no arrastra el motivo elegido.
        page.locator(f'[data-public-professional="{beto.pk}"]').click()
        page.locator('[data-public-slot="17:30"]').wait_for()
        self.assertFalse(motivos.is_visible())
        self.assertEqual(duracion.text_content(), "30 minutos")

        page.locator(f'[data-public-professional="{self.odontologo.pk}"]').click()
        page.get_by_role("radio", name="Limpieza").click()
        page.locator('[data-public-slot="10:00"]').click()
        page.locator("[data-public-slot-continue]").click()
        for campo, valor in {
            "nombre": "Paciente",
            "apellido": "Motivo",
            "telefono": "1122334455",
            "documento": "44555666",
            "email": "motivo.e2e@example.test",
        }.items():
            page.fill(f"input[name={campo}]", valor)
        page.get_by_role("button", name="Enviar solicitud").click()
        page.wait_for_url(f"**{reverse('turnos:solicitud_publica_ok')}")
        page.get_by_text("10:00 a 11:00 · Limpieza").wait_for()

        turno = Turno.objects.get()
        self.assertEqual((turno.duracion_minutos, turno.tipo_turno.nombre), (60, "Limpieza"))
        self.assertEqual(errores, [])

    def test_dia_sin_horarios_ofrece_el_proximo_disponible(self):
        control = TipoTurno.objects.create(
            nombre="Control",
            slug="control-e2e-vacio",
            descripcion_publica="Revisión periódica.",
            icono=TipoTurno.Icono.CONTROL,
            orden_publico=10,
            visible_publicamente=True,
        )
        TipoTurnoOdontologo.objects.create(
            odontologo=self.odontologo,
            tipo_turno=control,
            duracion_atencion_minutos=30,
            reserva_publica=True,
        )
        ExcepcionAgenda.objects.create(
            tipo=ExcepcionAgenda.Tipo.FERIADO,
            odontologo=self.odontologo,
            fecha_desde=self.fecha,
            fecha_hasta=self.fecha,
            todo_el_dia=True,
            motivo="Cierre E2E",
        )

        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(f"{self.live_server_url}{reverse('turnos:solicitud_publica')}")
        self.page.locator("[data-public-search-form].is-enhanced").wait_for()
        self.page.locator(f"[data-public-professional='{self.odontologo.pk}']").click()
        opcion = self.page.locator(f"[data-public-service='{control.pk}']")
        opcion.wait_for()
        opcion.click()
        self._elegir_fecha(self.fecha)

        siguiente = self.page.locator("[data-public-next-available]")
        siguiente.wait_for()
        self.assertIn("Próximo disponible", siguiente.inner_text())
        self.assertIn("09:00", siguiente.inner_text())
        self.assertEqual(self.page.locator("[data-public-slot]").count(), 0)
        self._assert_no_horizontal_overflow()
        self._capture("public-booking-no-slots-mobile.png")
        # El botón de dos líneas también tiene que entrar en el ancho mínimo soportado.
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.wait_for_timeout(150)
        self._assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 390, "height": 844})

        siguiente.click()
        self.page.get_by_role("heading", name="Completá tus datos").wait_for()
        self.page.get_by_text("Control", exact=True).first.wait_for()

    def test_landing_publica_mobile_sin_scroll_horizontal(self):
        for width, height in RESPONSIVE_VIEWPORTS:
            with self.subTest(viewport=f"{width}x{height}"):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.goto(f"{self.live_server_url}{reverse('landing_publica')}")
                self.page.get_by_role("link", name="Reservá tu turno").first.wait_for()
                self.page.wait_for_timeout(150)
                self._assert_centered(".public-home-hero")
                # Un solo profesional: su tarjeta va al medio, sin hueco al costado.
                self._assert_centered(".public-home-team-card")
                foto = self.page.locator(".public-home-cover img").bounding_box()
                self.assertLessEqual(foto["x"], 0)
                self.assertGreaterEqual(foto["x"] + foto["width"], width)
                self._assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(f"{self.live_server_url}{reverse('landing_publica')}")
        self.page.get_by_role("link", name="Reservá tu turno").first.wait_for()
        self._capture("public-home-mobile.png")

        menu = self.page.locator(".public-mobile-menu")
        menu.locator("summary").click()
        self.page.wait_for_function("""() => {
            const menu = document.querySelector('.public-mobile-menu');
            return menu.open
                && menu.querySelector('summary').getAttribute('aria-expanded') === 'true';
        }""")
        self.assertEqual(menu.locator("summary").get_attribute("aria-expanded"), "true")
        self.page.keyboard.press("Escape")
        self.page.wait_for_function("""() => {
            const menu = document.querySelector('.public-mobile-menu');
            return !menu.open
                && menu.querySelector('summary').getAttribute('aria-expanded') === 'false';
        }""")
        self.assertEqual(menu.locator("summary").get_attribute("aria-expanded"), "false")

        self.page.get_by_role("link", name="Reservá tu turno").first.click()
        self.page.locator("[data-public-search-form].is-enhanced").wait_for()
        self.page.locator(f"[data-public-professional='{self.odontologo.pk}']").click()
        self._elegir_fecha(self.fecha)
        self.page.locator(".public-slot-button").first.wait_for()
        self.page.locator("[data-public-results]").scroll_into_view_if_needed()
        self._capture("public-booking-mobile.png")
        self._assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 768, "height": 1024})
        self.page.wait_for_timeout(150)
        self._capture("public-booking-tablet.png")
        self._assert_no_horizontal_overflow()

    def test_acceso_publico_y_mis_turnos_sin_scroll_horizontal(self):
        paciente = Paciente.objects.create(
            nombre="Lucia",
            apellido="Acceso",
            documento="46111222",
            email="lucia.acceso@example.com",
        )
        Turno.objects.create(
            paciente=paciente,
            odontologo=self.odontologo,
            # Lejos: en el celular, su día arranca fuera de la tira que se desliza.
            fecha=self.fecha + timedelta(days=7),
            hora_inicio=time(11, 0),
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
            motivo="Control",
        )

        with patch("turnos.public_access.services.generar_codigo_otp", return_value="123456"):
            for nombre, (width, height) in (("mobile", (390, 844)), ("desktop", (1440, 900))):
                with self.subTest(viewport=nombre):
                    self.context.clear_cookies()
                    self.page.set_viewport_size({"width": width, "height": height})
                    self.page.goto(
                        f"{self.live_server_url}{reverse('turnos:acceso_publico_solicitar')}"
                    )
                    self._assert_no_horizontal_overflow()
                    self.page.fill("input[name='documento']", paciente.documento)
                    self.page.get_by_role("button", name="Enviar código de acceso").click()

                    self.page.get_by_role("heading", name="Revisá tu email").wait_for()
                    codigo = self.page.locator("input[name='codigo']")
                    self.assertEqual(codigo.get_attribute("autocomplete"), "one-time-code")
                    self._assert_no_horizontal_overflow()
                    self._capture(f"public-access-{nombre}.png")
                    codigo.fill("123456")
                    self.page.get_by_role("button", name="Ingresar a mis turnos").click()

                    self.page.get_by_role("heading", name="Tu próximo turno").wait_for()
                    self.assertEqual(
                        # El chip lleva un ícono en línea: según el render, inner_text puede traer
                        # un espacio inicial.
                        self.page.locator(".public-mine-next .public-status-chip")
                        .inner_text()
                        .strip(),
                        "Pendiente",
                    )
                    self._assert_no_horizontal_overflow()
                    self._capture(f"public-my-appointments-{nombre}.png")

                    self.page.locator(".public-mine-next").get_by_role(
                        "link", name="Cambiar horario"
                    ).click()
                    self.page.get_by_role("heading", name="Cambiar horario").wait_for()
                    # Sin JavaScript "Guardar" queda habilitado: lo desactiva un script diferido.
                    self.page.wait_for_load_state("load")
                    self.page.wait_for_function("""() => {
                        const dia = document.querySelector('.public-date-strip [aria-current]');
                        if (!dia) return false;
                        const tira = dia.parentElement.getBoundingClientRect();
                        const caja = dia.getBoundingClientRect();
                        return caja.left >= tira.left - 1 && caja.right <= tira.right + 1;
                    }""")
                    guardar = self.page.locator("[data-public-slot-continue]")
                    self.assertTrue(guardar.is_disabled())
                    nuevo = "12:00" if nombre == "mobile" else "12:30"
                    self.page.locator(f"[data-public-slot='{nuevo}']").click()
                    self._assert_no_horizontal_overflow()
                    self._capture(f"public-reschedule-{nombre}.png")
                    guardar.click()
                    self.page.get_by_text("Cambiamos el horario de tu turno.").wait_for()
                    self.assertIn(nuevo, self.page.locator(".public-mine-time").inner_text())

    def test_portada_esconde_la_barra_al_bajar_y_muestra_los_bloques_al_llegar(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(f"{self.live_server_url}{reverse('landing_publica')}")
        self.page.locator(".public-home-final-card.is-waiting").wait_for(state="attached")
        # El botón fijo aparece recién cuando el principal deja de verse.
        self.page.locator(".public-home-sticky-cta").wait_for(state="hidden")

        self.page.mouse.move(195, 400)
        self.page.mouse.wheel(0, 900)
        self.page.locator(".public-home-sticky-cta").wait_for()
        self.page.locator(".public-topbar.is-hidden").wait_for(state="attached")
        self.page.mouse.wheel(0, -200)
        self.page.locator(".public-topbar:not(.is-hidden)").wait_for()
        # Lejos del inicio, la barra tiene que quedar en pantalla y no solo perder la clase.
        self.page.wait_for_function(
            "window.scrollY > 200 && "
            "document.querySelector('.public-topbar').getBoundingClientRect().top === 0"
        )

        self.page.locator(".public-home-final-card").scroll_into_view_if_needed()
        self.page.locator(".public-home-final-card:not(.is-waiting)").wait_for()

        # Con el teclado, la barra vuelve apenas recibe el foco.
        self.page.locator(".public-topbar.is-hidden").wait_for(state="attached")
        self.page.locator(".public-brand").focus()
        self.page.locator(".public-topbar:not(.is-hidden)").wait_for()

    def test_landing_autenticada_conserva_shell_publico(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self._login()

        self.page.goto(f"{self.live_server_url}{reverse('landing_publica')}")
        self.page.locator(".public-home-hero").wait_for()

        self.assertEqual(self.page.locator("body.public-shell-body").count(), 1)
        self.assertEqual(self.page.locator(".public-topbar").count(), 1)
        self.assertEqual(self.page.locator(".app-sidebar").count(), 0)
        self.assertEqual(self.page.locator(".app-topbar").count(), 0)
        self.assertEqual(self.page.locator(".mobile-navigation").count(), 0)
        self._assert_centered(".public-home-hero")
        self._assert_no_horizontal_overflow()
        self._capture("public-home-authenticated-mobile.png")

        self.page.goto(f"{self.live_server_url}{reverse('inicio')}")
        self.page.locator(".app-page").wait_for()

        self.assertEqual(self.page.locator("body.app-shell-body").count(), 1)
        self.page.locator(".mobile-navigation").wait_for()
        self._assert_centered(".app-page")
        self._assert_no_horizontal_overflow()
        self._capture("internal-home-after-public-mobile.png")
