import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import DatabaseError, close_old_connections, connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from historias.models import AccesoClinicoAuditoria, HistoriaClinica
from historias.services import (
    actualizar_historia_borrador,
    construir_snapshot_historia,
    crear_historia_borrador,
    finalizar_historia_clinica,
    verificar_integridad_historia,
)
from pacientes.models import Paciente, PacienteOdontologo
from turnos.models import Odontologo
from usuarios.roles import ROL_ADMINISTRADOR, ROL_ODONTOLOGO, ROL_RECEPCIONISTA

from .domain import (
    PIEZAS_FDI,
    TIPOS,
    calcular_vigentes,
    caras_por_posicion,
    normalizar_caras,
    siglas_caras,
)
from .models import EstadoDental, Odontograma, RegistroDental
from .selectors import construir_arcadas, mostrar_temporales, registros_finalizados
from .services import RegistroDentalError, interpretar_registros

AJUSTES = {
    "ODONTOGRAMA_FEATURE_ENABLED": True,
    "CLINICAL_INTEGRITY_ENABLED": True,
    "CLINICAL_INTEGRITY_HMAC_KEY": "clave-de-pruebas-del-odontograma",
}
DATOS_CLINICOS = {
    "motivo_consulta": "Control",
    "diagnostico": "",
    "tratamiento_realizado": "",
    "pieza_dental": "",
    "observaciones": "",
    "proximo_control": None,
}


def registro(pieza, tipo, situacion, caras="", anterior=None, observacion=""):
    return {
        "pieza": pieza,
        "tipo": tipo,
        "situacion": situacion,
        "caras": caras,
        "anterior": anterior,
        "observacion": observacion,
    }


class DominioTests(SimpleTestCase):
    def test_mesial_mira_a_la_linea_media_en_todos_los_cuadrantes(self):
        for pieza in PIEZAS_FDI:
            # Los cuadrantes derechos del paciente se dibujan a la izquierda de la pantalla.
            hacia_la_linea_media = "derecha" if pieza // 10 in (1, 4, 5, 8) else "izquierda"
            with self.subTest(pieza=pieza):
                self.assertEqual(caras_por_posicion(pieza)[hacia_la_linea_media], "M")

    def test_vestibular_queda_del_lado_de_afuera(self):
        for pieza in PIEZAS_FDI:
            afuera = "arriba" if pieza // 10 in (1, 2, 5, 6) else "abajo"
            with self.subTest(pieza=pieza):
                self.assertEqual(caras_por_posicion(pieza)[afuera], "V")
                self.assertEqual(set(caras_por_posicion(pieza).values()), set("MODVL"))

    def test_piezas_fdi_completas_y_sin_repetir(self):
        self.assertEqual(len(PIEZAS_FDI), 52)
        self.assertEqual(len(set(PIEZAS_FDI)), 52)

    def test_siglas_segun_la_pieza(self):
        self.assertEqual(siglas_caras(16, "MOL"), "MOP")
        self.assertEqual(siglas_caras(36, "MOL"), "MOL")
        self.assertEqual(siglas_caras(11, "OV"), "IV")

    def test_normaliza_orden_y_repetidas(self):
        self.assertEqual(normalizar_caras("DOMO"), "MOD")
        with self.assertRaises(ValueError):
            normalizar_caras("MX")

    def test_los_resultados_se_pueden_registrar_como_realizados(self):
        for codigo, tipo in TIPOS.items():
            with self.subTest(tipo=codigo):
                self.assertEqual(bool(tipo.resultados), "a_tratar" in tipo.situaciones)
                for resultado in tipo.resultados:
                    self.assertIn("realizado", TIPOS[resultado].situaciones)

    def _hecho(self, pk, tipo, situacion, anterior_id=None):
        return SimpleNamespace(
            pk=pk, pieza=36, tipo=tipo, situacion=situacion, anterior_id=anterior_id
        )

    def _vigentes(self, *registros):
        return [r.pk for r in calcular_vigentes(registros).get(36, [])]

    def test_lo_resuelto_y_lo_quitado_dejan_de_estar_vigentes(self):
        caries = self._hecho(1, "caries", "a_tratar")
        obturacion = self._hecho(2, "obturacion", "realizado", 1)
        self.assertEqual(self._vigentes(caries, obturacion), [2])
        self.assertEqual(
            self._vigentes(caries, obturacion, self._hecho(3, "obturacion", "retirado", 2)), []
        )

    def test_la_extraccion_deja_sin_efecto_lo_anterior_y_admite_implante(self):
        corona = self._hecho(1, "corona", "existente")
        extraccion = self._hecho(2, "extraccion", "realizado")
        implante = self._hecho(3, "implante", "realizado")
        self.assertEqual(self._vigentes(corona, extraccion, implante), [2, 3])

    def test_corregir_una_ausencia_mal_cargada_recupera_lo_anterior(self):
        corona = self._hecho(1, "corona", "existente")
        ausente = self._hecho(2, "ausente", "existente")
        self.assertEqual(self._vigentes(corona, ausente), [2])
        self.assertEqual(
            self._vigentes(corona, ausente, self._hecho(3, "ausente", "retirado", 2)), [1]
        )


