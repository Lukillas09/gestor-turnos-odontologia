from calendar import monthrange
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from historias.access_policy import puede_modificar_datos_clinicos_de_paciente
from turnos.models import Turno
from usuarios.roles import obtener_odontologo_del_usuario

from ..models import Paciente, RetornoPaciente, TratamientoRetorno
from .selectors import retornos_activos, turnos_sin_definir
from .whatsapp import normalizar_celular

DIAS_ANTICIPACION = 15
DIAS_ENTRE_AVISOS = 15
# Plazos de partida: cada odontólogo los revisa y los cambia.
TRATAMIENTOS_SUGERIDOS = (
    ("Botox", 4),
    ("Ácido hialurónico", 9),
    ("Blanqueamiento", 12),
    ("Control", 6),
    ("Limpieza", 6),
)


def sumar_meses(fecha, meses):
    """El 31 de agosto más seis meses es el último día de febrero."""
    anio, mes = divmod(fecha.month - 1 + meses, 12)
    anio, mes = fecha.year + anio, mes + 1
    return fecha.replace(anio, mes, min(fecha.day, monthrange(anio, mes)[1]))


@transaction.atomic
def cargar_tratamientos_sugeridos(odontologo):
    if TratamientoRetorno.objects.filter(odontologo=odontologo).exists():
        raise ValidationError("Ya tenés tratamientos cargados.")
    for nombre, meses in TRATAMIENTOS_SUGERIDOS:
        TratamientoRetorno.objects.create(odontologo=odontologo, nombre=nombre, meses=meses)


@transaction.atomic
def registrar_retorno(
    *, paciente, usuario, tratamiento, fecha_tratamiento, fecha_retorno=None, turno=None
):
    """Guarda cuándo conviene que vuelva; reemplaza el aviso anterior del mismo tratamiento."""
    paciente = Paciente.objects.select_for_update().get(pk=paciente.pk)
    odontologo = obtener_odontologo_del_usuario(usuario)
    if (
        not puede_modificar_datos_clinicos_de_paciente(usuario, paciente)
        or tratamiento.odontologo_id != odontologo.pk
    ):
        raise PermissionDenied("No tenés permiso para programar este paciente.")

    fecha_retorno = fecha_retorno or sumar_meses(fecha_tratamiento, tratamiento.meses)
    if fecha_tratamiento > timezone.localdate():
        raise ValidationError({"fecha_tratamiento": "La fecha no puede ser futura."})
    if fecha_retorno <= fecha_tratamiento:
        raise ValidationError({"fecha_retorno": "Tiene que ser posterior al tratamiento."})

    anterior = RetornoPaciente.objects.filter(
        paciente=paciente,
        odontologo=odontologo,
        tratamiento=tratamiento,
        estado=RetornoPaciente.Estado.ACTIVO,
    ).first()
    if anterior:
        if anterior.fecha_tratamiento > fecha_tratamiento:
            raise ValidationError(
                f"Ya hay un registro más nuevo de {tratamiento}, "
                f"del {anterior.fecha_tratamiento:%d/%m/%Y}."
            )
        anterior.estado = RetornoPaciente.Estado.REEMPLAZADO
        anterior.save(update_fields=["estado", "actualizado_en"])

    # Cargado desde la ficha o la historia: el turno de ese día también queda resuelto.
    turno = (
        turno
        or Turno.objects.filter(
            paciente=paciente,
            odontologo=odontologo,
            estado=Turno.Estado.CONFIRMADO,
            fecha=fecha_tratamiento,
        ).first()
    )
    return RetornoPaciente.objects.create(
        paciente=paciente,
        odontologo=odontologo,
        turno=turno,
        tratamiento=tratamiento,
        fecha_tratamiento=fecha_tratamiento,
        fecha_retorno=fecha_retorno,
        mostrar_desde=_primer_dia_de_aviso(fecha_retorno),
        creado_por=usuario,
    )


@transaction.atomic
def resolver_turno_sin_retorno(*, turno_id, usuario, estado):
    """Marca un turno pasado como "no hace falta que vuelva" o "no vino"."""
    if estado not in RetornoPaciente.ESTADOS_SIN_FECHA:
        raise ValidationError("Elegí una opción válida.")
    odontologo = obtener_odontologo_del_usuario(usuario)
    # El bloqueo evita dos constancias si se toca dos veces.
    Turno.objects.select_for_update().filter(pk=turno_id, odontologo=odontologo).first()
    turno = turnos_sin_definir(odontologo).filter(pk=turno_id).first()
    if turno is None:
        raise ValidationError("Ese turno ya estaba resuelto.")
    return RetornoPaciente.objects.create(
        paciente=turno.paciente,
        odontologo=odontologo,
        turno=turno,
        fecha_tratamiento=turno.fecha,
        estado=estado,
        creado_por=usuario,
    )


