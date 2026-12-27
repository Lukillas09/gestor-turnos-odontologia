import logging
from datetime import datetime, timedelta
from time import perf_counter
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_time
from django.utils.formats import date_format
from django.views import View
from django.views.generic import FormView, TemplateView

from config.db_errors import es_espera_de_base_agotada, sqlstate_de

from ..excepciones import (
    buscar_proximo_horario_publico,
    obtener_avisos_publicos_de_cierre,
    obtener_horarios_publicos_disponibles,
    obtener_horarios_publicos_por_dia,
    obtener_rango_reserva_publica,
    validar_fecha_reserva_publica,
)
from ..forms import SolicitudTurnoBusquedaPublicaForm, SolicitudTurnoPublicaForm
from ..integrations.turnstile import turnstile_habilitado
from ..mixins import PublicShellMixin
from ..models import IdempotenciaSolicitudPublica, Odontologo
from ..parseo import parsear_fecha, parsear_hora
from ..public_access.exceptions import RETRY_AFTER_PROTECCION_PUBLICA_SECONDS
from ..services import crear_solicitud_turno_publica_resultado
from ..solicitudes_publicas.proteccion import (
    MENSAJE_PROTECCION_NO_DISPONIBLE,
    ProteccionSolicitudPublicaError,
    SolicitudPublicaEnProcesoError,
    TurnstileSolicitudPublicaInvalido,
    adquirir_idempotencia,
    completar_idempotencia,
    generar_idempotency_token,
    liberar_idempotencia,
    registrar_intento_creacion_publica,
    turnstile_requerido_para_request,
)
from ..solicitudes_publicas.services import (
    MaximoSolicitudesPendientesError,
    obtener_solicitud_duplicada_exacta,
)
from ..tipos_turno import (
    configuraciones_tipos_publicos,
    duraciones_por_modulos,
    motivos_publicos_con_duracion,
    obtener_configuracion_tipo_publica,
    resolver_tipo_turno_publico,
    tipos_turno_publicos,
)

SOLICITUD_PUBLICA_CONFIRMADA_SESSION_KEY = "solicitud_turno_publica_enviada"
PUBLIC_BOOKING_NEARBY_DAYS_LIMIT_DEFAULT = 14
PUBLIC_BOOKING_HORARIOS_CACHE_SECONDS_DEFAULT = 0

logger = logging.getLogger(__name__)


def obtener_horarios_publicos_disponibles_cacheados(
    *,
    odontologo,
    fecha,
    duracion_minutos,
    intervalo_minutos=None,
    ahora=None,
):
    ttl = _obtener_entero_configurado(
        "TURNOS_PUBLIC_BOOKING_HORARIOS_CACHE_SECONDS",
        PUBLIC_BOOKING_HORARIOS_CACHE_SECONDS_DEFAULT,
    )

    if ttl <= 0:
        return (
            obtener_horarios_publicos_disponibles(
                odontologo=odontologo,
                fecha=fecha,
                duracion_minutos=duracion_minutos,
                intervalo_minutos=intervalo_minutos,
                ahora=ahora,
            ),
            False,
        )

    momento = timezone.localtime(ahora or timezone.now())
    bucket = int(momento.timestamp() // ttl)
    cache_key = (
        "turnos:public_booking:horarios:v1:"
        f"{odontologo.pk}:{fecha.isoformat()}:{duracion_minutos}:{intervalo_minutos or ''}:{bucket}"
    )

    try:
        cached = cache.get(cache_key)
    except Exception as error:
        _registrar_warning_cache("get", error)
        cached = None

    if cached is not None:
        return [parse_time(valor) for valor in cached if parse_time(valor)], True

    horarios = obtener_horarios_publicos_disponibles(
        odontologo=odontologo,
        fecha=fecha,
        duracion_minutos=duracion_minutos,
        intervalo_minutos=intervalo_minutos,
        ahora=ahora,
    )

    try:
        cache.set(cache_key, [horario.strftime("%H:%M:%S") for horario in horarios], ttl)
    except Exception as error:
        _registrar_warning_cache("set", error)

    return horarios, False


def _registrar_warning_cache(etapa, error):
    logger.warning(
        "No se pudo usar cache de horarios publicos. etapa=%s cache=%s error_type=%s",
        etapa,
        cache.__class__.__name__,
        error.__class__.__name__,
    )


def _obtener_entero_configurado(nombre, default):
    valor = getattr(settings, nombre, default)

    try:
        return max(0, int(valor))
    except (TypeError, ValueError):
        return default


def _crear_url_seleccion(odontologo, fecha, configuracion_tipo=None):
    parametros = {
        "odontologo": odontologo.pk,
        "fecha": fecha.isoformat(),
    }
    if configuracion_tipo:
        parametros["tipo_turno"] = configuracion_tipo.tipo_turno_id
    querystring = urlencode(parametros)
    return f"{reverse('turnos:solicitud_publica')}?{querystring}"


class LandingPublicaPacientesView(PublicShellMixin, TemplateView):
    template_name = "turnos/public/landing.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["odontologos_publicos"] = Odontologo.objects.filter(activo=True).select_related(
            "usuario"
        )
        context["motivos_publicos"] = motivos_publicos_con_duracion()
        context["fecha_minima_reserva_publica"] = obtener_rango_reserva_publica().fecha_minima
        return context


