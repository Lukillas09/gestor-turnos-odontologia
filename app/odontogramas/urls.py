from django.urls import path

from .views import OdontogramaDetailView

app_name = "odontogramas"

urlpatterns = [
    path(
        "pacientes/<int:paciente_pk>/",
        OdontogramaDetailView.as_view(),
        name="detalle_paciente",
    ),
]
