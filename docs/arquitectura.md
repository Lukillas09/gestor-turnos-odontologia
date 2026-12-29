# Arquitectura del Proyecto

Este documento describe la arquitectura actual de `gestor-turnos-odontologia` según el código del repositorio.

El proyecto sigue una separación simple por apps Django, con reglas de negocio concentradas en modelos, servicios, selectores y permisos. La intención es mantener el sistema entendible, testeable y fácil de extender.

## Objetivo

Administrar turnos de un consultorio odontológico con dos superficies bien separadas:

- Interfaz pública para pacientes.
- Panel interno para odontólogos, recepción y administración.

Además, el sistema incluye historia clínica, odontograma, adjuntos clínicos, Google Calendar y notificaciones por email.

## Apps Principales

### `config`

Responsabilidades:

- Settings de Django.
- Carga de variables de entorno desde `.env`.
- Configuración de base de datos por `DATABASE_URL`.
- Configuración de email, storage, seguridad HTTPS y logs.
- URLs globales.
- Backend propio de email por API HTTP.
- Backend de storage para Supabase Storage.

Archivos relevantes:

- `config/settings.py`
- `config/env.py`
- `config/database.py`
- `config/email_backends.py`
- `config/storage_backends.py`
- `config/urls.py`

### `usuarios`

Responsabilidades:

- Login interno.
- Dashboard interno.
- Perfil del usuario/odontólogo.
- Roles por grupos de Django.
- Mixins de permisos para vistas internas.
- Scope de datos según usuario.

Roles actuales:

- `Recepcionista`
- `Odontologo`
- `Administrador`

Las reglas de acceso principales viven en `usuarios/roles.py`.

### `pacientes`

Responsabilidades:

- Datos personales y administrativos del paciente.
- Ficha odontológica.
- Asociación paciente-odontólogo.
- Derivación/asignación a otro odontólogo.
- Borrado seguro con confirmaciones.
- Perfil clínico del paciente.
- Avisos para volver a citar (`pacientes/retornos/`).

Modelos:

- `Paciente`
- `FichaOdontologica`
- `PacienteOdontologo`
- `TratamientoRetorno`
- `RetornoPaciente`

Volver a citar:

- El odontólogo registra qué hizo y cuándo vuelve el paciente; no se deduce del turno, porque `Turno` no guarda asistencia y un mismo servicio puede cubrir tratamientos con plazos distintos.
- Hay un solo retorno activo por paciente, odontólogo y tratamiento. Uno más nuevo reemplaza al anterior.
- La lista se calcula al abrirla: no hay tareas programadas. Un turno futuro con ese odontólogo saca al paciente de la lista y cancelarlo lo devuelve.
- El botón redirige a `wa.me` con el mensaje escrito y anota "WhatsApp abierto". El sistema no envía mensajes ni sabe si se enviaron.
- Si el teléfono es ambiguo, no se arma el enlace y se pide revisarlo (`pacientes/retornos/whatsapp.py`).

Notas:

- Un paciente puede estar asociado a varios odontólogos.
- La ficha odontológica concentra datos personales, cobertura, contacto y alertas clínicas.
- El perfil del paciente muestra resumen clínico, turnos, historia reciente y asociaciones.

### `turnos`

Responsabilidades:

- Odontólogos.
- Disponibilidad por día de semana.
- Turnos.
- Excepciones operativas de agenda.
- Solicitud pública.
- Autogestión pública con OTP por email, sesión temporal y permisos de acción de un solo uso.
- Agenda por día, por semana y en lista.
- Emails transaccionales.
- Recordatorios.
- Google Calendar OAuth y sincronización.

Modelos:

- `Odontologo`
- `DisponibilidadOdontologo`
- `ExcepcionAgenda`
- `Turno`
- `SolicitudTurnoPublica`
- `DesafioAccesoPublicoTurnos`
- `AccionPublicaTurno`
- `GoogleCalendarConexion`
- `TipoTurno`
- `TipoTurnoOdontologo`
- `ConfiguracionAgendaInteligente` (sin uso: conserva la configuración del motor retirado)

