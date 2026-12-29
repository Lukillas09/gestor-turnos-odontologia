from datetime import date, time, timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from historias.models import HistoriaClinica
from turnos.models import DisponibilidadOdontologo, Odontologo, Turno
from usuarios.roles import ROL_ADMINISTRADOR, ROL_ODONTOLOGO, ROL_RECEPCIONISTA

from .models import Paciente, PacienteOdontologo, RetornoPaciente, TratamientoRetorno
from .retornos import selectors, services
from .retornos.whatsapp import normalizar_celular
from .tests import TEST_STORAGES

Estado = RetornoPaciente.Estado


class NormalizarCelularTests(SimpleTestCase):
    def test_formatos_argentinos_validos(self):
        casos = {
            "2604123456": "5492604123456",
            "260 412-3456": "5492604123456",
            "0260 412 3456": "5492604123456",
            "(0260) 15 412-3456": "5492604123456",
            "260154123456": "5492604123456",
            "+54 9 260 412 3456": "5492604123456",
            "+54 260 412 3456": "5492604123456",
            "+54 0260 15 412 3456": "5492604123456",
            "5492604123456": "5492604123456",
            "00542604123456": "5492604123456",
            "11 1234-5678": "5491112345678",
            "011 15 1234 5678": "5491112345678",
            "2625 15 412345": "5492625412345",
            "+56 9 1234 5678": "56912345678",
        }
        for telefono, esperado in casos.items():
            with self.subTest(telefono=telefono):
                self.assertEqual(normalizar_celular(telefono), esperado)

    def test_ante_la_duda_no_devuelve_numero(self):
        for telefono in (
            "",
            None,
            "4123456",
            "15 4123456",
            "1541234567",
            "260 412345",
            "2604123456 / 2604999999",
            "2604123456 (mamá)",
            "2604123456 int 12",
            "+54 9 412 3456",
            "+549 260 412 3456 78",
            "9999999999",
            "+0 260 412 3456",
            "260+4123456",
        ):
            with self.subTest(telefono=telefono):
                self.assertEqual(normalizar_celular(telefono), "")


class SumarMesesTests(SimpleTestCase):
    def test_respeta_fin_de_mes_y_cambio_de_anio(self):
        self.assertEqual(services.sumar_meses(date(2026, 8, 31), 6), date(2027, 2, 28))
        self.assertEqual(services.sumar_meses(date(2027, 8, 31), 6), date(2028, 2, 29))
        self.assertEqual(services.sumar_meses(date(2026, 12, 15), 12), date(2027, 12, 15))
        self.assertEqual(services.sumar_meses(date(2026, 11, 30), 1), date(2026, 12, 30))


@override_settings(STORAGES=TEST_STORAGES)
class RetornosTestCase(TestCase):
    def setUp(self):
        self.hoy = timezone.localdate()
        self.usuario, self.odontologo = self.crear_odontologo("vale", "Valentina")
        self.paciente = self.crear_paciente("Ana", "Pérez", "30111222")
        self.botox = TratamientoRetorno.objects.create(
            odontologo=self.odontologo, nombre="Botox", meses=4
        )
        self.client.force_login(self.usuario)

    def crear_odontologo(self, username, nombre):
        usuario = get_user_model().objects.create_user(username=username, first_name=nombre)
        usuario.groups.add(Group.objects.get_or_create(name=ROL_ODONTOLOGO)[0])
        odontologo = Odontologo.objects.create(usuario=usuario, matricula=f"MN-{username}")
        for dia in range(7):
            DisponibilidadOdontologo.objects.create(
                odontologo=odontologo,
                dia_semana=dia,
                hora_inicio=time(0, 0),
                hora_fin=time(23, 0),
            )
        return usuario, odontologo

    def crear_paciente(self, nombre, apellido, documento, odontologo=None, telefono="2604123456"):
        paciente = Paciente.objects.create(
            nombre=nombre, apellido=apellido, documento=documento, telefono=telefono
        )
        PacienteOdontologo.objects.create(
            paciente=paciente, odontologo=odontologo or self.odontologo
        )
        return paciente

    def crear_turno(self, dias, estado=Turno.Estado.CONFIRMADO, hora=time(10, 0), **datos):
        return Turno.objects.create(
            paciente=datos.pop("paciente", self.paciente),
            odontologo=datos.pop("odontologo", self.odontologo),
            fecha=self.hoy + timedelta(days=dias),
            hora_inicio=hora,
            estado=estado,
            **datos,
        )

    def crear_retorno(self, vence_en=0, **datos):
        """Retorno que vence dentro de `vence_en` días, tal como lo deja el servicio."""
        return services.registrar_retorno(
            paciente=datos.pop("paciente", self.paciente),
            usuario=datos.pop("usuario", self.usuario),
            tratamiento=datos.pop("tratamiento", self.botox),
            fecha_tratamiento=self.hoy - timedelta(days=120),
            fecha_retorno=self.hoy + timedelta(days=vence_en),
            **datos,
        )

    def por_citar(self):
        return list(selectors.retornos_por_citar(self.odontologo))

    def accion(self, nombre, pk, **datos):
        return self.client.post(reverse(f"retornos:{nombre}", args=[pk]), datos)


