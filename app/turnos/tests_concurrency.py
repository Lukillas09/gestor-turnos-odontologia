from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import time, timedelta
from threading import Barrier, Event
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from pacientes.models import Paciente
from turnos.models import (
    AccionPublicaTurno,
    DisponibilidadOdontologo,
    IdempotenciaSolicitudPublica,
    Odontologo,
    SolicitudTurnoPublica,
    TipoTurno,
    TipoTurnoOdontologo,
    Turno,
    bloquear_agendas_de_turnos,
)
from turnos.notifications import ResultadoNotificacionEmail
from turnos.public_access.exceptions import ProteccionPublicaNoDisponible
from turnos.public_access.services import (
    cancelar_turno_publico_seguro,
    reprogramar_turno_publico_seguro,
)
from turnos.public_access.tokens import hash_token_accion
from turnos.services import confirmar_turno_con_duracion
from turnos.solicitudes_publicas.services import (
    crear_solicitud_publica_de_turno,
    rechazar_solicitud_publica_y_cancelar_turno,
    revisar_y_confirmar_solicitud_publica,
)
from turnos.tests import crear_idempotency_token_para_cliente


@skipUnless(
    connection.vendor == "postgresql",
    "La concurrencia de agenda requiere PostgreSQL real; SQLite no implementa row locks.",
)
@override_settings(
    TURNOS_PUBLIC_BOOKING_MAX_PENDING_PER_DNI=10,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class AgendaConcurrentePostgreSQLTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        self.fecha = timezone.localdate() + timedelta(days=7)
        self.odontologo_a = self._crear_odontologo("a")
        self.odontologo_b = self._crear_odontologo("b")

    def test_dos_pacientes_mismo_horario_tienen_un_solo_ganador(self):
        barrera = Barrier(2)

        def reservar(indice):
            odontologo = Odontologo.objects.get(pk=self.odontologo_a.pk)
            barrera.wait(timeout=10)
            try:
                crear_solicitud_publica_de_turno(
                    self._datos_publicos(indice, odontologo, time(10, 0))
                )
                return "creada"
            except ValidationError:
                return "conflicto"

        with (
            patch("turnos.solicitudes_publicas.services._notificar_solicitud") as notificar,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            resultados = list(
                executor.map(lambda indice: self._en_worker(reservar, indice), (1, 2))
            )

        self.assertEqual(resultados.count("creada"), 1)
        self.assertEqual(resultados.count("conflicto"), 1)
        self.assertEqual(self._turnos_en(self.odontologo_a, time(10, 0)).count(), 1)
        self.assertEqual(SolicitudTurnoPublica.objects.count(), 1)
        notificar.assert_called_once()
        self._assert_sin_solapamientos(self.odontologo_a)

    def test_motivos_que_comparten_un_modulo_tienen_un_solo_ganador(self):
        horas = {}
        for nombre, minutos, hora in (("Limpieza", 60, time(10, 0)), ("Control", 30, time(10, 30))):
            tipo = TipoTurno.objects.create(
                nombre=nombre, slug=nombre.lower(), visible_publicamente=True
            )
            TipoTurnoOdontologo.objects.create(
                odontologo=self.odontologo_a,
                tipo_turno=tipo,
                duracion_atencion_minutos=minutos,
                reserva_publica=True,
            )
            horas[tipo.pk] = hora
        barrera = Barrier(2)

        def reservar(tipo_id):
            datos = self._datos_publicos(
                tipo_id, Odontologo.objects.get(pk=self.odontologo_a.pk), horas[tipo_id]
            )
            barrera.wait(timeout=10)
            try:
                crear_solicitud_publica_de_turno({**datos, "tipo_turno": tipo_id})
                return "creada"
            except ValidationError:
                return "conflicto"

        with (
            patch("turnos.solicitudes_publicas.services._notificar_solicitud"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            resultados = list(
                executor.map(lambda tipo_id: self._en_worker(reservar, tipo_id), horas)
            )

        self.assertCountEqual(resultados, ["creada", "conflicto"])
        self._assert_sin_solapamientos(self.odontologo_a)

    def test_paciente_y_recepcion_mismo_horario_tienen_un_solo_ganador(self):
        barrera = Barrier(2)
        paciente_interno = self._crear_paciente("interno", "70000001")

        def reservar_publico():
            odontologo = Odontologo.objects.get(pk=self.odontologo_a.pk)
            barrera.wait(timeout=10)
            try:
                crear_solicitud_publica_de_turno(self._datos_publicos(3, odontologo, time(10, 0)))
                return "publico"
            except ValidationError:
                return "conflicto"

        def reservar_interno():
            odontologo = Odontologo.objects.get(pk=self.odontologo_a.pk)
            paciente = Paciente.objects.get(pk=paciente_interno.pk)
            barrera.wait(timeout=10)
            try:
                Turno.objects.create(
                    paciente=paciente,
                    odontologo=odontologo,
                    fecha=self.fecha,
                    hora_inicio=time(10, 0),
                    duracion_minutos=30,
                    estado=Turno.Estado.CONFIRMADO,
                )
                return "interno"
            except ValidationError:
                return "conflicto"

        with (
            patch("turnos.solicitudes_publicas.services._notificar_solicitud"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futuros = [
                executor.submit(self._en_worker, reservar_publico),
                executor.submit(self._en_worker, reservar_interno),
            ]
            resultados = [futuro.result(timeout=20) for futuro in futuros]

        self.assertEqual(resultados.count("conflicto"), 1)
        self.assertEqual(self._turnos_en(self.odontologo_a, time(10, 0)).count(), 1)
        self._assert_sin_solapamientos(self.odontologo_a)

    def test_reprogramacion_compite_con_reserva_nueva_sin_superponer(self):
        turno = self._crear_turno(self.odontologo_a, time(9, 0), "reprogramar")
        accion, token = self._crear_accion(turno, AccionPublicaTurno.TipoAccion.REPROGRAMAR)
        barrera = Barrier(2)

        def reprogramar():
            barrera.wait(timeout=10)
            try:
                ok, _turno = reprogramar_turno_publico_seguro(
                    accion.pk,
                    token,
                    turno.paciente_id,
                    {"fecha": self.fecha, "hora_inicio": time(10, 0)},
                )
                return ok
            except ValidationError:
                return False

        def reservar():
            odontologo = Odontologo.objects.get(pk=self.odontologo_a.pk)
            barrera.wait(timeout=10)
            try:
                crear_solicitud_publica_de_turno(self._datos_publicos(4, odontologo, time(10, 0)))
                return True
            except ValidationError:
                return False

        with (
            patch("turnos.services.programar_integraciones_turno"),
            patch("turnos.solicitudes_publicas.services._notificar_solicitud"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futuros = [
                executor.submit(self._en_worker, reprogramar),
                executor.submit(self._en_worker, reservar),
            ]
            resultados = [futuro.result(timeout=20) for futuro in futuros]

        self.assertEqual(sum(resultados), 1)
        self.assertEqual(self._turnos_en(self.odontologo_a, time(10, 0)).count(), 1)
        self._assert_sin_solapamientos(self.odontologo_a)

    def test_dos_reprogramaciones_al_mismo_horario_tienen_un_ganador(self):
        turno_a = self._crear_turno(self.odontologo_a, time(9, 0), "reprogramar-a")
        turno_b = self._crear_turno(self.odontologo_a, time(10, 0), "reprogramar-b")
        accion_a, token_a = self._crear_accion(
            turno_a,
            AccionPublicaTurno.TipoAccion.REPROGRAMAR,
        )
        accion_b, token_b = self._crear_accion(
            turno_b,
            AccionPublicaTurno.TipoAccion.REPROGRAMAR,
        )
        barrera = Barrier(2)

        def reprogramar(accion_id, token, paciente_id):
            barrera.wait(timeout=10)
            try:
                ok, _turno = reprogramar_turno_publico_seguro(
                    accion_id,
                    token,
                    paciente_id,
                    {"fecha": self.fecha, "hora_inicio": time(12, 0)},
                )
                return ok
            except ValidationError:
                return False

        with (
            patch("turnos.services.programar_integraciones_turno"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futuros = [
                executor.submit(
                    self._en_worker,
                    reprogramar,
                    accion_a.pk,
                    token_a,
                    turno_a.paciente_id,
                ),
                executor.submit(
                    self._en_worker,
                    reprogramar,
                    accion_b.pk,
                    token_b,
                    turno_b.paciente_id,
                ),
            ]
            resultados = [futuro.result(timeout=20) for futuro in futuros]

        self.assertEqual(sum(resultados), 1)
        self.assertEqual(self._turnos_en(self.odontologo_a, time(12, 0)).count(), 1)
        self._assert_sin_solapamientos(self.odontologo_a)

    def test_mismo_paciente_con_dos_profesionales_a_la_vez_obtiene_un_solo_turno(self):
        self._crear_paciente("existente", "79999971")

        for caso, documento in (("existente", "79999971"), ("nuevo", "79999972")):
            with self.subTest(paciente=caso):
                barrera = Barrier(2)

                def reservar(odontologo_id, documento=documento, barrera=barrera):
                    odontologo = Odontologo.objects.get(pk=odontologo_id)
                    barrera.wait(timeout=10)
                    try:
                        crear_solicitud_publica_de_turno(
                            self._datos_publicos(1, odontologo, time(10, 0), documento=documento)
                        )
                        return "creada"
                    except ValidationError:
                        return "conflicto"

                with (
                    patch("turnos.solicitudes_publicas.services._notificar_solicitud"),
                    ThreadPoolExecutor(max_workers=2) as executor,
                ):
                    resultados = list(
                        executor.map(
                            lambda pk, reservar=reservar: self._en_worker(reservar, pk),
                            (self.odontologo_a.pk, self.odontologo_b.pk),
                        )
                    )

                self.assertCountEqual(resultados, ["creada", "conflicto"])
                turnos = Turno.objects.filter(paciente__documento=documento)
                self.assertEqual(turnos.count(), 1)
                turnos.update(estado=Turno.Estado.CANCELADO)

    def test_reprogramacion_y_reserva_del_mismo_paciente_no_quedan_simultaneas(self):
        turno = self._crear_turno(self.odontologo_a, time(9, 0), "simultaneo")
        accion, token = self._crear_accion(turno, AccionPublicaTurno.TipoAccion.REPROGRAMAR)
        barrera = Barrier(2)

        def reprogramar():
            barrera.wait(timeout=10)
            try:
                return reprogramar_turno_publico_seguro(
                    accion.pk,
                    token,
                    turno.paciente_id,
                    {"fecha": self.fecha, "hora_inicio": time(10, 0)},
                )[0]
            except ValidationError:
                return False

        def reservar():
            odontologo = Odontologo.objects.get(pk=self.odontologo_b.pk)
            barrera.wait(timeout=10)
            try:
                crear_solicitud_publica_de_turno(
                    self._datos_publicos(
                        1, odontologo, time(10, 0), documento=turno.paciente.documento
                    )
                )
                return True
            except ValidationError:
                return False

        with (
            patch("turnos.services.programar_integraciones_turno"),
            patch("turnos.solicitudes_publicas.services._notificar_solicitud"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futuros = [
                executor.submit(self._en_worker, reprogramar),
                executor.submit(self._en_worker, reservar),
            ]
            resultados = [futuro.result(timeout=20) for futuro in futuros]

        self.assertEqual(sum(resultados), 1)
        self.assertEqual(
            Turno.objects.filter(paciente=turno.paciente, hora_inicio=time(10, 0)).count(), 1
        )

    def test_cancelacion_contra_confirmacion_deja_un_unico_resultado_valido(self):
        turno = self._crear_turno(self.odontologo_a, time(9, 0), "estado")
        accion, token = self._crear_accion(turno, AccionPublicaTurno.TipoAccion.CANCELAR)
        barrera = Barrier(2)

        def cancelar():
            barrera.wait(timeout=10)
            return cancelar_turno_publico_seguro(
                accion.pk,
                token,
                turno.paciente_id,
                "Cancelación concurrente",
            )

        def confirmar():
            turno_actual = Turno.objects.get(pk=turno.pk)
            barrera.wait(timeout=10)
            return confirmar_turno_con_duracion(turno_actual, 30).confirmado

        with (
            patch("turnos.services.programar_integraciones_turno"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futuros = [
                executor.submit(self._en_worker, cancelar),
                executor.submit(self._en_worker, confirmar),
            ]
            resultados = [futuro.result(timeout=20) for futuro in futuros]

        turno.refresh_from_db()
        accion.refresh_from_db()
        self.assertEqual(sum(resultados), 1)
        self.assertIn(turno.estado, {Turno.Estado.CANCELADO, Turno.Estado.CONFIRMADO})
        self.assertEqual(bool(accion.utilizado_en), turno.estado == Turno.Estado.CANCELADO)

    def test_dos_recepcionistas_confirman_la_misma_solicitud_publica_una_sola_vez(self):
        solicitud = self._crear_solicitud_publica()
        usuario = self.odontologo_a.usuario
        barrera = Barrier(2)

        def confirmar(_indice):
            barrera.wait(timeout=10)
            try:
                revisar_y_confirmar_solicitud_publica(
                    solicitud.pk, usuario, "validar_paciente", duracion_minutos=30
                )
                return "confirmada"
            except ValidationError:
                return "ya revisada"

        with (
            patch("turnos.solicitudes_publicas.services.programar_integraciones_turno") as avisar,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            resultados = list(
                executor.map(lambda indice: self._en_worker(confirmar, indice), range(2))
            )

        solicitud.refresh_from_db()
        self.assertCountEqual(resultados, ["confirmada", "ya revisada"])
        self.assertEqual(solicitud.turno.estado, Turno.Estado.CONFIRMADO)
        self.assertNotEqual(
            solicitud.estado_revision, SolicitudTurnoPublica.EstadoRevision.PENDIENTE
        )
        avisar.assert_called_once()

    def test_rechazar_solicitud_publica_cancela_el_turno(self):
        solicitud = self._crear_solicitud_publica()

        with patch("turnos.solicitudes_publicas.services.programar_integraciones_turno"):
            rechazar_solicitud_publica_y_cancelar_turno(
                solicitud.pk, self.odontologo_a.usuario, "Datos falsos"
            )

        solicitud.refresh_from_db()
        self.assertEqual(solicitud.turno.estado, Turno.Estado.CANCELADO)
        self.assertEqual(solicitud.estado_revision, SolicitudTurnoPublica.EstadoRevision.RECHAZADA)

    def test_doble_click_crea_una_solicitud_y_reutiliza_la_misma(self):
        barrera = Barrier(2)

        def reservar(_indice):
            odontologo = Odontologo.objects.get(pk=self.odontologo_a.pk)
            barrera.wait(timeout=10)
            resultado = crear_solicitud_publica_de_turno(
                self._datos_publicos(
                    5,
                    odontologo,
                    time(10, 0),
                    documento="79999995",
                )
            )
            return resultado.turno.pk, resultado.duplicada

        with (
            patch("turnos.solicitudes_publicas.services._notificar_solicitud") as notificar,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            resultados = list(
                executor.map(lambda indice: self._en_worker(reservar, indice), (1, 2))
            )

        self.assertEqual({resultado[0] for resultado in resultados}, {resultados[0][0]})
        self.assertEqual(sorted(resultado[1] for resultado in resultados), [False, True])
        self.assertEqual(SolicitudTurnoPublica.objects.count(), 1)
        self.assertEqual(self._turnos_en(self.odontologo_a, time(10, 0)).count(), 1)
        notificar.assert_called_once_with(SolicitudTurnoPublica.objects.get().pk)

    def test_mismo_paciente_y_horario_con_payload_distinto_no_deduplica(self):
        barrera = Barrier(2)

        def reservar(indice):
            odontologo = Odontologo.objects.get(pk=self.odontologo_a.pk)
            barrera.wait(timeout=10)
            try:
                resultado = crear_solicitud_publica_de_turno(
                    self._datos_publicos(
                        indice,
                        odontologo,
                        time(10, 0),
                        documento="79999996",
                    )
                )
                return resultado.duplicada
            except ValidationError:
                return "conflicto"

        with (
            patch("turnos.solicitudes_publicas.services._notificar_solicitud") as notificar,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            resultados = list(
                executor.map(lambda indice: self._en_worker(reservar, indice), (10, 11))
            )

        self.assertEqual(resultados.count(False), 1)
        self.assertEqual(resultados.count("conflicto"), 1)
        self.assertNotIn(True, resultados)
        self.assertEqual(SolicitudTurnoPublica.objects.count(), 1)
        self.assertEqual(self._turnos_en(self.odontologo_a, time(10, 0)).count(), 1)
        notificar.assert_called_once_with(SolicitudTurnoPublica.objects.get().pk)

    def test_horarios_distintos_del_mismo_profesional_progresan_sin_conflicto(self):
        resultados = self._reservas_independientes(
            (self.odontologo_a.pk, time(9, 0), 6),
            (self.odontologo_a.pk, time(11, 0), 7),
        )

        self.assertEqual(resultados, [True, True])
        self._assert_sin_solapamientos(self.odontologo_a)

    def test_profesionales_distintos_progresan_sin_conflicto(self):
        resultados = self._reservas_independientes(
            (self.odontologo_a.pk, time(10, 0), 8),
            (self.odontologo_b.pk, time(10, 0), 9),
        )

        self.assertEqual(resultados, [True, True])
        self.assertEqual(self._turnos_en(self.odontologo_a, time(10, 0)).count(), 1)
        self.assertEqual(self._turnos_en(self.odontologo_b, time(10, 0)).count(), 1)

    def test_google_lento_no_mantiene_lock_de_agenda(self):
        self._assert_proveedor_lento_no_mantiene_lock("google")

    def test_email_lento_no_mantiene_lock_de_agenda(self):
        self._assert_proveedor_lento_no_mantiene_lock("email")

    def _reservas_independientes(self, *reservas):
        barrera = Barrier(len(reservas))

        def reservar(odontologo_id, hora_inicio, indice):
            odontologo = Odontologo.objects.get(pk=odontologo_id)
            barrera.wait(timeout=10)
            crear_solicitud_publica_de_turno(self._datos_publicos(indice, odontologo, hora_inicio))
            return True

        with (
            patch("turnos.solicitudes_publicas.services._notificar_solicitud"),
            ThreadPoolExecutor(max_workers=len(reservas)) as executor,
        ):
            futuros = [executor.submit(self._en_worker, reservar, *reserva) for reserva in reservas]
            return [futuro.result(timeout=20) for futuro in futuros]

    def _assert_proveedor_lento_no_mantiene_lock(self, proveedor):
        turno = self._crear_turno(self.odontologo_a, time(9, 0), f"proveedor-{proveedor}")
        proveedor_iniciado = Event()
        liberar_proveedor = Event()
        lock_adquirido = Event()
        estado_transaccion_proveedor = []

        def proveedor_lento(_turno):
            estado_transaccion_proveedor.append(connection.in_atomic_block)
            proveedor_iniciado.set()
            if not liberar_proveedor.wait(timeout=10):
                raise TimeoutError("La prueba no liberó el proveedor simulado.")
            return ResultadoNotificacionEmail(enviada=True)

        def confirmar():
            turno_actual = Turno.objects.get(pk=turno.pk)
            return confirmar_turno_con_duracion(turno_actual, 30).confirmado

        def tomar_lock():
            with transaction.atomic():
                bloquear_agendas_de_turnos([(self.odontologo_a.pk, self.fecha)])
                lock_adquirido.set()
            return True

        google_side_effect = proveedor_lento if proveedor == "google" else None
        email_side_effect = proveedor_lento if proveedor == "email" else None
        google_return_value = None if proveedor == "google" else object()
        email_return_value = (
            None if proveedor == "email" else ResultadoNotificacionEmail(enviada=True)
        )

        with (
            patch(
                "turnos.google_calendar_sync.sincronizar_turno_actualizado",
                side_effect=google_side_effect,
                return_value=google_return_value,
            ),
            patch(
                "turnos.notifications.notificar_turno_confirmado",
                side_effect=email_side_effect,
                return_value=email_return_value,
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futuro_confirmacion = executor.submit(self._en_worker, confirmar)
            self.assertTrue(proveedor_iniciado.wait(timeout=10))
            futuro_lock = executor.submit(self._en_worker, tomar_lock)
            lock_libre = lock_adquirido.wait(timeout=5)
            liberar_proveedor.set()
            self.assertTrue(futuro_confirmacion.result(timeout=20))
            self.assertTrue(futuro_lock.result(timeout=20))

        self.assertTrue(lock_libre)
        self.assertEqual(estado_transaccion_proveedor, [False])

    @override_settings(TURNSTILE_ENABLED=False)
    def test_lock_agotado_en_reserva_publica_responde_503_neutral_y_libera_idempotencia(self):
        odontologo = self.odontologo_a
        url = reverse("turnos:solicitud_publica_datos")
        datos = {
            "nombre": "Paciente",
            "apellido": "Bloqueada",
            "telefono": "1100000000",
            "documento": "78111222",
            "email": "bloqueada@example.test",
            "odontologo": odontologo.pk,
            "fecha": self.fecha.isoformat(),
            "hora_inicio": "11:00",
            "motivo": "",
            "idempotency_token": crear_idempotency_token_para_cliente(self.client),
        }

        with (
            patch("turnos.solicitudes_publicas.services._notificar_solicitud"),
            self._agenda_retenida(),
            self._lock_timeout_corto(),
        ):
            respuesta = self.client.post(url, datos)

        self.assertContains(
            respuesta,
            "No pudimos registrar la solicitud en este momento",
            status_code=503,
        )
        self.assertIn("Retry-After", respuesta.headers)
        self.assertFalse(Turno.objects.filter(paciente__documento="78111222").exists())
        # Sin liberar el lease de idempotencia, el reenvío quedaría bloqueado hasta que venza.
        self.assertFalse(IdempotenciaSolicitudPublica.objects.exists())

        with patch("turnos.solicitudes_publicas.services._notificar_solicitud"):
            reenvio = self.client.post(url, datos)

        self.assertEqual(reenvio.status_code, 302)
        self.assertEqual(self._turnos_en(odontologo, time(11, 0)).count(), 1)

    def test_permiso_invalido_vencido_ajeno_o_con_hash_anterior_no_modifica_el_turno(self):
        turno = self._crear_turno(self.odontologo_a, time(9, 0), "permiso")
        otro_paciente = self._crear_paciente("ajeno", "72000001")
        datos = {"fecha": self.fecha, "hora_inicio": time(12, 0)}
        casos = {
            "token inválido": ({}, {"token": "otro-token"}),
            "vencido": ({"expira_en": timezone.now() - timedelta(seconds=1)}, {}),
            "de otro paciente": ({}, {"paciente_id": otro_paciente.pk}),
            "hash anterior": ({"token_hash": make_password("viejo")}, {"token": "viejo"}),
        }

        for nombre, (cambios, argumentos) in casos.items():
            with self.subTest(caso=nombre):
                cancelar, token_cancelar = self._crear_accion(
                    turno, AccionPublicaTurno.TipoAccion.CANCELAR
                )
                reprogramar, token_reprogramar = self._crear_accion(
                    turno, AccionPublicaTurno.TipoAccion.REPROGRAMAR
                )
                if cambios:
                    AccionPublicaTurno.objects.update(**cambios)
                base = {"paciente_id": turno.paciente_id}

                self.assertFalse(
                    cancelar_turno_publico_seguro(
                        cancelar.pk,
                        motivo_cancelacion="",
                        **{**base, "token": token_cancelar, **argumentos},
                    )
                )
                self.assertEqual(
                    reprogramar_turno_publico_seguro(
                        reprogramar.pk,
                        datos=datos,
                        **{**base, "token": token_reprogramar, **argumentos},
                    ),
                    (False, None),
                )

        turno.refresh_from_db()
        self.assertEqual((turno.estado, turno.hora_inicio), (Turno.Estado.PENDIENTE, time(9, 0)))
        self.assertFalse(AccionPublicaTurno.objects.filter(utilizado_en__isnull=False).exists())

    def test_un_permiso_usado_dos_veces_a_la_vez_reprograma_una_sola(self):
        turno = self._crear_turno(self.odontologo_a, time(9, 0), "doble-uso")
        accion, token = self._crear_accion(turno, AccionPublicaTurno.TipoAccion.REPROGRAMAR)
        barrera = Barrier(2)

        def reprogramar(hora):
            barrera.wait(timeout=10)
            ok, _turno = reprogramar_turno_publico_seguro(
                accion.pk,
                token,
                turno.paciente_id,
                {"fecha": self.fecha, "hora_inicio": hora},
            )
            return ok

        horas = [time(12, 0), time(13, 0)]
        with (
            patch("turnos.services.programar_integraciones_turno"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futuros = [executor.submit(self._en_worker, reprogramar, hora) for hora in horas]
            resultados = [futuro.result(timeout=20) for futuro in futuros]

        self.assertEqual(sorted(resultados), [False, True])
        turno.refresh_from_db()
        accion.refresh_from_db()
        self.assertEqual(turno.hora_inicio, horas[resultados.index(True)])
        self.assertIsNotNone(accion.utilizado_en)

    def test_lock_agotado_en_reprogramacion_publica_es_proteccion_no_disponible(self):
        turno = self._crear_turno(self.odontologo_a, time(9, 0), "reprogramar-lock")
        accion, token = self._crear_accion(turno, AccionPublicaTurno.TipoAccion.REPROGRAMAR)

        with (
            patch("turnos.services.programar_integraciones_turno"),
            self._agenda_retenida(),
            self._lock_timeout_corto(),
            self.assertRaises(ProteccionPublicaNoDisponible),
        ):
            reprogramar_turno_publico_seguro(
                accion.pk,
                token,
                turno.paciente_id,
                {"fecha": self.fecha, "hora_inicio": time(12, 0)},
            )

        # La transacción se revirtió por completo: el turno no se movió y la acción sigue vigente.
        turno.refresh_from_db()
        accion.refresh_from_db()
        self.assertEqual(turno.hora_inicio, time(9, 0))
        self.assertIsNone(accion.utilizado_en)

    def test_lock_agotado_en_alta_interna_responde_503_en_lugar_de_500(self):
        usuario = get_user_model().objects.create_user(username="recepcion.lock")
        grupo, _ = Group.objects.get_or_create(name="Recepcionista")
        usuario.groups.add(grupo)
        paciente = self._crear_paciente("alta-lock", "78333444")
        self.client.force_login(usuario)

        with (
            patch("turnos.services.programar_integraciones_turno"),
            self._agenda_retenida(),
            self._lock_timeout_corto(),
        ):
            respuesta = self.client.post(
                reverse("turnos:crear"),
                {
                    "paciente": paciente.pk,
                    "odontologo": self.odontologo_a.pk,
                    "fecha": self.fecha.isoformat(),
                    "hora_inicio": "11:00",
                    "duracion_minutos": 30,
                    "motivo": "Control",
                    "notas": "",
                },
            )

        self.assertContains(respuesta, "El sistema está ocupado", status_code=503)
        self.assertIn("Retry-After", respuesta.headers)
        self.assertFalse(self._turnos_en(self.odontologo_a, time(11, 0)).exists())

    @contextmanager
    def _agenda_retenida(self):
        """Otro worker retiene el bloqueo de agenda de odontologo_a mientras dura el with."""
        adquirido = Event()
        liberar = Event()

        def retener():
            with transaction.atomic():
                bloquear_agendas_de_turnos([(self.odontologo_a.pk, self.fecha)])
                adquirido.set()
                liberar.wait(timeout=15)
            return True

        with ThreadPoolExecutor(max_workers=1) as executor:
            futuro = executor.submit(self._en_worker, retener)
            try:
                self.assertTrue(adquirido.wait(timeout=10))
                yield
            finally:
                liberar.set()
                self.assertTrue(futuro.result(timeout=20))

    @contextmanager
    def _lock_timeout_corto(self):
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout TO '300ms'")
        try:
            yield
        finally:
            with connection.cursor() as cursor:
                cursor.execute("RESET lock_timeout")

    def _crear_odontologo(self, sufijo):
        usuario = get_user_model().objects.create_user(username=f"concurrencia.{sufijo}")
        odontologo = Odontologo.objects.create(
            usuario=usuario,
            matricula=f"CONC-{sufijo.upper()}",
        )
        DisponibilidadOdontologo.objects.create(
            odontologo=odontologo,
            dia_semana=self.fecha.weekday(),
            hora_inicio=time(8, 0),
            hora_fin=time(18, 0),
        )
        return odontologo

    def _crear_paciente(self, sufijo, documento):
        return Paciente.objects.create(
            nombre="Paciente",
            apellido=f"Concurrente {sufijo}",
            documento=documento,
            telefono="1100000000",
            email=f"{sufijo}@example.test",
        )

    def _crear_turno(self, odontologo, hora_inicio, sufijo):
        paciente = self._crear_paciente(sufijo, f"71{Paciente.objects.count():06d}")
        return Turno.objects.create(
            paciente=paciente,
            odontologo=odontologo,
            fecha=self.fecha,
            hora_inicio=hora_inicio,
            duracion_minutos=30,
            estado=Turno.Estado.PENDIENTE,
        )

    def _crear_solicitud_publica(self):
        with patch("turnos.solicitudes_publicas.services._notificar_solicitud"):
            crear_solicitud_publica_de_turno(
                self._datos_publicos(1, self.odontologo_a, time(10, 0))
            )
        return SolicitudTurnoPublica.objects.get()

    def _crear_accion(self, turno, tipo_accion):
        token = f"token-concurrente-{turno.pk}-{tipo_accion}"
        accion = AccionPublicaTurno.objects.create(
            turno=turno,
            paciente=turno.paciente,
            tipo_accion=tipo_accion,
            token_hash=hash_token_accion(token),
            version_turno=turno.version_publica,
            expira_en=timezone.now() + timedelta(minutes=10),
        )
        return accion, token

    def _datos_publicos(self, indice, odontologo, hora_inicio, documento=None):
        return {
            "nombre": "Paciente",
            "apellido": f"Concurrente {indice}",
            "telefono": "1100000000",
            "documento": documento or f"799999{indice:02d}",
            "email": f"concurrente.{indice}@example.test",
            "odontologo": odontologo,
            "fecha": self.fecha,
            "hora_inicio": hora_inicio,
            "motivo": "",
        }

    def _turnos_en(self, odontologo, hora_inicio):
        return Turno.objects.filter(
            odontologo=odontologo,
            fecha=self.fecha,
            hora_inicio=hora_inicio,
            estado__in=[Turno.Estado.PENDIENTE, Turno.Estado.CONFIRMADO],
        )

    def _assert_sin_solapamientos(self, odontologo):
        turnos = list(
            Turno.objects.filter(
                odontologo=odontologo,
                fecha=self.fecha,
                estado__in=[Turno.Estado.PENDIENTE, Turno.Estado.CONFIRMADO],
            ).order_by("hora_inicio", "pk")
        )
        for anterior, siguiente in zip(turnos, turnos[1:], strict=False):
            self.assertLessEqual(anterior.fecha_hora_fin, siguiente.fecha_hora_inicio)

    @staticmethod
    def _en_worker(funcion, *args):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout TO '5s'")
                cursor.execute("SET statement_timeout TO '15s'")
            return funcion(*args)
        finally:
            close_old_connections()