`SolicitudTurnoPublica` separa lo enviado desde la web pública del registro principal del paciente. Guarda documento, nombre, apellido, teléfono, email y motivo enviados como fotografía de auditoría, junto con diferencias detectadas, estado de revisión, usuario revisor y campos aceptados/descartados. Esa fotografía no debe usarse como fuente confiable para datos clínicos ni reemplaza automáticamente a `Paciente`.

Capas internas:

- `models.py`: estructura y validaciones esenciales.
- `forms/`: paquete de formularios por dominio. `__init__.py` reexporta los nombres públicos históricos para conservar `from turnos.forms import TurnoForm`.
  - `fields.py`: campos y conversiones reutilizables.
  - `turnos.py`: formularios internos de turno, confirmación, filtros y búsqueda de horarios.
  - `solicitudes_publicas.py`: solicitud pública inicial y revisión interna de datos enviados.
  - `public_access.py`: formularios OTP, cancelación y reprogramación pública segura.
  - `tipos_turno.py`: catálogo de motivos y configuración por odontólogo.
  - `agenda.py`: filtros de agenda.
  - `excepciones.py`: formulario de bloqueos/excepciones de agenda.
- `views/`: paquete de vistas por dominio. `__init__.py` reexporta las clases usadas por URLs y tests para mantener compatibilidad.
  - `turnos.py`: listado, detalle, alta, edición, confirmación, cancelación, reprogramación y horarios internos.
  - `public_booking.py`: landing/selección/formulario/confirmación del flujo público de solicitud.
  - `solicitudes_publicas.py`: bandeja, alertas administrativas y revisión de solicitudes.
  - `agenda.py`: agenda diaria y semanal.
  - `excepciones.py`: ABM operativo de excepciones.
  - `google_calendar.py`: OAuth y conexión de Google Calendar.
  - `tipos_turno.py`: gestión interna de servicios según rol.
  - `helpers.py`: helpers de presentación compartidos.
- `services.py`: casos de uso que modifican datos.
- `selectors.py`: consultas reutilizables y cálculo de disponibilidad.
- `excepciones.py`: ventana pública de reserva, bloqueos operativos, detección de turnos afectados y locks técnicos por agenda.
- `tipos_turno.py`: consultas de motivos, duración por módulos y snapshots de turnos internos.
- `excepcion_permissions.py`: permisos de excepciones por rol y por odontólogo.
- `notifications.py`: notificaciones de email.
- `integrations/google_calendar.py`: cliente HTTP de Google Calendar.
- `integrations/post_commit.py`: recarga el turno y ejecuta Calendar/email después del commit.
- `google_calendar_oauth.py`: guardado/desconexión OAuth.
- `google_calendar_sync.py`: coordinación entre turnos y Google Calendar.
- `solicitudes_publicas/`: caso de uso transaccional de solicitud pública, comparación de datos, selectores y permisos de revisión.
- `public_access/`: OTP público, sesión temporal, rate limiting transaccional en PostgreSQL y acciones públicas de un solo uso.
- `LimitePublico` e `IdempotenciaSolicitudPublica`: estado compartido entre workers; Redis y `LocMemCache` quedan fuera de las garantías de seguridad.

`turnos/models.py` no se divide todavía para evitar riesgos de imports circulares y cambios accidentales en migraciones. El plan técnico está documentado en `docs/refactor_modelos_turnos.md`.

### `consultorio`

Responsabilidades:

- Perfil singleton del consultorio para una instalación y una base de datos.
- Nombre comercial, nombre corto, logo, contacto, textos públicos, política de cancelación y color principal.
- Responsable de los datos que se publica en `/privacidad/`; si está vacío se usan el nombre comercial y la dirección visible.
- Ventana de reserva pública, reserva el mismo día y anticipación mínima.
- Context processor global de solo lectura para templates.
- Pantalla interna `/configuracion/consultorio/` para usuarios con permiso de gestión del consultorio.
- Datos explícitos para emails transaccionales, sin cambiar `DEFAULT_FROM_EMAIL`.
- Registro de errores inesperados sin datos personales (`ErrorInterno`) y `/estado/`, que lee el control automático.

Reglas:

