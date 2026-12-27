import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from functools import partial

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from historias.access_policy import registrar_evento_acceso_clinico
from historias.models import AccesoClinicoAuditoria
from pacientes.models import Paciente
from turnos.excepciones import (
    obtener_horarios_publicos_disponibles,
    validar_intervalo_reserva_publica,
)
from turnos.models import bloquear_agendas_de_turnos
from turnos.notifications import notificar_codigo_acceso_publico_turnos
from turnos.selectors import obtener_turno_simultaneo_del_paciente
from turnos.services import cancelar_turno, reprogramar_turno

from ..models import (
    AccionPublicaTurno,
    DesafioAccesoPublicoTurnos,
    SolicitudTurnoPublica,
    Turno,
)
from .exceptions import ProteccionPublicaNoDisponible
from .rate_limit import incrementar_limite
from .tokens import (
    PUBLIC_ACCESS_PENDING_CHALLENGE_KEY,
    PUBLIC_ACCESS_SESSION_KEY,
    PUBLIC_ACTION_TOKENS_SESSION_KEY,
    generar_codigo_otp,
    generar_token_accion,
    hash_token_accion,
    hash_valor_publico,
    normalizar_documento,
    obtener_ip_cliente,
)

logger = logging.getLogger(__name__)

# Acotado para no sumar conexiones a la base; al cerrar el proceso termina los envíos pendientes.
_ejecutor_envios = ThreadPoolExecutor(max_workers=2, thread_name_prefix="otp-publico")

MENSAJE_SOLICITUD_GENERICA = (
    "Revisá tu medio de contacto. Si los datos ingresados coinciden con un paciente "
    "registrado, recibirás un código para continuar."
)
MENSAJE_CODIGO_INVALIDO = "El código no es válido o ya venció. Revisalo o solicitá uno nuevo."
MENSAJE_ACCION_INVALIDA = "La acción ya no es válida. Volvé a consultar tus turnos."


@dataclass(frozen=True)
class ResultadoSolicitudAcceso:
    desafio_id: str
    mensaje: str = MENSAJE_SOLICITUD_GENERICA
    limitado: bool = False
    requiere_turnstile: bool = False


@dataclass(frozen=True)
class ResultadoValidacionOTP:
    valido: bool
    mensaje: str = MENSAJE_CODIGO_INVALIDO
    paciente_id: int | None = None
    desafio_id: str | None = None


@dataclass(frozen=True)
class ReferenciaAccionPublica:
    turno_id: int
    odontologo_id: int
    fecha: object


def registrar_intento_solicitud_acceso(request, documento):
    documento = normalizar_documento(documento)
    ip_hash = hash_valor_publico(obtener_ip_cliente(request), "ip")
    dni_hash = hash_valor_publico(documento, "dni")
    limite_ip = incrementar_limite(
        "solicitud_ip",
        ip_hash,
        settings.TURNOS_PUBLIC_ACCESS_IP_LIMIT,
        settings.TURNOS_PUBLIC_ACCESS_REQUEST_WINDOW_SECONDS,
    )
    limite_dni = incrementar_limite(
        "solicitud_dni",
        dni_hash,
        settings.TURNOS_PUBLIC_ACCESS_REQUEST_LIMIT,
        settings.TURNOS_PUBLIC_ACCESS_REQUEST_WINDOW_SECONDS,
    )
    return limite_ip, limite_dni


