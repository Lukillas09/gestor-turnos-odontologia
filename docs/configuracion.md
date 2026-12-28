# Configuración

El proyecto se configura por variables de entorno. En desarrollo se puede usar `.env`; en Railway las variables se cargan desde el panel del servicio.

El loader actual lee:

- `.env` en la raíz del repo.
- `app/.env`, si existe.

## Plantillas

- `.env.example`: desarrollo local.
- `.env.railway-supabase.example`: Railway + Supabase.

Nunca subir `.env` ni claves reales al repositorio.

## Variables Django

| Variable | Obligatoria | Uso |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | Sí en producción | Clave criptográfica de Django. |
| `DJANGO_DEBUG` | Sí | `True` local, `False` deploy. |
| `DJANGO_ALLOWED_HOSTS` | Sí si `DEBUG=False` | Dominios permitidos separados por coma. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Recomendado en deploy | Orígenes HTTPS confiables separados por coma. |
| `DJANGO_LOG_LEVEL` | No | Nivel de logs. Default: `INFO`. |

Ejemplo:

```env
DJANGO_DEBUG=False
DJANGO_SECRET_KEY=clave-segura
DJANGO_ALLOWED_HOSTS=tu-app.up.railway.app
DJANGO_CSRF_TRUSTED_ORIGINS=https://tu-app.up.railway.app
DJANGO_LOG_LEVEL=INFO
```

## Seguridad HTTPS

| Variable | Default | Uso |
| --- | --- | --- |
| `DJANGO_SECURE_SSL_REDIRECT` | `False` | Redirige HTTP a HTTPS. |
| `DJANGO_SESSION_COOKIE_SECURE` | `not DEBUG` | Cookie de sesión solo por HTTPS. |
| `DJANGO_CSRF_COOKIE_SECURE` | `not DEBUG` | Cookie CSRF solo por HTTPS. |
| `DJANGO_SECURE_PROXY_SSL_HEADER` | `False` | Permite confiar en `X-Forwarded-Proto=https`. |
| `DJANGO_SECURE_HSTS_SECONDS` | `0` | HSTS. Dejar en `0` hasta validar dominio real. |
| `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS` | `False` | HSTS para subdominios. |
| `DJANGO_SECURE_HSTS_PRELOAD` | `False` | Preload HSTS. |

Para Railway:

```env
DJANGO_SECURE_SSL_REDIRECT=True
DJANGO_SESSION_COOKIE_SECURE=True
DJANGO_CSRF_COOKIE_SECURE=True
DJANGO_SECURE_PROXY_SSL_HEADER=True
DJANGO_SECURE_HSTS_SECONDS=0
```

## Acceso a Datos Clinicos

| Variable | Default | Uso |
| --- | --- | --- |
| `DATOS_CLINICOS_COMPARTIDOS_ENTRE_ODONTOLOGOS` | `False` | Si queda apagado, un odontologo normal solo lee datos clinicos de pacientes activos asociados. Si se activa, habilita lectura compartida entre odontologos con auditoria y sin permisos de escritura. |
| `ACCESO_CLINICO_EMERGENCIA_SECONDS` | `900` | Duracion del acceso clinico de emergencia para superusuarios. Es por paciente, exige motivo y queda auditado. |

En produccion se recomienda mantener `DATOS_CLINICOS_COMPARTIDOS_ENTRE_ODONTOLOGOS=False` salvo una decision explicita de politica clinica.

## Integridad de Historia Clínica

| Variable | Default | Uso |
| --- | --- | --- |
| `CLINICAL_INTEGRITY_ENABLED` | `True` | Habilita la creación y verificación de sellos de integridad. |
| `CLINICAL_INTEGRITY_HMAC_KEY` | Sin default | Clave independiente y estable para HMAC-SHA-256. Es obligatoria si la función está habilitada, también en local. |

Generar una clave con un CSPRNG:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Configurar el resultado en el entorno local o en las variables del servicio Railway. No
reutilizar `DJANGO_SECRET_KEY`, `OAUTH_TOKEN_ENCRYPTION_KEY`, contraseñas ni API keys. La
clave no se guarda en PostgreSQL, Storage, manifiestos de exportación ni logs.

```env
CLINICAL_INTEGRITY_ENABLED=True
CLINICAL_INTEGRITY_HMAC_KEY=valor-aleatorio-independiente
```