class ListaDeRetornosTests(RetornosTestCase):
    def test_aparece_quince_dias_antes(self):
        dentro = self.crear_retorno(vence_en=15)
        otro = self.crear_paciente("Leo", "Ruiz", "30111223")
        fuera = self.crear_retorno(vence_en=16, paciente=otro)

        self.assertEqual(self.por_citar(), [dentro])
        self.assertEqual(list(selectors.retornos_programados(self.odontologo)), [fuera])

    def test_sale_con_turno_futuro_y_vuelve_si_se_cancela(self):
        retorno = self.crear_retorno()
        turno = self.crear_turno(3, estado=Turno.Estado.PENDIENTE)
        self.assertEqual(self.por_citar(), [])
        self.assertEqual(list(selectors.retornos_programados(self.odontologo)), [retorno])

        turno.estado = Turno.Estado.CANCELADO
        turno.save()

        self.assertEqual(self.por_citar(), [retorno])

    def test_advierte_si_ya_tuvo_turno_despues_del_tratamiento(self):
        self.crear_retorno()
        turno = self.crear_turno(-1)
        url = reverse("retornos:lista")
        response = self.client.get(url)
        self.assertContains(response, f"Tuvo turno el {turno.fecha:%d/%m/%Y}")
        registrar = reverse("retornos:crear", args=[self.paciente.pk], query={"turno": turno.pk})
        self.assertContains(response, f'href="{registrar}"')
        formulario = self.client.get(registrar).context["form"]
        self.assertEqual(formulario.initial["fecha_tratamiento"], turno.fecha)

        self.accion("turno_sin_retorno", turno.pk, estado="ausente")
        self.assertNotContains(self.client.get(url), "Tuvo turno el")

    def test_un_turno_con_otro_odontologo_no_lo_oculta(self):
        retorno = self.crear_retorno()
        _, otro = self.crear_odontologo("otro", "Bruno")
        self.crear_turno(3, odontologo=otro)

        self.assertEqual(self.por_citar(), [retorno])

    def test_no_aparecen_archivados_sin_asociacion_ni_quienes_no_quieren_avisos(self):
        self.crear_retorno()
        for cambios in (
            lambda: Paciente.objects.filter(pk=self.paciente.pk).update(
                activo=False, archivado_en=timezone.now(), motivo_archivado="Se mudó"
            ),
            lambda: PacienteOdontologo.objects.update(activo=False),
            lambda: Paciente.objects.update(acepta_avisos_retorno=False),
        ):
            with self.subTest():
                self.assertEqual(len(self.por_citar()), 1)
                cambios()
                self.assertEqual(self.por_citar(), [])
                Paciente.objects.update(
                    activo=True, archivado_en=None, motivo_archivado="", acepta_avisos_retorno=True
                )
                PacienteOdontologo.objects.update(activo=True)

    def test_la_cantidad_de_consultas_no_depende_de_los_pacientes(self):
        self.crear_retorno()
        url = reverse("retornos:lista")
        self.client.get(url)
        with CaptureQueriesContext(connection) as con_uno:
            self.client.get(url)
        for numero in range(5):
            self.crear_retorno(paciente=self.crear_paciente("Eva", "Sosa", f"3022200{numero}"))
        with CaptureQueriesContext(connection) as con_seis:
            self.client.get(url)

        self.assertEqual(len(con_seis), len(con_uno))

    def test_todas_las_listas_y_el_inicio_responden(self):
        self.crear_retorno()
        self.crear_turno(-1)
        for vista in ("por_citar", "sin_definir", "programados", "sin_respuesta", "inventada"):
            with self.subTest(vista=vista):
                response = self.client.get(reverse("retornos:lista"), {"vista": vista})
                self.assertEqual(response.status_code, 200)

        inicio = self.client.get(reverse("inicio"))
        self.assertContains(inicio, "1 paciente para volver a citar")
        self.assertContains(inicio, "1 turno sin definir")


