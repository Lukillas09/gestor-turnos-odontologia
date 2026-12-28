import logging
from contextlib import suppress


class GuardarErrores(logging.Handler):
    """Anota los errores inesperados que la web escribe en el log, para poder avisar.

    Guarda solo la pantalla y el tipo de error. El mensaje, la ruta y el traceback pueden llevar
    datos de pacientes: quedan únicamente en el log.
    """

    def emit(self, record):
        # Si la base falla, el error original ya está en el log y la respuesta no debe cambiar.
        with suppress(Exception):
            from django.core.exceptions import ValidationError

            from .services import registrar_error

            error = record.exc_info[1] if record.exc_info else None
            # Un dato rechazado no es una falla del sistema.
            if error is None or isinstance(error, ValidationError):
                return

            ruta = getattr(getattr(record, "request", None), "resolver_match", None)
            registrar_error(ruta.view_name if ruta else record.funcName, type(error).__name__)
