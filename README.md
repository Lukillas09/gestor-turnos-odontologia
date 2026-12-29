# Gestor de Turnos Odontológico

[![CI Django](https://github.com/Lukillas09/gestor-turnos-odontologia/actions/workflows/ci.yml/badge.svg)](https://github.com/Lukillas09/gestor-turnos-odontologia/actions/workflows/ci.yml)

Aplicación web para un consultorio odontológico: los pacientes piden turno desde la web y el equipo gestiona agenda, pacientes e historia clínica desde un panel interno.

Cubre el recorrido completo: solicitud pública, revisión de datos, confirmación, recordatorio, atención y registro clínico.

![Portada pública del consultorio](docs/screenshots/readme/web-inicio.webp)

## Capturas

Todas usan un consultorio, profesionales y pacientes ficticios.

### Lo que ve el paciente

![Reserva de turno con motivos, calendario y resumen](docs/screenshots/readme/web-reserva.webp)

### Lo que usa el consultorio

| Hoy | Agenda del día |
| --- | --- |
| ![Panel Hoy con los turnos del día](docs/screenshots/readme/panel-hoy.webp) | ![Agenda diaria de una odontóloga](docs/screenshots/readme/panel-agenda.webp) |
| **Agenda semanal** | **Solicitudes web por revisar** |
| ![Agenda semanal por profesional](docs/screenshots/readme/panel-semana.webp) | ![Solicitudes públicas con datos por revisar](docs/screenshots/readme/panel-solicitudes.webp) |
| **Ficha del paciente** | **Historia clínica** |
| ![Ficha con alertas clínicas](docs/screenshots/readme/panel-paciente.webp) | ![Línea de tiempo de la historia clínica](docs/screenshots/readme/panel-historia.webp) |

### En el celular

| Portada | Reserva | Panel Hoy |
| --- | --- | --- |
| <img src="docs/screenshots/readme/web-inicio-celular.webp" alt="Portada en un celular" width="240"> | <img src="docs/screenshots/readme/web-reserva-celular.webp" alt="Reserva de turno en un celular" width="240"> | <img src="docs/screenshots/readme/panel-hoy-celular.webp" alt="Panel interno en un celular" width="240"> |

## Qué resuelve

**Web pública**

- Reserva en tres pasos: profesional, motivo (con su duración real) y horario disponible.
- «Mis turnos» sin cuenta ni contraseña: el paciente entra con un código de un solo uso enviado al email registrado, y puede cancelar o cambiar el horario.
- Respuestas neutrales: la web nunca revela si un DNI ya es paciente del consultorio.

**Panel interno**

- Agenda por día, semana y lista, con bloqueos por feriados, vacaciones o ausencias.
- Revisión de cada solicitud web: se comparan los datos enviados con los registrados y se decide qué actualizar.
- Pacientes con ficha odontológica, asociación por profesional, derivación y archivado reversible.
- Avisos para volver a citar: el odontólogo ve a quién le toca repetir un tratamiento y abre WhatsApp con el mensaje ya escrito.
- Historia clínica con borradores versionados, asientos finalizados inmutables, enmiendas y adjuntos.
- Servicios, perfil del consultorio, fotos de los profesionales y Google Calendar por odontólogo.
- Emails de solicitud, confirmación, cancelación, reprogramación y recordatorio.

Dos módulos están en el código pero desactivados por defecto:

| Módulo | Variable | Estado |
| --- | --- | --- |
| Indicaciones postoperatorias en PDF | `INDICACIONES_POSTOPERATORIAS_ENABLED` | Completo; falta validar el entorno ([detalle](docs/indicaciones_postoperatorias.md)) |
| Odontograma FDI | `ODONTOGRAMA_FEATURE_ENABLED` | Completo; falta que lo validen los odontólogos ([detalle](docs/odontograma.md)) |

## Decisiones técnicas

- **Sin turnos superpuestos.** Reservas, confirmaciones y reprogramaciones bloquean la agenda del profesional dentro de una transacción y vuelven a validar la disponibilidad en el servidor. Los casos concurrentes se prueban sobre PostgreSQL real.
- **PostgreSQL en lugar de Redis para lo crítico.** Los límites por IP y DNI y la idempotencia de las reservas viven en la base, así que sobreviven a reinicios y a varios workers. Redis es opcional y sólo acelera el cálculo de horarios.
- **Historia clínica verificable.** Cada versión lleva un sello HMAC encadenado con la anterior, y los adjuntos guardan su SHA-256. Lo finalizado no se edita: se corrige con una enmienda.
- **Permisos por objeto.** Conocer un ID no da acceso: cada vista parte de los pacientes que ese usuario puede ver, y lo que queda fuera responde `404`. El superusuario necesita un acceso de emergencia con motivo, vencimiento y auditoría.
- **Integraciones después del commit.** Emails y Google Calendar se ejecutan con la transacción cerrada. Si el proveedor falla, el turno se conserva.

## Stack

| Área | Tecnología |
| --- | --- |
| Backend | Python 3.13, Django 6.1 |
| Frontend | Django Templates, CSS propio y JavaScript nativo, sin frameworks |
| Base de datos | PostgreSQL en Supabase; SQLite en desarrollo |
| Archivos clínicos | Supabase Storage privado o carpeta local |
| Email | API HTTP de Resend o Brevo, SMTP o consola |
| Calendario | Google Calendar API con OAuth por odontólogo |
| Hosting | Railway, Gunicorn y WhiteNoise |
| Calidad | Playwright, Coverage, Black, Ruff, Mypy, Bandit y pip-audit en GitHub Actions |

## Instalación local

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # pegá el resultado en CLINICAL_INTEGRITY_HMAC_KEY
cd app
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Linux o macOS:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # pegá el resultado en CLINICAL_INTEGRITY_HMAC_KEY
cd app
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

La clave `CLINICAL_INTEGRITY_HMAC_KEY` va en `.env`: sin ella la aplicación no arranca. Con `DATABASE_URL` vacío se usa SQLite y no hace falta ningún servicio externo.

| Ruta | Pantalla |
| --- | --- |
| `/` | Web pública |
| `/turnos/solicitar/` | Reserva de turno |
| `/turnos/mis-turnos/solicitar-acceso/` | Acceso del paciente con código |
| `/privacidad/` | Política de privacidad |
| `/cuentas/login/` | Ingreso del equipo |
| `/inicio/` | Panel interno |
| `/admin/` | Django Admin |

La política de privacidad hay que actualizarla si cambian los datos que se guardan o los proveedores.

## Configuración

Todo se configura con variables de entorno. `.env` no se versiona; las plantillas son `.env.example` (local) y `.env.railway-supabase.example` (Railway con Supabase).

En producción hacen falta, como mínimo, `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, `DATABASE_URL`, `CLINICAL_INTEGRITY_HMAC_KEY` y `OAUTH_TOKEN_ENCRYPTION_KEY`, además de las de email y storage.

La lista completa, con valores por defecto, está en [docs/configuracion.md](docs/configuracion.md).

## Estructura

```text
gestor-turnos-odontologia/
├── .github/workflows/     CI y recordatorios de staging
├── app/
│   ├── config/            settings, URLs, email, storage
│   ├── consultorio/       identidad, contacto y reglas de reserva
│   ├── usuarios/          ingreso, panel Hoy, perfil y roles
│   ├── pacientes/         datos, ficha, asociaciones y archivado
│   ├── turnos/            agenda, reserva pública, emails y Google Calendar
│   ├── historias/         asientos, versiones, enmiendas y adjuntos
│   ├── indicaciones/      indicaciones postoperatorias (desactivado)
│   ├── odontogramas/      odontograma (desactivado)
│   ├── static/            CSS, JavaScript, fuentes e imágenes
│   └── templates/         plantillas compartidas
├── docs/                  documentación técnica y guía de uso
├── scripts/               build, release, start, recordatorios y backups
├── pyproject.toml         Black, Ruff, Mypy, Coverage y Bandit
├── railway.json           comandos de despliegue
├── requirements.txt       producción
└── requirements-dev.txt   desarrollo y CI
```

## Roles

| Rol | Qué puede hacer |
| --- | --- |
| Recepcionista | Agenda, pacientes, solicitudes, bloqueos y perfil del consultorio. No ve información clínica. |
| Odontólogo | Su agenda y sus pacientes asociados, con ficha e historia clínica. |
| Administrador | Profesionales, disponibilidad y servicios. No accede a datos clínicos sin perfil de odontólogo. |

El detalle está en [docs/arquitectura.md](docs/arquitectura.md#permisos-y-alcance-de-datos).

## Tests y calidad

```powershell
pip install -r requirements-dev.txt
python -m playwright install chromium
cd app
python manage.py test                                         # suite general
python manage.py test turnos.tests_e2e indicaciones.tests_e2e  # recorridos en navegador
```

El workflow [`ci.yml`](.github/workflows/ci.yml) corre en cada pull request y en cada push a `main`:

| Job | Qué valida |
| --- | --- |
| `Quality` | Codificación de textos, Black, Ruff y Mypy |
| `Django checks and tests` | Configuración, migraciones, `collectstatic` y tests con cobertura mínima del 83 % |
| `PostgreSQL guarantees` | Integridad clínica, concurrencia de agenda y protecciones públicas sobre PostgreSQL 17 |
| `Security` | Bandit y pip-audit sobre las dependencias de producción |
| `E2E browser smoke` | Recorridos públicos e internos con Playwright y Chromium |

Ningún job usa secretos reales ni servicios externos.

## Despliegue

Railway hospeda la aplicación y Supabase, la base y los archivos. `railway.json` ya declara los comandos:

| Etapa | Script | Qué hace |
| --- | --- | --- |
| Build | `scripts/build.sh` | Instala dependencias y corre `collectstatic` |
| Pre-deploy | `scripts/release.sh` | Aplica las migraciones |
| Start | `scripts/start.sh` | Levanta Gunicorn y borra a diario códigos, límites y sesiones vencidos |

Antes de usarlo con pacientes reales, seguí el [checklist de producción](docs/seguridad_produccion.md#checklist-de-salida-a-produccion) y probá la [restauración de un backup](docs/backups.md).

## Documentación

| Tema | Documentos |
| --- | --- |
| Uso | [Guía de uso en PDF](docs/guia-de-uso/guia-de-uso.pdf) |
| Producto | [Flujo de turnos](docs/flujo-turnos.md) · [Historia clínica](docs/historia_clinica_inmutable.md) · [Odontograma](docs/odontograma.md) · [Indicaciones postoperatorias](docs/indicaciones_postoperatorias.md) |
| Arquitectura | [Arquitectura](docs/arquitectura.md) · [Configuración](docs/configuracion.md) · [Modelos de turnos](docs/refactor_modelos_turnos.md) · [Rendimiento](docs/rendimiento_y_fluidez.md) |
| Diseño | [Sistema de diseño](docs/design-system.md) · [Web pública (V3)](docs/ui-ux-v3.md) · [Panel interno (V2)](docs/ui-ux-v2.md) |
| Operación | [Deploy](docs/deploy.md) · [Staging](docs/staging.md) · [Hosting](docs/proveedor_deploy.md) · [PostgreSQL](docs/postgresql.md) · [Storage](docs/supabase_storage.md) · [Estáticos](docs/staticfiles.md) · [Email](docs/email_api.md) · [Recordatorios](docs/recordatorios.md) |
| Seguridad | [Producción](docs/seguridad_produccion.md) · [Backups](docs/backups.md) · [Incidente de integridad clínica](docs/runbooks/incidente_integridad_clinica.md) · [RLS en Supabase](docs/runbooks/supabase_rls_auto_enable.md) |

## Próximos pasos

- Reportes de turnos por período, ausencias y pendientes.
- Dominio propio y HSTS definitivo.
- Validar el entorno para activar las indicaciones postoperatorias.
- Validar el odontograma con los odontólogos y activarlo.

## Autor

Lucas Martínez, estudiante de Ingeniería en Sistemas de Información en la UTN · [github.com/Lukillas09](https://github.com/Lukillas09)

## Licencia

Publicado bajo la licencia MIT. Ver [LICENSE](LICENSE).
