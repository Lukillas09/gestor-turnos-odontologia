from django import forms
from django.db.models import Q

from ..models import TipoTurno, TipoTurnoOdontologo


class TipoTurnoForm(forms.ModelForm):
    class Meta:
        model = TipoTurno
        fields = (
            "nombre",
            "slug",
            "descripcion_publica",
            "icono",
            "orden_publico",
            "activo",
            "visible_publicamente",
        )
        labels = {
            "descripcion_publica": "Descripción pública",
            "visible_publicamente": "Visible públicamente",
        }
        widgets = {
            "descripcion_publica": forms.Textarea(attrs={"rows": 3}),
        }


class TipoTurnoOdontologoForm(forms.ModelForm):
    class Meta:
        model = TipoTurnoOdontologo
        fields: tuple[str, ...] = (
            "tipo_turno",
            "duracion_atencion_minutos",
            "margen_posterior_minutos",
            "activo",
            "reserva_publica",
        )
        labels = {
            "duracion_atencion_minutos": "Duración aproximada para el paciente",
            "margen_posterior_minutos": "Margen operativo posterior",
            "reserva_publica": "Disponible para reserva online",
        }
        widgets = {
            "duracion_atencion_minutos": forms.NumberInput(
                attrs={"min": 10, "max": 240, "step": 5}
            ),
            "margen_posterior_minutos": forms.NumberInput(attrs={"min": 0, "max": 60, "step": 5}),
        }

    def __init__(self, *args, odontologo, **kwargs):
        self.odontologo = odontologo
        super().__init__(*args, **kwargs)
        self.instance.odontologo = odontologo
        tipos = TipoTurno.objects.filter(activo=True)
        configurados = TipoTurnoOdontologo.objects.filter(odontologo=odontologo).values_list(
            "tipo_turno_id", flat=True
        )
        if self.instance.pk:
            tipos = TipoTurno.objects.filter(
                Q(pk=self.instance.tipo_turno_id)
                | Q(activo=True, configuraciones_odontologos__odontologo=odontologo)
                | Q(activo=True)
            )
            configurados = configurados.exclude(pk=self.instance.pk)
            self.fields["tipo_turno"].disabled = True
        self.fields["tipo_turno"].queryset = tipos.exclude(pk__in=configurados).distinct()
        self.fields["duracion_atencion_minutos"].help_text = (
            "En la reserva online ocupa módulos enteros de "
            f"{odontologo.duracion_turno_minutos} minutos: lo que sobra redondea hacia arriba."
        )

    def save(self, commit=True):
        self.instance.odontologo = self.odontologo
        return super().save(commit=commit)


class TipoTurnoOdontologoSimplificadoForm(TipoTurnoOdontologoForm):
    """Lo que ve el odontólogo: tipo (al crear), duración y si se reserva online.

    El margen operativo y el estado administrativo quedan solo para administración. Los campos
    no declarados acá se ignoran aunque lleguen en el POST.
    """

    class Meta(TipoTurnoOdontologoForm.Meta):
        fields = (
            "tipo_turno",
            "duracion_atencion_minutos",
            "reserva_publica",
        )
