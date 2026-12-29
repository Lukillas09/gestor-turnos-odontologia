# Sistema de diseño

La interfaz V2 sigue la dirección "clínica moderna, clara y tranquila". El objetivo es que la superficie pública sea simple y cálida, mientras que el panel interno sea compacto, predecible y orientado al trabajo.

## Fundamentos

Los tokens viven en `app/static/css/tokens.css`, con una sola paleta para la web pública, el ingreso y el panel. Los generales (`--primary`, `--text`, `--line`, `--success-*`, `--warning-*`, `--danger-*`) apuntan a los de marca (`--public-*`). Usá los generales en el panel y no declares paletas por hoja de estilos.

El color configurable del consultorio (`color_principal`) no cambia la interfaz: solo se usa en los PDF de indicaciones postoperatorias. Los colores de las caras del odontograma son clínicos y no siguen la paleta.

### Color

- Verde (`--primary`, `--primary-dark`): acciones, selección y barra lateral.
- Salvia (`--bg`, `--surface-subtle`, `--primary-soft`): fondo del panel, bloques interiores, íconos y opción activa.
- `--success-*`: confirmado o correcto. `--warning-*` (bronce sobre arena): pendientes y avisos. `--danger-*`: errores, cancelaciones y acciones destructivas.
- `--text`, `--muted`: texto principal y secundario. `--line` separa bloques; `--line-strong` (3,25:1) bordea los campos.

Los estados siempre incluyen texto o iconografía; nunca dependen solo del color.

### Tipografía

La interfaz usa una pila nativa sin descargas externas: `Inter`, `ui-sans-serif`, fuentes del sistema, `Segoe UI`, Roboto, Helvetica y Arial. La escala va de `--font-xs` (metadatos) a `--font-4xl` (hero público). Inputs y contenido móvil conservan 16 px para evitar zoom involuntario.

Fraunces (`--public-font-serif`) se usa para titulares en toda la app. En el panel va solo en el título de la pantalla y de sus bloques en Hoy: nombres, horas y cantidades usan la pila nativa con cifras de ancho fijo. Se sirve desde `static/fonts/fraunces/` (licencia OFL, subset latino 400/500/400 itálica) mediante `css/public-fonts.css`, sin depender de servicios externos de fuentes.

### Espacio, radio y sombra

- Espaciado: `--space-1` a `--space-8`, desde 4 px hasta 64 px.
- Radio habitual de controles y tarjetas: `--radius-sm` (8 px).
- Radios mayores se reservan para hero, overlays y superficies destacadas.
- Sombras: `--shadow-xs` para tarjetas operativas; `--shadow-md` o superior solo para overlays y focos de atención.

## Componentes

### Botones

Las variantes principales son `.button`, `.button-secondary`, `.button-tertiary`, `.button-success`, `.button-danger`, `.button-icon`, `.button-small` y `.button-large`. Todos tienen foco visible, estado presionado, deshabilitado y loading. El objetivo táctil mínimo es 44 px.

### Tarjetas y paneles

`.ui-card` define borde, superficie y sombra mínima. Las vistas internas usan paneles sin anidar tarjetas decorativas. Las listas repetidas emplean una barra lateral o un icono para facilitar el escaneo.

### Badges

`.status-badge` comunica pendiente, confirmado, cancelado, sincronización o revisión. El punto o forma anterior al texto aporta una segunda señal visual.

### Formularios

`includes/form_field.html` unifica label, requerido, ayuda y errores. `.internal-form-v2` organiza formularios largos por secciones y limita el ancho de DNI, fecha, hora y teléfono. Las acciones pueden permanecer visibles con `.sticky-form-actions`.

### Estados vacíos y carga

`includes/empty_state.html` admite icono o ilustración, explicación y acciones. `.ui-skeleton` se utiliza durante la consulta progresiva de horarios y respeta movimiento reducido.

### Navegación

En escritorio, el panel interno usa barra lateral verde profundo y una barra superior con la fecha y la cuenta. Hasta 767 px se reemplaza por navegación inferior: Hoy, Agenda, Pacientes, Solicitudes (solo para quien puede revisarlas) y Más. El drawer Más tiene overlay, cierre visible, `aria-expanded`, Escape y ciclo de foco.

Cada pantalla del panel tiene un único nombre, igual en el menú, el título y los botones:

| Sección | Qué contiene |
| --- | --- |
| Hoy | Resumen y turnos del día (`/inicio/`). |
| Agenda | Día, Semana y Lista: las tres vistas se cambian con el mismo selector. |
| Pacientes | Directorio, fichas e historias. |
| Volver a citar | Pacientes a los que les toca repetir un tratamiento. Solo odontólogos; en móvil está en Más. |
| Solicitudes | Turnos de la web con datos por revisar y alertas administrativas. |
| Configuración | Perfil del consultorio, Servicios, Bloqueos y Google Calendar. |

La sección activa la calcula `obtener_seccion_panel` (`usuarios/context_processors.py`); los menús no comparan rutas por su cuenta. "Bloqueo" es el nombre visible de `ExcepcionAgenda`.

### Acciones y filtros del panel

- Un solo botón lleno por pantalla: la acción principal. Las acciones de cada fila, "Aplicar" y el botón de un estado vacío son secundarias.
- Lo que cancela o desactiva dentro de una lista o un detalle usa `.button-soft-danger`; el rojo lleno queda para la pantalla que confirma una acción sensible.
- El estado siempre lleva color y palabra (`.status-badge`).
- Para elegir un paciente se usa `turnos/includes/buscador_paciente.html` con `js/patient-picker.js`, no un selector con todos. Busca por `POST` en `pacientes:buscar`, para que el DNI no quede en la dirección.
- Los filtros van en `<details data-clinical-filter-panel>` con `includes/filter_summary.html`: plegados en celular, con la cantidad de filtros activos, y siempre a la vista desde 768 px. No usan JavaScript; en un navegador sin `::details-content` el botón también aparece en escritorio.

