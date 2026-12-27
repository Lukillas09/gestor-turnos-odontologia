# Interfaz UI/UX V3: experiencia pública

> La paleta dorada de este documento fue reemplazada por verde y salvia. Los colores vigentes están en [Sistema de diseño](design-system.md).

## Alcance

El rediseño V3 cubre solo la experiencia pública del paciente: landing, elegí tu turno, tus datos,
solicitud enviada, acceso con código, mis turnos y reprogramar. Reemplaza la parte pública de
[`ui-ux-v2.md`](ui-ux-v2.md). Los cambios del panel interno están en
[Sistema de diseño](design-system.md#navegación).

Es una capa de presentación. El servidor sigue decidiendo disponibilidad, duración, elegibilidad,
márgenes, idempotencia, CSRF, Turnstile y OTP. No cambian reglas de turnos, servicios, permisos,
rate limiting ni modelos, y no hay migraciones.

## Sistema visual

- Tokens `--public-*` en `app/static/css/tokens.css`, que es la única fuente (el shell público ya
  no los redefine). Nuevos: `--public-subtle`, `--public-border-strong`, `--public-gold-ink`,
  `--public-gold-ink-hover`, `--public-green-ink`, `--public-warning-bg`/`-text`,
  `--public-danger-bg` y `--public-font-serif`. `--public-muted` pasa a `#5E5750`.
- El botón primario usa `--public-gold-ink` (`#8A6224`, texto blanco ≈ 5.4:1). El oro claro
  `--public-gold` queda para bordes, números y foco.
- Fraunces (OFL) se sirve desde `static/fonts/fraunces/` y solo se carga con
  `usar_shell_publico`. No hay dependencias de servicios externos de fuentes.
- Foco visible: `outline: 3px solid var(--public-gold)` con offset. Controles de al menos 44 px.
- Estilos nuevos al final de `public.css` y `public-responsive.css`, en secciones "Rediseño público V3",
  con prefijos propios por pantalla (`public-home-*`, `public-pick-*`, `public-patient-*`,
  `public-received-*`, `public-access`, `public-mine-*`).

## Componentes compartidos

- **Header** (`includes/public_topbar.html`): marca en Fraunces, "Odontología · Turnos online",
  navegación Inicio · Equipo · Mis turnos (Equipo solo en la landing y si la sección existe) y CTA "Reservar turno". Variante mínima en Tus datos. En móvil, el menú
  `details` existente. El acceso del personal pasó al footer.
- **Stepper** (`turnos/includes/public_stepper.html`): una línea en tres tramos con etiqueta;
  lo recorrido va en el dorado del logo y avanza en 280 ms al llegar a un paso nuevo (no al volver
  con errores). El actual lleva `aria-current="step"` y los completados, check. Desde Tus datos, el paso 1 vuelve a la
  selección conservando profesional, fecha y motivo (`url_seleccion`).
- **Footer** (`includes/public_footer.html`): solo en el shell público. `brand_footer.html`
  sigue siendo el del panel interno.
- **Chip de estado** (`turnos/includes/public_status_chip.html`): pendiente, confirmado y
  cancelado, siempre con ícono y texto.
- **Campos**: `includes/form_field.html` agrega `id` al error (para `aria-describedby`) y un
  parámetro opcional `optional_note`.

## Pantallas

- **Landing**: presentación con el trazo grande, foto, motivos de consulta con duración, equipo,
  cómo pedir turno, datos de contacto (cada uno respeta su `mostrar_*`, "Cómo llegar" a Google
  Maps sin iframe), CTA final y CTA fija en móvil. Los motivos salen de los servicios publicados
  (`motivos_publicos_con_duracion`); sin servicios publicados, el bloque no aparece. Si un motivo
  lo atiende un solo profesional, el enlace abre la reserva con ambos ya elegidos. Con logo
  propio, la foto ocupa el lugar del trazo.
- **Elegí tu turno**: tarjetas numeradas y resumen sticky; en móvil, barra fija con resumen
  compacto. Profesionales y motivos como `radiogroup`. Calendario sobre el `input[type=date]`
  canónico; en móvil la tira de días es la vista principal y el calendario queda detrás de
  "Ver calendario" para no perder fechas fuera de los 14 días de la tira. Horarios en "Mañana" y
  "Tarde", en orden cronológico; un día sin
  horarios ofrece "Próximo disponible" con link directo. Un enlace
  viejo con solo `?tipo_turno=` abre la selección sin errores.
- **Tus datos**: campos desde el form Django, errores con borde, fondo, ícono y `role="alert"`,
  resumen "Tu turno" con "Cambiar": a la derecha en escritorio y compacto antes de los campos
  hasta 1023 px.
- **Solicitud enviada**: el envío redirige a la vista OK, con un texto neutral que solo agrega el
  detalle del turno cuando ya estaba en la sesión. El trazo se dibuja una vez al llegar; con logo
  propio se ve un check.
- **Acceso con código**: tarjeta centrada, código en un único campo con
  `autocomplete="one-time-code"` y aviso de seguridad.
- **Mis turnos**: "Tu próximo turno" es la primera cita futura; las demás citas futuras van en
  "Más adelante" y las que ya pasaron en "Turnos pasados", plegado y de la más nueva a la más
  vieja. El acceso temporal se avisa una sola vez, junto al título. Los enlaces y POST con
  permiso de un solo uso no cambian.
- **Cambiar horario**: usa el mismo calendario (`includes/public_date_picker.html`), los mismos
  horarios y el mismo script que la reserva (`public-booking.js`). El horario elegido se guarda en
  el campo `hora_inicio` y se envía por POST; el servidor vuelve a validarlo. Sin JavaScript quedan
  la fecha y la lista nativas.

## Decisiones sobre textos

Ningún texto promete algo que el backend no hace:

- Se habla de **solicitud** que el consultorio revisa; no de confirmación inmediata.
- No se prometen recordatorios: `enviar_recordatorios_email` depende de una programación
  externa que el repositorio no garantiza.
- La nota de Tus datos dice que el horario se revalida al enviar y que, si ya no está libre, se
  avisa para elegir otro. No se ofrecen alternativas automáticas.
- La respuesta tras enviar es neutral (igual para todos los resultados), como exige
  `docs/flujo-turnos.md`.
- El reenvío de código muestra un aviso fijo con `TURNOS_PUBLIC_RESEND_SECONDS`, el mismo setting
  con el que el servidor aplica el cooldown. Se redacta como condición mínima ("tiene que pasar al
  menos") porque además rige `TURNOS_PUBLIC_RESEND_LIMIT` por ventana. No hay cuenta regresiva
  porque el límite por ventana la haría inexacta. El cooldown corre igual para cualquier DNI.
- No se muestra email enmascarado ni "Hola, {nombre}": el contexto no los provee.

## Accesibilidad

Verificado con axe-core 4.14 (WCAG 2.0/2.1/2.2 A y AA más best practices) en las pantallas
públicas y del panel a 1440 x 900 y 390 x 844, incluidos estados con errores y detalles abiertos:
sin observaciones. El recorrido con Tab se hizo aparte, porque axe no detecta el foco tapado: las
barras fijas inferiores reservan su alto con `scroll-padding-bottom`.

## Validación y capturas

- E2E (`turnos/tests_e2e/test_public_booking_smoke.py`) en 1440 x 900 y 390 x 844, con
  comprobación de scroll horizontal, incluido el flujo de acceso, mis turnos y reprogramar.
- Las capturas se generan con `CAPTURE_UI_SCREENSHOTS=1`. Usar `UI_SCREENSHOT_DIR` y correr solo
  el smoke público: el smoke interno escribe siempre en `docs/screenshots/`.
- Capturas públicas en `docs/screenshots/`: `public-home-desktop.png`, `public-home-mobile.png`,
  `public-booking-desktop.png`, `public-booking-mobile.png`, `public-data-desktop.png`,
  `public-access-mobile.png` y `public-my-appointments-desktop.png`.