- No es multi-tenant y no agrega FK de consultorio a pacientes, turnos, historias ni odontólogos.
- Usa `pk=1` como identificador estable.
- El context processor no crea registros en cada request; si falta la fila, usa defaults seguros en memoria.
- La vista interna puede crear la fila con `get_or_create`.
- El logo usa el storage default de Django, por lo que funciona con filesystem local o Supabase Storage.
- La limpieza del logo anterior se ejecuta después del commit; si falla el borrado remoto, se registra un warning seguro y no se revierte la configuración ya guardada.
- No permite SVG, valida tamaño máximo y evita usar valores arbitrarios como CSS.

### `historias`

Responsabilidades:

- Asientos de historia clínica por paciente con estado borrador/finalizado.
- Versiones completas append-only de cada cambio efectivo.
- Finalización transaccional y folio secuencial por paciente.
- Enmiendas inmutables para correcciones posteriores.
- Adjuntos privados con SHA-256.
- Sellos HMAC-SHA-256 encadenados y verificación operativa.
- Exportación clínica completa y auditada.
- Auditoría de acceso y actuaciones sin contenido clínico en los motivos.
- Integración opcional con referencias del odontograma existente.

Modelos:

- `HistoriaClinica`
- `HistoriaClinicaAdjunto`
- `HistoriaClinicaVersion`
- `HistoriaClinicaEnmienda`
- `AccesoClinicoAuditoria`

Reglas actuales:

- Solo usuarios con perfil de odontólogo pueden acceder a historia clínica.
- Un odontólogo puede ver según las reglas de permisos clínicos.
- La creación exige asociación del odontólogo con el paciente.
- La edición de borradores queda limitada al odontólogo responsable y exige motivo.
- Las escrituras pasan por `historias/services.py` con transacciones y locks.
- Una entrada finalizada no se edita ni se elimina; toda corrección es una enmienda.
- Versiones, enmiendas y adjuntos clínicos no admiten borrado físico.
- PostgreSQL agrega triggers de inmutabilidad; SQLite conserva constraints y controles
  de aplicación para desarrollo y tests.
- `historias/integrity.py` implementa serialización canónica y sellos de integridad. El
  HMAC no es una firma digital.

El diseño, la migración legacy, la exportación y las limitaciones están detallados en
[`docs/historia_clinica_inmutable.md`](historia_clinica_inmutable.md).

### `odontogramas`

Responsabilidades:

- Reglas del odontograma FDI en `domain.py`: piezas, caras, tipos de registro y qué sigue vigente.
- Registros por pieza que pertenecen a una entrada de historia clínica.
- Página de solo lectura con el estado de la boca y el historial por pieza.
- Editor dentro del formulario de la entrada clínica.

Modelos:

- `RegistroDental`: lo que se vio o se hizo en una pieza durante una atención.
- `Odontograma` y `EstadoDental`: primera versión, de solo lectura.

El detalle está en [Odontograma](odontograma.md).

## Flujo de URLs

URLs públicas:

```text
/                                      landing pública
/turnos/solicitar/                     selección pública de turno
/turnos/solicitar/tipos/               servicios públicos del odontólogo
/turnos/solicitar/horarios/            endpoint JSON de horarios públicos
/turnos/solicitar/datos/               formulario público de datos mínimos
/turnos/solicitar/gracias/             confirmación pública
/turnos/mis-turnos/solicitar-acceso/  solicitud de acceso publico por OTP
/turnos/mis-turnos/verificar/         verificacion de codigo OTP
/turnos/mis-turnos/                   listado publico de turnos activos con sesion verificada
/turnos/mis-turnos/cerrar/            cierre de sesion publica
/turnos/mis-turnos/<uuid>/cancelar/   cancelacion publica por permiso persistente
/turnos/mis-turnos/<uuid>/reprogramar/ reprogramacion publica por permiso persistente
```

URLs internas:

```text
/cuentas/login/
/inicio/
/perfil/
/perfil/contrasena/
/pacientes/
/volver-a-citar/
/volver-a-citar/paciente/<paciente_id>/
/volver-a-citar/tratamientos/
/turnos/
/turnos/agenda/dia/
/turnos/agenda/semana/
/turnos/excepciones/
/turnos/excepciones/nueva/
/turnos/excepciones/<id>/editar/
/turnos/configuracion/servicios/
/turnos/alertas-administrativas/
/turnos/solicitudes-publicas/       # compatibilidad: redirige a Turnos o Alertas
/turnos/solicitudes-publicas/<uuid>/ # compatibilidad: redirige al turno si existe
/turnos/google-calendar/
/historias/pacientes/<paciente_id>/
/odontogramas/pacientes/<paciente_id>/
/admin/
```

