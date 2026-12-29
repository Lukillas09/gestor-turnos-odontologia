from datetime import timedelta

from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from turnos.models import Turno

from ..models import PacienteOdontologo, RetornoPaciente

MAXIMO_AVISOS = 2
DIAS_TURNOS_SIN_DEFINIR = 30


def retornos_activos(odontologo):
    """Retornos vigentes del odontólogo, solo de pacientes que hoy puede atender y avisar."""
    proximo_turno = Turno.objects.filter(
        paciente=OuterRef("paciente"),
        odontologo=odontologo,
        fecha__gte=timezone.localdate(),
        estado__in=[Turno.Estado.PENDIENTE, Turno.Estado.CONFIRMADO],
    ).order_by("fecha", "hora_inicio")
    # Si vino y no se registró el tratamiento nuevo, el aviso viejo sigue: la tarjeta lo advierte.
    ultimo_turno = (
        Turno.objects.filter(
            paciente=OuterRef("paciente"),
            odontologo=odontologo,
            fecha__gt=OuterRef("fecha_tratamiento"),
            fecha__lt=timezone.localdate(),
            estado=Turno.Estado.CONFIRMADO,
        )
        .exclude(retornos__estado=RetornoPaciente.Estado.AUSENTE)
        .order_by("-fecha", "-hora_inicio", "-pk")
    )
    return (
        RetornoPaciente.objects.filter(
            _con_asociacion_activa(odontologo),
            odontologo=odontologo,
            estado=RetornoPaciente.Estado.ACTIVO,
            paciente__activo=True,
            paciente__acepta_avisos_retorno=True,
        )
        .select_related("paciente", "tratamiento")
        .annotate(
            proximo_turno=Subquery(proximo_turno.values("fecha")[:1]),
            ultimo_turno=Subquery(ultimo_turno.values("fecha")[:1]),
            ultimo_turno_id=Subquery(ultimo_turno.values("pk")[:1]),
        )
        .order_by("fecha_retorno", "pk")
    )


def retornos_por_citar(odontologo):
    return _retornos_a_la_vista(odontologo).filter(avisos__lt=MAXIMO_AVISOS)


def retornos_sin_respuesta(odontologo):
    return _retornos_a_la_vista(odontologo).filter(avisos__gte=MAXIMO_AVISOS)


def retornos_programados(odontologo):
    return retornos_activos(odontologo).filter(
        Q(mostrar_desde__gt=timezone.localdate()) | Q(proximo_turno__isnull=False)
    )


def retornos_avisados_hoy(odontologo):
    return retornos_activos(odontologo).filter(
        ultimo_aviso_en__date=timezone.localdate(),
        proximo_turno__isnull=True,
    )


def turnos_sin_definir(odontologo):
    """Turnos confirmados que ya pasaron y todavía no dicen si el paciente tiene que volver."""
    ahora = timezone.localtime()
    hoy = ahora.date()
    return (
        Turno.objects.filter(
            Q(fecha__lt=hoy) | Q(fecha=hoy, hora_inicio__lte=ahora.time()),
            _con_asociacion_activa(odontologo),
            ~Exists(RetornoPaciente.objects.filter(turno=OuterRef("pk"))),
            odontologo=odontologo,
            estado=Turno.Estado.CONFIRMADO,
            fecha__gte=hoy - timedelta(days=DIAS_TURNOS_SIN_DEFINIR),
            paciente__activo=True,
            paciente__acepta_avisos_retorno=True,
        )
        .select_related("paciente")
        .order_by("-fecha", "-hora_inicio")
    )


def _retornos_a_la_vista(odontologo):
    return retornos_activos(odontologo).filter(
        mostrar_desde__lte=timezone.localdate(),
        proximo_turno__isnull=True,
    )


def _con_asociacion_activa(odontologo):
    return Exists(
        PacienteOdontologo.objects.filter(
            paciente=OuterRef("paciente"),
            odontologo=odontologo,
            activo=True,
        )
    )
