"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from django.views.generic import TemplateView

from consultorio.views import estado
from turnos.views import LandingPublicaPacientesView, PrivacidadView
from usuarios.login_limitado import CambioClaveAdminForm, LoginAdminForm
from usuarios.views import CambiarClaveView, InicioView, LoginInternoView, PerfilUsuarioView

admin.site.login_form = LoginAdminForm
admin.site.password_change_form = CambioClaveAdminForm

urlpatterns = [
    path("", LandingPublicaPacientesView.as_view(), name="landing_publica"),
    path("privacidad/", PrivacidadView.as_view(), name="privacidad"),
    path(
        "robots.txt",
        TemplateView.as_view(template_name="robots.txt", content_type="text/plain; charset=utf-8"),
    ),
    path("estado/", estado, name="estado"),
    path("inicio/", InicioView.as_view(), name="inicio"),
    path("cuentas/login/", LoginInternoView.as_view(), name="login"),
    path("cuentas/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("perfil/", PerfilUsuarioView.as_view(), name="perfil"),
    path("perfil/contrasena/", CambiarClaveView.as_view(), name="cambiar_clave"),
    path("admin/", admin.site.urls),
    path("pacientes/", include("pacientes.urls")),
    path(
        "pacientes/<int:paciente_pk>/indicaciones/",
        include("indicaciones.urls"),
    ),
    path("volver-a-citar/", include("pacientes.retornos.urls")),
    path("turnos/", include("turnos.urls")),
    path("historias/", include("historias.urls")),
    path("odontogramas/", include("odontogramas.urls")),
    path("configuracion/", include("consultorio.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