`/odontogramas/pacientes/<paciente_id>/` es de solo lectura. Los cambios se cargan en el borrador de una entrada de historia clínica.

### `indicaciones`

Responsabilidades:

- plantillas clínicas configurables con historial append-only;
- borradores asociados al odontólogo autenticado y al alcance clínico del paciente;
- emisión transaccional e idempotente con snapshots, PDF A4, SHA-256 y HMAC;
- almacenamiento en el alias privado `clinical_private`;
- descarga autenticada y auditada, sin depender de una URL pública del storage;
- email adjunto posterior al commit, con estado e intentos independientes;
- anulación sin borrado y reemplazos vinculados.

Las vistas coordinan formularios y servicios; las reglas de transición viven en
`indicaciones/services.py` y `indicaciones/models.py`. PostgreSQL agrega triggers para
versiones, borrado físico e inmutabilidad de emitidas/anuladas. La auditoría reutiliza
`AccesoClinicoAuditoria` y la firma HMAC reutiliza `historias/integrity.py`.

El diseño completo está en
[`docs/indicaciones_postoperatorias.md`](indicaciones_postoperatorias.md).

## Reglas de Turnos

Estados válidos:

- `pendiente`
- `confirmado`
- `cancelado`

Reglas:

- Turnos internos: se crean como `confirmado`.
- Turnos públicos: se crean como `pendiente`; usan el módulo del odontólogo (`duracion_turno_minutos`) o los módulos enteros del motivo elegido, derivados y revalidados en el servidor.
- Solicitudes públicas normales: crean un `Turno` y una `SolicitudTurnoPublica`; el turno aparece directamente en Solicitudes y Agenda.
- `SolicitudTurnoPublica` se conserva como auditoría de los datos enviados, diferencias, revisor, fecha de revisión y campos aceptados/descartados.
- Si el DNI ya existe, los datos enviados no modifican automáticamente el `Paciente`; sólo se aplican campos seleccionados desde la revisión interna.
- Si el DNI corresponde a un paciente archivado, no se crea turno y la solicitud queda como alerta administrativa sin reactivar ni borrar pacientes.
- Turnos pendientes y confirmados bloquean disponibilidad.
- Turnos cancelados no bloquean disponibilidad.
- No se puede crear turno en odontólogo inactivo.
- El turno debe estar dentro de una disponibilidad activa.
- El turno debe terminar el mismo día.
- No puede superponerse con otro turno activo del mismo odontólogo.
- No puede caer dentro de una `ExcepcionAgenda` activa que afecte al odontólogo o a todo el consultorio.
- Los turnos públicos solo pueden reservarse o reprogramarse dentro de la ventana pública configurada en `ConfiguracionConsultorio`.
- La confirmación de un pendiente permite elegir duración real. Si el turno proviene de una solicitud pública pendiente, la revisión de datos y la confirmación se ejecutan juntas en una transacción.
- Si la duración real genera conflicto, el turno no cambia de estado.
- Crear o actualizar una excepción que afecta turnos existentes requiere confirmación explícita en dos pasos; esos turnos no se cancelan automáticamente.
- Las excepciones de agenda no se sincronizan con Google Calendar.
- Las superficies del paciente usan `hora_fin_atencion`; agenda, solapamientos y Calendar usan
  `hora_fin_bloqueada`.

El orden canónico de locks para mutaciones concurrentes es: agendas por
`(odontologo_id, fecha)`, turnos por `pk`, solicitudes por `pk` y acciones públicas por `pk`.
La reserva web y la reprogramación web también bloquean la fila del paciente, para que no obtenga a
la vez dos turnos simultáneos con distintos odontólogos.
Las referencias leídas antes de la transacción se revalidan después de adquirir esos locks.
PostgreSQL es la referencia para estas garantías; SQLite permite pruebas funcionales, pero no
equivale a `select_for_update()`.

Los turnos guardan una copia del motivo y su duración, por lo que editar o desactivar un tipo no
cambia turnos existentes. El POST final bloquea la agenda y recalcula sin caché; la
reprogramación usa la duración histórica del turno. El detalle está en
[`flujo-turnos.md`](flujo-turnos.md).

