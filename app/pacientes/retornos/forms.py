from datetime import timedelta

from django import forms
from django.utils import timezone

from config.form_widgets import HtmlDateInput

from ..models import TratamientoRetorno

# Tope amplio: solo frena años mal escritos.
MAXIMO_DIAS = 366 * 5


class TratamientoChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, tratamiento):
        unidad = "mes" if tratamiento.meses == 1 else "meses"
        return f"{tratamiento.nombre} ({tratamiento.meses} {unidad})"


class RetornoForm(forms.Form):
    tratamiento = TratamientoChoiceField(
        queryset=TratamientoRetorno.objects.none(),
        label="¿Qué le hiciste?",
        widget=forms.RadioSelect,
        empty_label=None,
    )
    fecha_tratamiento = forms.DateField(label="Fecha del tratamiento", widget=HtmlDateInput())
    fecha_retorno = forms.DateField(
        required=False,
        label="Fecha para volver",
        help_text="Si la dejás vacía, se calcula con el plazo del tratamiento.",
        widget=HtmlDateInput(),
    )

    def __init__(self, *args, odontologo, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["tratamiento"].queryset = TratamientoRetorno.objects.filter(
            odontologo=odontologo, activo=True
        )
        if self.initial.get("fecha_retorno"):
            self.fields["fecha_retorno"].help_text = (
                "Es el próximo control que cargaste en la historia. "
                "Borrala para usar el plazo del tratamiento."
            )

    def clean_fecha_tratamiento(self):
        fecha = self.cleaned_data["fecha_tratamiento"]
        if abs((timezone.localdate() - fecha).days) > MAXIMO_DIAS:
            raise forms.ValidationError("Revisá el año.")
        return fecha

    def clean_fecha_retorno(self):
        fecha = self.cleaned_data["fecha_retorno"]
        if fecha and abs((fecha - timezone.localdate()).days) > MAXIMO_DIAS:
            raise forms.ValidationError("Revisá el año.")
        return fecha


class PosponerRetornoForm(forms.Form):
    hasta = forms.DateField(label="Recordármelo el", widget=HtmlDateInput())

    def clean_hasta(self):
        hasta = self.cleaned_data["hasta"]
        hoy = timezone.localdate()
        if not hoy < hasta <= hoy + timedelta(days=MAXIMO_DIAS):
            raise forms.ValidationError("Elegí una fecha posterior a hoy.")
        return hasta


class TratamientoRetornoForm(forms.ModelForm):
    class Meta:
        model = TratamientoRetorno
        fields = ("nombre", "meses", "activo")
        labels = {"meses": "Meses para volver", "activo": "Usar este tratamiento"}
        help_texts = {
            "nombre": "El paciente lo va a leer en el mensaje.",
            "meses": "Se usa para calcular la fecha. Después la podés cambiar en cada paciente.",
        }
        widgets = {"meses": forms.NumberInput(attrs={"min": 1, "max": 60, "inputmode": "numeric"})}

    def __init__(self, *args, odontologo, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.odontologo = odontologo

    def clean_nombre(self):
        nombre = " ".join(self.cleaned_data["nombre"].split())
        repetidos = TratamientoRetorno.objects.filter(
            odontologo=self.instance.odontologo, nombre__iexact=nombre
        ).exclude(pk=self.instance.pk)
        if repetidos.exists():
            raise forms.ValidationError("Ya tenés un tratamiento con ese nombre.")
        return nombre
