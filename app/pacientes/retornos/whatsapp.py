import re
from urllib.parse import quote

PAIS_ARGENTINA = "54"
# Con "15" en el medio, el número tiene código de área (2 a 4 cifras) + 15 + abonado.
PATRON_AREA_CON_15 = re.compile(r"^(11|[23][0-9]{2,3})15([0-9]+)$")
PATRON_NACIONAL = re.compile(r"^(11|[23][0-9])[0-9]{8}$")


def normalizar_celular(telefono):
    """Número para wa.me, o "" si hay alguna duda.

    Un número mal adivinado le manda datos de salud a un desconocido: ante la duda se pide
    revisar el teléfono. WhatsApp pide 54 + 9 + código de área + abonado, sin 0 ni 15.
    """
    telefono = str(telefono or "").strip()
    if not re.fullmatch(r"[0-9\s+().\-]+", telefono) or "+" in telefono[1:]:
        return ""

    digitos = re.sub(r"[^0-9]", "", telefono)
    es_internacional = telefono.startswith("+") or digitos.startswith("00")
    if digitos.startswith("00"):
        digitos = digitos[2:]

    # Ningún código de área argentino empieza con 5: "54..." siempre es el país.
    if digitos.startswith(PAIS_ARGENTINA) and (es_internacional or len(digitos) >= 12):
        digitos = digitos[2:].removeprefix("9")
    elif es_internacional:
        return digitos if 8 <= len(digitos) <= 15 and digitos[0] != "0" else ""

    digitos = digitos.removeprefix("0")
    if len(digitos) == 12 and (con_15 := PATRON_AREA_CON_15.match(digitos)):
        digitos = "".join(con_15.groups())

    return f"{PAIS_ARGENTINA}9{digitos}" if PATRON_NACIONAL.match(digitos) else ""


def construir_mensaje(retorno, *, consultorio, url_reserva, hoy):
    tratamiento = retorno.tratamiento.nombre
    # "Botox" va en minúscula dentro de la frase; "PRP" queda igual.
    if not tratamiento[1:2].isupper():
        tratamiento = tratamiento[:1].lower() + tratamiento[1:]

    profesional = retorno.odontologo.usuario.first_name or retorno.odontologo.nombre_completo
    cuando = "te correspondía" if retorno.fecha_retorno < hoy else "te convendría"
    return (
        f"Hola {retorno.paciente.nombre}, soy {profesional}, de {consultorio}. "
        f"Tu última visita por {tratamiento} fue el {retorno.fecha_tratamiento:%d/%m/%Y} "
        f"y {cuando} volver alrededor del {retorno.fecha_retorno:%d/%m/%Y}. "
        f"¿Querés que busquemos un turno? También podés pedirlo acá: {url_reserva}\n\n"
        "Si preferís no recibir estos recordatorios, avisame."
    )


def construir_url(numero, mensaje):
    return f"https://wa.me/{numero}?text={quote(mensaje, safe='')}"
