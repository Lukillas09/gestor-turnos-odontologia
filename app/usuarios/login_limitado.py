import logging

from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import AuthenticationForm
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


class LimiteIntentosLoginMixin:
    """Limita los intentos antes de comprobar la contraseña, exista o no el usuario."""

    def clean(self):
        usuario = self.cleaned_data.get("username")

        if usuario and self.cleaned_data.get("password"):
            self._registrar_intento(usuario)

        return super().clean()

    def _registrar_intento(self, usuario):
        # La IP va primero: si ya está frenada, sus intentos no siguen bloqueando al usuario.
        limites = (
            ("login_ip", obtener_ip_cliente(self.request), LOGIN_LIMITE_IP),
            ("login_usuario", usuario, LOGIN_LIMITE_USUARIO),
        )

        for ambito, valor, limite in limites:
            sujeto_hash = salted_hmac(f"usuarios.{ambito}", valor).hexdigest()

            try:
                resultado = incrementar_limite(ambito, sujeto_hash, limite, LOGIN_VENTANA_SEGUNDOS)
            except ProteccionPublicaNoDisponible as error:
                raise ValidationError(MENSAJE_PROTECCION_PUBLICA_NO_DISPONIBLE) from error

            if not resultado.permitido:
                logger.warning("Ingreso frenado por exceso de intentos. ambito=%s", ambito)
                raise ValidationError(
                    "Hubo demasiados intentos de ingreso. Esperá 15 minutos y volvé a probar.",
                    code="demasiados_intentos",
                )


class LoginInternoForm(LimiteIntentosLoginMixin, AuthenticationForm):
    pass


class LoginAdminForm(LimiteIntentosLoginMixin, AdminAuthenticationForm):
    pass