class InterpretarRegistrosTests(SimpleTestCase):
    def test_rechaza_datos_invalidos(self):
        casos = {
            "no es lista": {"pieza": 36},
            "item invalido": ["36"],
            "pieza inexistente": [registro(19, "caries", "a_tratar", "O")],
            "pieza booleana": [registro(True, "caries", "a_tratar", "O")],
            "pieza como texto": [registro("36", "caries", "a_tratar", "O")],
            "tipo inexistente": [registro(36, "otro", "a_tratar", "O")],
            "tipo no es texto": [registro(36, ["caries"], "a_tratar", "O")],
            "situacion no admitida": [registro(36, "caries", "existente", "O")],
            "situacion no es texto": [registro(36, "caries", [], "O")],
            "sin cara": [registro(36, "caries", "a_tratar")],
            "cara desconocida": [registro(36, "caries", "a_tratar", "Z")],
            "caras no es texto": [registro(36, "caries", "a_tratar", ["O"])],
            "anterior invalido": [registro(36, "corona", "realizado", anterior="1")],
            "nota larga": [registro(36, "corona", "realizado", observacion="x" * 201)],
        }
        for nombre, datos in casos.items():
            with self.subTest(nombre), self.assertRaises(RegistroDentalError):
                interpretar_registros(datos)

    def test_descarta_caras_de_un_registro_de_pieza_entera(self):
        [datos] = interpretar_registros([registro(36, "corona", "existente", "MO")])
        self.assertEqual(datos.caras, "")


class BaseOdontograma:
    def setUp(self):
        super().setUp()
        self.usuario, self.odontologo = self.crear_odontologo("dra.odontograma", "ODO-1")
        self.paciente = self.crear_paciente("55111222")

    def crear_odontologo(self, username, matricula):
        usuario = get_user_model().objects.create_user(username=username)
        usuario.groups.add(Group.objects.get_or_create(name=ROL_ODONTOLOGO)[0])
        return usuario, Odontologo.objects.create(usuario=usuario, matricula=matricula)

    def crear_paciente(self, documento, *odontologos):
        paciente = Paciente.objects.create(nombre="Juan", apellido="Odonto", documento=documento)
        for odontologo in odontologos or (self.odontologo,):
            PacienteOdontologo.objects.create(
                paciente=paciente, odontologo=odontologo, motivo="Atención de prueba"
            )
        return paciente

    def crear_borrador(self, *registros, paciente=None, usuario=None, odontologo=None):
        historia, _ = crear_historia_borrador(
            paciente=paciente or self.paciente,
            odontologo=odontologo or self.odontologo,
            usuario=usuario or self.usuario,
            datos={**DATOS_CLINICOS, "fecha_hora_atencion": timezone.now()},
            registros_dentales=interpretar_registros(list(registros)),
        )
        return historia

    def finalizar(self, historia, usuario=None):
        historia, _ = finalizar_historia_clinica(historia=historia, usuario=usuario or self.usuario)
        return historia

    def crear_finalizada(self, *registros, **kwargs):
        historia = self.finalizar(self.crear_borrador(*registros, **kwargs))
        return list(historia.registros_dentales.all())

    def actualizar(self, historia, registros, motivo="Se completó el odontograma"):
        return actualizar_historia_borrador(
            historia=historia,
            usuario=self.usuario,
            datos={**DATOS_CLINICOS, "fecha_hora_atencion": historia.fecha_hora_atencion},
            motivo_cambio=motivo,
            registros_dentales=(
                None if registros is None else interpretar_registros(list(registros))
            ),
        )

    def vigentes(self, paciente=None):
        return {
            pieza: [str(r) for r in registros]
            for pieza, registros in calcular_vigentes(
                registros_finalizados(paciente or self.paciente)
            ).items()
        }


