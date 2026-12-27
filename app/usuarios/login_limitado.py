import logging

from django.contrib.admin.forms import AdminAuthenticationForm, AdminPasswordChangeForm
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm
from django.core.exceptions import ValidationError
from django.utils.crypto import salted_hmac

from turnos.public_access.exceptions import (
    MENSAJE_PROTECCION_PUBLICA_NO_DISPONIBLE,
    ProteccionPublicaNoDisponible,
)
from turnos.public_access.rate_limit import incrementar_limite
from turnos.public_access.tokens import obtener_ip_cliente

logger = logging.getLogger(__name__)

LOGIN_VENTANA_SEGUNDOS = 15 * 60
LOGIN_LIMITE_IP = 30
LOGIN_LIMITE_USUARIO = 10
CAMBIO_CLAVE_LIMITE = 10


def _registrar_intento(ambito, valor, limite, mensaje):
    sujeto_hash = salted_hmac(f"usuarios.{ambito}", valor).hexdigest()

    try:
        resultado = incrementar_limite(ambito, sujeto_hash, limite, LOGIN_VENTANA_SEGUNDOS)
    except ProteccionPublicaNoDisponible as error:
        raise ValidationError(MENSAJE_PROTECCION_PUBLICA_NO_DISPONIBLE) from error

    if not resultado.permitido:
        logger.warning("Contraseña frenada por exceso de intentos. ambito=%s", ambito)
        raise ValidationError(mensaje, code="demasiados_intentos")


class LimiteIntentosLoginMixin:
    """Limita los intentos antes de comprobar la contraseña, exista o no el usuario."""

    def clean(self):
        usuario = self.cleaned_data.get("username")

        if usuario and self.cleaned_data.get("password"):
            mensaje = "Hubo demasiados intentos de ingreso. Esperá 15 minutos y volvé a probar."
            # La IP va primero: si ya está frenada, sus intentos no siguen bloqueando al usuario.
            ip = obtener_ip_cliente(self.request)
            _registrar_intento("login_ip", ip, LOGIN_LIMITE_IP, mensaje)
            _registrar_intento("login_usuario", usuario, LOGIN_LIMITE_USUARIO, mensaje)

        return super().clean()


class LimiteCambioClaveMixin:
    """Evita adivinar la contraseña actual desde una sesión que quedó abierta."""

    def clean_old_password(self):
        _registrar_intento(
            "cambio_clave",
            str(self.user.pk),
            CAMBIO_CLAVE_LIMITE,
            "Hubo demasiados intentos. Esperá 15 minutos y volvé a probar.",
        )
        return super().clean_old_password()


class LoginInternoForm(LimiteIntentosLoginMixin, AuthenticationForm):
    pass


class LoginAdminForm(LimiteIntentosLoginMixin, AdminAuthenticationForm):
    pass


class CambioClaveForm(LimiteCambioClaveMixin, PasswordChangeForm):
    error_messages = {
        "password_incorrect": "La contraseña actual no es correcta.",
        "password_mismatch": "Las dos contraseñas nuevas no coinciden.",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["old_password"].label = "Contraseña actual"
        self.fields["new_password1"].label = "Contraseña nueva"
        self.fields["new_password2"].label = "Repetí la contraseña nueva"
        # La ayuda de Django es una lista y form_field.html la pone dentro de un párrafo.
        self.fields["new_password1"].help_text = (
            "Al menos 8 caracteres. No uses solo números, tus datos ni una contraseña muy común."
        )
        self.fields["new_password2"].help_text = ""


class CambioClaveAdminForm(LimiteCambioClaveMixin, AdminPasswordChangeForm):
    pass