class PrivacidadView(PublicShellMixin, TemplateView):
    template_name = "turnos/public/privacidad.html"
    extra_context = {"turnstile_activo": turnstile_habilitado}


class SolicitudTurnoPublicaDisponibilidadMixin:
    def _crear_disponibilidad_publica(self, odontologo, fecha, configuracion_tipo=None):
        atencion, bloqueada = duraciones_por_modulos(odontologo, configuracion_tipo)
        horarios, cache_hit = obtener_horarios_publicos_disponibles_cacheados(
            odontologo=odontologo,
            fecha=fecha,
            duracion_minutos=bloqueada,
        )
        proximo_disponible = None
        mensaje_sin_horarios = ""
        if not horarios:
            proximo_disponible = self._buscar_proximo_modulo_disponible(
                odontologo,
                fecha,
                configuracion_tipo,
            )
            mensaje_sin_horarios = (
                "No hay horarios disponibles para esa fecha."
                if proximo_disponible
                else (
                    "No encontramos horarios disponibles después de esta fecha dentro de la "
                    "ventana de reserva. Probá con otra fecha u otro profesional."
                )
            )

        horarios_por_dia = self._obtener_horarios_de_la_ventana(odontologo, bloqueada)
        return {
            "odontologo": odontologo,
            "fecha": fecha,
            "configuracion_tipo": configuracion_tipo,
            "tipo_turno": configuracion_tipo.tipo_turno if configuracion_tipo else None,
            "duracion_atencion_minutos": atencion,
            "proximo_disponible": proximo_disponible,
            "mensaje_sin_horarios": mensaje_sin_horarios,
            "horarios_manana": self._crear_opciones_horarias(
                odontologo,
                fecha,
                [horario for horario in horarios if horario.hour < 13],
                configuracion_tipo,
            ),
            "horarios_tarde": self._crear_opciones_horarias(
                odontologo,
                fecha,
                [horario for horario in horarios if horario.hour >= 13],
                configuracion_tipo,
            ),
            "dias_cercanos": self._obtener_dias_cercanos(
                odontologo, fecha, horarios_por_dia, configuracion_tipo
            ),
            "dias_sin_horarios": [
                dia.isoformat() for dia, libres in horarios_por_dia.items() if not libres
            ],
            "avisos_cierre": obtener_avisos_publicos_de_cierre(odontologo),
            "cache_hit": cache_hit,
        }

    def _buscar_proximo_modulo_disponible(self, odontologo, fecha, configuracion_tipo):
        _atencion, bloqueada = duraciones_por_modulos(odontologo, configuracion_tipo)
        encontrado = buscar_proximo_horario_publico(odontologo, fecha, bloqueada)
        if not encontrado:
            return None
        dia, hora = encontrado
        return {
            "fecha": dia,
            "hora": hora,
            "label": hora.strftime("%H:%M"),
            "url": self._crear_url_reserva(odontologo, dia, hora, configuracion_tipo),
        }

    def _crear_opciones_horarias(self, odontologo, fecha, horarios, configuracion_tipo=None):
        if not odontologo or not fecha:
            return []

        return [
            {
                "hora": horario,
                "label": horario.strftime("%H:%M"),
                "url": self._crear_url_reserva(odontologo, fecha, horario, configuracion_tipo),
            }
            for horario in horarios
        ]

    @staticmethod
    def _obtener_horarios_de_la_ventana(odontologo, duracion_minutos):
        rango = obtener_rango_reserva_publica()
        dias = (rango.fecha_maxima - rango.fecha_minima).days + 1
        return obtener_horarios_publicos_por_dia(
            odontologo=odontologo,
            fechas=[rango.fecha_minima + timedelta(days=offset) for offset in range(dias)],
            duracion_minutos=duracion_minutos,
        )

    def _obtener_dias_cercanos(self, odontologo, fecha, horarios_por_dia, configuracion_tipo=None):
        rango = obtener_rango_reserva_publica()
        limite = _obtener_entero_configurado(
            "TURNOS_PUBLIC_BOOKING_NEARBY_DAYS_LIMIT",
            PUBLIC_BOOKING_NEARBY_DAYS_LIMIT_DEFAULT,
        )
        limite = max(1, limite)
        candidatos = self._obtener_fechas_candidatas_dias_cercanos(rango, fecha, limite)
        return [
            self._crear_dia_cercano(odontologo, dia, fecha, configuracion_tipo)
            for dia in candidatos
            if horarios_por_dia.get(dia)
        ]

    @staticmethod
    def _crear_dia_cercano(odontologo, dia, fecha_seleccionada, configuracion_tipo=None):
        return {
            "fecha": dia,
            "cantidad": None,
            "seleccionado": dia == fecha_seleccionada,
            "url": _crear_url_seleccion(odontologo, dia, configuracion_tipo),
        }

    @staticmethod
    def _obtener_fechas_candidatas_dias_cercanos(rango, fecha_seleccionada, limite):
        candidatos = [
            rango.fecha_minima + timedelta(days=offset)
            for offset in range(min(limite, (rango.fecha_maxima - rango.fecha_minima).days + 1))
        ]

        if (
            rango.fecha_minima <= fecha_seleccionada <= rango.fecha_maxima
            and fecha_seleccionada not in candidatos
        ):
            candidatos.append(fecha_seleccionada)

        return sorted(candidatos)

    @staticmethod
    def _crear_url_reserva(odontologo, fecha, hora, configuracion_tipo=None):
        parametros = {
            "odontologo": odontologo.pk,
            "fecha": fecha.isoformat(),
            "hora_inicio": hora.strftime("%H:%M"),
        }
        if configuracion_tipo:
            parametros["tipo_turno"] = configuracion_tipo.tipo_turno_id
        querystring = urlencode(parametros)
        return f"{reverse('turnos:solicitud_publica_datos')}?{querystring}"


