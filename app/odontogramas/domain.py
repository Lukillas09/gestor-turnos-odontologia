"""Reglas del odontograma: piezas FDI, caras, tipos de registro y qué sigue vigente.

No depende de la base de datos. La interfaz recibe este catálogo desde el servidor.
"""

from dataclasses import dataclass

EXISTENTE = "existente"
A_TRATAR = "a_tratar"
REALIZADO = "realizado"
RETIRADO = "retirado"

SITUACIONES = {
    A_TRATAR: "A tratar",
    REALIZADO: "Realizado",
    EXISTENTE: "Ya existía",
    RETIRADO: "Quitado",
}

# Orden en que se escriben las siglas de una marca: "MOD", "OV".
CARAS = ("M", "O", "D", "V", "L")


def _hemiarcada(cuadrante, cantidad):
    return tuple(cuadrante * 10 + posicion for posicion in range(1, cantidad + 1))


# Como se ve al paciente de frente: su derecha queda a la izquierda de la pantalla.
ARCADAS_PERMANENTES = (
    ("Superior derecha", _hemiarcada(1, 8)[::-1]),
    ("Superior izquierda", _hemiarcada(2, 8)),
    ("Inferior derecha", _hemiarcada(4, 8)[::-1]),
    ("Inferior izquierda", _hemiarcada(3, 8)),
)
ARCADAS_TEMPORALES = (
    ("Superior derecha", _hemiarcada(5, 5)[::-1]),
    ("Superior izquierda", _hemiarcada(6, 5)),
    ("Inferior derecha", _hemiarcada(8, 5)[::-1]),
    ("Inferior izquierda", _hemiarcada(7, 5)),
)
PIEZAS_TEMPORALES = tuple(pieza for _, piezas in ARCADAS_TEMPORALES for pieza in piezas)
PIEZAS_FDI = tuple(pieza for _, piezas in ARCADAS_PERMANENTES for pieza in piezas) + (
    PIEZAS_TEMPORALES
)


def es_superior(pieza):
    return pieza // 10 in (1, 2, 5, 6)


def es_derecha(pieza):
    return pieza // 10 in (1, 4, 5, 8)


def es_anterior(pieza):
    return pieza % 10 <= 3


def caras_por_posicion(pieza):
    """Qué cara va en cada lado del dibujo.

    Mesial mira siempre a la línea media y vestibular hacia afuera de la boca, así que la
    ubicación cambia según el cuadrante.
    """
    superior = es_superior(pieza)
    derecha = es_derecha(pieza)
    return {
        "arriba": "V" if superior else "L",
        "derecha": "M" if derecha else "D",
        "abajo": "L" if superior else "V",
        "izquierda": "D" if derecha else "M",
        "centro": "O",
    }


def nombre_cara(pieza, cara):
    return {
        "M": "mesial",
        "D": "distal",
        "V": "vestibular",
        "L": "palatina" if es_superior(pieza) else "lingual",
        "O": "incisal" if es_anterior(pieza) else "oclusal",
    }[cara]


def siglas_caras(pieza, caras):
    """Siglas como las escribe el odontólogo: P en superiores e I en anteriores."""
    return "".join(nombre_cara(pieza, cara)[0].upper() for cara in caras)


def normalizar_caras(caras):
    """Ordena las caras y descarta repetidas. Una cara desconocida es un error."""
    recibidas = set(caras or "")
    if recibidas - set(CARAS):
        raise ValueError("Hay una cara dental que no es válida.")
    return "".join(cara for cara in CARAS if cara in recibidas)


@dataclass(frozen=True)
class TipoRegistro:
    nombre: str
    situaciones: tuple[str, ...]
    por_cara: bool = False
    # Con qué se puede dar por hecho cuando estaba "a tratar".
    resultados: tuple[str, ...] = ()
    # Se puede registrar aunque la pieza natural no esté.
    sin_pieza: bool = False


_TODAS = (A_TRATAR, REALIZADO, EXISTENTE)

TIPOS = {
    "caries": TipoRegistro("Caries", (A_TRATAR,), True, ("obturacion", "corona")),
    "obturacion": TipoRegistro("Obturación", _TODAS, True, ("obturacion",)),
    "fractura": TipoRegistro("Fractura", (A_TRATAR,), True, ("obturacion", "corona")),
    "sellador": TipoRegistro("Sellador", _TODAS, True, ("sellador",)),
    "endodoncia": TipoRegistro("Tratamiento de conducto", _TODAS, resultados=("endodoncia",)),
    "corona": TipoRegistro("Corona", _TODAS, resultados=("corona",)),
    "extraccion": TipoRegistro("Extracción", (A_TRATAR, REALIZADO), resultados=("extraccion",)),
    "ausente": TipoRegistro("Pieza ausente", (EXISTENTE,)),
    "implante": TipoRegistro("Implante", _TODAS, resultados=("implante",), sin_pieza=True),
    "protesis_fija": TipoRegistro(
        "Prótesis fija", _TODAS, resultados=("protesis_fija",), sin_pieza=True
    ),
    "protesis_removible": TipoRegistro(
        "Prótesis removible", _TODAS, resultados=("protesis_removible",), sin_pieza=True
    ),
}


def quita_pieza(tipo, situacion):
    """Después de este registro la pieza natural ya no está en la boca."""
    return tipo == "ausente" or (tipo == "extraccion" and situacion == REALIZADO)


def calcular_vigentes(registros):
    """Agrupa por pieza lo que sigue valiendo.

    Los registros llegan en orden cronológico. Se descarta lo que otro registro dio por hecho o
    quitó, y una pieza ausente o extraída deja sin efecto lo que tenía antes.
    """
    registros = list(registros)
    cerrados = {registro.anterior_id for registro in registros if registro.anterior_id}
    vigentes = {}

    for registro in registros:
        if registro.situacion == RETIRADO or registro.pk in cerrados:
            continue
        if quita_pieza(registro.tipo, registro.situacion):
            vigentes[registro.pieza] = [registro]
        else:
            vigentes.setdefault(registro.pieza, []).append(registro)

    return vigentes
