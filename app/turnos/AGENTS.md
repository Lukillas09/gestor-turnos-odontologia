# Scope

These instructions extend the repository root `AGENTS.md` for all work under `app/turnos/`.

# Read first

- `../../docs/flujo-turnos.md`
- `../../docs/arquitectura.md`
- `../../docs/seguridad_produccion.md`

# Core invariants

The browser is not authoritative for availability, duration, operational margin, or
appointment type. Derive these values on the server and revalidate them at
the final mutation boundary.

Pending and confirmed appointments block availability; cancelled appointments do not. Preserve
public booking windows, minimum notice, active dentist/patient checks, agenda exceptions, and
overlap validation.

# Concurrency

Before changing create, confirm, cancel, or reschedule flows, inspect:

- current `transaction.atomic()` boundaries;
- agenda locks and `select_for_update()` calls;
- the documented lock order in `../../docs/arquitectura.md`;
- exception and overlap checks;
- `tests_concurrency.py` and relevant PostgreSQL suites.

Do not casually change lock ordering. Revalidate after acquiring locks. Do not replace database
guarantees with cache state. Validate meaningful concurrency changes against real PostgreSQL.

# Public booking

Preserve these guarantees:

- Public submissions never overwrite trusted patient data automatically.
- `SolicitudTurnoPublica` remains an auditable snapshot separate from `Paciente`.
- DNI alone is not authentication.
- A proposed email is not a verified identity or OTP destination.
- OTP uses an allowed persisted contact.
- Public responses remain neutral and non-enumerable.
- Sensitive mutations require the established session/token/POST/CSRF protections.

Do not expose occupied intervals or patient data.

# Public protections

PostgreSQL is authoritative for rate limits, idempotency, OTP state, and sensitive public
authorization. Do not reintroduce Redis, `LocMemCache`, generic cache state, or frontend state as
an authority. Preserve fail-closed behavior and neutral HTTP 503 responses when the database
cannot guarantee protection.

Read `public_access/` and `solicitudes_publicas/` before changing any public flow.

# Module scheduling

`Odontologo.duracion_turno_minutos` is the agenda module. Public appointments use one module, or
the whole modules needed by the chosen reason (`duraciones_por_modulos`). Never trust duration or
margin sent by the client, and recalculate availability without cache under the existing
transactional protection. Preserve appointment snapshots so later configuration changes do not
rewrite historical bookings, including those created by the retired smart-scheduling engine.

# Integrations

Email and Google Calendar must not prolong agenda locks. Read before changing them:

- `integrations/post_commit.py`
- `integrations/google_calendar.py`
- `google_calendar_sync.py`
- `notifications.py`
- `../config/email_backends.py`

Keep external work post-commit, time-bounded, independently recoverable, and free of PII in logs
or provider identifiers.

# Tests

Map changes to the existing suites:

- General turn and agenda behavior: `tests.py`.
- Public protection and OTP behavior: `tests_public_protection.py`.
- Internal object scope: `tests_internal_availability_permissions.py`.
- Appointment types and public booking by reason: `tests_tipos_turno.py`.
- Post-commit behavior: `tests_post_commit_integrations.py`.
- Google Calendar and email: `tests_google_calendar.py` and `tests_email_api.py`.
- Concurrency: `tests_concurrency.py`.
- Browser workflows: `tests_e2e/`.

Run focused tests first. SQLite tests do not validate PostgreSQL concurrency or public-protection
guarantees.