def solicitar_acceso_publico_turnos(request, documento, *, limites=None):
    documento = normalizar_documento(documento)
    ip_hash = hash_valor_publico(obtener_ip_cliente(request), "ip")
    dni_hash = hash_valor_publico(documento, "dni")
    limite_ip, limite_dni = limites or registrar_intento_solicitud_acceso(request, documento)

    limitado = not limite_ip.permitido or not limite_dni.permitido

    if limitado:
        # Un pedido de más no puede dejar sin efecto el código que la persona ya recibió.
        vigente = obtener_desafio_pendiente(request)
        if vigente and vigente.dni_hash == dni_hash:
            return ResultadoSolicitudAcceso(str(vigente.id), limitado=True)

    desafio, codigo = _crear_desafio(documento, ip_hash, dni_hash, ficticio=limitado)
    request.session[PUBLIC_ACCESS_PENDING_CHALLENGE_KEY] = str(desafio.id)
    request.session.modified = True

    if limitado:
        return ResultadoSolicitudAcceso(str(desafio.id), limitado=True)

    _programar_envio_codigo(desafio, codigo)
    return ResultadoSolicitudAcceso(str(desafio.id))


def _crear_desafio(documento, ip_hash, dni_hash, *, ficticio=False):
    try:
        with transaction.atomic():
            return _crear_desafio_persistente(documento, ip_hash, dni_hash, ficticio=ficticio)
    except DatabaseError as error:
        _registrar_fallo_db("otp_create", error)
        raise ProteccionPublicaNoDisponible() from error


def _crear_desafio_persistente(documento, ip_hash, dni_hash, *, ficticio=False):
    paciente = Paciente.objects.filter(documento=documento).first() if documento else None
    canal = DesafioAccesoPublicoTurnos.Canal.EMAIL

    # El tiempo de respuesta no puede delatar si el DNI es de un paciente: con o sin paciente se
    # hacen las mismas consultas y el mismo hash, y el email sale fuera del pedido.
    if paciente and not paciente.activo:
        registrar_evento_acceso_clinico(
            accion=AccesoClinicoAuditoria.Accion.OTP_ARCHIVADO,
            resultado=AccesoClinicoAuditoria.Resultado.DENEGADO,
            politica=AccesoClinicoAuditoria.Politica.PACIENTE_ARCHIVADO,
            paciente=paciente,
            motivo="Solicitud de OTP publico para paciente archivado.",
        )
        paciente = None
        canal = DesafioAccesoPublicoTurnos.Canal.FICTICIO
    else:
        # Compensa la consulta de auditoría de los pacientes archivados.
        AccesoClinicoAuditoria.objects.filter(pk=0).exists()

    if ficticio or not paciente or not paciente.email:
        paciente = None
        canal = DesafioAccesoPublicoTurnos.Canal.FICTICIO

    ahora = timezone.now()

    if not ficticio:
        DesafioAccesoPublicoTurnos.objects.filter(
            dni_hash=dni_hash,
            validado_en__isnull=True,
            invalidado_en__isnull=True,
        ).update(invalidado_en=ahora)

    codigo = generar_codigo_otp()
    return (
        DesafioAccesoPublicoTurnos.objects.create(
            paciente=paciente,
            canal=canal,
            codigo_hash=make_password(codigo),
            expira_en=ahora + timedelta(seconds=settings.TURNOS_PUBLIC_OTP_SECONDS),
            cantidad_envios=0,
            ultimo_envio_en=ahora,
            ip_hash=ip_hash,
            dni_hash=dni_hash,
        ),
        codigo,
    )


def _programar_envio_codigo(desafio, codigo):
    transaction.on_commit(partial(_despachar_envio_codigo, desafio.pk, codigo, desafio.codigo_hash))


def _despachar_envio_codigo(*args):
    if connection.in_atomic_block:
        # Dentro de otra transacción (TestCase) el hilo no vería el desafío.
        _enviar_codigo_post_commit(*args)
        return

    _ejecutor_envios.submit(_enviar_codigo_en_segundo_plano, *args)


def _enviar_codigo_en_segundo_plano(*args):
    try:
        _enviar_codigo_post_commit(*args)
    except Exception as error:
        logger.warning(
            "Falló el envío de OTP en segundo plano. error_type=%s", error.__class__.__name__
        )
    finally:
        connection.close()


