from django.utils import timezone

from .domain import (
    A_TRATAR,
    ARCADAS_PERMANENTES,
    ARCADAS_TEMPORALES,
    CARAS,
    EXISTENTE,
    PIEZAS_TEMPORALES,
    REALIZADO,
    SITUACIONES,
    TIPOS,
    calcular_vigentes,
    caras_por_posicion,
    es_superior,
    nombre_cara,
    quita_pieza,
    siglas_caras,
)
from .models import EstadoDental, RegistroDental

EDAD_FIN_RECAMBIO = 13
POLIGONOS_CARAS = {
    "arriba": "3,0 37,0 28,9 12,9",
    "derecha": "37,0 37,34 28,25 28,9",
    "abajo": "3,34 37,34 28,25 12,25",
    "izquierda": "3,0 12,9 12,25 3,34",
    "centro": "12,9 28,9 28,25 12,25",
}


def registros_finalizados(paciente):
    """Registros de asientos finalizados, del más viejo al más nuevo.

    Un borrador todavía puede cambiar, así que no forma parte del estado de la boca.
    """
    registros = (
        RegistroDental.objects.filter(historia__paciente=paciente, historia__borrador=False)
        .select_related(
            "anterior", "historia", "historia__odontologo", "historia__odontologo__usuario"
        )
        .order_by("historia__numero_asiento", "pk")
    )
    # Si en la misma atención se saca la pieza y se coloca un implante, la salida va primero.
    return sorted(
        registros,
        key=lambda registro: (
            registro.historia.numero_asiento,
            not quita_pieza(registro.tipo, registro.situacion),
        ),
    )


def construir_arcadas(vigentes, piezas_con_detalle=()):
    """Las dos denticiones listas para dibujar."""
    return {
        "permanentes": _dibujar(ARCADAS_PERMANENTES, vigentes, piezas_con_detalle),
        "temporales": _dibujar(ARCADAS_TEMPORALES, vigentes, piezas_con_detalle),
    }


def _dibujar(arcadas, vigentes, piezas_con_detalle):
    return [
        {
            "nombre": nombre,
            "piezas": [
                _dibujar_pieza(pieza, vigentes.get(pieza, []), pieza in piezas_con_detalle)
                for pieza in piezas
            ],
        }
        for nombre, piezas in arcadas
    ]


def _dibujar_pieza(pieza, registros, tiene_detalle):
    caras = []
    for posicion, cara in caras_por_posicion(pieza).items():
        situaciones = {registro.situacion for registro in registros if cara in registro.caras}
        caras.append(
            {
                "codigo": cara,
                "nombre": nombre_cara(pieza, cara),
                "puntos": POLIGONOS_CARAS[posicion],
                "hecho": bool(situaciones & {EXISTENTE, REALIZADO}),
                "a_tratar": A_TRATAR in situaciones,
            }
        )
    marcas = {}
    for registro in registros:
        estado = "a_tratar" if registro.situacion == A_TRATAR else "hecho"
        if marcas.get(registro.tipo) != "a_tratar":
            marcas[registro.tipo] = estado
    return {
        "numero": pieza,
        "superior": es_superior(pieza),
        "caras": caras,
        "marcas": marcas,
        "falta": any(quita_pieza(registro.tipo, registro.situacion) for registro in registros),
        "resumen": "; ".join(
            f"{registro.descripcion}, {registro.get_situacion_display().lower()}"
            for registro in registros
        ),
        "tiene_detalle": tiene_detalle,
    }


def agrupar_por_pieza(registros):
    """Historial por pieza, con lo más reciente primero."""
    historial = {}
    for registro in reversed(registros):
        historial.setdefault(registro.pieza, []).append(registro)
    return dict(sorted(historial.items()))


def mostrar_temporales(paciente, vigentes):
    if any(pieza in vigentes for pieza in PIEZAS_TEMPORALES):
        return True
    nacimiento = paciente.fecha_nacimiento
    if nacimiento is None:
        return False
    hoy = timezone.localdate()
    limite = (hoy.year - EDAD_FIN_RECAMBIO, hoy.month, hoy.day)
    return limite < (nacimiento.year, nacimiento.month, nacimiento.day)


def estados_version_anterior(paciente):
    return EstadoDental.objects.filter(odontograma__paciente=paciente).select_related(
        "odontologo", "odontologo__usuario"
    )


def contexto_editor(paciente):
    """Dibujo y datos del editor. La única lógica del navegador es mostrar y ocultar."""
    vigentes = calcular_vigentes(registros_finalizados(paciente))
    return {
        "arcadas": construir_arcadas(vigentes),
        "abrir_temporales": mostrar_temporales(paciente, vigentes),
        "datos_editor": {
            "tipos": {
                codigo: {
                    "nombre": tipo.nombre,
                    "situaciones": tipo.situaciones,
                    "porCara": tipo.por_cara,
                    "sinPieza": tipo.sin_pieza,
                    "resultados": tipo.resultados,
                    "quitaPieza": [s for s in tipo.situaciones if quita_pieza(codigo, s)],
                }
                for codigo, tipo in TIPOS.items()
            },
            "situaciones": SITUACIONES,
            "ordenCaras": "".join(CARAS),
            "vigentes": [
                {
                    "id": registro.pk,
                    "pieza": registro.pieza,
                    "tipo": registro.tipo,
                    "situacion": registro.situacion,
                    "caras": registro.caras,
                    "siglas": siglas_caras(registro.pieza, registro.caras),
                    "observacion": registro.observacion,
                    "asiento": registro.historia.numero_asiento,
                    "fecha": f"{registro.historia.fecha:%d/%m/%Y}",
                }
                for registros in vigentes.values()
                for registro in registros
            ],
        },
    }


def registros_desde_snapshot(snapshot):
    """Registros de una versión sellada, solo para mostrarlos. No se guardan."""
    return [
        RegistroDental(
            pieza=datos["pieza"],
            tipo=datos["tipo"],
            situacion=datos["situacion"],
            caras=datos["caras"],
            observacion=datos["observacion"],
        )
        for datos in snapshot.get("registros_dentales", [])
    ]


def registros_para_editor(historia):
    return [
        {
            "pieza": registro.pieza,
            "tipo": registro.tipo,
            "situacion": registro.situacion,
            "caras": registro.caras,
            "observacion": registro.observacion,
            "anterior": registro.anterior_id,
        }
        for registro in historia.registros_dentales.all()
    ]