@transaction.atomic
def anotar_whatsapp_abierto(*, retorno_id, odontologo):
    """Anota el aviso y devuelve el retorno con el número listo para abrir WhatsApp."""
    retorno = _bloquear_retorno(retorno_id, odontologo)
    if retorno.proximo_turno:
        raise ValidationError(
            f"{retorno.paciente} ya tiene turno el {retorno.proximo_turno:%d/%m/%Y}."
        )
    numero = normalizar_celular(retorno.paciente.telefono)
    if not numero:
        raise ValidationError(f"Revisá el teléfono de {retorno.paciente}: falta algún dato.")

    # Volver a abrirlo el mismo día no cuenta como otro aviso.
    if not _avisado_hoy(retorno):
        retorno.avisos += 1
    retorno.ultimo_aviso_en = timezone.now()
    retorno.mostrar_desde = _no_antes_de_lo_previsto(
        retorno, timezone.localdate() + timedelta(days=DIAS_ENTRE_AVISOS)
    )
    retorno.save(update_fields=["avisos", "ultimo_aviso_en", "mostrar_desde", "actualizado_en"])
    return retorno, numero


@transaction.atomic
def deshacer_aviso(*, retorno_id, odontologo):
    retorno = _bloquear_retorno(retorno_id, odontologo)
    if not _avisado_hoy(retorno):
        raise ValidationError("Solo se puede deshacer un aviso de hoy.")
    retorno.avisos -= 1
    retorno.ultimo_aviso_en = None
    retorno.mostrar_desde = _no_antes_de_lo_previsto(retorno, timezone.localdate())
    retorno.save(update_fields=["avisos", "ultimo_aviso_en", "mostrar_desde", "actualizado_en"])
    return retorno


@transaction.atomic
def posponer_retorno(*, retorno_id, odontologo, hasta):
    retorno = _bloquear_retorno(retorno_id, odontologo)
    retorno.mostrar_desde = hasta
    # Es un pedido nuevo: si estaba en "Sin respuesta", vuelve a tener sus avisos.
    retorno.avisos = 0
    retorno.ultimo_aviso_en = None
    retorno.save(update_fields=["avisos", "ultimo_aviso_en", "mostrar_desde", "actualizado_en"])
    return retorno


@transaction.atomic
def descartar_retorno(*, retorno_id, odontologo):
    retorno = _bloquear_retorno(retorno_id, odontologo)
    retorno.estado = RetornoPaciente.Estado.DESCARTADO
    retorno.save(update_fields=["estado", "actualizado_en"])
    return retorno


def cambiar_preferencia_de_avisos(*, paciente, usuario, acepta):
    if not puede_modificar_datos_clinicos_de_paciente(usuario, paciente):
        raise PermissionDenied("No tenés permiso para modificar este paciente.")
    # Con update() un dato viejo mal cargado en la ficha no impide respetar el pedido.
    Paciente.objects.filter(pk=paciente.pk).update(
        acepta_avisos_retorno=acepta,
        actualizado_en=timezone.now(),
    )


def _bloquear_retorno(retorno_id, odontologo):
    RetornoPaciente.objects.select_for_update().filter(pk=retorno_id, odontologo=odontologo).first()
    retorno = retornos_activos(odontologo).filter(pk=retorno_id).first()
    if retorno is None:
        raise RetornoPaciente.DoesNotExist
    return retorno


def _primer_dia_de_aviso(fecha_retorno):
    return fecha_retorno - timedelta(days=DIAS_ANTICIPACION)


def _no_antes_de_lo_previsto(retorno, fecha):
    """Escribirle antes de tiempo, desde "Programados", no adelanta el aviso."""
    return max(fecha, _primer_dia_de_aviso(retorno.fecha_retorno))


def _avisado_hoy(retorno):
    return bool(
        retorno.ultimo_aviso_en
        and timezone.localdate(retorno.ultimo_aviso_en) == timezone.localdate()
    )
