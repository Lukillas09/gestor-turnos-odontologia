from django.conf import settings

from .roles import (
    obtener_odontologo_del_usuario,
    puede_archivar_pacientes,
    puede_borrar_pacientes,
    puede_conectar_google_calendar,
    puede_configurar_disponibilidad,
    puede_gestionar_catalogo_servicios,
    puede_gestionar_consultorio,
    puede_gestionar_historias_clinicas,
    puede_revisar_solicitudes_publicas,
    puede_ver_configuracion_servicios,
    puede_ver_pacientes,
    puede_ver_turnos,
    puede_volver_a_citar,
)

SECCIONES_POR_NAMESPACE = {
    "pacientes": "pacientes",
    "historias": "pacientes",
    "indicaciones": "pacientes",
    "odontogramas": "pacientes",
    "retornos": "retornos",
    "consultorio": "configuracion",
}
RUTAS_DE_CONFIGURACION = {
    "configuracion_servicios",
    "servicio_odontologo_crear",
    "servicio_odontologo_editar",
    "tipo_turno_crear",
    "tipo_turno_editar",
    "excepciones",
    "excepcion_crear",
    "excepcion_editar",
    "google_calendar",
}
RUTAS_DE_SOLICITUDES = {"alertas_administrativas", "solicitud_publica_revision"}


def obtener_seccion_panel(request, puede_revisar_publicas):
    """Sección del menú a la que pertenece la pantalla; vacía si no es de ninguna."""
    ruta = getattr(request, "resolver_match", None)

    if ruta is None:
        return ""

    if ruta.namespace == "turnos":
        if ruta.url_name in RUTAS_DE_CONFIGURACION:
            return "configuracion"

        es_lista_por_revisar = ruta.url_name == "lista" and request.GET.get("datos_por_revisar")
        if ruta.url_name in RUTAS_DE_SOLICITUDES or (
            es_lista_por_revisar and puede_revisar_publicas
        ):
            return "solicitudes"

        return "agenda"

    if ruta.view_name == "inicio":
        return "hoy"

    return SECCIONES_POR_NAMESPACE.get(ruta.namespace, "")


def permisos_usuario(request):
    usuario = request.user
    puede_revisar_publicas = puede_revisar_solicitudes_publicas(usuario)
    acceso_clinico_emergencia = None

    if usuario.is_authenticated:
        from historias.access_policy import obtener_estado_acceso_emergencia

        acceso_clinico_emergencia = obtener_estado_acceso_emergencia(request)

    puede_archivar = puede_archivar_pacientes(usuario)

    return {
        "seccion_panel": obtener_seccion_panel(request, puede_revisar_publicas),
        "odontologo_usuario": obtener_odontologo_del_usuario(usuario),
        "puede_ver_pacientes": puede_ver_pacientes(usuario),
        "puede_gestionar_pacientes": puede_gestionar_consultorio(usuario),
        "puede_archivar_pacientes": puede_archivar,
        "puede_borrar_pacientes": puede_borrar_pacientes(usuario),
        "puede_gestionar_turnos": puede_gestionar_consultorio(usuario),
        "puede_revisar_solicitudes_publicas": puede_revisar_publicas,
        "puede_ver_turnos": puede_ver_turnos(usuario),
        "puede_ver_configuracion_servicios": puede_ver_configuracion_servicios(usuario),
        "puede_gestionar_catalogo_servicios": puede_gestionar_catalogo_servicios(usuario),
        "puede_ver_excepciones_agenda": _puede_ver_excepciones_agenda(usuario),
        "puede_configurar_disponibilidad": puede_configurar_disponibilidad(usuario),
        "puede_conectar_google_calendar": puede_conectar_google_calendar(usuario),
        "puede_gestionar_historias_clinicas": puede_gestionar_historias_clinicas(usuario),
        "puede_volver_a_citar": puede_volver_a_citar(usuario),
        "odontograma_feature_enabled": settings.ODONTOGRAMA_FEATURE_ENABLED,
        "acceso_clinico_emergencia": acceso_clinico_emergencia,
    }


def _puede_ver_excepciones_agenda(usuario):
    try:
        from turnos.excepcion_permissions import puede_ver_excepciones_agenda
    except Exception:
        return False

    return puede_ver_excepciones_agenda(usuario)