class RegistrarRetornoTests(RetornosTestCase):
    def url(self, **parametros):
        return reverse("retornos:crear", args=[self.paciente.pk], query=parametros)

    def test_calcula_la_fecha_y_resuelve_el_turno(self):
        turno = self.crear_turno(-2)
        response = self.client.post(
            self.url(turno=turno.pk),
            {"tratamiento": self.botox.pk, "fecha_tratamiento": turno.fecha.isoformat()},
        )

        self.assertRedirects(response, f"{reverse('retornos:lista')}?vista=sin_definir")
        retorno = RetornoPaciente.objects.get()
        self.assertEqual(retorno.turno, turno)
        self.assertEqual(retorno.fecha_retorno, services.sumar_meses(turno.fecha, 4))
        self.assertEqual(retorno.mostrar_desde, retorno.fecha_retorno - timedelta(days=15))
        self.assertFalse(selectors.turnos_sin_definir(self.odontologo).exists())

    def test_desde_la_ficha_tambien_resuelve_el_turno_de_ese_dia(self):
        turno = self.crear_turno(-2)
        services.registrar_retorno(
            paciente=self.paciente,
            usuario=self.usuario,
            tratamiento=self.botox,
            fecha_tratamiento=turno.fecha,
        )
        self.assertFalse(selectors.turnos_sin_definir(self.odontologo).exists())

    def test_uno_nuevo_reemplaza_al_anterior_y_uno_viejo_no(self):
        anterior = self.crear_retorno()
        self.client.post(
            self.url(),
            {"tratamiento": self.botox.pk, "fecha_tratamiento": self.hoy.isoformat()},
        )
        anterior.refresh_from_db()
        self.assertEqual(anterior.estado, Estado.REEMPLAZADO)
        self.assertEqual(self.por_citar(), [])

        response = self.client.post(
            self.url(),
            {
                "tratamiento": self.botox.pk,
                "fecha_tratamiento": (self.hoy - timedelta(days=30)).isoformat(),
            },
        )
        self.assertContains(response, "Ya hay un registro más nuevo de Botox")
        self.assertEqual(RetornoPaciente.objects.filter(estado=Estado.ACTIVO).count(), 1)

    def test_rechaza_fechas_invalidas(self):
        for tratamiento, retorno in (
            (self.hoy + timedelta(days=1), ""),
            (self.hoy, self.hoy.isoformat()),
            (date(202, 6, 1), ""),
            (self.hoy, "9999-01-01"),
        ):
            with self.subTest(tratamiento=tratamiento, retorno=retorno):
                response = self.client.post(
                    self.url(),
                    {
                        "tratamiento": self.botox.pk,
                        "fecha_tratamiento": tratamiento.isoformat(),
                        "fecha_retorno": retorno,
                    },
                )
                self.assertEqual(response.status_code, 200)
        self.assertFalse(RetornoPaciente.objects.exists())

    def test_no_acepta_tratamiento_de_otro_odontologo(self):
        _, otro = self.crear_odontologo("otro", "Bruno")
        ajeno = TratamientoRetorno.objects.create(odontologo=otro, nombre="Láser", meses=2)
        self.client.post(
            self.url(), {"tratamiento": ajeno.pk, "fecha_tratamiento": self.hoy.isoformat()}
        )
        self.assertFalse(RetornoPaciente.objects.exists())

    def test_desde_la_historia_propone_el_proximo_control(self):
        control = self.hoy + timedelta(days=50)
        historia = HistoriaClinica.objects.create(
            paciente=self.paciente,
            odontologo=self.odontologo,
            motivo_consulta="Control",
            proximo_control=control,
        )
        response = self.client.get(self.url(historia=historia.pk))
        self.assertEqual(response.context["form"].initial["fecha_retorno"], control)
        self.assertContains(response, "Es el próximo control que cargaste en la historia")

    def test_sin_tratamientos_lleva_a_cargarlos_y_ofrece_sugeridos(self):
        self.botox.delete()
        self.assertRedirects(self.client.get(self.url()), reverse("retornos:tratamientos"))

        self.client.post(reverse("retornos:tratamientos_sugeridos"))
        self.client.post(reverse("retornos:tratamientos_sugeridos"))
        self.assertEqual(self.odontologo.tratamientos_retorno.count(), 5)