class SolicitudTurnoPublicaView(
    PublicShellMixin,
    SolicitudTurnoPublicaDisponibilidadMixin,
    TemplateView,
):
    template_name = "turnos/solicitud_publica_seleccion.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        busqueda_form = self._obtener_busqueda_form()
        disponibilidad = {}

        if busqueda_form.is_valid():
            disponibilidad = self._crear_disponibilidad_publica(
                busqueda_form.cleaned_data["odontologo"],
                busqueda_form.cleaned_data["fecha"],
                obtener_configuracion_tipo_publica(
                    busqueda_form.cleaned_data["odontologo"],
                    busqueda_form.cleaned_data["tipo_turno"],
                ),
            )

        # El profesional se conserva aunque todavía falte elegir el motivo o la fecha.
        odontologo = getattr(busqueda_form, "cleaned_data", {}).get("odontologo")
        configuraciones_tipos = (
            list(configuraciones_tipos_publicos(odontologo)) if odontologo else []
        )
        context["busqueda_form"] = busqueda_form
        context["hay_odontologos"] = Odontologo.objects.filter(activo=True).exists()
        context["configuraciones_tipos_iniciales"] = configuraciones_tipos
        context["motivos_habilitados"] = tipos_turno_publicos().exists()
        context["mostrar_motivos"] = bool(configuraciones_tipos)
        context.update(
            {
                "odontologo": odontologo,
                "tipo_turno": None,
                "configuracion_tipo": None,
                "fecha": None,
                "horarios_manana": [],
                "horarios_tarde": [],
                "proximo_disponible": None,
                "mensaje_sin_horarios": "",
                "dias_cercanos": [],
                "dias_sin_horarios": [],
                "avisos_cierre": [],
                **disponibilidad,
            }
        )
        return context

    def _obtener_busqueda_form(self):
        data = self.request.GET if self.request.GET else None
        if data is not None and set(data) <= {"tipo_turno"}:
            # Un motivo sin profesional no es una búsqueda: abre la selección sin errores.
            data = None
        return SolicitudTurnoBusquedaPublicaForm(
            data or self._obtener_busqueda_con_profesional_unico(),
            initial={"fecha": obtener_rango_reserva_publica().fecha_minima},
            auto_id="id_busqueda_%s",
        )

    @staticmethod
    def _obtener_busqueda_con_profesional_unico():
        """Con un solo profesional no hay nada que elegir: abre su primer día con lugar."""
        odontologos = list(Odontologo.objects.filter(activo=True)[:2])
        if len(odontologos) != 1:
            return None
        proximo = buscar_proximo_horario_publico(
            odontologos[0],
            obtener_rango_reserva_publica().fecha_minima,
            odontologos[0].duracion_turno_minutos,
        )
        if not proximo:
            return None
        return {"odontologo": odontologos[0].pk, "fecha": proximo[0].isoformat()}


