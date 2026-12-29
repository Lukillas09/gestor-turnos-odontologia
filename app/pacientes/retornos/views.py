from datetime import timedelta

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.generic import CreateView, FormView, ListView, UpdateView, View

from consultorio.services import obtener_configuracion_consultorio
from historias.access_policy import (
    limitar_historias_clinicas_por_usuario,
    obtener_politica_escritura,
    registrar_evento_acceso_clinico,
)
from historias.models import AccesoClinicoAuditoria, HistoriaClinica
from turnos.models import Turno
from usuarios.mixins import VolverACitarRequeridoMixin
from usuarios.roles import limitar_pacientes_por_usuario, obtener_odontologo_del_usuario

from ..models import Paciente, RetornoPaciente, TratamientoRetorno
from . import selectors, services
from .forms import PosponerRetornoForm, RetornoForm, TratamientoRetornoForm
from .whatsapp import construir_mensaje, construir_url, normalizar_celular

VISTAS = {
    "por_citar": ("Para escribir", selectors.retornos_por_citar),
    "sin_definir": ("Turnos sin definir", selectors.turnos_sin_definir),
    "programados": ("Programados", selectors.retornos_programados),
    "sin_respuesta": ("Sin respuesta", selectors.retornos_sin_respuesta),
}


class OdontologoMixin(VolverACitarRequeridoMixin):
    @property
    def odontologo(self):
        return obtener_odontologo_del_usuario(self.request.user)

    def obtener_paciente(self):
        """Paciente activo y asociado; fuera de alcance responde 404."""
        paciente = get_object_or_404(
            limitar_pacientes_por_usuario(Paciente.objects.activos(), self.request.user),
            pk=self.kwargs["paciente_pk"],
        )
        if not obtener_politica_escritura(self.request.user, paciente):
            raise Http404
        return paciente


class RetornoListView(OdontologoMixin, ListView):
    template_name = "pacientes/retornos/lista.html"
    context_object_name = "items"
    paginate_by = 20

    @property
    def vista(self):
        vista = self.request.GET.get("vista")
        return vista if vista in VISTAS else "por_citar"

    def get_queryset(self):
        return VISTAS[self.vista][1](self.odontologo)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["vista"] = self.vista
        context["pestanas"] = [
            {"vista": vista, "nombre": nombre, "cantidad": consulta(self.odontologo).count()}
            for vista, (nombre, consulta) in VISTAS.items()
        ]
        if self.vista != "sin_definir":
            _marcar_celulares(context["items"])
        if self.vista == "por_citar":
            context["avisados_hoy"] = _marcar_celulares(
                selectors.retornos_avisados_hoy(self.odontologo)
            )
        context["sin_tratamientos"] = not TratamientoRetorno.objects.filter(
            odontologo=self.odontologo
        ).exists()
        context["hoy"] = timezone.localdate()
        context["manana"] = context["hoy"] + timedelta(days=1)
        return context


class RetornoCreateView(OdontologoMixin, FormView):
    form_class = RetornoForm
    template_name = "pacientes/retornos/form.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not self.test_func():
            return super().dispatch(request, *args, **kwargs)

        self.paciente = self.obtener_paciente()
        self.turno = self._obtener_turno()
        if not TratamientoRetorno.objects.filter(odontologo=self.odontologo, activo=True).exists():
            messages.info(request, "Primero cargá los tratamientos que se repiten y su plazo.")
            return redirect("retornos:tratamientos")
        return super().dispatch(request, *args, **kwargs)

    def _obtener_turno(self):
        turno_id = self.request.GET.get("turno", "")
        if not turno_id:
            return None
        if not turno_id.isdecimal() or len(turno_id) > 18:
            raise Http404
        return get_object_or_404(
            Turno,
            pk=turno_id,
            paciente=self.paciente,
            odontologo=self.odontologo,
            estado=Turno.Estado.CONFIRMADO,
            fecha__lte=timezone.localdate(),
        )

    def _obtener_historia(self):
        """Entrada propia desde la que se llegó: aporta la fecha y el próximo control."""
        historia_id = self.request.GET.get("historia", "")
        if not historia_id.isdecimal() or len(historia_id) > 18:
            return None
        historia = (
            limitar_historias_clinicas_por_usuario(
                HistoriaClinica.objects.filter(paciente=self.paciente, odontologo=self.odontologo),
                self.request.user,
            )
            .filter(pk=historia_id)
            .first()
        )
        if historia:
            registrar_evento_acceso_clinico(
                request=self.request,
                accion=AccesoClinicoAuditoria.Accion.VER_DETALLE_HISTORIA,
                resultado=AccesoClinicoAuditoria.Resultado.PERMITIDO,
                politica=obtener_politica_escritura(self.request.user, self.paciente),
                paciente=self.paciente,
                historia=historia,
                motivo="Fechas consultadas para volver a citar.",
            )
        return historia

    def get_initial(self):
        initial = {"fecha_tratamiento": timezone.localdate()}
        if self.turno:
            initial["fecha_tratamiento"] = self.turno.fecha
        elif historia := self._obtener_historia():
            initial["fecha_tratamiento"] = historia.fecha
            initial["fecha_retorno"] = historia.proximo_control
        return initial

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "odontologo": self.odontologo}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["paciente"] = self.paciente
        context["turno"] = self.turno
        context["url_cancelar"] = self._url_de_vuelta()
        return context

    def _url_de_vuelta(self):
        if self.turno:
            return f"{reverse('retornos:lista')}?vista=sin_definir"
        return reverse("pacientes:detalle", kwargs={"pk": self.paciente.pk})

    def form_valid(self, form):
        try:
            retorno = services.registrar_retorno(
                paciente=self.paciente,
                usuario=self.request.user,
                turno=self.turno,
                **form.cleaned_data,
            )
        except ValidationError as error:
            form.add_error(None, error)
            return self.form_invalid(form)

        messages.success(
            self.request,
            f"Listo: {self.paciente} vuelve por {retorno.tratamiento} "
            f"el {retorno.fecha_retorno:%d/%m/%Y}. Te avisamos desde el "
            f"{retorno.mostrar_desde:%d/%m/%Y}.",
        )
        if "agregar_otro" in self.request.POST:
            return redirect(self.request.get_full_path())
        return redirect(self._url_de_vuelta())