class TurnosSinDefinirTests(RetornosTestCase):
    def test_solo_confirmados_pasados_y_recientes(self):
        esperado = self.crear_turno(-1)
        self.crear_turno(-1, hora=time(12, 0), estado=Turno.Estado.PENDIENTE)
        self.crear_turno(-1, hora=time(14, 0), estado=Turno.Estado.CANCELADO)
        self.crear_turno(-31)
        self.crear_turno(1)

        self.assertEqual(list(selectors.turnos_sin_definir(self.odontologo)), [esperado])

    def test_no_vino_y_no_hace_falta_lo_resuelven_una_sola_vez(self):
        for estado in ("ausente", "sin_retorno"):
            with self.subTest(estado=estado):
                turno = self.crear_turno(-1 if estado == "ausente" else -2)
                self.accion("turno_sin_retorno", turno.pk, estado=estado)
                self.accion("turno_sin_retorno", turno.pk, estado=estado)
                self.assertEqual(RetornoPaciente.objects.filter(turno=turno).count(), 1)
        self.assertFalse(selectors.turnos_sin_definir(self.odontologo).exists())

    def test_rechaza_un_estado_que_no_corresponde(self):
        turno = self.crear_turno(-1)
        self.accion("turno_sin_retorno", turno.pk, estado="activo")
        self.assertFalse(RetornoPaciente.objects.exists())