La clave debe permanecer estable mientras existan sellos creados con ella. La versión
actual no implementa keyring: cambiarla directamente invalida la verificación histórica.
Consultar [Historia clínica inmutable](historia_clinica_inmutable.md) antes de una
rotación, migración o recuperación.

Después de migrar datos legacy:

```powershell
python manage.py completar_hashes_adjuntos_legacy --dry-run
python manage.py completar_hashes_adjuntos_legacy --fallar-si-hay-errores
python manage.py inicializar_integridad_historias_legacy --dry-run
python manage.py inicializar_integridad_historias_legacy --fallar-si-hay-errores
python manage.py verificar_integridad_historias --verificar-adjuntos --fallar-si-hay-errores
```

Los comandos muestran IDs internos y conteos; no imprimen contenido clínico.

## Indicaciones Postoperatorias

| Variable | Default | Uso |
| --- | --- | --- |
| `INDICACIONES_POSTOPERATORIAS_ENABLED` | `False` | Muestra el módulo y habilita sus URLs. No elimina datos cuando se apaga. |
| `INDICACIONES_PDF_MAX_BYTES` | `5242880` | Tamaño máximo del PDF generado y del adjunto enviado. Debe ser mayor a cero. |
| `PRIVATE_CLINICAL_STORAGE_BACKEND` | Filesystem privado local o `MEDIA_STORAGE_BACKEND` en deploy | Alias `clinical_private` utilizado por los PDF. |

Configuración local:

```env
INDICACIONES_POSTOPERATORIAS_ENABLED=False
INDICACIONES_PDF_MAX_BYTES=5242880
PRIVATE_CLINICAL_STORAGE_BACKEND=config.storage_backends.PrivateClinicalFileSystemStorage
```

Railway con Supabase privado:

```env
INDICACIONES_POSTOPERATORIAS_ENABLED=False
INDICACIONES_PDF_MAX_BYTES=5242880
PRIVATE_CLINICAL_STORAGE_BACKEND=config.storage_backends.SupabaseStorage
```

Aplicar migraciones y validar storage, permisos, email y backups antes de cambiar el flag a
`True`. El módulo reutiliza `CLINICAL_INTEGRITY_HMAC_KEY`; no necesita una segunda clave.
Consultar [Indicaciones postoperatorias](indicaciones_postoperatorias.md).

## Perfil del Consultorio

La identidad visible del consultorio se configura desde:

```text
/configuracion/consultorio/
```

Es una configuración singleton de la app `consultorio`, con `pk=1`. Permite editar nombre comercial, nombre corto, logo, datos de contacto, textos de portada, política de cancelación, color principal y reglas de reserva pública sin modificar código ni redeployar.

Puntos importantes:

- No agrega multi-tenancy.
- No guarda secretos ni variables de entorno.
- No modifica `DEFAULT_FROM_EMAIL`; esa dirección sigue dependiendo del dominio verificado del proveedor de email.
- El logo se guarda con el storage default de Django, local o Supabase Storage según `MEDIA_STORAGE_BACKEND`.
- Cuando se reemplaza, quita o restaura el logo, el archivo anterior se elimina como limpieza no crítica después del commit de base de datos. Si esa limpieza falla en el storage, la configuración nueva queda guardada y se registra un warning seguro.
- Los errores al subir el logo nuevo siguen siendo errores reales: no se silencian y no disparan el borrado del logo anterior.
- El context processor global expone defaults seguros si la fila todavía no existe y no escribe en base durante requests públicos.

### Reservas públicas

La misma pantalla incluye una sección `Reservas públicas` con parámetros persistidos en base:

| Campo | Default | Rango | Uso |
| --- | --- | --- | --- |
| `ventana_reserva_publica_dias` | `14` | `1` a `90` | Cantidad de días visibles y reservables desde hoy inclusive. |
| `permitir_reserva_publica_mismo_dia` | `True` | Booleano | Permite que pacientes tomen turnos para la fecha actual si cumplen la anticipación mínima. |
| `anticipacion_minima_reserva_publica_minutos` | `120` | `0` a `10080` | Tiempo mínimo entre el momento actual y el inicio del turno público. |

Estas reglas aplican a selección pública, endpoint JSON de horarios, formulario final, URLs directas y reprogramación pública. Los turnos internos no usan esta ventana pública, pero sí respetan disponibilidad, superposición y excepciones de agenda.

## Seguridad del Flujo Publico de Turnos