def _enviar_codigo_post_commit(desafio_id, codigo, codigo_hash):
    try:
        desafio = DesafioAccesoPublicoTurnos.objects.select_related("paciente").get(pk=desafio_id)
    except DesafioAccesoPublicoTurnos.DoesNotExist:
        return
    except DatabaseError as error:
        _registrar_fallo_db("otp_post_commit_load", error)
        return

    if (
        desafio.canal != DesafioAccesoPublicoTurnos.Canal.EMAIL
        or not desafio.paciente_id
        or not desafio.esta_activo
        or desafio.codigo_hash != codigo_hash
    ):
        return

    resultado = notificar_codigo_acceso_publico_turnos(
        paciente=desafio.paciente,
        codigo=codigo,
        expira_en=desafio.expira_en,
    )

    try:
        DesafioAccesoPublicoTurnos.objects.filter(pk=desafio.pk).update(
            cantidad_envios=F("cantidad_envios") + 1,
        )
    except DatabaseError as error:
        _registrar_fallo_db("otp_post_commit_update", error)

    if not resultado.enviada:
        logger.warning("No se pudo enviar OTP de acceso público. provider=email")


def _regenerar_y_programar_codigo(desafio_id):
    try:
        with transaction.atomic():
            desafio = (
                DesafioAccesoPublicoTurnos.objects.select_for_update(of=("self",))
                .select_related("paciente")
                .get(pk=desafio_id)
            )
            if not desafio.esta_activo:
                return

            # También para los ficticios: si no, el reenvío delataría cuáles son.
            codigo = generar_codigo_otp()
            desafio.codigo_hash = make_password(codigo)
            desafio.ultimo_envio_en = timezone.now()
            desafio.save(update_fields=["codigo_hash", "ultimo_envio_en"])
            _programar_envio_codigo(desafio, codigo)
    except DesafioAccesoPublicoTurnos.DoesNotExist:
        return
    except DatabaseError as error:
        _registrar_fallo_db("otp_resend", error)
        raise ProteccionPublicaNoDisponible() from error


def reenviar_codigo_acceso_publico(request):
    desafio = obtener_desafio_pendiente(request)

    if not desafio:
        return MENSAJE_SOLICITUD_GENERICA

    ip_hash = hash_valor_publico(obtener_ip_cliente(request), "ip")
    limite_ip = incrementar_limite(
        "reenvio_ip",
        ip_hash,
        settings.TURNOS_PUBLIC_ACCESS_IP_LIMIT,
        settings.TURNOS_PUBLIC_RESEND_WINDOW_SECONDS,
    )
    limite_dni = incrementar_limite(
        "reenvio_dni",
        desafio.dni_hash or hash_valor_publico("sin-dni", "dni"),
        settings.TURNOS_PUBLIC_RESEND_LIMIT,
        settings.TURNOS_PUBLIC_RESEND_WINDOW_SECONDS,
    )

    ahora = timezone.now()
    en_cooldown = desafio.ultimo_envio_en and ahora - desafio.ultimo_envio_en < timedelta(
        seconds=settings.TURNOS_PUBLIC_RESEND_SECONDS
    )

    if not limite_ip.permitido or not limite_dni.permitido or en_cooldown:
        return MENSAJE_SOLICITUD_GENERICA

    _regenerar_y_programar_codigo(desafio.pk)
    return MENSAJE_SOLICITUD_GENERICA


def obtener_desafio_pendiente(request):
    desafio_id = request.session.get(PUBLIC_ACCESS_PENDING_CHALLENGE_KEY)

    if not desafio_id:
        return None

    try:
        return DesafioAccesoPublicoTurnos.objects.select_related("paciente").get(pk=desafio_id)
    except (DesafioAccesoPublicoTurnos.DoesNotExist, ValueError, TypeError):
        return None
    except DatabaseError as error:
        _registrar_fallo_db("otp_read", error)
        raise ProteccionPublicaNoDisponible() from error


def validar_codigo_acceso_publico(request, codigo):
    try:
        with transaction.atomic():
            return _validar_codigo_acceso_publico_persistente(request, codigo)
    except DatabaseError as error:
        _registrar_fallo_db("otp_verify", error)
        raise ProteccionPublicaNoDisponible() from error