class WhatsAppTests(RetornosTestCase):
    def test_abre_el_chat_con_el_mensaje_y_lo_anota(self):
        retorno = self.crear_retorno(vence_en=5)
        response = self.accion("whatsapp", retorno.pk)

        self.assertEqual(response.status_code, 302)
        destino = urlsplit(response.url)
        self.assertEqual((destino.netloc, destino.path), ("wa.me", "/5492604123456"))
        mensaje = parse_qs(destino.query)["text"][0]
        self.assertIn("Hola Ana, soy Valentina, de ", mensaje)
        self.assertIn(f"por botox fue el {retorno.fecha_tratamiento:%d/%m/%Y}", mensaje)
        self.assertIn(
            f"te convendría volver alrededor del {retorno.fecha_retorno:%d/%m/%Y}", mensaje
        )
        self.assertIn(reverse("turnos:solicitud_publica"), mensaje)

        retorno.refresh_from_db()
        self.assertEqual(retorno.avisos, 1)
        self.assertEqual(retorno.mostrar_desde, self.hoy + timedelta(days=15))
        self.assertEqual(self.por_citar(), [])
        self.assertContains(self.client.get(reverse("retornos:lista")), "No lo envié")

    def test_abrirlo_dos_veces_el_mismo_dia_cuenta_uno_y_se_puede_deshacer(self):
        retorno = self.crear_retorno()
        self.accion("whatsapp", retorno.pk)
        self.accion("whatsapp", retorno.pk)
        retorno.refresh_from_db()
        self.assertEqual(retorno.avisos, 1)

        self.accion("deshacer", retorno.pk)
        self.accion("deshacer", retorno.pk)
        retorno.refresh_from_db()
        self.assertEqual(retorno.avisos, 0)
        self.assertEqual(self.por_citar(), [retorno])

    def test_escribir_antes_de_tiempo_no_adelanta_el_aviso(self):
        retorno = self.crear_retorno(vence_en=100)
        previsto = retorno.mostrar_desde
        for accion in ("whatsapp", "deshacer"):
            with self.subTest(accion=accion):
                self.accion(accion, retorno.pk)
                retorno.refresh_from_db()
                self.assertEqual(retorno.mostrar_desde, previsto)

    def test_despues_de_dos_avisos_pasa_a_sin_respuesta_y_posponer_lo_devuelve(self):
        retorno = self.crear_retorno()
        RetornoPaciente.objects.update(avisos=2, mostrar_desde=self.hoy)
        self.assertEqual(self.por_citar(), [])
        self.assertEqual(list(selectors.retornos_sin_respuesta(self.odontologo)), [retorno])

        self.accion("posponer", retorno.pk, hasta=self.hoy.isoformat())
        retorno.refresh_from_db()
        self.assertEqual(retorno.avisos, 2)

        hasta = self.hoy + timedelta(days=7)
        self.accion("posponer", retorno.pk, hasta=hasta.isoformat())
        retorno.refresh_from_db()
        self.assertEqual((retorno.avisos, retorno.mostrar_desde), (0, hasta))

    def test_telefono_dudoso_no_abre_whatsapp(self):
        Paciente.objects.filter(pk=self.paciente.pk).update(telefono="15 4123456")
        retorno = self.crear_retorno()
        self.assertContains(self.client.get(reverse("retornos:lista")), "Revisar teléfono")

        response = self.accion("whatsapp", retorno.pk, vista="por_citar")
        self.assertRedirects(response, f"{reverse('retornos:lista')}?vista=por_citar")
        retorno.refresh_from_db()
        self.assertEqual(retorno.avisos, 0)

    def test_si_ya_saco_turno_no_abre_whatsapp(self):
        retorno = self.crear_retorno()
        self.crear_turno(2)
        response = self.accion("whatsapp", retorno.pk)
        self.assertRedirects(response, reverse("retornos:lista"))

    def test_descartar_y_no_quiere_recordatorios(self):
        retorno = self.crear_retorno()
        self.accion("descartar", retorno.pk)
        retorno.refresh_from_db()
        self.assertEqual(retorno.estado, Estado.DESCARTADO)

        self.crear_retorno()
        self.accion("preferencia_avisos", self.paciente.pk, acepta="no")
        self.assertEqual(self.por_citar(), [])
        self.accion("preferencia_avisos", self.paciente.pk, acepta="si")
        self.assertEqual(len(self.por_citar()), 1)

    def test_las_acciones_no_aceptan_get(self):
        retorno = self.crear_retorno()
        self.assertEqual(
            self.client.get(reverse("retornos:whatsapp", args=[retorno.pk])).status_code, 405
        )