El flujo público de autogestión usa un desafío OTP por email, sesión temporal verificada y permisos persistentes de un solo uso por turno. PostgreSQL guarda los rate limits y la idempotencia, por lo que sleeping, reinicios, despliegues y varios workers comparten exactamente la misma protección.

La solicitud publica de un turno crea un `Turno` pendiente y conserva una `SolicitudTurnoPublica` asociada como auditoria. El email es obligatorio para pacientes nuevos y para pacientes existentes activos sin email registrado. En pacientes existentes, el email enviado desde la web no sobrescribe automaticamente `Paciente.email`: queda como propuesta en `SolicitudTurnoPublica.email_enviado` y se aplica solo si un usuario autorizado selecciona ese campo durante la revision.

El POST final de creación de solicitud pública agrega defensa contra abuso: rate limit por IP y DNI hasheados, token de idempotencia por formulario, deduplicación exacta, máximo configurable de solicitudes pendientes por DNI y Turnstile progresivo. Los mensajes públicos son neutrales y no indican si el DNI existe, si el paciente está archivado, qué límite se alcanzó ni cuántos turnos pendientes tiene.

El OTP publico consulta exclusivamente el email persistido en `Paciente.email`. Un email propuesto no se usa para codigos de acceso ni para notificaciones sensibles antes de la revision interna. Cuando se aplica un email nuevo, `email_verificado_en` queda en `None` hasta que el paciente complete correctamente el OTP. Las solicitudes que no generan turno, como pacientes archivados, quedan en `/turnos/alertas-administrativas/`.

| Variable | Default | Uso |
| --- | --- | --- |
| `REDIS_URL` | vacío | URL opcional de Redis, exclusivamente para caché de rendimiento. |
| `TURNOS_PUBLIC_REDIS_REQUIRED` | `False` | Compatibilidad operativa: si se activa explícitamente exige `REDIS_URL`, pero no mejora las garantías de seguridad almacenadas en PostgreSQL. |
| `TURNOS_PUBLIC_ACCESS_REQUEST_LIMIT` | `5` | Cantidad maxima de solicitudes de acceso por DNI hasheado dentro de la ventana. |
| `TURNOS_PUBLIC_ACCESS_IP_LIMIT` | `20` | Solicitudes de acceso por IP hasheada dentro de su ventana y, contados aparte, reenvios dentro de la suya. Es mas alto que el limite por DNI porque varias personas pueden compartir la conexion. `0` deshabilita este limite. |
| `TURNOS_PUBLIC_ACCESS_REQUEST_WINDOW_SECONDS` | `900` | Ventana de rate limit para solicitudes de acceso. |
| `TURNOS_PUBLIC_OTP_ATTEMPTS` | `5` | Intentos maximos antes de invalidar un desafio OTP. |
| `TURNOS_PUBLIC_OTP_SECONDS` | `600` | Tiempo de vida del codigo OTP. |
| `TURNOS_PUBLIC_SESSION_SECONDS` | `900` | Duracion de la sesion publica verificada. |
| `TURNOS_PUBLIC_RESEND_SECONDS` | `60` | Cooldown minimo entre reenvios de codigo. |
| `TURNOS_PUBLIC_RESEND_LIMIT` | `3` | Reenvios maximos por DNI hasheado dentro de la ventana. |
| `TURNOS_PUBLIC_RESEND_WINDOW_SECONDS` | `3600` | Ventana de rate limit para reenvios. |
| `TURNOS_PUBLIC_ACTION_TOKEN_SECONDS` | `900` | Tiempo de vida de permisos de cancelar/reprogramar generados para la sesion. |
| `TURNOS_PUBLIC_ACTION_LIMIT` | `20` | Cantidad maxima de acciones publicas verificadas por IP dentro de la ventana. |
| `TURNOS_PUBLIC_ACTION_WINDOW_SECONDS` | `900` | Ventana de rate limit para cancelar/reprogramar desde la sesion publica. |
| `TURNOS_PUBLIC_BOOKING_IP_LIMIT` | `10` | Intentos máximos de creación de solicitud pública por IP hasheada dentro de la ventana. `0` deshabilita este límite. |
| `TURNOS_PUBLIC_BOOKING_IP_WINDOW_SECONDS` | `900` | Ventana del rate limit de creación por IP. |
| `TURNOS_PUBLIC_BOOKING_DNI_LIMIT` | `5` | Intentos máximos de creación de solicitud pública por DNI normalizado y hasheado dentro de la ventana. `0` deshabilita este límite. |
| `TURNOS_PUBLIC_BOOKING_DNI_WINDOW_SECONDS` | `3600` | Ventana del rate limit de creación por DNI. |
| `TURNOS_PUBLIC_BOOKING_TURNSTILE_AFTER_ATTEMPTS` | `3` | Intentos previos desde los que se exige Turnstile en la creación pública cuando `TURNSTILE_ENABLED=True`. `0` lo exige desde el primer POST. |
| `TURNOS_PUBLIC_BOOKING_MAX_PENDING_PER_DNI` | `2` | Máximo de solicitudes públicas futuras con turno pendiente para el mismo DNI. `0` lo deshabilita y no se recomienda en producción. |
| `TURNOS_PUBLIC_BOOKING_IDEMPOTENCY_SECONDS` | `3600` | Vigencia del token de idempotencia usado para evitar doble click, recarga o reenvío del POST. |
| `TURNOS_PUBLIC_BOOKING_PROCESSING_SECONDS` | `120` | Lease del worker que procesa un token. Al vencer, otro worker puede recuperar una operación interrumpida. Debe ser positivo y no superar la vigencia total. |
| `TURNOS_PUBLIC_BOOKING_DUPLICATE_WINDOW_SECONDS` | `86400` | Ventana para reutilizar alertas administrativas sin turno y evitar duplicados repetidos. Los turnos activos exactos se deduplican mientras sigan pendientes o confirmados. |
| `TURNOS_PUBLIC_BOOKING_NEARBY_DAYS_LIMIT` | `14` | Cantidad maxima de dias cercanos que se evaluan en el selector publico. Solo se muestran los que tienen lugar. No cambia la ventana real de reserva. |
| `TURNSTILE_ENABLED` | `False` | Activa Cloudflare Turnstile como desafío complementario; no reemplaza rate limiting ni máximos duros. |
| `TURNSTILE_SITE_KEY` | vacio | Site key publica de Turnstile. |
| `TURNSTILE_SECRET_KEY` | vacio | Secret key privada de Turnstile. |
| `TURNSTILE_REQUIRED_AFTER_ATTEMPTS` | `3` | Umbral de intentos desde el cual se exige Turnstile en el flujo OTP de autogestion. |
| `TURNSTILE_TIMEOUT_SECONDS` | `5` | Timeout para verificar Turnstile. |