def _validar_codigo_acceso_publico_persistente(request, codigo):
    desafio = obtener_desafio_pendiente(request)

    if not desafio or not desafio.esta_activo:
        return ResultadoValidacionOTP(False)

    if desafio.intentos_fallidos >= settings.TURNOS_PUBLIC_OTP_ATTEMPTS:
        desafio.invalidar()
        desafio.save(update_fields=["invalidado_en"])
        return ResultadoValidacionOTP(False)

    if not check_password(codigo, desafio.codigo_hash):
        desafio.intentos_fallidos += 1

        if desafio.intentos_fallidos >= settings.TURNOS_PUBLIC_OTP_ATTEMPTS:
            desafio.invalidar()
            desafio.save(update_fields=["intentos_fallidos", "invalidado_en"])
        else:
            desafio.save(update_fields=["intentos_fallidos"])

        return ResultadoValidacionOTP(False)

    if not desafio.paciente_id or not desafio.paciente.activo:
        desafio.invalidar()
        desafio.save(update_fields=["invalidado_en"])
        return ResultadoValidacionOTP(False)

    ahora = timezone.now()
    desafio.validado_en = ahora
    desafio.save(update_fields=["validado_en"])

    paciente = desafio.paciente

    if paciente.email and paciente.email_verificado_en is None:
        paciente.email_verificado_en = ahora
        paciente.save(update_fields=["email_verificado_en", "actualizado_en"])

    request.session.cycle_key()
    request.session[PUBLIC_ACCESS_SESSION_KEY] = {
        "paciente_id": desafio.paciente_id,
        "desafio_id": str(desafio.id),
        "validado_en": ahora.isoformat(),
    }
    request.session.pop(PUBLIC_ACCESS_PENDING_CHALLENGE_KEY, None)
    request.session.pop(PUBLIC_ACTION_TOKENS_SESSION_KEY, None)
    request.session.set_expiry(settings.TURNOS_PUBLIC_SESSION_SECONDS)
    request.session.modified = True

    return ResultadoValidacionOTP(True, paciente_id=desafio.paciente_id, desafio_id=str(desafio.id))


def cerrar_acceso_publico(request):
    request.session.pop(PUBLIC_ACCESS_SESSION_KEY, None)
    request.session.pop(PUBLIC_ACCESS_PENDING_CHALLENGE_KEY, None)
    request.session.pop(PUBLIC_ACTION_TOKENS_SESSION_KEY, None)
    request.session.modified = True


def generar_permisos_para_turnos(request, paciente_id, turnos):
    try:
        with transaction.atomic():
            acciones_por_turno, tokens_session = _generar_permisos_persistentes(
                paciente_id,
                turnos,
            )
    except DatabaseError as error:
        _registrar_fallo_db("public_actions_create", error)
        raise ProteccionPublicaNoDisponible() from error

    request.session[PUBLIC_ACTION_TOKENS_SESSION_KEY] = tokens_session
    request.session.modified = True
    return acciones_por_turno


def _generar_permisos_persistentes(paciente_id, turnos):
    ahora = timezone.now()
    acciones_por_turno: dict[int, dict[str, AccionPublicaTurno]] = {}
    tokens_session = {}

    for turno in turnos:
        acciones_por_turno[turno.pk] = {}

        for tipo_accion in _tipos_accion_para_turno(turno):
            AccionPublicaTurno.objects.filter(
                paciente_id=paciente_id,
                turno=turno,
                tipo_accion=tipo_accion,
                utilizado_en__isnull=True,
                revocado_en__isnull=True,
            ).update(revocado_en=ahora)

            token = generar_token_accion()
            accion = AccionPublicaTurno.objects.create(
                paciente_id=paciente_id,
                turno=turno,
                tipo_accion=tipo_accion,
                token_hash=hash_token_accion(token),
                version_turno=turno.version_publica,
                expira_en=ahora + timedelta(seconds=settings.TURNOS_PUBLIC_ACTION_TOKEN_SECONDS),
            )
            acciones_por_turno[turno.pk][tipo_accion] = accion
            tokens_session[str(accion.id)] = token

    return acciones_por_turno, tokens_session


