from django import forms

from turnos.models import (
    DURACION_MAXIMA_MINUTOS,
    DURACION_MINIMA_MINUTOS,
    DURACION_PASO_MINUTOS,
    Odontologo,
    validar_foto_odontologo,
)


class PerfilUsuarioForm(forms.Form):
    first_name = forms.CharField(
        max_length=150,
        required=False,
        label="Nombre",
        widget=forms.TextInput(attrs={"autocomplete": "given-name"}),
    )
    last_name = forms.CharField(
        max_length=150,
        required=False,
        label="Apellido",
        widget=forms.TextInput(attrs={"autocomplete": "family-name"}),
    )
    email = forms.EmailField(
        required=False,
        label="Email",
        widget=forms.EmailInput(attrs={"autocomplete": "email", "inputmode": "email"}),
    )
    celular = forms.CharField(
        max_length=30,
        required=False,
        label="Celular profesional",
        widget=forms.TextInput(attrs={"autocomplete": "tel", "inputmode": "tel"}),
    )
    especialidad = forms.CharField(max_length=100, required=False)
    matricula = forms.CharField(max_length=50, required=False)
    duracion_turno_minutos = forms.IntegerField(
        min_value=DURACION_MINIMA_MINUTOS,
        max_value=DURACION_MAXIMA_MINUTOS,
        step_size=DURACION_PASO_MINUTOS,
        required=False,
        label="Duración del turno",
        help_text="En minutos. Define cada cuánto se ofrecen horarios, también en la web.",
    )
    foto_perfil = forms.FileField(
        required=False,
        label="Foto de perfil",
        widget=forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}),
    )
    foto_posicion_x = forms.IntegerField(
        min_value=0,
        max_value=100,
        required=False,
        widget=forms.NumberInput(attrs={"type": "range", "min": 0, "max": 100}),
    )
    foto_posicion_y = forms.IntegerField(
        min_value=0,
        max_value=100,
        required=False,
        widget=forms.NumberInput(attrs={"type": "range", "min": 0, "max": 100}),
    )

    def __init__(self, *args, usuario=None, odontologo=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.usuario = usuario
        self.odontologo = odontologo

        if usuario and not self.is_bound:
            self.initial.update(
                {
                    "first_name": usuario.first_name,
                    "last_name": usuario.last_name,
                    "email": usuario.email,
                }
            )

        if odontologo and not self.is_bound:
            self.initial.update(
                {
                    "celular": odontologo.celular,
                    "especialidad": odontologo.especialidad,
                    "matricula": odontologo.matricula,
                    "duracion_turno_minutos": odontologo.duracion_turno_minutos,
                    "foto_posicion_x": odontologo.foto_posicion_x,
                    "foto_posicion_y": odontologo.foto_posicion_y,
                }
            )

        if odontologo:
            self.fields["matricula"].required = True
            self.fields["duracion_turno_minutos"].required = True
        else:
            for field_name in (
                "especialidad",
                "celular",
                "matricula",
                "duracion_turno_minutos",
                "foto_perfil",
                "foto_posicion_x",
                "foto_posicion_y",
            ):
                self.fields.pop(field_name)

    def clean_matricula(self):
        if "matricula" not in self.fields:
            return ""

        matricula = self.cleaned_data["matricula"].strip()
        existentes = Odontologo.objects.filter(matricula=matricula)

        if self.odontologo and self.odontologo.pk:
            existentes = existentes.exclude(pk=self.odontologo.pk)

        if existentes.exists():
            raise forms.ValidationError("Ya existe un odontólogo con esa matrícula.")

        return matricula

    def clean_foto_perfil(self):
        foto = self.cleaned_data.get("foto_perfil")
        validar_foto_odontologo(foto)
        return foto

    def save(self):
        usuario = self.usuario
        usuario.first_name = self.cleaned_data["first_name"]
        usuario.last_name = self.cleaned_data["last_name"]
        usuario.email = self.cleaned_data["email"]
        usuario.save(update_fields=["first_name", "last_name", "email"])

        if not self.odontologo:
            return usuario

        odontologo = self.odontologo
        odontologo.celular = self.cleaned_data["celular"]
        odontologo.especialidad = self.cleaned_data["especialidad"]
        odontologo.matricula = self.cleaned_data["matricula"]
        odontologo.duracion_turno_minutos = self.cleaned_data["duracion_turno_minutos"]
        odontologo.foto_posicion_x = self.cleaned_data.get("foto_posicion_x") or 50
        odontologo.foto_posicion_y = self.cleaned_data.get("foto_posicion_y") or 50

        foto_perfil = self.cleaned_data.get("foto_perfil")

        if foto_perfil:
            odontologo.foto_perfil = foto_perfil

        odontologo.save()
        return usuario