## Permisos y Alcance de Datos

El scope de pacientes y turnos se centraliza en `usuarios/roles.py`.

La autorizacion por objeto se aplica al construir el queryset, antes de resolver `pk`,
`paciente_pk` o cualquier identificador de URL. El patron esperado es limitar primero y
recien despues usar `get_object_or_404()`. Un ID interno no concede acceso por si solo.

Recepción y administración:

- Pueden ver y gestionar el consultorio segun permisos operativos.
- Mantienen alcance administrativo sobre pacientes y turnos.
- Mantienen alcance administrativo sobre excepciones globales y por odontólogo.
- Si no tienen perfil `Odontologo`, no acceden a historias clinicas, adjuntos clinicos ni odontogramas.

Odontólogo:

- Ve turnos propios y turnos de pacientes asociados.
- Ve solo pacientes con asociacion activa en `PacienteOdontologo`.
- Una asociacion con `activo=False` no concede alcance.
- Puede cargar historia clinica solo si esta asociado a un paciente activo.
- Puede editar entradas clinicas propias.
- Puede gestionar excepciones solo de su propia agenda; no puede crear bloqueos globales ni modificar excepciones de otro odontólogo.
- Puede conectar su propia cuenta de Google Calendar.
- Ve y gestiona solo sus propios avisos para volver a citar. Recepción y administración no acceden.

Lectura clinica compartida y emergencia:

- `DATOS_CLINICOS_COMPARTIDOS_ENTRE_ODONTOLOGOS=False` es el comportamiento recomendado: sin asociacion activa no hay lectura clinica.
- Si se activa lectura compartida, es solo lectura, requiere perfil `Odontologo` y queda auditada.
- Un usuario administrativo sin perfil odontologico no recibe acceso clinico por ser administrador.
- El superusuario debe iniciar un acceso de emergencia por paciente para leer datos clinicos fuera de las reglas normales. Ese acceso exige motivo, vence y queda auditado.

Historias, adjuntos y odontogramas:

- Heredan el alcance del paciente.
- El detalle y la edicion de historias usan `limitar_historias_clinicas_por_usuario()`.
- La descarga de adjuntos se resuelve desde historias visibles y no abre el archivo antes de autorizar.
- El odontograma permanece detras de `ODONTOGRAMA_FEATURE_ENABLED`; cuando se active, resuelve el paciente visible antes de crear `Odontograma` o `EstadoDental`.
- Acceder a una URL no crea asociaciones, fichas, odontogramas ni estados dentales.

Respuestas HTTP internas:

- Usuario anonimo: redireccion a login.
- Usuario autenticado sin permiso general del modulo: `403`.
- Usuario con permiso general pero objeto fuera de alcance: `404`.
- Objeto visible pero accion no permitida, por ejemplo editar una historia ajena visible: `403`.

Archivado de pacientes:

- El modelo `Paciente` bloquea el borrado fisico y usa archivado reversible.
- El archivado conserva historia clinica, adjuntos, fichas, turnos y asociaciones para auditoria.
- Las consultas operativas usan pacientes activos por defecto.
- No se crean nuevos turnos, historias, fichas, odontogramas ni asociaciones activas para pacientes archivados.

Interfaz pública:

- No requiere login.
- No expone historia clínica.
- Opera con desafio OTP por email, respuesta generica para evitar enumeracion y permisos de accion atados a paciente, turno, tipo de accion, version del turno y vencimiento.
- La solicitud pública de turno usa respuesta neutral: no revela si el DNI existe, si hubo diferencias ni a qué contacto se notificó.
- La revisión de diferencias queda restringida a usuarios con permiso de gestión del consultorio, principalmente recepción.
- El endpoint JSON interno de horarios exige autenticación y permiso para ver turnos. Un
  odontólogo sólo consulta su agenda y una reprogramación valida también el alcance del turno.

## Integraciones

### Google Calendar

Cada odontólogo tiene una conexión independiente en `GoogleCalendarConexion`.

El sistema guarda:

- `access_token` cifrado en reposo
- `refresh_token` cifrado en reposo
- `token_expira_en`
- `calendar_id`
- `scopes`
- `ultimo_error`