`LimitePublico` usa ventanas fijas calculadas desde epoch y una clave única por ámbito, hash y comienzo de ventana. `IdempotenciaSolicitudPublica` conserva sólo el hash del token, un estado y un lease recuperable. Ante un error de base, la operación protegida falla cerrada con HTTP 503, `Retry-After` y un mensaje neutral.

`LocMemCache` y Redis son opcionales y no autoritativos. Sólo almacenan cálculos de horarios cuando el TTL es mayor a cero; el POST final siempre bloquea y revalida en PostgreSQL. La aplicación puede usar `WEB_CONCURRENCY=2` sin `REDIS_URL`.

`scripts/start.sh` elimina los registros expirados 30 segundos después de arrancar y luego una vez por día: códigos y permisos (`limpiar_desafios_acceso_publico`), límites e idempotencias (`limpiar_protecciones_publicas`) y sesiones (`clearsessions`). También se pueden correr a mano, sin imprimir hashes:

```bash
python manage.py limpiar_protecciones_publicas --dry-run
python manage.py limpiar_protecciones_publicas --batch-size 500 --max-batches 20
```

El comando es idempotente y acotado. No requiere mantener Railway despierto ni hacer pings. SQLite sirve para desarrollo funcional; las garantías concurrentes se validan con PostgreSQL real.

## Motivos y duración de los turnos

No se configuran con variables de entorno ni con parámetros públicos: el módulo está en el perfil
del odontólogo y los motivos en `/turnos/configuracion/servicios/`, según rol. Ver
[`flujo-turnos.md`](flujo-turnos.md).

`TURNOS_PUBLIC_SMART_SCHEDULING_ENABLED` ya no existe. Si sigue cargada en un entorno, se ignora y
se puede borrar.

## Cifrado de Tokens OAuth

| Variable | Obligatoria | Uso |
| --- | --- | --- |
| `OAUTH_TOKEN_ENCRYPTION_KEY` | Si `DJANGO_DEBUG=False` | Clave Fernet para cifrar `access_token` y `refresh_token` de Google Calendar en base de datos. |

Generar una clave:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

