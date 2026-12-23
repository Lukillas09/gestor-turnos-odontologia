from django.apps import AppConfig


class ConsultorioConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "consultorio"
    verbose_name = "Consultorio"

    def ready(self):
        # Django no traduce esta etiqueta al español y pide reemplazarla en ready().
        from django.db.models import fields

        fields.BLANK_CHOICE_LABEL = "Elegí una opción"
