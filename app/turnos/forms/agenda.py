from datetime import date

from django import forms
from django.core.validators import MaxValueValidator, MinValueValidator

from config.form_widgets import HtmlDateInput

from ..models import Odontologo
from .turnos import limitar_odontologos_por_usuario


class AgendaFiltroForm(forms.Form):
    # La agenda calcula los días vecinos: sin límites, los extremos del calendario dan error.
    fecha = forms.DateField(
        required=False,
        validators=[
            MinValueValidator(date(1900, 1, 1)),
            MaxValueValidator(date(2999, 12, 31)),
        ],
        widget=HtmlDateInput(),
    )
    odontologo = forms.ModelChoiceField(
        required=False,
        queryset=Odontologo.objects.filter(activo=True),
        empty_label="Todos los odontólogos",
    )
    buscar = forms.CharField(
        required=False,
        label="Buscar",
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "placeholder": "Paciente, teléfono, email o motivo",
            }
        ),
    )

    def __init__(self, *args, usuario=None, **kwargs):
        super().__init__(*args, **kwargs)
        limitar_odontologos_por_usuario(self.fields["odontologo"], usuario)