class SolicitudTurnoPublicaTiposView(View):
    http_method_names = ["get"]

    def get(self, request):
        odontologo = SolicitudTurnoPublicaHorariosView._obtener_odontologo(
            request.GET.get("odontologo")
        )
        if not odontologo:
            return JsonResponse(
                {
                    "ok": False,
                    "tipos": [],
                    "codigo": "odontologo_invalido",
                    "mensaje": "No se encontró el profesional seleccionado.",
                }
            )

        configuraciones = list(configuraciones_tipos_publicos(odontologo))
        return JsonResponse(
            {
                "ok": True,
                "odontologo": {
                    "id": odontologo.pk,
                    "nombre": odontologo.nombre_completo,
                },
                "tipos": [
                    {
                        "configuracion_id": configuracion.pk,
                        "tipo_turno_id": configuracion.tipo_turno_id,
                        "nombre": configuracion.tipo_turno.nombre,
                        "descripcion": configuracion.tipo_turno.descripcion_publica,
                        "icono": configuracion.tipo_turno.icono or "calendar",
                        "duracion_aproximada": configuracion.duracion_atencion_minutos,
                    }
                    for configuracion in configuraciones
                ],
                "mensaje": "Elegí el motivo de la visita." if configuraciones else "",
            }
        )


class SolicitudTurnoPublicaHorariosView(SolicitudTurnoPublicaDisponibilidadMixin, View):
    def get(self, request):
        inicio = perf_counter()
        odontologo = self._obtener_odontologo(request.GET.get("odontologo"))
        fecha = self._obtener_fecha(request.GET.get("fecha"))

        if not request.GET.get("odontologo"):
            return self._respuesta_error(
                "sin_odontologo",
                "Elegí un odontólogo para ver los horarios disponibles.",
            )

        if not odontologo:
            return self._respuesta_error(
                "odontologo_invalido",
                "No se encontró el odontólogo seleccionado.",
            )

        try:
            configuracion_tipo = resolver_tipo_turno_publico(
                odontologo,
                request.GET.get("tipo_turno"),
            )
        except ValidationError as error:
            return self._respuesta_error(error.code, error.message, odontologo=odontologo)

        if not request.GET.get("fecha"):
            return self._respuesta_error(
                "sin_fecha",
                "Elegí una fecha para ver horarios disponibles.",
                odontologo=odontologo,
            )

        if not fecha:
            return self._respuesta_error(
                "fecha_invalida",
                "Ingresá una fecha válida.",
                odontologo=odontologo,
            )

        try:
            validar_fecha_reserva_publica(fecha)
        except ValidationError as error:
            return self._respuesta_error(
                "fecha_fuera_de_ventana",
                error.messages[0],
                odontologo=odontologo,
            )

        try:
            disponibilidad = self._crear_disponibilidad_publica(
                odontologo,
                fecha,
                configuracion_tipo,
            )
        except Exception:
            duracion_ms = round((perf_counter() - inicio) * 1000)
            logger.exception(
                "Error al cargar horarios publicos. odontologo_id=%s fecha=%s duracion_ms=%s",
                odontologo.pk,
                fecha.isoformat(),
                duracion_ms,
            )
            return self._respuesta_error(
                "error_horarios",
                "No se pudieron cargar los horarios. Intenta nuevamente.",
                status=500,
            )

        return self._respuesta_horarios(odontologo, fecha, disponibilidad, inicio)

    def _respuesta_error(self, codigo, mensaje, *, odontologo=None, status=200):
        payload = {"ok": False, "codigo": codigo, "mensaje": mensaje}

        if odontologo is not None:
            payload["odontologo"] = self._serializar_odontologo(odontologo)

        return JsonResponse(payload, status=status)

    def _respuesta_horarios(self, odontologo, fecha, disponibilidad, inicio):
        horarios_manana = disponibilidad["horarios_manana"]
        horarios_tarde = disponibilidad["horarios_tarde"]
        duracion_ms = round((perf_counter() - inicio) * 1000)

        logger.info(
            (
                "Horarios publicos cargados. odontologo_id=%s fecha=%s duracion_ms=%s "
                "horarios_manana=%s horarios_tarde=%s dias_cercanos=%s cache_hit=%s"
            ),
            odontologo.pk,
            fecha.isoformat(),
            duracion_ms,
            len(horarios_manana),
            len(horarios_tarde),
            len(disponibilidad["dias_cercanos"]),
            disponibilidad.get("cache_hit", False),
        )

        return JsonResponse(
            {
                "ok": True,
                "mensaje": (
                    "Horarios disponibles actualizados."
                    if horarios_manana or horarios_tarde
                    else disponibilidad["mensaje_sin_horarios"]
                ),
                "odontologo": self._serializar_odontologo(odontologo),
                "tipo_turno": self._serializar_tipo_turno(disponibilidad["configuracion_tipo"]),
                "fecha": self._serializar_fecha(fecha),
                "dias_cercanos": [
                    self._serializar_dia_cercano(dia) for dia in disponibilidad["dias_cercanos"]
                ],
                "dias_sin_horarios": disponibilidad["dias_sin_horarios"],
                "avisos_cierre": disponibilidad["avisos_cierre"],
                "horarios_manana": self._serializar_horarios(horarios_manana),
                "horarios_tarde": self._serializar_horarios(horarios_tarde),
                "proximo_disponible": self._serializar_proximo_disponible(
                    disponibilidad["proximo_disponible"]
                ),
            }
        )

    @staticmethod
    def _obtener_odontologo(odontologo_id):
        if not odontologo_id:
            return None

        try:
            return (
                Odontologo.objects.select_related("usuario")
                .filter(
                    pk=odontologo_id,
                    activo=True,
                )
                .first()
            )
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _obtener_fecha(valor):
        if not valor:
            return None

        return parsear_fecha(valor)

    @staticmethod
    def _serializar_odontologo(odontologo):
        return {
            "id": odontologo.pk,
            "nombre": odontologo.nombre_completo,
            "especialidad": odontologo.especialidad or "Odontología general",
            "duracion": odontologo.duracion_turno_minutos,
            "matricula": odontologo.matricula,
            "celular": odontologo.celular,
            "foto_url": odontologo.foto_perfil_url,
            "foto_object_position": odontologo.foto_object_position,
            "inicial": odontologo.nombre_completo[:1],
        }

    @staticmethod
    def _serializar_tipo_turno(configuracion_tipo):
        if not configuracion_tipo:
            return None
        return {
            "id": configuracion_tipo.tipo_turno_id,
            "nombre": configuracion_tipo.tipo_turno.nombre,
            "duracion_aproximada": configuracion_tipo.duracion_atencion_minutos,
        }

    @staticmethod
    def _serializar_fecha(fecha):
        return {
            "iso": fecha.isoformat(),
            "display": date_format(fecha, "l d/m/Y"),
        }

    @staticmethod
    def _serializar_dia_cercano(dia):
        return {
            "fecha": dia["fecha"].isoformat(),
            "label": dia["fecha"].strftime("%d/%m"),
            "cantidad": dia["cantidad"],
            "seleccionado": dia["seleccionado"],
            "url": dia["url"],
        }

    @staticmethod
    def _serializar_horarios(horarios):
        return [{"label": opcion["label"], "url": opcion["url"]} for opcion in horarios]

    @classmethod
    def _serializar_proximo_disponible(cls, proximo_disponible):
        if not proximo_disponible:
            return None
        return {
            "fecha": cls._serializar_fecha(proximo_disponible["fecha"]),
            "hora": proximo_disponible["label"],
            "url": proximo_disponible["url"],
        }