def turno_ya_comenzo(turno):
    ahora = timezone.localtime()
    return (turno.fecha, turno.hora_inicio) < (ahora.date(), ahora.time())


def _tipos_accion_para_turno(turno):
    acciones = [] if turno_ya_comenzo(turno) else [AccionPublicaTurno.TipoAccion.CANCELAR]

    if turno.estado == Turno.Estado.PENDIENTE:
        acciones.append(AccionPublicaTurno.TipoAccion.REPROGRAMAR)

    return acciones


def obtener_token_accion_desde_session(request, accion_id):
    return request.session.get(PUBLIC_ACTION_TOKENS_SESSION_KEY, {}).get(str(accion_id), "")


def validar_accion_publica_sin_consumir(accion_id, token, paciente_id, tipo_accion):
    try:
        accion = AccionPublicaTurno.objects.select_related("turno", "paciente").get(pk=accion_id)
    except (AccionPublicaTurno.DoesNotExist, ValueError, TypeError, ValidationError):
        return None
    except DatabaseError as error:
        _registrar_fallo_db("public_action_read", error)
        raise ProteccionPublicaNoDisponible() from error

    if not _accion_publica_valida(accion, token, paciente_id, tipo_accion):
        return None

    return accion


def cancelar_turno_publico_seguro(accion_id, token, paciente_id, motivo_cancelacion):
    referencia = _obtener_referencia_accion(accion_id)
    if referencia is None:
        return False

    try:
        with transaction.atomic():
            bloquear_agendas_de_turnos([(referencia.odontologo_id, referencia.fecha)])
            turno = (
                Turno.objects.select_for_update()
                .select_related("paciente", "odontologo", "odontologo__usuario")
                .get(pk=referencia.turno_id)
            )
            if turno.odontologo_id != referencia.odontologo_id or turno.fecha != referencia.fecha:
                return False

            # Las solicitudes se bloquean antes que las acciones públicas en todos los flujos.
            SolicitudTurnoPublica.objects.select_for_update().filter(turno_id=turno.pk).first()
            accion = _obtener_accion_bloqueada(accion_id)
            if accion is None or accion.turno_id != turno.pk:
                return False

            if not _accion_publica_valida(
                accion,
                token,
                paciente_id,
                AccionPublicaTurno.TipoAccion.CANCELAR,
                turno=turno,
            ):
                return False

            if turno.estado not in [Turno.Estado.PENDIENTE, Turno.Estado.CONFIRMADO]:
                return False

            if turno_ya_comenzo(turno):
                return False

            cancelar_turno(
                turno,
                motivo_cancelacion_paciente=motivo_cancelacion,
                agenda_ya_bloqueada=True,
            )
            _consumir_accion(accion)
            revocar_acciones_publicas_de_turno(turno)
            return True
    except DatabaseError as error:
        _registrar_fallo_db("public_cancel", error)
        raise ProteccionPublicaNoDisponible() from error