En desarrollo, si la variable queda vacia, se deriva una clave desde `DJANGO_SECRET_KEY`. En produccion debe configurarse una clave Fernet explicita y conservarse estable: si cambia, los tokens OAuth ya guardados no podran descifrarse.

## Base de Datos

| Variable | Obligatoria | Uso |
| --- | --- | --- |
| `DATABASE_URL` | No en local, sí en deploy | Configura SQLite o PostgreSQL. |
| `DATABASE_CONN_MAX_AGE` | No (`60`) | Segundos que se reutiliza una conexión PostgreSQL entre requests; se verifica antes de reutilizarla. |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | No (`5`) | `connect_timeout` si la URL no lo trae. |
| `DATABASE_LOCK_TIMEOUT_SECONDS` | No (`5`) | `lock_timeout` de sesión. |
| `DATABASE_STATEMENT_TIMEOUT_SECONDS` | No (`20`) | `statement_timeout` de sesión. |
| `DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS` | No (`60`) | `idle_in_transaction_session_timeout` de sesión. |
| `DATABASE_MIGRATION_STATEMENT_TIMEOUT_SECONDS` | No (`0`) | `statement_timeout` que usa `scripts/release.sh` al migrar (`0` lo desactiva). |
| `DATABASE_MIGRATION_LOCK_TIMEOUT_SECONDS` | No (`30`) | `lock_timeout` que usa `scripts/release.sh` al migrar. |

Si `DATABASE_URL` está vacío, Django usa SQLite local en `app/db.sqlite3`. Las variables
`DATABASE_*` solo aplican a PostgreSQL y aceptan enteros no negativos (`0` desactiva el límite);
un valor inválido detiene el arranque.

Supabase PostgreSQL (pooler en modo sesión, recomendado en Railway):

```env
DATABASE_URL=postgres://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require
```

Lo que ya traiga la URL (`connect_timeout`, `options=-c lock_timeout=...`) no se pisa. Con el
puerto `6543` (pooler en modo transacción) se desactivan los cursores del servidor y las
sentencias preparadas, y no se envían los timeouts de sesión. Detalle, cómo verificarlos y la
relación con gunicorn en [postgresql.md](postgresql.md).

Si la contraseña tiene caracteres especiales, deben estar codificados para URL.

## Email

### Desarrollo local

```env
EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend
DEFAULT_FROM_EMAIL=turnos@localhost
```

### API HTTP para Railway

```env
EMAIL_BACKEND=config.email_backends.EmailApiBackend
EMAIL_API_PROVIDER=brevo
EMAIL_API_KEY=clave-real
EMAIL_API_URL=
DEFAULT_FROM_EMAIL=Consultorio <turnos@tu-dominio.com>
EMAIL_TIMEOUT=10
```

Proveedores implementados:

- `resend`
- `brevo`
- `sendinblue` como alias de `brevo`

Resend y Brevo admiten los PDF de indicaciones como adjuntos. Ambos validan nombre, MIME,
contenido binario y tamaño antes de codificar el archivo en Base64 sólo en memoria.

### SMTP

```env
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=smtp.example.com
EMAIL_PORT=587
EMAIL_HOST_USER=usuario
EMAIL_HOST_PASSWORD=clave
EMAIL_USE_TLS=True
EMAIL_USE_SSL=False
EMAIL_TIMEOUT=10
DEFAULT_FROM_EMAIL=Consultorio <turnos@example.com>
```

`EMAIL_USE_TLS` y `EMAIL_USE_SSL` no pueden estar activos al mismo tiempo.

## Recordatorios

```env
TURNOS_RECORDATORIO_HORAS=24
```

El comando `enviar_recordatorios_email` busca turnos confirmados dentro de esa ventana.

## Google Calendar

| Variable | Uso |
| --- | --- |
| `GOOGLE_CALENDAR_CLIENT_ID` | Client ID OAuth web. |
| `GOOGLE_CALENDAR_CLIENT_SECRET` | Client Secret OAuth web. |
| `GOOGLE_CALENDAR_CLIENT_SECRET_FILE` | Alternativa con JSON OAuth web, opcional. |
| `GOOGLE_CALENDAR_CLIENT_SECRETS_FILE` | Alias legacy del nombre anterior. |
| `GOOGLE_CALENDAR_REDIRECT_URI` | Callback exacto configurado en Google Cloud. |
| `GOOGLE_CALENDAR_SCOPES` | Scopes separados por coma. |

