import re

from django.core.exceptions import ValidationError

MENSAJE_DNI_INVALIDO = "Ingresá un DNI válido, de 7 u 8 números."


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


def normalizar_texto_persona(valor):
    valor = " ".join(str(valor or "").strip().split())
    return valor.casefold()


def normalizar_email_para_comparacion(valor):
    return str(valor or "").strip().lower()


def normalizar_email(valor):
    return normalizar_email_para_comparacion(valor)


def normalizar_telefono(valor):
    return re.sub(r"[\s\-().+]", "", str(valor or ""))