class PermisosDeRetornosTests(RetornosTestCase):
    def test_anonimo_va_al_login(self):
        self.client.logout()
        response = self.client.get(reverse("retornos:lista"))
        self.assertRedirects(response, f"{reverse('login')}?next={reverse('retornos:lista')}")

    def test_recepcion_y_administracion_no_ven_los_avisos(self):
        retorno = self.crear_retorno()
        turno = self.crear_turno(-1)
        for rol in (ROL_RECEPCIONISTA, ROL_ADMINISTRADOR):
            with self.subTest(rol=rol):
                usuario = get_user_model().objects.create_user(username=rol)
                usuario.groups.add(Group.objects.get_or_create(name=rol)[0])
                self.client.force_login(usuario)

                self.assertEqual(self.client.get(reverse("retornos:lista")).status_code, 403)
                self.assertEqual(self.accion("whatsapp", retorno.pk).status_code, 403)
                for url in (
                    reverse("inicio"),
                    reverse("pacientes:detalle", args=[self.paciente.pk]),
                    reverse("turnos:detalle", args=[turno.pk]),
                ):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotContains(response, "olver a citar")
                    self.assertNotContains(response, "¿Cuándo vuelve?")

    def test_otro_odontologo_recibe_404_y_no_cambia_nada(self):
        retorno = self.crear_retorno()
        turno = self.crear_turno(-1)
        usuario, odontologo = self.crear_odontologo("otro", "Bruno")
        # Comparte el paciente: aun así, los avisos son de quien hizo el tratamiento.
        PacienteOdontologo.objects.create(paciente=self.paciente, odontologo=odontologo)
        self.client.force_login(usuario)

        for accion in ("whatsapp", "deshacer", "descartar"):
            self.assertEqual(self.accion(accion, retorno.pk).status_code, 404)
        hasta = (self.hoy + timedelta(days=3)).isoformat()
        self.assertEqual(self.accion("posponer", retorno.pk, hasta=hasta).status_code, 404)
        self.assertEqual(
            self.accion("turno_sin_retorno", turno.pk, estado="ausente").status_code, 404
        )
        self.assertEqual(
            self.client.get(
                reverse("retornos:tratamiento_editar", args=[self.botox.pk])
            ).status_code,
            404,
        )
        retorno.refresh_from_db()
        self.assertEqual((retorno.estado, retorno.avisos), (Estado.ACTIVO, 0))

    def test_paciente_sin_asociacion_activa_o_archivado_responde_404(self):
        retorno = self.crear_retorno()
        url = reverse("retornos:crear", args=[self.paciente.pk])
        PacienteOdontologo.objects.update(activo=False)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.accion("whatsapp", retorno.pk).status_code, 404)
        self.assertEqual(
            self.accion("preferencia_avisos", self.paciente.pk, acepta="no").status_code, 404
        )

        PacienteOdontologo.objects.update(activo=True)
        Paciente.objects.update(
            activo=False, archivado_en=timezone.now(), motivo_archivado="Se mudó"
        )
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_turno_de_otro_paciente_responde_404(self):
        otro = self.crear_paciente("Leo", "Ruiz", "30111223")
        turno = self.crear_turno(-1, paciente=otro)
        for valor in (turno.pk, "abc", "9" * 30):
            with self.subTest(valor=valor):
                url = reverse("retornos:crear", args=[self.paciente.pk], query={"turno": valor})
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_el_odontologo_ve_los_accesos(self):
        self.crear_retorno()
        turno = self.crear_turno(-1)
        historia = HistoriaClinica.objects.create(
            paciente=self.paciente, odontologo=self.odontologo, motivo_consulta="Control"
        )
        for url in (
            reverse("pacientes:detalle", args=[self.paciente.pk]),
            reverse("turnos:detalle", args=[turno.pk]),
            reverse("historias:detalle", args=[historia.pk]),
        ):
            with self.subTest(url=url):
                self.assertContains(self.client.get(url), "¿Cuándo vuelve?")


class TratamientosTests(RetornosTestCase):
    def test_crear_editar_y_rechazar_repetidos(self):
        self.client.post(
            reverse("retornos:tratamiento_crear"),
            {"nombre": "Blanqueamiento", "meses": 12, "activo": "on"},
        )
        nuevo = TratamientoRetorno.objects.get(nombre="Blanqueamiento")
        self.assertEqual(nuevo.odontologo, self.odontologo)

        response = self.client.post(
            reverse("retornos:tratamiento_crear"), {"nombre": "BOTOX", "meses": 3, "activo": "on"}
        )
        self.assertContains(response, "Ya tenés un tratamiento con ese nombre")

        self.client.post(
            reverse("retornos:tratamiento_editar", args=[self.botox.pk]),
            {"nombre": "Botox", "meses": 3, "activo": "on"},
        )
        self.botox.refresh_from_db()
        self.assertEqual(self.botox.meses, 3)
