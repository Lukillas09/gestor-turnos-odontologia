from django.urls import path

from . import views

app_name = "retornos"

urlpatterns = [
    path("", views.RetornoListView.as_view(), name="lista"),
    path("paciente/<int:paciente_pk>/", views.RetornoCreateView.as_view(), name="crear"),
    path(
        "paciente/<int:paciente_pk>/avisos/",
        views.PreferenciaAvisosView.as_view(),
        name="preferencia_avisos",
    ),
    path("<int:pk>/whatsapp/", views.RetornoWhatsAppView.as_view(), name="whatsapp"),
    path("<int:pk>/deshacer/", views.RetornoDeshacerAvisoView.as_view(), name="deshacer"),
    path("<int:pk>/posponer/", views.RetornoPosponerView.as_view(), name="posponer"),
    path("<int:pk>/descartar/", views.RetornoDescartarView.as_view(), name="descartar"),
    path("turno/<int:pk>/", views.TurnoSinRetornoView.as_view(), name="turno_sin_retorno"),
    path("tratamientos/", views.TratamientoListView.as_view(), name="tratamientos"),
    path(
        "tratamientos/sugeridos/",
        views.TratamientosSugeridosView.as_view(),
        name="tratamientos_sugeridos",
    ),
    path("tratamientos/nuevo/", views.TratamientoCreateView.as_view(), name="tratamiento_crear"),
    path(
        "tratamientos/<int:pk>/editar/",
        views.TratamientoUpdateView.as_view(),
        name="tratamiento_editar",
    ),
]