Scope actual:

```env
GOOGLE_CALENDAR_SCOPES=https://www.googleapis.com/auth/calendar.events
```

Callback local:

```env
GOOGLE_CALENDAR_REDIRECT_URI=http://127.0.0.1:8000/turnos/google-calendar/callback/
```

Callback Railway:

```env
GOOGLE_CALENDAR_REDIRECT_URI=https://tu-app.up.railway.app/turnos/google-calendar/callback/
```

Las credenciales completas en `GOOGLE_CALENDAR_CLIENT_ID` y
`GOOGLE_CALENDAR_CLIENT_SECRET` tienen prioridad. Si falta ese par, el resolvedor lee el archivo
configurado, exige un objeto JSON `web` con `client_id` y `client_secret`, y mantiene fijos los
endpoints OAuth del código. No registra la ruta ni el contenido del archivo.

Los eventos se crean con un ID determinista sin PII y un payload mínimo: resumen genérico,
inicio, fin bloqueado, zona horaria y propiedades privadas técnicas. Las operaciones de Calendar
se ejecutan después del commit de la mutación del turno.

## Storage Clínico

Local:

```env
MEDIA_STORAGE_BACKEND=django.core.files.storage.FileSystemStorage
```

Supabase Storage:

```env
MEDIA_STORAGE_BACKEND=config.storage_backends.SupabaseStorage
SUPABASE_STORAGE_URL=https://tu-proyecto.supabase.co
SUPABASE_STORAGE_BUCKET=historias-clinicas
SUPABASE_STORAGE_SERVICE_ROLE_KEY=clave-service-role
SUPABASE_STORAGE_TIMEOUT=30
SUPABASE_STORAGE_CACHE_CONTROL=3600
SUPABASE_STORAGE_SIGNED_URL_SECONDS=300
```

El bucket debe ser privado. Django genera URLs firmadas temporales para abrir adjuntos.
La del logo y las de fotos de perfil se reutilizan durante la mitad de
`SUPABASE_STORAGE_SIGNED_URL_SECONDS`, para no pedir una nueva en cada página; las de archivos
clinicos no se guardan.
El logo y las fotos de perfil se achican al subirlos (800 px de lado, WEBP) y pierden sus metadatos,
incluida la ubicacion. Si la app no puede procesar la imagen, o supera 50 megapixeles, la rechaza.
Los archivos clinicos se guardan tal cual.

## Deploy

```env
WEB_CONCURRENCY=2
GUNICORN_THREADS=3
GUNICORN_TIMEOUT=30
GUNICORN_MAX_REQUESTS=1000
GUNICORN_MAX_REQUESTS_JITTER=100
```

Gunicorn usa estas variables en `scripts/start.sh`. `GUNICORN_TIMEOUT` también lo lee Django:
con PostgreSQL, `DATABASE_STATEMENT_TIMEOUT_SECONDS + DATABASE_LOCK_TIMEOUT_SECONDS` debe ser
menor, o el arranque falla. `GUNICORN_THREADS` son los hilos de cada worker y cada uno usa una
conexión a la base: ver el límite en [deploy.md](deploy.md). `GUNICORN_MAX_REQUESTS` y su jitter reciclan los workers (`0` lo
desactiva).

## Validación de Configuración

Desde `app/`:

```powershell
python manage.py check
python manage.py probar_email tu-email@example.com
python manage.py probar_storage_historias
```

No todos los comandos son obligatorios en local: `probar_storage_historias` requiere variables de Supabase si se usa ese backend.

## Herramientas de Desarrollo

Las dependencias de calidad están separadas en `requirements-dev.txt` para no aumentar el entorno de producción de Railway.

Desde la raíz del repo:

```powershell
pip install -r requirements-dev.txt
python -m black --check app scripts --exclude migrations
python -m ruff check app scripts
python -m mypy app/config app/consultorio app/turnos/public_access app/turnos/solicitudes_publicas app/turnos/forms app/turnos/views
python -m bandit -r app -x "*/migrations/*,*/tests/*" -ll
python -m pip_audit -r requirements.txt
```

Coverage se mide desde `app/` y genera `coverage.xml`:

```powershell
python -m coverage erase
python -m coverage run manage.py test --verbosity 2
python -m coverage report -m
python -m coverage xml
```

Playwright se usa solo para smoke tests E2E:

```powershell
python -m playwright install chromium
cd app
python manage.py test turnos.tests_e2e --verbosity 2
```