@override_settings(**AJUSTES)
class RegistroDentalServiciosTests(BaseOdontograma, TestCase):
    def test_el_borrador_no_cambia_el_estado_de_la_boca_hasta_finalizar(self):
        historia = self.crear_borrador(registro(36, "caries", "a_tratar", "OM"))
        self.assertEqual(self.vigentes(), {})
        self.finalizar(historia)
        self.assertEqual(self.vigentes(), {36: ["36 · Caries MO"]})

    def test_resolver_una_caries_la_reemplaza_por_la_obturacion(self):
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "MO"))
        self.crear_finalizada(registro(36, "obturacion", "realizado", "MOD", anterior=caries.pk))
        self.assertEqual(self.vigentes(), {36: ["36 · Obturación MOD"]})

    def test_una_obturacion_vieja_convive_con_una_caries_nueva_en_la_misma_cara(self):
        self.crear_finalizada(registro(16, "obturacion", "existente", "O"))
        self.crear_finalizada(registro(16, "caries", "a_tratar", "O"))
        self.assertEqual(self.vigentes()[16], ["16 · Obturación O", "16 · Caries O"])
        superior_derecha = construir_arcadas(
            calcular_vigentes(registros_finalizados(self.paciente))
        )["permanentes"][0]
        pieza = next(p for p in superior_derecha["piezas"] if p["numero"] == 16)
        centro = next(cara for cara in pieza["caras"] if cara["codigo"] == "O")
        self.assertTrue(centro["hecho"] and centro["a_tratar"])

    def test_rechaza_cambios_incoherentes_sin_guardar_nada(self):
        [caries, corona, ausente] = self.crear_finalizada(
            registro(36, "caries", "a_tratar", "O"),
            registro(11, "corona", "existente"),
            registro(46, "ausente", "existente"),
        )
        casos = {
            "caries repetida": [registro(36, "caries", "a_tratar", "MO")],
            "corona repetida": [registro(11, "corona", "existente")],
            "caries en pieza ausente": [registro(46, "caries", "a_tratar", "O")],
            "extraer una ausente": [registro(46, "extraccion", "a_tratar")],
            "ausente dos veces": [registro(46, "ausente", "existente")],
            "ausente y con caries": [
                registro(37, "ausente", "existente"),
                registro(37, "caries", "a_tratar", "O"),
            ],
            "duplicado en el mismo envio": [
                registro(37, "caries", "a_tratar", "O"),
                registro(37, "caries", "a_tratar", "OD"),
            ],
            "otra pieza": [registro(37, "obturacion", "realizado", "O", anterior=caries.pk)],
            "resultado que no corresponde": [
                registro(36, "implante", "realizado", anterior=caries.pk)
            ],
            "resolver algo existente": [registro(11, "corona", "realizado", anterior=corona.pk)],
            "anterior en un registro nuevo": [
                registro(36, "obturacion", "a_tratar", "O", anterior=caries.pk)
            ],
            "quitar sin decir que": [registro(36, "caries", "retirado", "O")],
            "quitar sin motivo": [registro(46, "ausente", "retirado", anterior=ausente.pk)],
            "dos cierres del mismo": [
                registro(36, "obturacion", "realizado", "O", anterior=caries.pk),
                registro(36, "caries", "retirado", "O", anterior=caries.pk, observacion="Error"),
            ],
            "anterior inexistente": [registro(36, "corona", "realizado", anterior=999999)],
        }
        antes = HistoriaClinica.objects.count()
        for nombre, datos in casos.items():
            with self.subTest(nombre), self.assertRaises(RegistroDentalError):
                self.crear_borrador(*datos)
        self.assertEqual(HistoriaClinica.objects.count(), antes)

    def test_no_se_puede_cerrar_un_registro_de_otro_paciente(self):
        otro = self.crear_paciente("55111333")
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "O"), paciente=otro)
        with self.assertRaises(RegistroDentalError):
            self.crear_borrador(registro(36, "obturacion", "realizado", "O", anterior=caries.pk))

    def test_no_se_puede_cerrar_un_registro_de_un_borrador(self):
        borrador = self.crear_borrador(registro(36, "caries", "a_tratar", "O"))
        caries = borrador.registros_dentales.get()
        with self.assertRaises(RegistroDentalError):
            self.crear_borrador(registro(36, "obturacion", "realizado", "O", anterior=caries.pk))

    def test_quitar_copia_lo_guardado_y_no_lo_que_manda_el_navegador(self):
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "MO"))
        [quitado] = self.crear_finalizada(
            registro(36, "corona", "retirado", anterior=caries.pk, observacion="Era una mancha")
        )
        self.assertEqual((quitado.tipo, quitado.caras), ("caries", "MO"))
        self.assertEqual(self.vigentes(), {})

    def test_extraccion_e_implante_en_la_misma_atencion(self):
        self.crear_finalizada(registro(24, "corona", "existente"))
        self.crear_finalizada(
            registro(24, "implante", "realizado"), registro(24, "extraccion", "realizado")
        )
        self.assertEqual(self.vigentes()[24], ["24 · Extracción", "24 · Implante"])

    def test_rehacer_una_obturacion_es_valido(self):
        self.crear_finalizada(registro(36, "obturacion", "realizado", "O"))
        self.crear_finalizada(registro(36, "obturacion", "realizado", "O"))
        self.assertEqual(len(self.vigentes()[36]), 2)

    def test_editar_el_borrador_conserva_agrega_y_saca_con_su_version(self):
        historia = self.crear_borrador(
            registro(36, "caries", "a_tratar", "O"), registro(11, "corona", "existente")
        )
        corona = historia.registros_dentales.get(tipo="corona")
        historia, version, hubo_cambios = self.actualizar(
            historia,
            [registro(11, "corona", "existente"), registro(37, "caries", "a_tratar", "M")],
        )
        self.assertTrue(hubo_cambios)
        self.assertEqual(
            [str(r) for r in historia.registros_dentales.all()], ["11 · Corona", "37 · Caries M"]
        )
        self.assertTrue(historia.registros_dentales.filter(pk=corona.pk).exists())
        self.assertEqual([r["pieza"] for r in version.snapshot["registros_dentales"]], [11, 37])
        primera = historia.versiones.get(numero_version=1)
        self.assertEqual([r["pieza"] for r in primera.snapshot["registros_dentales"]], [36, 11])
        self.assertTrue(verificar_integridad_historia(historia)["valida"])

    def test_guardar_lo_mismo_no_crea_una_version_vacia(self):
        historia = self.crear_borrador(registro(36, "caries", "a_tratar", "O"))
        _, version, hubo_cambios = self.actualizar(
            historia, [registro(36, "caries", "a_tratar", "O")]
        )
        self.assertIsNone(version)
        self.assertFalse(hubo_cambios)

    def test_sin_datos_del_odontograma_no_se_borra_nada(self):
        historia = self.crear_borrador(registro(36, "caries", "a_tratar", "O"))
        self.actualizar(historia, None)
        self.assertEqual(historia.registros_dentales.count(), 1)
        with override_settings(ODONTOGRAMA_FEATURE_ENABLED=False):
            self.actualizar(historia, [])
        self.assertEqual(historia.registros_dentales.count(), 1)
        self.actualizar(historia, [])
        self.assertEqual(historia.registros_dentales.count(), 0)

    def test_finalizar_vuelve_a_comprobar_si_otro_asiento_ya_resolvio_lo_mismo(self):
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "O"))
        cierre = registro(36, "obturacion", "realizado", "O", anterior=caries.pk)
        primero, segundo = self.crear_borrador(cierre), self.crear_borrador(cierre)
        self.finalizar(primero)
        with self.assertRaises(RegistroDentalError):
            self.finalizar(segundo)
        segundo.refresh_from_db()
        self.assertTrue(segundo.borrador)

    def test_finalizado_no_se_modifica_ni_se_borra(self):
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "O"))
        caries.caras = "M"
        with self.assertRaises(ValidationError):
            caries.save()
        with self.assertRaises(ValidationError):
            RegistroDental.objects.update(caras="M")
        with self.assertRaises(ProtectedError):
            caries.delete()
        with self.assertRaises(ProtectedError):
            RegistroDental.objects.filter(pk=caries.pk).delete()
        with self.assertRaises(ValidationError):
            RegistroDental.objects.create(
                historia=caries.historia, pieza=11, tipo="corona", situacion="existente"
            )

    def test_el_sello_detecta_un_registro_alterado(self):
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "O"))
        self.assertTrue(verificar_integridad_historia(caries.historia)["valida"])
        if connection.vendor == "postgresql":
            self.skipTest("En PostgreSQL el trigger impide la alteración.")
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE odontogramas_registrodental SET caras = 'M' WHERE id = %s", [caries.pk]
            )
        resultado = verificar_integridad_historia(caries.historia)
        self.assertIn("SNAPSHOT_ACTUAL_NO_COINCIDE", resultado["tipos_error"])

    def test_el_snapshot_sin_odontograma_no_cambia_de_formato(self):
        """Los asientos sellados antes de este módulo tienen que seguir verificando."""
        historia = self.crear_borrador()
        odontograma = Odontograma.objects.create(paciente=self.paciente)
        EstadoDental.objects.create(
            odontograma=odontograma,
            historia_clinica=historia,
            diente=16,
            cara="mesial",
            estado_clinico="caries",
        )
        snapshot = construir_snapshot_historia(historia)
        self.assertEqual(snapshot["schema_version"], 1)
        self.assertNotIn("registros_dentales", snapshot)
        self.assertEqual(
            set(snapshot["referencias_odontograma"][0]),
            {"id", "diente", "cara", "estado_clinico", "realizado", "creado_en"},
        )
        con_registros = self.crear_borrador(registro(36, "caries", "a_tratar", "O"))
        self.assertEqual(construir_snapshot_historia(con_registros)["schema_version"], 2)

    def test_dientes_temporales_abiertos_segun_edad_o_registros(self):
        hoy = timezone.localdate()
        self.assertFalse(mostrar_temporales(self.paciente, {}))
        self.paciente.fecha_nacimiento = hoy - timedelta(days=8 * 365)
        self.assertTrue(mostrar_temporales(self.paciente, {}))
        self.paciente.fecha_nacimiento = hoy - timedelta(days=30 * 365)
        self.assertFalse(mostrar_temporales(self.paciente, {}))
        self.assertTrue(mostrar_temporales(self.paciente, {75: []}))