def reprogramar_turno_publico_seguro(accion_id, token, paciente_id, datos):
    referencia = _obtener_referencia_accion(accion_id)
    if referencia is None:
        return False, None

    try:
        with transaction.atomic():
            bloquear_agendas_de_turnos(
                [
                    (referencia.odontologo_id, referencia.fecha),
                    (referencia.odontologo_id, datos["fecha"]),
                ]
            )

            # Sin `of` también bloquea al paciente: así no reserva a la vez otro turno simultáneo.
            turno = (
                Turno.objects.select_for_update()
                .select_related("paciente", "odontologo", "odontologo__usuario")
                .get(pk=referencia.turno_id)
            )
            if turno.odontologo_id != referencia.odontologo_id or turno.fecha != referencia.fecha:
                return False, None

            accion = _obtener_accion_bloqueada(accion_id)
            if accion is None or accion.turno_id != turno.pk:
                return False, None

            if not _accion_publica_valida(
                accion,
                token,
                paciente_id,
                AccionPublicaTurno.TipoAccion.REPROGRAMAR,
                turno=turno,
            ):
                return False, None

            if turno.estado != Turno.Estado.PENDIENTE:
                return False, None

            datos = _validar_nuevo_horario_publico(turno, datos)
            turno = reprogramar_turno(turno, datos, agenda_ya_bloqueada=True)
            _consumir_accion(accion)
            revocar_acciones_publicas_de_turno(turno)
            return True, turno
    except DatabaseError as error:
        _registrar_fallo_db("public_reschedule", error)
        raise ProteccionPublicaNoDisponible() from error


def _validar_nuevo_horario_publico(turno, datos):
    """Valida el horario elegido con la agenda ya bloqueada y devuelve los datos a guardar."""
    datos = {**datos, "duracion_minutos": turno.duracion_minutos}
    validar_intervalo_reserva_publica(
        datos["fecha"],
        datos["hora_inicio"],
        turno.duracion_minutos,
    )
    horarios = obtener_horarios_publicos_disponibles(
        odontologo=turno.odontologo,
        fecha=datos["fecha"],
        duracion_minutos=turno.duracion_minutos,
        turno_excluido=turno,
    )
    if datos["hora_inicio"] not in horarios:
        raise ValidationError("Ese horario ya no está disponible. Elegí otro horario.")

    if obtener_turno_simultaneo_del_paciente(
        turno.paciente,
        datos["fecha"],
        datos["hora_inicio"],
        turno.duracion_atencion_efectiva_minutos,
        turno_excluido=turno,
    ):
        raise ValidationError("Ya tenés otro turno a esa hora. Elegí otro horario.")

    return datos


def _obtener_accion_bloqueada(accion_id):
    try:
        return (
            AccionPublicaTurno.objects.select_for_update()
            .select_related("paciente")
            .get(pk=accion_id)
        )
    except (AccionPublicaTurno.DoesNotExist, ValueError, TypeError):
        return None


def _accion_publica_valida(accion, token, paciente_id, tipo_accion, *, turno=None):
    if accion is None or not token:
        return False

    if not accion.esta_activa:
        return False

    if accion.paciente_id != paciente_id or accion.tipo_accion != tipo_accion:
        return False

    if not accion.paciente.activo:
        return False

    turno = turno or accion.turno

    if turno.paciente_id != paciente_id:
        return False

    if turno.version_publica != accion.version_turno:
        return False

    return constant_time_compare(hash_token_accion(token), accion.token_hash)


def _consumir_accion(accion):
    accion.utilizado_en = timezone.now()
    accion.save(update_fields=["utilizado_en"])


def revocar_acciones_publicas_de_turno(turno):
    AccionPublicaTurno.objects.filter(
        turno=turno,
        utilizado_en__isnull=True,
        revocado_en__isnull=True,
    ).update(revocado_en=timezone.now())


def _obtener_referencia_accion(accion_id):
    try:
        referencia = (
            AccionPublicaTurno.objects.filter(pk=accion_id)
            .values("turno_id", "turno__odontologo_id", "turno__fecha")
            .first()
        )
    except (ValueError, TypeError, ValidationError):
        return None
    except DatabaseError as error:
        _registrar_fallo_db("public_action_reference", error)
        raise ProteccionPublicaNoDisponible() from error

    if not referencia:
        return None

    return ReferenciaAccionPublica(
        turno_id=referencia["turno_id"],
        odontologo_id=referencia["turno__odontologo_id"],
        fecha=referencia["turno__fecha"],
    )


def _registrar_fallo_db(operacion, error):
    logger.warning(
        "Protección pública no disponible. operation=%s error_type=%s",
        operacion,
        error.__class__.__name__,
    )