## Iconografía e ilustraciones

`includes/icon.html` contiene SVG de trazo redondeado, `currentColor` y tamaño estable. La excepción es `whatsapp`: usa el logo y el verde de la marca, sin recolorear. Las ilustraciones originales están en `app/static/images/`: calendario vacío y sin resultados. La portada usa la fotografía `dental-clinic-hero.webp` difuminada, de lado a lado, con un velo verde y el texto blanco centrado encima.

## Experiencia pública V3

La superficie pública usa los tokens `--public-*` (salvia de fondo, tarjetas blancas y verde), Fraunces para titulares, botón primario en `--public-accent` y componentes propios: header, línea de avance, footer público y chip de estado. El detalle de pantallas, decisiones y criterios de accesibilidad está en [Interfaz UI/UX V3](ui-ux-v3.md).

Cada color de marca tiene una función:

- Verde (`--public-accent`, `--public-accent-strong`): acciones y selección. Salvia (`--public-accent-soft`): bandas, fechas e íconos. Salvia clara (`--public-bg`): fondo de página; lo que va directo sobre ella es blanco o `--public-accent-soft`, porque `--public-surface-soft` es el mismo color y no se vería.
- Bronce sobre arena (`--public-warning-text`, `--public-warning-bg`): avisos y pendientes.
- Dorado (`--public-trazo`): solo el trazo, el paso actual y el foco. No llega a 4,5:1 sobre blanco, así que nunca va en texto.

El logo por defecto es `includes/trazo.html`, un SVG calcado del PNG original. Si el consultorio carga su propio logo, se muestra ese archivo y el trazo no aparece. Sobre verde profundo (barra lateral y portada), `--public-trazo` se aclara a `#d9b26a`.

El ícono de la pestaña (`images/favicon.svg`) es el trazo completo en `--public-trazo` sobre blanco, con la línea más gruesa para que se lea a 16 px. `apple-touch-icon.png` es el mismo dibujo a 180 px, con la línea más fina y sin esquinas redondeadas. No cambia con el logo que cargue el consultorio.

## Movimiento

El ritmo sale de las variables de `tokens.css`; no se escriben duraciones sueltas en los componentes. Una curva que arranca de golpe hace que un movimiento largo parezca corto: por eso las entradas usan `--ease-reveal`, que empieza suave.

| Variable | Duración | Uso |
| --- | --- | --- |
| `--motion-instant` | 140 ms | Respuesta al tocar un botón. |
| `--motion-fast` | 220 ms | Color y borde al pasar el mouse o elegir. |
| `--motion-normal` | 320 ms | Menús, diálogos, tarjetas y cambio de página. |
| `--motion-slow` | 550 ms | Barra superior, horarios, avisos y recuadro del menú lateral. |
| `--motion-reveal` | 1100 ms | Entradas de la portada. Solo web pública. |

- Portada: el texto entra en orden mientras se dibuja el trazo; el resto aparece una vez al llegar con el scroll, escalonado cada 110 ms. En "Cómo pedir tu turno" los pasos se cuentan uno por uno: sube la tarjeta, se elige lo de su miniatura y la línea sigue hasta el próximo globo.
- Reserva: la línea de avance se llena en 1,4 s al entrar a cada paso; los horarios entran al cargar y el calendario se desliza hacia el lado del mes elegido.
- "¿Qué necesitás?": al pasar el mouse la fila se adelanta y su tarjeta verde, con sombra, se abre en círculo desde el centro (700 ms); al salir se cierra en 320 ms. Con el foco del teclado pasa lo mismo.
- La barra superior pública se va al bajar y vuelve al subir; no se esconde con el menú abierto ni con el foco del teclado adentro.
- El panel usa solo las cuatro primeras: se abre muchas veces por día y no tiene entradas de página. Al cambiar de sección, el recuadro del menú lateral se desliza hasta la nueva (`view-transition-name: menu-activo`); en un navegador sin transiciones entre páginas, cambia de golpe.
- `js/public-motion.js` maneja la barra y las apariciones: sin él, todo queda visible.
- `prefers-reduced-motion: reduce` muestra todo en su lugar, con el trazo ya dibujado. Esa regla no acorta las demoras: una animación con demora necesita `animation: none`, y una hecha con `element.animate()` tiene que consultar la preferencia.

## Responsive

- Hasta 520 px: móvil pequeño, una columna y acciones anchas.
- 521-767 px: móvil grande, navegación inferior y filtros colapsables.
- 768-1023 px: tablet, layouts simplificados.
- 1024-1279 px: escritorio.
- Desde 1280 px: escritorio amplio con ancho máximo estable.

No se comprimen siete columnas de agenda en móvil. La vista semanal ofrece navegación por días y contenido vertical. Las tiras de fechas y tabs pueden desplazarse dentro de su propio contenedor sin generar scroll horizontal de página.

## Accesibilidad

La base incluye skip link, landmarks, labels visibles, foco de teclado, `aria-current`, `aria-live`, `aria-busy`, roles de mensajes y títulos jerárquicos. Los botones de solo icono tienen nombre accesible. El objetivo es WCAG 2.2 AA.