@override_settings(**AJUSTES)
class OdontogramaVistasTests(BaseOdontograma, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("odontogramas:detalle_paciente", args=[self.paciente.pk])
        self.url_crear = reverse("historias:crear", args=[self.paciente.pk])

    def _datos(self, *registros, **extra):
        return {
            "fecha_hora_atencion": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
            "motivo_consulta": "Control",
            "registros_dentales": json.dumps(registros),
            **extra,
        }

    def test_ver_no_crea_datos_y_queda_auditado(self):
        self.client.force_login(self.usuario)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertFalse(Odontograma.objects.exists())
        self.assertFalse(HistoriaClinica.objects.exists())
        self.assertTrue(AccesoClinicoAuditoria.objects.filter(accion="ver_odontograma").exists())

    def test_pagina_muestra_pendientes_historial_y_origen(self):
        [caries, _] = self.crear_finalizada(
            registro(16, "caries", "a_tratar", "LM"), registro(11, "corona", "existente")
        )
        self.client.force_login(self.usuario)
        response = self.client.get(self.url)
        self.assertEqual([r.pk for r in response.context["pendientes"]], [caries.pk])
        self.assertContains(response, "16 · Caries MP")
        self.assertContains(response, 'href="#pieza-16"')
        self.assertContains(response, 'id="pieza-16"')
        self.assertContains(response, 'aria-label="Pieza 16: Caries MP, a tratar"')
        self.assertContains(response, reverse("historias:detalle", args=[caries.historia_id]))

    def test_cantidad_de_consultas_no_crece_con_los_registros(self):
        self.client.force_login(self.usuario)
        self.crear_finalizada(registro(36, "caries", "a_tratar", "O"))
        self.client.get(self.url)
        with CaptureQueriesContext(connection) as captura:
            self.client.get(self.url)
        self.crear_finalizada(
            *[registro(pieza, "caries", "a_tratar", "O") for pieza in (11, 12, 13, 14, 15, 16)]
        )
        with self.assertNumQueries(len(captura)):
            self.client.get(self.url)

    def test_registros_de_la_version_anterior_se_muestran_aparte(self):
        odontograma = Odontograma.objects.create(paciente=self.paciente)
        EstadoDental.objects.create(
            odontograma=odontograma, diente=46, cara="distal", estado_clinico="obturacion"
        )
        self.client.force_login(self.usuario)
        response = self.client.get(self.url)
        self.assertContains(response, "Registros del odontograma anterior")
        self.assertContains(response, "46 · Obturación")
        self.assertContains(response, 'aria-label="Pieza 46: sin registros"')

    def test_quien_no_corresponde_no_ve_el_odontograma(self):
        self.crear_finalizada(registro(36, "caries", "a_tratar", "O"))
        no_asociado, _ = self.crear_odontologo("dr.no.asociado", "ODO-2")
        inactivo, odontologo_inactivo = self.crear_odontologo("dr.inactivo", "ODO-3")
        PacienteOdontologo.objects.create(
            paciente=self.paciente, odontologo=odontologo_inactivo, activo=False, motivo="Baja"
        )
        casos = [(no_asociado, 404), (inactivo, 404)]
        for rol in (ROL_RECEPCIONISTA, ROL_ADMINISTRADOR):
            usuario = get_user_model().objects.create_user(username=f"sin.clinica.{rol}")
            usuario.groups.add(Group.objects.get_or_create(name=rol)[0])
            casos.append((usuario, 403))
        superusuario = get_user_model().objects.create_superuser(username="root.odonto")
        casos.append((superusuario, 404))
        for usuario, estado in casos:
            with self.subTest(usuario=usuario.username):
                self.client.force_login(usuario)
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, estado)
                self.assertNotContains(response, "Caries", status_code=estado)

    def test_requiere_ingresar(self):
        self.assertRedirects(self.client.get(self.url), f"{reverse('login')}?next={self.url}")

    @override_settings(ODONTOGRAMA_FEATURE_ENABLED=False)
    def test_apagado_no_existe_y_el_formulario_no_lo_incluye(self):
        self.client.force_login(self.usuario)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertNotContains(self.client.get(self.url_crear), "data-odontograma")
        self.client.post(self.url_crear, self._datos(registro(36, "caries", "a_tratar", "O")))
        self.assertEqual(HistoriaClinica.objects.count(), 1)
        self.assertFalse(RegistroDental.objects.exists())

    def test_crear_editar_y_finalizar_desde_las_pantallas(self):
        self.client.force_login(self.usuario)
        self.assertContains(self.client.get(self.url_crear), "data-odontograma")
        response = self.client.post(
            self.url_crear, self._datos(registro(36, "caries", "a_tratar", "O"))
        )
        historia = HistoriaClinica.objects.get()
        detalle = reverse("historias:detalle", args=[historia.pk])
        self.assertRedirects(response, detalle)
        self.assertContains(self.client.get(detalle), "36 · Caries O")
        self.assertTrue(AccesoClinicoAuditoria.objects.filter(accion="editar_odontograma").exists())

        editar = reverse("historias:editar", args=[historia.pk])
        inicial = json.loads(self.client.get(editar).context["form"]["registros_dentales"].value())
        self.assertEqual(inicial, [registro(36, "caries", "a_tratar", "O")])
        self.client.post(
            editar,
            self._datos(
                registro(36, "caries", "a_tratar", "MO"),
                motivo_cambio="Se agregó la cara mesial",
            ),
        )
        self.assertEqual(historia.registros_dentales.get().caras, "MO")
        primera = historia.versiones.get(numero_version=1)
        self.assertContains(
            self.client.get(reverse("historias:detalle_version", args=[primera.pk])),
            "36 · Caries O",
        )
        self.client.post(reverse("historias:finalizar", args=[historia.pk]), {"confirmar": "on"})
        self.assertEqual(self.vigentes(), {36: ["36 · Caries MO"]})

    def test_un_error_del_formulario_conserva_lo_marcado(self):
        self.client.force_login(self.usuario)
        marcas = [registro(36, "caries", "a_tratar", "O")]
        response = self.client.post(self.url_crear, self._datos(*marcas, motivo_consulta=""))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.context["form"]["registros_dentales"].value()), marcas)

    def test_un_error_del_odontograma_se_muestra_sin_guardar(self):
        self.client.force_login(self.usuario)
        for valor, mensaje in (
            ("{roto", "No se pudieron leer los cambios"),
            (json.dumps([registro(19, "caries", "a_tratar", "O")]), "pieza dental que no existe"),
            (
                json.dumps([registro(36, "obturacion", "realizado", "O", anterior=12345)]),
                "ya no está vigente",
            ),
        ):
            with self.subTest(mensaje):
                response = self.client.post(
                    self.url_crear, {**self._datos(), "registros_dentales": valor}
                )
                self.assertContains(response, mensaje)
        self.assertFalse(HistoriaClinica.objects.exists())

    def test_finalizar_con_un_conflicto_avisa_y_deja_el_borrador(self):
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "O"))
        cierre = registro(36, "obturacion", "realizado", "O", anterior=caries.pk)
        primero, segundo = self.crear_borrador(cierre), self.crear_borrador(cierre)
        self.finalizar(primero)
        self.client.force_login(self.usuario)
        response = self.client.post(
            reverse("historias:finalizar", args=[segundo.pk]), {"confirmar": "on"}, follow=True
        )
        self.assertContains(response, "No se finalizó la entrada")
        segundo.refresh_from_db()
        self.assertTrue(segundo.borrador)

    def test_ofrece_seguir_el_borrador_propio(self):
        self.client.force_login(self.usuario)
        self.assertContains(self.client.get(self.url), "Registrar cambios")
        historia = self.crear_borrador()
        response = self.client.get(self.url)
        self.assertContains(response, "Continuar borrador")
        self.assertContains(response, reverse("historias:editar", args=[historia.pk]))

    def test_no_ofrece_el_borrador_de_otro_profesional(self):
        otro_usuario, otro = self.crear_odontologo("dr.colega", "ODO-4")
        PacienteOdontologo.objects.create(
            paciente=self.paciente, odontologo=otro, motivo="Derivación"
        )
        self.crear_borrador(usuario=otro_usuario, odontologo=otro)
        self.client.force_login(self.usuario)
        self.assertNotContains(self.client.get(self.url), "Continuar borrador")

    def test_la_nota_se_muestra_escapada(self):
        self.crear_finalizada(
            registro(36, "corona", "existente", observacion="<script>alert(1)</script>")
        )
        self.client.force_login(self.usuario)
        response = self.client.get(self.url)
        self.assertNotContains(response, "<script>alert(1)")
        self.assertNotContains(self.client.get(self.url_crear), "<script>alert(1)")

    def test_la_exportacion_incluye_el_odontograma(self):
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "MO"))
        self.client.force_login(self.usuario)
        response = self.client.post(
            reverse("historias:exportar", args=[caries.historia_id]),
            {"motivo": "solicitud_paciente"},
        )
        with ZipFile(BytesIO(b"".join(response.streaming_content))) as archivo:
            html = archivo.read("historia_clinica.html").decode()
        self.assertIn("Pieza 36: Caries (mesial, oclusal) · A tratar", html)


