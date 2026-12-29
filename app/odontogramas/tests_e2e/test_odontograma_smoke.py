import os
import re
from datetime import timedelta

os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect, sync_playwright

from pacientes.models import Paciente, PacienteOdontologo
from turnos.models import Odontologo
from usuarios.roles import ROL_ODONTOLOGO


@override_settings(
    ODONTOGRAMA_FEATURE_ENABLED=True,
    CLINICAL_INTEGRITY_HMAC_KEY="clave-clinica-e2e-odontograma",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class OdontogramaSmokeE2ETests(StaticLiveServerTestCase):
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
        usuario = get_user_model().objects.create_user(
            username="dra.odontograma.e2e", password="clave-e2e-odontograma"
        )
        usuario.groups.add(Group.objects.get_or_create(name=ROL_ODONTOLOGO)[0])
        odontologo = Odontologo.objects.create(usuario=usuario, matricula="E2E-ODO")
        self.paciente = Paciente.objects.create(
            nombre="Paciente",
            apellido="Odontograma",
            documento="55999111",
            fecha_nacimiento=timezone.localdate() - timedelta(days=8 * 365),
        )
        PacienteOdontologo.objects.create(
            paciente=self.paciente, odontologo=odontologo, motivo="Atención E2E"
        )
        self.url_crear = self.live_server_url + reverse("historias:crear", args=[self.paciente.pk])
        self.url_odontograma = self.live_server_url + reverse(
            "odontogramas:detalle_paciente", args=[self.paciente.pk]
        )

    def _abrir(self, **opciones):
        contexto = self.browser.new_context(**opciones)
        self.addCleanup(contexto.close)
        self.page = contexto.new_page()
        self.errores = []
        self.page.on("pageerror", lambda error: self.errores.append(str(error)))
        self.page.goto(self.live_server_url + reverse("login"))
        self.page.fill("input[name='username']", "dra.odontograma.e2e")
        self.page.fill("input[name='password']", "clave-e2e-odontograma")
        self.page.get_by_role("button", name="Ingresar").click()
        self.page.wait_for_url(f"**{reverse('inicio')}")

    def _cara(self, pieza, cara, dentro=".odonto-pieza"):
        return self.page.locator(f"{dentro}[data-pieza='{pieza}'] [data-cara='{cara}']")

    def _herramienta(self, situacion, nombre):
        barra = self.page.locator("[data-barra]")
        barra.get_by_role("button", name=situacion, exact=True).click()
        barra.get_by_role("button", name=nombre, exact=True).click()

    def _guardar_y_finalizar(self):
        self.page.get_by_role("button", name="Guardar borrador").click()
        self.page.locator("[data-finalize-open]").click()
        self.page.locator("[data-finalize-dialog] [name='confirmar']").check()
        self.page.get_by_role("button", name="Finalizar y bloquear").click()
        self.page.get_by_text("Registro finalizado e inmutable").wait_for()

    def _dibujo(self):
        """Lo que está pintado, para comparar el editor con la página del servidor."""
        return self.page.evaluate(
            """() => Object.fromEntries(Array.from(document.querySelectorAll('.odonto-pieza'))
                .map(pieza => [
                    pieza.querySelector('.odonto-numero').textContent,
                    [
                        ...Array.from(pieza.querySelectorAll('[data-hecho], [data-a-tratar]'))
                            .map(c => c.dataset.cara
                                + (c.hasAttribute('data-hecho') ? '+hecho' : '')
                                + (c.hasAttribute('data-a-tratar') ? '+tratar' : '')),
                        ...Array.from(pieza.querySelectorAll('[data-marca]'))
                            .filter(m => m.dataset.estado)
                            .map(m => m.dataset.marca + '+' + m.dataset.estado),
                    ].sort(),
                ]).filter(([, marcas]) => marcas.length))"""
        )

    def _sin_scroll_horizontal(self):
        self.page.wait_for_load_state("load")
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"),
            self.page.evaluate("document.documentElement.clientWidth") + 1,
        )

    def test_registrar_corregir_error_finalizar_y_resolver(self):
        self._abrir(viewport={"width": 1440, "height": 900})
        self.page.goto(self.url_crear)

        # Mesial mira a la línea media: a la derecha en 16 y a la izquierda en 26.
        for pieza, a_la_derecha in ((16, True), (26, False), (46, True), (36, False)):
            mesial = self._cara(pieza, "M").bounding_box()["x"]
            distal = self._cara(pieza, "D").bounding_box()["x"]
            self.assertEqual(mesial > distal, a_la_derecha, pieza)

        self._herramienta("A tratar", "Caries")
        self._cara(36, "O").click()
        self._cara(36, "M").click()
        self._cara(36, "D").click()
        self._cara(36, "D").click()
        self._herramienta("Ya existía", "Obturación")
        self._cara(36, "O").click()
        self._herramienta("Ya existía", "Pieza ausente")
        self._cara(47, "V").click()
        self._herramienta("A tratar", "Caries")
        self._cara(47, "O").click()
        expect(self.page.locator("[data-ayuda]")).to_contain_text("no está en la boca")
        esperado = {"36": ["M+tratar", "O+hecho+tratar"], "47": ["ausente+hecho"]}
        self.assertEqual(self._dibujo(), esperado)

        # El motivo es obligatorio: el error no puede borrar lo marcado.
        self.page.get_by_role("button", name="Guardar borrador").click()
        self.page.locator(".errorlist, .field-error").first.wait_for()
        self.assertEqual(self._dibujo(), esperado)

        self.page.fill("[name='motivo_consulta']", "Primera consulta")
        self._guardar_y_finalizar()
        self.page.goto(self.url_odontograma)
        self.assertEqual(self._dibujo(), esperado)
        self._sin_scroll_horizontal()

        self.page.get_by_role("link", name="Registrar cambios").click()
        pendientes = self.page.locator("[data-pendientes]")
        pendientes.get_by_role("button", name="Hecho: obturación").click()
        expect(pendientes).to_contain_text("No hay tratamientos pendientes")
        self._cara(47, "O").click()
        detalle = self.page.locator("[data-detalle]")
        detalle.get_by_role("button", name="Quitar").click()
        detalle.get_by_role("button", name="Guardar").click()
        expect(detalle).to_contain_text("Escribí el motivo")
        detalle.get_by_label("¿Por qué se quita?").fill("Estaba retenida")
        detalle.get_by_label("¿Por qué se quita?").press("Enter")
        self.page.fill("[name='motivo_consulta']", "Obturación")
        self._guardar_y_finalizar()
        self.page.goto(self.url_odontograma)
        self.assertEqual(self._dibujo(), {"36": ["M+hecho", "O+hecho"]})
        expect(self.page.locator("#pieza-47")).to_contain_text("Estaba retenida")
        self.assertEqual(self.errores, [])

    def test_celular_marca_en_la_pieza_ampliada(self):
        self._abrir(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
        self.page.goto(self.url_crear)
        self._sin_scroll_horizontal()
        self._herramienta("A tratar", "Caries")
        # Con ocho años, los dientes temporales ya están a la vista.
        self._cara(75, "O").tap()
        self.assertEqual(self._dibujo(), {})
        ampliada = self._cara(75, "O", dentro="[data-ampliada]")
        expect(ampliada).to_be_in_viewport()
        self.assertGreaterEqual(ampliada.bounding_box()["width"], 44)
        ampliada.tap()
        self.assertEqual(self._dibujo(), {"75": ["O+tratar"]})
        self._sin_scroll_horizontal()
        self.assertEqual(self.errores, [])

    def test_se_puede_usar_solo_con_teclado(self):
        self._abrir(viewport={"width": 1440, "height": 900})
        self.page.goto(self.url_crear)
        self._herramienta("A tratar", "Caries")
        self.assertEqual(self.page.locator(".odonto-pieza [data-cara][tabindex='0']").count(), 1)
        self.page.locator(".odonto-pieza [data-cara][tabindex='0']").focus()
        self.page.keyboard.press("ArrowRight")
        self.page.keyboard.press("ArrowDown")
        self.page.keyboard.press("Enter")
        self.assertEqual(list(self._dibujo()), ["17"])
        expect(self.page.locator(":focus")).to_have_attribute(
            "aria-label", re.compile("^Pieza 17, .*: Caries")
        )
