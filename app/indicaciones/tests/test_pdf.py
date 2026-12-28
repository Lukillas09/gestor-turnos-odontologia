from unittest.mock import patch

from django.test import SimpleTestCase

from indicaciones.pdf import _registrar_fuentes


class RegistrarFuentesTests(SimpleTestCase):
    def test_las_completa_si_otro_hilo_todavia_no_termino_de_cargarlas(self):
        with patch("indicaciones.pdf.pdfmetrics") as pdfmetrics:
            pdfmetrics.getRegisteredFontNames.return_value = ["Vera"]
            _registrar_fuentes()

        nombres = [llamada.args[0].fontName for llamada in pdfmetrics.registerFont.call_args_list]
        self.assertEqual(nombres, ["Vera", "Vera-Bold"])