El turno guarda `google_calendar_event_id`. Los eventos nuevos usan un ID determinista derivado
con SHA-256 de un namespace estable y el identificador interno; no expone ese identificador ni
PII. Los IDs legacy ya persistidos se conservan.

El payload contiene sólo resumen genérico, inicio, fin bloqueado, zona horaria y metadata privada
técnica. No incluye paciente, contacto, motivo ni datos clínicos. Calendar y las notificaciones
se ejecutan mediante `transaction.on_commit()` y cada proveedor falla de forma independiente;
si uno falla, la operación del dominio se mantiene y se registra sólo proveedor, operación y
tipo de error.

### Email

El envío se concentra en `turnos/notifications.py`.

Backends soportados:

- Consola de Django para desarrollo.
- SMTP estándar.
- `config.email_backends.EmailApiBackend` para Resend o Brevo.

Resend y Brevo soportan PDF en memoria. El envío de indicaciones reclama y finaliza el estado en
transacciones cortas, mientras que la lectura del archivo y la llamada HTTP ocurren fuera de
ellas.

### Storage

Los adjuntos clínicos usan `FileField`.

Backends soportados:

- `django.core.files.storage.FileSystemStorage` para desarrollo local.
- `config.storage_backends.SupabaseStorage` para Supabase Storage privado.

## Deploy

Railway ejecuta:

- `scripts/build.sh`: instala dependencias y corre `collectstatic`.
- `scripts/release.sh`: aplica migraciones.
- `scripts/start.sh`: levanta Gunicorn.

Supabase mantiene:

- PostgreSQL.
- Storage privado para adjuntos clínicos.

## Frontend base

`base.html` mantiene solo la estructura HTML general, los bloques Django y las variables CSS dinámicas del color del consultorio. El CSS estático vive en `app/static/css/`. `base.html` enlaza las hojas comunes y después solo las de la superficie que se muestra: el panel (`internal.css`, `mobile-navigation.css`, `internal-shell.css`) o la web pública (`public.css`, `public-responsive.css`). No hay `@import`.

La navegación interna, la navegación pública, mensajes y banner de emergencia clínica viven en includes reutilizables bajo `app/templates/includes/`.

### Sistema visual V2

La interfaz continúa siendo server-rendered con Django Templates. No se agregó un framework frontend ni una dependencia de iconos. La composición se divide en:

- `tokens.css`: paleta clínica, escala tipográfica, espacios, radios, sombras y tiempos de movimiento.
- `components.css`: botones, badges, mensajes, estados vacíos, skeletons e iconos.
- `mobile-navigation.css`: navegación inferior y drawer accesible para el panel interno.
- `animations.css`: transiciones breves con fallback para `prefers-reduced-motion`.
- `internal.css` e `internal-shell.css`: solo el panel. `public.css` y `public-responsive.css`: solo la web pública.
- `responsive.css`: adaptación por viewport común a las dos superficies.

Una clase que usan las dos superficies va en una hoja común (`base.css`, `forms.css`, `components.css`): si queda en `public.css`, el panel no la recibe, y al revés.

Los SVG se sirven desde `app/static/images/` y fueron creados para el proyecto. `includes/icon.html` centraliza la iconografía de trazo con `currentColor`; `form_field.html`, `empty_state.html` y `public_stepper.html` evitan repetir markup.

El JavaScript es progresivo y modular. `ui.js` contiene interacciones globales pequeñas; `public-booking.js`, `consultorio-preview.js`, `profile-preview.js`, `exception-form.js` y `review-form.js` solo se cargan o inicializan donde existe su componente. Las reglas de disponibilidad, permisos y persistencia continúan en Django.

La lista de pacientes anota próximo y último turno mediante subconsultas para mostrar contexto operativo sin introducir consultas por tarjeta.

## Calidad automatizada

La configuración de Black, Ruff, Coverage, Mypy y Bandit vive en `pyproject.toml`. `requirements-dev.txt` contiene herramientas de desarrollo y no se usa en runtime de Railway.

## Criterios de Código Limpio

- No duplicar reglas de negocio entre vistas.
- Mantener cambios de datos en servicios.
- Mantener consultas complejas en selectores.
- Mantener integraciones externas fuera de modelos y vistas.
- Usar nombres de dominio claros.
- Mantener tests para reglas críticas.
- Actualizar documentación cuando cambie un flujo real.
