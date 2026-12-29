from django.conf import settings
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.views.generic import TemplateView

from historias.access_policy import (
    limitar_pacientes_clinicos_para_request,
    obtener_politica_lectura,
    puede_crear_historia_de_paciente,
    registrar_evento_acceso_clinico,
)
from historias.models import AccesoClinicoAuditoria, HistoriaClinica
from pacientes.models import Paciente
from usuarios.mixins import HistoriaClinicaOdontologoRequeridoMixin

from .domain import A_TRATAR, calcular_vigentes
from .selectors import (
    agrupar_por_pieza,
    construir_arcadas,
    estados_version_anterior,
    mostrar_temporales,
    registros_finalizados,
)


class OdontogramaDetailView(HistoriaClinicaOdontologoRequeridoMixin, TemplateView):
    """Estado actual de la boca. Solo lectura: los cambios se cargan en una entrada clínica."""

    template_name = "odontogramas/odontograma_detail.html"

    def dispatch(self, request, *args, **kwargs):
        if not settings.ODONTOGRAMA_FEATURE_ENABLED:
            raise Http404("El odontograma todavía no está disponible.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        usuario = self.request.user
        paciente = get_object_or_404(
            limitar_pacientes_clinicos_para_request(Paciente.objects.all(), self.request),
            pk=self.kwargs["paciente_pk"],
        )
        registros = registros_finalizados(paciente)
        vigentes = calcular_vigentes(registros)
        historial = agrupar_por_pieza(registros)
        puede_registrar = puede_crear_historia_de_paciente(usuario, paciente)
        registrar_evento_acceso_clinico(
            request=self.request,
            accion=AccesoClinicoAuditoria.Accion.VER_ODONTOGRAMA,
            resultado=AccesoClinicoAuditoria.Resultado.PERMITIDO,
            politica=obtener_politica_lectura(usuario, paciente, request=self.request),
            paciente=paciente,
            motivo="Odontograma consultado.",
        )
        context.update(
            {
                "paciente": paciente,
                "arcadas": construir_arcadas(vigentes, piezas_con_detalle=historial),
                "abrir_temporales": mostrar_temporales(paciente, vigentes),
                "pendientes": [
                    registro
                    for pieza in sorted(vigentes)
                    for registro in vigentes[pieza]
                    if registro.situacion == A_TRATAR
                ],
                "historial": historial,
                "estados_anteriores": estados_version_anterior(paciente),
                "puede_registrar": puede_registrar,
                "borrador": (
                    HistoriaClinica.objects.filter(
                        paciente=paciente, odontologo__usuario=usuario, borrador=True
                    )
                    .order_by("-actualizado_en")
                    .first()
                    if puede_registrar
                    else None
                ),
            }
        )
        return context
