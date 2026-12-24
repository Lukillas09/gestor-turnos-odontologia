from itertools import groupby
from operator import attrgetter

from django.core.exceptions import ValidationError

from .models import TipoTurno, TipoTurnoOdontologo, Turno

MENSAJE_MOTIVO_NO_DISPONIBLE = "El motivo elegido ya no está disponible para este profesional."


def _configuraciones_tipos_reservables_publicamente():
    return TipoTurnoOdontologo.objects.filter(
        odontologo__activo=True,
        activo=True,
        reserva_publica=True,
        tipo_turno__activo=True,
        tipo_turno__visible_publicamente=True,
    )


def configuraciones_tipos_publicos(odontologo):
    return (
        _configuraciones_tipos_reservables_publicamente()
        .select_related("tipo_turno", "odontologo")
        .filter(odontologo=odontologo)
        .order_by("tipo_turno__orden_publico", "tipo_turno__nombre", "pk")
    )


def tipos_turno_publicos():
    """Tipos que al menos un odontólogo activo ofrece para reserva pública."""
    return TipoTurno.objects.filter(
        pk__in=_configuraciones_tipos_reservables_publicamente().values("tipo_turno_id")
    ).order_by("orden_publico", "nombre", "pk")


def motivos_publicos_con_duracion():
    """Motivos de la portada; `odontologo_id` solo si los atiende un único profesional."""
    configuraciones = (
        _configuraciones_tipos_reservables_publicamente()
        .select_related("tipo_turno")
        .order_by("tipo_turno__orden_publico", "tipo_turno__nombre", "tipo_turno_id")
    )
    motivos = []
    for tipo_turno, grupo in groupby(configuraciones, key=attrgetter("tipo_turno")):
        grupo = list(grupo)
        duraciones = [configuracion.duracion_atencion_minutos for configuracion in grupo]
        motivos.append(
            {
                "tipo_turno": tipo_turno,
                "duracion_minima": min(duraciones),
                "duracion_maxima": max(duraciones),
                "odontologo_id": grupo[0].odontologo_id if len(grupo) == 1 else None,
            }
        )
    return motivos


def obtener_configuracion_tipo_publica(odontologo, tipo_turno, *, bloquear=False):
    queryset = configuraciones_tipos_publicos(odontologo)
    if bloquear:
        queryset = queryset.select_for_update(of=("self",))

    tipo_turno_id = getattr(tipo_turno, "pk", tipo_turno)
    if not tipo_turno_id:
        return None
    try:
        return queryset.filter(tipo_turno_id=tipo_turno_id).first()
    except (TypeError, ValueError):
        return None


def resolver_tipo_turno_publico(odontologo, tipo_turno, *, bloquear=False):
    """Configuración del motivo elegido; None si el profesional no ofrece motivos.

    El motivo es obligatorio solo para quien tiene motivos publicados.
    """
    configuracion = obtener_configuracion_tipo_publica(odontologo, tipo_turno, bloquear=bloquear)
    if configuracion:
        return configuracion
    if tipo_turno:
        raise ValidationError(MENSAJE_MOTIVO_NO_DISPONIBLE, code="tipo_turno_invalido")
    if configuraciones_tipos_publicos(odontologo).exists():
        raise ValidationError(
            "Elegí el motivo de la visita para ver horarios.",
            code="sin_tipo_turno",
        )
    return None


def duraciones_por_modulos(odontologo, configuracion_tipo=None):
    """(atención visible, tiempo bloqueado) de un turno público en la agenda por módulos."""
    if configuracion_tipo is None:
        return odontologo.duracion_turno_minutos, odontologo.duracion_turno_minutos
    return (
        configuracion_tipo.duracion_atencion_minutos,
        configuracion_tipo.cantidad_modulos * configuracion_tipo.odontologo.duracion_turno_minutos,
    )


def aplicar_snapshot_interno(turno, configuracion_tipo=None):
    turno.algoritmo_horario_version = ""
    turno.clasificacion_horario = Turno.ClasificacionHorario.INTERNO
    turno.puntaje_horario = None

    if configuracion_tipo is None:
        turno.tipo_turno = None
        turno.tipo_turno_nombre_snapshot = ""
        turno.duracion_atencion_minutos = None
        turno.margen_posterior_minutos_snapshot = 0
        return turno

    turno.tipo_turno = configuracion_tipo.tipo_turno
    turno.tipo_turno_nombre_snapshot = configuracion_tipo.tipo_turno.nombre
    turno.duracion_atencion_minutos = configuracion_tipo.duracion_atencion_minutos
    turno.margen_posterior_minutos_snapshot = configuracion_tipo.margen_posterior_minutos
    turno.duracion_minutos = configuracion_tipo.duracion_bloqueada_minutos
    return turno