class SolicitudTurnoPublicaDatosView(PublicShellMixin, FormView):
    form_class = SolicitudTurnoPublicaForm
    template_name = "turnos/solicitud_publica_form.html"
    success_url = reverse_lazy("turnos:solicitud_publica_ok")
    turnstile_requerido = False
    proteccion_no_disponible = False

    def get_initial(self):
        initial = super().get_initial()
        reserva = self._obtener_reserva_desde_get()

        if reserva:
            initial.update(reserva)

        if self.request.method == "GET":
            initial["idempotency_token"] = generar_idempotency_token(self.request)

        return initial

    def get(self, request, *args, **kwargs):
        if not self._obtener_reserva_desde_get():
            messages.error(
                request,
                "Elegí un horario disponible antes de completar tus datos.",
            )
            return redirect("turnos:solicitud_publica")

        try:
            return super().get(request, *args, **kwargs)
        except ProteccionSolicitudPublicaError as error:
            self.proteccion_no_disponible = True
            form = self.get_form()
            form.add_error(None, error.mensaje)
            return self._form_invalid_con_estado(form, error.status_code, error.retry_after)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        reserva = self._obtener_reserva_desde_get() or self._obtener_reserva_desde_post()
        context.update(reserva or {})
        documento = self.request.POST.get("documento") if self.request.method == "POST" else ""
        if self.proteccion_no_disponible:
            context["turnstile_requerido"] = False
        else:
            context["turnstile_requerido"] = (
                self.turnstile_requerido
                if self.request.method == "POST"
                else turnstile_requerido_para_request(self.request, documento)
            )
        context["turnstile_site_key"] = settings.TURNSTILE_SITE_KEY

        if reserva:
            context["url_seleccion"] = _crear_url_seleccion(
                reserva["odontologo"],
                reserva["fecha"],
                reserva.get("configuracion_tipo"),
            )
            context["hora_fin"] = self._calcular_hora_fin(reserva)
        else:
            # El motivo pudo retirarse mientras completaba sus datos: que pueda volver a elegir.
            datos = getattr(context["form"], "cleaned_data", {})
            if datos.get("odontologo") and datos.get("fecha"):
                context["url_seleccion"] = _crear_url_seleccion(datos["odontologo"], datos["fecha"])

        return context

    def post(self, request, *args, **kwargs):
        try:
            intento = registrar_intento_creacion_publica(request)
            self.turnstile_requerido = intento.requiere_turnstile
        except ProteccionSolicitudPublicaError as error:
            self.turnstile_requerido = isinstance(error, TurnstileSolicitudPublicaInvalido)
            return self._form_invalid_por_proteccion(self.get_form(), error)

        if self._existe_duplicado_exacto_desde_post():
            try:
                resultado_idempotencia = adquirir_idempotencia(
                    request,
                    request.POST.get("idempotency_token"),
                )
                if resultado_idempotencia.debe_procesar:
                    with transaction.atomic():
                        completar_idempotencia(resultado_idempotencia.token_hash)
            except ProteccionSolicitudPublicaError as error:
                return self._form_invalid_por_proteccion(self.get_form(), error)

            return self._redirigir_confirmacion()

        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        resultado_idempotencia = None

        try:
            resultado_idempotencia = adquirir_idempotencia(
                self.request,
                form.cleaned_data.get("idempotency_token"),
            )

            if resultado_idempotencia.es_repetido:
                if resultado_idempotencia.estado != IdempotenciaSolicitudPublica.Estado.COMPLETED:
                    # El primer envío todavía puede fallar: no se confirma nada.
                    raise SolicitudPublicaEnProcesoError(retry_after=5)
                self.request.session.setdefault(SOLICITUD_PUBLICA_CONFIRMADA_SESSION_KEY, None)
                # El reenvío puede traer otros datos: se conserva lo que ya se registró.
                return redirect(self.get_success_url())

            with transaction.atomic():
                crear_solicitud_turno_publica_resultado(form.cleaned_data)
                completar_idempotencia(resultado_idempotencia.token_hash)
        except ValidationError as error:
            respuesta_liberacion = self._liberar_idempotencia_adquirida(
                form,
                resultado_idempotencia,
            )

            if respuesta_liberacion:
                return respuesta_liberacion

            self._agregar_errores_de_validacion(form, error)
            return self.form_invalid(form)
        except MaximoSolicitudesPendientesError as error:
            respuesta_liberacion = self._liberar_idempotencia_adquirida(
                form,
                resultado_idempotencia,
            )

            if respuesta_liberacion:
                return respuesta_liberacion

            form.add_error(None, error.mensaje)
            return self._form_invalid_con_estado(
                form,
                429,
                settings.TURNOS_PUBLIC_BOOKING_DNI_WINDOW_SECONDS,
            )
        except ProteccionSolicitudPublicaError as error:
            return self._form_invalid_por_proteccion(form, error)
        except OperationalError as error:
            if not es_espera_de_base_agotada(error):
                raise
            # Un lock o una consulta agotaron su tiempo: la transacción ya se revirtió. Se libera
            # la idempotencia (sin esto el reenvío quedaría bloqueado hasta vencer el lease) y se
            # responde con el mensaje neutral existente. No se reintenta la mutación.
            logger.warning(
                "Espera de base agotada al crear la solicitud publica. error_type=%s sqlstate=%s",
                error.__class__.__name__,
                sqlstate_de(error),
            )
            respuesta_liberacion = self._liberar_idempotencia_adquirida(
                form,
                resultado_idempotencia,
            )

            if respuesta_liberacion:
                return respuesta_liberacion

            form.add_error(None, MENSAJE_PROTECCION_NO_DISPONIBLE)
            return self._form_invalid_con_estado(
                form,
                503,
                RETRY_AFTER_PROTECCION_PUBLICA_SECONDS,
            )

        return self._redirigir_confirmacion()

    def _redirigir_confirmacion(self):
        # Neutral: es un eco de lo enviado, igual para turnos nuevos, duplicados y archivados.
        reserva = self._obtener_reserva_desde_post()
        self.request.session[SOLICITUD_PUBLICA_CONFIRMADA_SESSION_KEY] = (
            {
                "odontologo": reserva["odontologo"].nombre_completo,
                "tipo_turno": reserva["tipo_turno"].nombre if reserva.get("tipo_turno") else "",
                "fecha": reserva["fecha"].isoformat(),
                "hora_inicio": reserva["hora_inicio"].strftime("%H:%M"),
                "hora_fin": self._calcular_hora_fin(reserva).strftime("%H:%M"),
            }
            if reserva
            else None
        )
        return redirect(self.get_success_url())

    @staticmethod
    def _calcular_hora_fin(reserva):
        inicio = datetime.combine(reserva["fecha"], reserva["hora_inicio"])
        return (inicio + timedelta(minutes=reserva["duracion_atencion_minutos"])).time()

    def _form_invalid_por_proteccion(self, form, error):
        form.add_error(None, error.mensaje)
        return self._form_invalid_con_estado(form, error.status_code, error.retry_after)

    @staticmethod
    def _agregar_errores_de_validacion(form, error):
        if hasattr(error, "message_dict"):
            for field, errores in error.message_dict.items():
                form.add_error(field if field in form.fields else None, errores)
        else:
            form.add_error(None, error)

    def _form_invalid_con_estado(self, form, status_code, retry_after=None):
        response = self.form_invalid(form)
        response.status_code = status_code

        if retry_after:
            response["Retry-After"] = str(retry_after)

        return response

    def _liberar_idempotencia_adquirida(self, form, resultado_idempotencia):
        if not resultado_idempotencia or not resultado_idempotencia.debe_procesar:
            return None

        try:
            liberar_idempotencia(resultado_idempotencia.token_hash)
        except ProteccionSolicitudPublicaError as error:
            return self._form_invalid_por_proteccion(form, error)

        return None

    def _existe_duplicado_exacto_desde_post(self):
        return obtener_solicitud_duplicada_exacta(self.request.POST) is not None

    def _obtener_reserva_desde_get(self):
        return self._obtener_reserva(self.request.GET, validar_disponibilidad=True)

    def _obtener_reserva_desde_post(self):
        return self._obtener_reserva(self.request.POST, validar_disponibilidad=False)

    @staticmethod
    def _obtener_reserva(data, validar_disponibilidad):
        odontologo_id = data.get("odontologo")
        fecha = parsear_fecha(data.get("fecha") or "")
        hora_inicio = parsear_hora(data.get("hora_inicio") or "")

        if not odontologo_id or not fecha or not hora_inicio:
            return None

        try:
            validar_fecha_reserva_publica(fecha)
        except ValidationError:
            return None

        try:
            odontologo = Odontologo.objects.filter(pk=odontologo_id, activo=True).first()
        except (TypeError, ValueError):
            return None

        if not odontologo:
            return None

        try:
            configuracion_tipo = resolver_tipo_turno_publico(odontologo, data.get("tipo_turno"))
        except ValidationError:
            return None

        atencion, bloqueada = duraciones_por_modulos(odontologo, configuracion_tipo)
        if validar_disponibilidad:
            horarios = obtener_horarios_publicos_disponibles(
                odontologo=odontologo,
                fecha=fecha,
                duracion_minutos=bloqueada,
            )

            if hora_inicio not in horarios:
                return None

        return {
            "odontologo": odontologo,
            "tipo_turno": configuracion_tipo.tipo_turno if configuracion_tipo else None,
            "configuracion_tipo": configuracion_tipo,
            "duracion_atencion_minutos": atencion,
            "fecha": fecha,
            "hora_inicio": hora_inicio,
        }


class SolicitudTurnoPublicaOkView(PublicShellMixin, TemplateView):
    template_name = "turnos/solicitud_publica_ok.html"

    def get(self, request, *args, **kwargs):
        # `None` es un envío real sin detalle para mostrar; sin la clave no se envió nada.
        if SOLICITUD_PUBLICA_CONFIRMADA_SESSION_KEY not in request.session:
            return redirect("turnos:solicitud_publica")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pedido = self.request.session.get(SOLICITUD_PUBLICA_CONFIRMADA_SESSION_KEY)
        context["pedido"] = {**pedido, "fecha": parsear_fecha(pedido["fecha"])} if pedido else None
        return context