@unittest.skipUnless(
    connection.vendor == "postgresql",
    "Los triggers y la concurrencia se prueban únicamente con PostgreSQL.",
)
@override_settings(**AJUSTES)
class OdontogramaPostgreSQLTests(BaseOdontograma, TransactionTestCase):
    def _sql(self, sentencia, parametros):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sentencia, parametros)

    def _insertar(self, historia_id):
        self._sql(
            "INSERT INTO odontogramas_registrodental "
            "(historia_id, pieza, tipo, situacion, caras, observacion, creado_en) "
            "VALUES (%s, 11, 'corona', 'existente', '', '', now())",
            [historia_id],
        )

    def test_trigger_protege_lo_finalizado(self):
        borrador = self.crear_borrador(registro(36, "caries", "a_tratar", "O"))
        caries = borrador.registros_dentales.get()
        cambiar = "UPDATE odontogramas_registrodental SET caras = 'M' WHERE id = %s"
        borrar = "DELETE FROM odontogramas_registrodental WHERE id = %s"

        with self.assertRaises(DatabaseError):
            self._sql(cambiar, [caries.pk])
        self.finalizar(borrador)
        for sentencia in (cambiar, borrar):
            with self.subTest(sentencia), self.assertRaises(DatabaseError):
                self._sql(sentencia, [caries.pk])
        with self.assertRaises(DatabaseError):
            self._insertar(borrador.pk)
        self.assertTrue(verificar_integridad_historia(borrador)["valida"])

    def test_restricciones_de_la_tabla(self):
        historia = self.crear_borrador()
        for datos in (
            {"pieza": 19, "tipo": "corona", "situacion": "existente"},
            {"pieza": 11, "tipo": "corona", "situacion": "retirado", "observacion": "Error"},
        ):
            with self.subTest(datos), self.assertRaises(DatabaseError), transaction.atomic():
                RegistroDental.objects.create(historia=historia, **datos)

    def test_funcion_del_trigger_tiene_search_path_fijo(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT proconfig FROM pg_proc "
                "WHERE proname = 'odontogramas_proteger_registro_dental'"
            )
            self.assertEqual(cursor.fetchone()[0], ["search_path=pg_catalog, pg_temp"])

    def test_un_registro_directo_espera_a_la_finalizacion_y_falla(self):
        historia = self.crear_borrador()
        finalizada_sin_confirmar, intento_iniciado = Event(), Event()

        def finalizar():
            try:
                with transaction.atomic():
                    self.finalizar(historia)
                    finalizada_sin_confirmar.set()
                    intento_iniciado.wait(5)
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_sleep(0.3)")
            finally:
                close_old_connections()
                connection.close()

        def insertar():
            try:
                finalizada_sin_confirmar.wait(5)
                intento_iniciado.set()
                self._insertar(historia.pk)
                return "insertado"
            except DatabaseError:
                return "rechazado"
            finally:
                close_old_connections()
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as ejecutor:
            primero, segundo = ejecutor.submit(finalizar), ejecutor.submit(insertar)
            primero.result(timeout=15)
            self.assertEqual(segundo.result(timeout=15), "rechazado")
        self.assertFalse(RegistroDental.objects.exists())

    def test_dos_finalizaciones_simultaneas_no_resuelven_dos_veces_lo_mismo(self):
        [caries] = self.crear_finalizada(registro(36, "caries", "a_tratar", "O"))
        cierre = registro(36, "obturacion", "realizado", "O", anterior=caries.pk)
        borradores = [self.crear_borrador(cierre), self.crear_borrador(cierre)]

        def finalizar(historia):
            try:
                self.finalizar(historia)
                return "finalizada"
            except RegistroDentalError:
                return "conflicto"
            finally:
                close_old_connections()
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as ejecutor:
            resultados = sorted(ejecutor.map(finalizar, borradores))
        self.assertEqual(resultados, ["conflicto", "finalizada"])
