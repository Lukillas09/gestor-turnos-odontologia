from secrets import choice, token_urlsafe
from string import digits

from django.utils.crypto import salted_hmac

from pacientes.normalizacion import normalizar_documento

PUBLIC_ACCESS_SESSION_KEY = "turnos_public_access"
PUBLIC_ACCESS_PENDING_CHALLENGE_KEY = "turnos_public_access_pending_challenge"
PUBLIC_ACTION_TOKENS_SESSION_KEY = "turnos_public_action_tokens"


def hash_valor_publico(valor, proposito):
    # Una IP no se normaliza como un DNI: sin los puntos, 10.1.11.5 y 10.11.1.5 son iguales.
    if proposito not in {"ip", "booking_ip"}:
        valor = normalizar_documento(valor)

    return salted_hmac(f"turnos.public_access.{proposito}", valor).hexdigest()


def obtener_ip_cliente(request):
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")

    if forwarded_for:
        return forwarded_for.split(",")[0].strip()

    return request.META.get("REMOTE_ADDR", "unknown")


def generar_codigo_otp():
    return "".join(choice(digits) for _ in range(6))


def generar_token_accion():
    return token_urlsafe(32)


def hash_token_accion(token):
    # Alcanza un hash rápido porque el token tiene 256 bits al azar; el OTP sigue con PBKDF2.
    return salted_hmac(
        "turnos.public_access.accion",
        token,
        algorithm="sha256",
    ).hexdigest()