class AccionView(OdontologoMixin, View):
    """POST que ejecuta un servicio y vuelve a la pantalla de origen con el resultado."""

    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        try:
            return self.ejecutar() or self.volver()
        except RetornoPaciente.DoesNotExist as error:
            raise Http404 from error
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
            return self.volver()

    def ejecutar(self):
        raise NotImplementedError

    def volver(self):
        vista = self.request.POST.get("vista")
        url = reverse("retornos:lista")
        return redirect(f"{url}?vista={vista}" if vista in VISTAS else url)


class RetornoWhatsAppView(AccionView):
    def ejecutar(self):
        retorno, numero = services.anotar_whatsapp_abierto(
            retorno_id=self.kwargs["pk"], odontologo=self.odontologo
        )
        mensaje = construir_mensaje(
            retorno,
            consultorio=obtener_configuracion_consultorio().nombre_visible,
            url_reserva=self.request.build_absolute_uri(reverse("turnos:solicitud_publica")),
            hoy=timezone.localdate(),
        )
        return HttpResponseRedirect(construir_url(numero, mensaje))


class RetornoDeshacerAvisoView(AccionView):
    def ejecutar(self):
        services.deshacer_aviso(retorno_id=self.kwargs["pk"], odontologo=self.odontologo)
        messages.success(self.request, "Listo: el paciente sigue en la lista para escribirle.")


class RetornoPosponerView(AccionView):
    def ejecutar(self):
        form = PosponerRetornoForm(self.request.POST)
        if not form.is_valid():
            raise ValidationError("Elegí una fecha posterior a hoy.")
        retorno = services.posponer_retorno(
            retorno_id=self.kwargs["pk"],
            odontologo=self.odontologo,
            hasta=form.cleaned_data["hasta"],
        )
        messages.success(
            self.request,
            f"Te lo recordamos el {retorno.mostrar_desde:%d/%m/%Y}.",
        )


class RetornoDescartarView(AccionView):
    def ejecutar(self):
        retorno = services.descartar_retorno(
            retorno_id=self.kwargs["pk"], odontologo=self.odontologo
        )
        messages.success(
            self.request,
            f"Descartaste el aviso de {retorno.tratamiento} para {retorno.paciente}.",
        )


class TurnoSinRetornoView(AccionView):
    def ejecutar(self):
        get_object_or_404(Turno, pk=self.kwargs["pk"], odontologo=self.odontologo)
        services.resolver_turno_sin_retorno(
            turno_id=self.kwargs["pk"],
            usuario=self.request.user,
            estado=self.request.POST.get("estado"),
        )
        messages.success(self.request, "Turno resuelto.")

    def volver(self):
        return redirect(f"{reverse('retornos:lista')}?vista=sin_definir")


class PreferenciaAvisosView(AccionView):
    def ejecutar(self):
        self.paciente = self.obtener_paciente()
        acepta = self.request.POST.get("acepta") == "si"
        services.cambiar_preferencia_de_avisos(
            paciente=self.paciente, usuario=self.request.user, acepta=acepta
        )
        messages.success(
            self.request,
            (
                f"{self.paciente} vuelve a aparecer en los avisos."
                if acepta
                else f"{self.paciente} no va a aparecer más en los avisos. "
                "Podés cambiarlo desde su ficha."
            ),
        )

    def volver(self):
        if self.request.POST.get("vista") in VISTAS:
            return super().volver()
        return redirect("pacientes:detalle", pk=self.kwargs["paciente_pk"])


class TratamientoListView(OdontologoMixin, ListView):
    template_name = "pacientes/retornos/tratamientos.html"
    context_object_name = "tratamientos"

    def get_queryset(self):
        return TratamientoRetorno.objects.filter(odontologo=self.odontologo)


class TratamientosSugeridosView(AccionView):
    def ejecutar(self):
        services.cargar_tratamientos_sugeridos(self.odontologo)
        messages.success(self.request, "Tratamientos cargados. Revisá los plazos.")

    def volver(self):
        return redirect("retornos:tratamientos")


class TratamientoFormMixin(OdontologoMixin):
    model = TratamientoRetorno
    form_class = TratamientoRetornoForm
    template_name = "pacientes/retornos/tratamiento_form.html"
    success_url = reverse_lazy("retornos:tratamientos")

    def get_queryset(self):
        return TratamientoRetorno.objects.filter(odontologo=self.odontologo)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "odontologo": self.odontologo}

    def form_valid(self, form):
        messages.success(self.request, "Tratamiento guardado.")
        return super().form_valid(form)


class TratamientoCreateView(TratamientoFormMixin, CreateView):
    extra_context = {"titulo": "Nuevo tratamiento"}


class TratamientoUpdateView(TratamientoFormMixin, UpdateView):
    extra_context = {"titulo": "Editar tratamiento"}


def _marcar_celulares(retornos):
    retornos = list(retornos)
    for retorno in retornos:
        retorno.tiene_celular = bool(normalizar_celular(retorno.paciente.telefono))
    return retornos
