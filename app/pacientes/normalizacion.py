import re
from unicodedata import category

from django.core.exceptions import ValidationError

MENSAJE_DNI_INVALIDO = "Ingresá un DNI válido, de 7 u 8 números."
MENSAJE_NOMBRE_INVALIDO = "Usá solo letras, sin números ni símbolos."
MENSAJE_TELEFONO_INVALIDO = "Ingresá un teléfono válido, con el código de área."


def normalizar_documento(documento):
    if documento is None:
        return None

    documento = re.sub(r"[\s.\-]", "", str(documento).strip())
    # Los DNI de 7 números a veces se escriben con un 0 adelante: es la misma persona.
    return documento.lstrip("0") or None


def validar_dni(documento):
    """Exige un DNI ya normalizado de 7 u 8 números."""
    if not re.fullmatch(r"[0-9]{7,8}", documento or ""):
        raise ValidationError(MENSAJE_DNI_INVALIDO)


def validar_nombre_persona(valor):
    """Letras de cualquier idioma, con espacios, apóstrofos, guiones y puntos."""
    letras = re.sub(r"[\s'’´`.\-]", "", valor)
    # "M" son los acentos que algunos teclados mandan separados de la letra.
    if not letras or any(category(caracter)[0] not in "LM" for caracter in letras):
        raise ValidationError(MENSAJE_NOMBRE_INVALIDO)


def validar_telefono(valor):
    if not 8 <= len(re.findall(r"[0-9]", valor)) <= 15:
        raise ValidationError(MENSAJE_TELEFONO_INVALIDO)


def normalizar_texto_persona(valor):
    valor = " ".join(str(valor or "").strip().split())
    return valor.casefold()


def normalizar_email_para_comparacion(valor):
    return str(valor or "").strip().lower()


def normalizar_email(valor):
    return normalizar_email_para_comparacion(valor)


def normalizar_telefono(valor):
    return re.sub(r"[\s\-().+]", "", str(valor or ""))
