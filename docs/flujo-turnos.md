# Flujo de Turnos

Este documento resume cómo se crean, confirman, reprograman y cancelan turnos en el estado actual del proyecto.

## Estados

El modelo `Turno` permite tres estados:

- `pendiente`
- `confirmado`
- `cancelado`

No hay un cuarto estado para marcar una atención finalizada.

## Reglas de Disponibilidad

Un turno bloquea disponibilidad si está:

- pendiente;
- confirmado.

Un turno no bloquea disponibilidad si está:

- cancelado.

La disponibilidad se calcula con:

- odontólogo activo;
- disponibilidades activas del odontólogo;
- fecha y día de semana;
- duración;
- turnos ocupados del mismo odontólogo;
- excepciones de agenda activas del odontólogo o globales del consultorio.

Funciones relevantes:

- `turnos.selectors.obtener_horarios_disponibles` y `obtener_horarios_disponibles_por_dia` (varias fechas con una cantidad fija de consultas)
- `turnos.excepciones.obtener_horarios_publicos_por_dia` y `buscar_proximo_horario_publico`
- `turnos.selectors.obtener_turno_superpuesto`
- `turnos.excepciones.obtener_excepcion_que_bloquea_intervalo`

### Módulo del odontólogo

`Odontologo.duracion_turno_minutos` (perfil del odontólogo) es el módulo de su agenda. Los
horarios empiezan cada un módulo desde el inicio de cada bloque de atención, en la web, en el
panel y al reprogramar. Un turno puede durar más o menos que el módulo, pero no cambia la grilla.
Cambiar el módulo no modifica los turnos ya creados; al reprogramarlos se sigue ofreciendo su hora
actual si está libre. Admite de 10 a 240 minutos, de 5 en 5, igual que la atención de los motivos.

### Motivos por módulos

Un odontólogo puede publicar motivos en `/turnos/configuracion/servicios/`. La
reserva online pide el motivo solo si ese profesional publica alguno; si no, ofrece turnos de un
módulo. Cada motivo ocupa módulos enteros: atención más margen se redondean hacia arriba
(`TipoTurnoOdontologo.cantidad_modulos`) y solo se ofrecen horarios donde entra completo. El turno
guarda la atención que ve el paciente en `duracion_atencion_minutos` y el resto del bloque en
`margen_posterior_minutos_snapshot`. El servidor resuelve el motivo y la duración, y los vuelve a
validar con la agenda bloqueada.

`crear_tipos_turno_iniciales` carga cinco motivos: Control, Consulta y Dolor o molestia (1 módulo),
Limpieza y Tratamiento ya indicado (2 módulos). Con `--publicar` los ofrece para cada odontólogo
activo según su módulo, sin cambiar lo ya configurado; `--dry-run` muestra el resultado sin guardar.

`hora_inicio` es la hora de llegada. `Turno.hora_fin_atencion` es el fin que ve el paciente en la web
y los emails; `Turno.hora_fin_bloqueada` suma el margen y es el que usan la agenda interna y Google
Calendar.

### Turnos simultáneos del mismo paciente

`turnos.selectors.obtener_turno_simultaneo_del_paciente` busca otro turno pendiente o confirmado del
paciente, con cualquier odontólogo, que coincida con el tiempo de atención (sin el margen).

- **Reserva web:** se rechaza con un mensaje neutral, porque el formulario solo pide un DNI y no debe
  revelar los turnos de esa persona.
- **Reprogramación web:** se rechaza y se explica el motivo; el paciente ya validó su código.
- **Panel:** al crear, editar o reprogramar se avisa antes de guardar y el botón pasa a «Guardar
  igual». Al confirmar, el aviso aparece en la pantalla y después de confirmar. No muestra el
  profesional ni el motivo del otro turno. El admin de Django no avisa.

### Turnos de la agenda inteligente anterior

El motor de horarios sugeridos se retiró. Los turnos que creó conservan su duración, su margen y las
columnas `algoritmo_horario_version`, `clasificacion_horario` y `puntaje_horario`, que quedan como
registro y no influyen en la disponibilidad. Pueden empezar fuera de la grilla: bloquean todos los
módulos que tocan y se reprograman como cualquier otro. La tabla `ConfiguracionAgendaInteligente`
tampoco tiene efecto; se ve en el admin en modo consulta hasta que se elimine.

## Solicitud Pública

Ruta:

```text
/turnos/solicitar/
```

Flujo:

1. El paciente elige odontólogo. Si ese profesional publica motivos, elige uno antes de la fecha.
   Con un único odontólogo activo, la pantalla abre en su primer día con lugar o pide el motivo.
2. La pantalla consulta horarios disponibles. Los días cercanos son solo los que tienen lugar y un día completo muestra el próximo horario disponible. El calendario tacha los días de la ventana de reserva sin horarios, y arriba se ven los mensajes públicos de las excepciones de agenda activas del consultorio o de ese profesional. El motivo y el tipo internos nunca se envían.
3. El paciente elige cualquier horario válido.
4. Completa datos mínimos:
   - nombre;
   - apellido;
   - teléfono;
   - DNI obligatorio;
   - email condicional: obligatorio para pacientes nuevos y para pacientes existentes activos sin email registrado;
   - comentario adicional opcional.
5. Cada POST final incrementa primero ventanas fijas de rate limit por IP y DNI hasheados en PostgreSQL, incluso si una validación posterior falla.
6. Si corresponde por umbral, se exige Turnstile antes de procesar la solicitud.
7. Se adquiere en PostgreSQL el hash del token de idempotencia. Un lease permite recuperar el procesamiento si el worker se interrumpe.
8. El DNI se normaliza con una función centralizada (sin puntos, espacios, guiones ni ceros iniciales) y debe tener 7 u 8 números. La regla está en `Paciente.clean()`, así que también vale para el panel y el admin. No se aceptan pasaportes ni otros documentos.
9. Si el DNI no existe, el email es obligatorio y se crea un paciente nuevo con `origen_alta=solicitud_publica`, `estado_validacion_datos=pendiente` y `email_verificado_en=None`.
10. Si el DNI ya existe, el paciente se reutiliza sin modificar nombre, apellido, teléfono ni email. Si el paciente activo no tiene email registrado, debe enviar uno como propuesta para revisión.
11. Se valida ventana pública de reserva, anticipación mínima, disponibilidad, excepciones y superposición.
12. Dentro de la transacción se detectan duplicados exactos y se aplica el máximo de pendientes por DNI.
13. Se crea un turno pendiente. Ocupa un módulo del odontólogo o los que necesite el motivo elegido; el servidor deriva la duración, la recalcula bajo bloqueo y guarda la copia en el turno.
14. Se crea una `SolicitudTurnoPublica` con la fotografía inmutable de los datos enviados y se marca la idempotencia como completada dentro del mismo commit.
15. Si hay diferencias contra el paciente existente, la solicitud queda pendiente de revisión para recepción.
16. La respuesta pública es neutral y no revela si el paciente existía, si se creó, si hubo diferencias ni si se reutilizó una solicitud previa. `/turnos/solicitar/gracias/` repite el profesional, el día y el horario enviados, siempre como «Pendiente de confirmación», y es igual en todos esos casos. Como puede no existir un turno (paciente archivado), el texto le dice a todos que todavía no tienen uno y que no vayan sin la confirmación; no se avisa solo al archivado porque revelaría su estado. Sin un envío previo en la sesión, esa página redirige a la selección.
17. Si el mismo formulario se reenvía mientras el primer envío sigue en proceso, se responde 409 y se pide reintentar: el primero todavía puede fallar.

Servicio principal:

```python
crear_solicitud_turno_publica_resultado(datos)
```

Internamente delega en el caso de uso transaccional `crear_solicitud_publica_de_turno(datos)`, que crea el paciente nuevo cuando corresponde, bloquea pacientes existentes con `select_for_update()`, maneja carreras por DNI duplicado, recalcula pendientes dentro de la transacción, bloquea la agenda técnica del odontólogo y agenda notificaciones con `transaction.on_commit()`.

Reglas:

- No permite fechas fuera de la ventana pública configurada en el perfil del consultorio.
- Respeta la anticipación mínima configurada.
- No permite horarios ocupados.
- No permite que el paciente tenga dos turnos activos a la misma hora, aunque sean con distintos odontólogos (ver «Turnos simultáneos del mismo paciente»).
- No permite horarios dentro de excepciones de agenda.
- No pide datos clínicos ni administrativos extensos.
- No crea registros si se supera el rate limit por IP/DNI o si PostgreSQL no puede garantizar la protección; en ese caso responde 503 de forma neutral.
- El máximo de pendientes cuenta solo solicitudes públicas futuras con turno pendiente, no turnos internos, confirmados, cancelados, pasados ni solicitudes rechazadas.
- Un duplicado exacto activo reutiliza la solicitud existente cuando coinciden, tras normalizar, el DNI, odontólogo, fecha, hora, tipo de turno cuando aplica y la fotografía enviada (nombre, apellido, teléfono, email y motivo). Un cambio relevante conserva la competencia normal por disponibilidad y nunca reutiliza silenciosamente otra intención.
- Las alertas administrativas sin turno para pacientes archivados se reutilizan dentro de la ventana configurada para no generar pendientes ilimitados.
- Crea asociación paciente-odontólogo.
- No usa el email enviado para notificar a un paciente ya registrado si difiere del email persistido.
- Para pacientes existentes, el aviso y cualquier OTP se envían únicamente al email almacenado previamente, si existe.
- Para pacientes existentes sin email, el email enviado queda guardado como propuesta en `SolicitudTurnoPublica.email_enviado` y no se usa para OTP hasta que recepción lo aplique explícitamente.
- Para pacientes nuevos, se puede enviar confirmación al email enviado, pero ese contacto no queda verificado automáticamente.
- El primer OTP validado correctamente marca `Paciente.email_verificado_en`; crear la solicitud, enviar emails o confirmar el turno no verifican el correo.
- Las diferencias se guardan en `diferencias_detectadas` y solo se muestran a usuarios internos autorizados.

## Revisión Integrada de Solicitudes Públicas

Las solicitudes públicas normales crean dos registros:

- un `Turno` en estado `pendiente`;
- una `SolicitudTurnoPublica` asociada al turno como fotografía auditable de los datos enviados.

El trabajo diario ya no requiere entrar a una bandeja separada. El turno aparece directamente en:

- Solicitudes, para quien puede revisarlas;
- Agenda, en las vistas Día, Semana y Lista.

Si la solicitud necesita revisión se muestra la etiqueta `Datos por revisar`. Al abrir el turno se muestra la sección `Solicitud realizada desde la web`, con datos registrados y datos enviados lado a lado. Sólo se resaltan diferencias.

Para confirmar un turno con revisión pendiente se usa la pantalla `Revisar y confirmar turno`. En un solo POST se decide la revisión y se confirma el turno con duración real.

Acciones permitidas:

- conservar los datos actuales;
- aplicar únicamente campos seleccionados;
- validar administrativamente un paciente nuevo;
- rechazar la solicitud y cancelar el turno pendiente.

Reglas de seguridad:

- Los datos enviados desde la web no sobrescriben automáticamente pacientes existentes.
- Teléfono y email enviados se tratan como datos no verificados.
- Si se conservan datos actuales, la confirmación usa el contacto persistido.
- Si se aplican campos seleccionados, sólo esos campos cambian.
- Si se aplica un email propuesto distinto, el paciente queda con `email_verificado_en=None` hasta que complete un OTP exitoso.
- Si el email propuesto coincide con el actual después de normalizar espacios y mayúsculas, no se reescribe ni se borra una verificación existente.
- Pacientes nuevos se validan administrativamente al confirmar.
- La operación integrada usa una transacción: si falla la confirmación, no quedan cambios parciales en paciente ni solicitud.
- Emails y Google Calendar se ejecutan después de guardar correctamente.
- Un segundo POST no vuelve a aplicar cambios porque la solicitud deja de estar pendiente.

## Alertas Administrativas

Las solicitudes que no pueden convertirse en turno permanecen separadas como alertas administrativas. El caso principal es un DNI asociado a un paciente archivado.

Ruta:

```text
/turnos/alertas-administrativas/
```

Estas alertas:

- no se muestran en la agenda;
- aparecen en Hoy sólo cuando hay pendientes, y siempre en la pestaña Alertas administrativas de Solicitudes;
- se revisan desde una pantalla secundaria;
- mantienen `SolicitudTurnoPublica` como historial;
- muestran el odontólogo, el día y la hora pedidos. Ese horario no queda reservado y las alertas anteriores a la migración `0020` no lo tienen;
- no reactivan pacientes archivados automáticamente.

Rutas:

- `/turnos/solicitudes-publicas/` es la entrada Solicitudes del menú: abre los turnos con `Datos por revisar` si no hay alertas, o Alertas administrativas si existen. Las dos pantallas se enlazan entre sí.
- `/turnos/solicitudes-publicas/<uuid>/` redirige al flujo de confirmar si la solicitud tiene turno, o permite revisar la alerta si no lo tiene.

## Autogestion Publica de Turnos

Rutas:

```text
/turnos/mis-turnos/solicitar-acceso/
/turnos/mis-turnos/verificar/
/turnos/mis-turnos/
/turnos/mis-turnos/<uuid>/cancelar/
/turnos/mis-turnos/<uuid>/reprogramar/
```

El paciente ingresa su DNI para iniciar un desafio de acceso. La respuesta siempre es generica: si el DNI corresponde a un paciente activo con email persistido, se envia un codigo OTP de 6 digitos; si no corresponde, si esta archivado o si solo existe un email propuesto en una solicitud publica, se crea un desafio ficticio y no se revela si el paciente existe.

Un pedido que supera el limite responde igual que los demas, no envia codigo y no anula el que el paciente ya recibio.

El tiempo de respuesta tampoco distingue: el servidor hace las mismas consultas y calculos para cualquier DNI, y el email sale en segundo plano, despues de guardar el desafio. Si el proceso se corta antes de enviarlo, el paciente puede pedir el reenvio.

Luego de validar el codigo, se crea una sesion publica temporal. Desde esa sesion se muestran solo turnos activos del paciente:

- pendientes;
- confirmados.

No se muestran turnos cancelados, datos clinicos, notas internas ni motivo del turno.

Acciones:

- Cancelar turno pendiente o confirmado que todavía no empezó.
- Reprogramar solo turno pendiente.

Cada accion se protege con un registro persistente `AccionPublicaTurno` y un token de un solo uso guardado hasheado en base de datos. El permiso queda atado al paciente, turno, tipo de accion, version publica del turno y vencimiento. Si el turno cambia, se cancela o se reprograma, la version publica rota y los permisos anteriores dejan de ser validos.

La cancelacion publica:

- requiere sesion OTP verificada;
- requiere permiso de cancelacion activo y token correcto;
- se rechaza si el turno ya empezo, aunque el permiso siga vigente;
- permite motivo opcional;
- cambia estado a `cancelado`;
- no borra el turno;
- dispara sincronizacion con Google Calendar si corresponde;
- envia email de cancelacion si corresponde.

La reprogramacion publica:

- requiere sesion OTP verificada;
- requiere permiso de reprogramacion activo y token correcto;
- solo se permite para turnos pendientes;
- valida ventana pública, anticipación mínima y disponibilidad del nuevo horario;
- la consulta de horarios responde con el mismo formato que la reserva, usa la duración del turno guardado y nunca informa horarios ocupados;
- rechaza horarios dentro de excepciones de agenda;
- conserva el turno en estado `pendiente`.

El flujo aplica rate limiting por IP y DNI hasheados en PostgreSQL. Redis es opcional y sólo acelera horarios; Turnstile puede activarse como desafío adicional después de varios intentos.
## Creación Interna

Ruta:

```text
/turnos/nuevo/
```

Regla:

- Todo turno creado desde el panel interno se guarda como `confirmado`.

Servicio:

```python
crear_turno_desde_formulario(form, usuario=None)
```

También crea o asegura la asociación paciente-odontólogo.

## Confirmación Interna de Pendientes

Ruta:

```text
/turnos/<id>/confirmar/
```

El odontólogo elige duración real:

- 1 a 4 módulos del odontólogo (hasta 360 minutos);
- la duración actual del turno, aunque no sea múltiplo del módulo;
- duración personalizada válida.

Servicio:

```python
confirmar_turno_con_duracion(turno, duracion_minutos)
```

Si no hay conflicto:

- cambia estado a `confirmado`;
- actualiza duración;
- sincroniza Google Calendar;
- envía email de confirmación.

Si hay conflicto:

- mantiene el turno pendiente;
- no envía email;
- no sincroniza Google Calendar;
- muestra el turno conflictivo.

## Reprogramación Interna

Ruta:

```text
/turnos/<id>/reprogramar/
```

Disponible para turnos pendientes o confirmados según permisos.

Servicio:

```python
reprogramar_turno(turno, datos)
```

Efectos:

- actualiza fecha, hora y duración;
- valida reglas del modelo;
- sincroniza Google Calendar;
- envía email de reprogramación.

## Excepciones de Agenda

Ruta:

```text
/turnos/excepciones/
```

`ExcepcionAgenda` representa bloqueos operativos visibles: vacaciones, feriados, capacitaciones, ausencias, cierres del consultorio o bloqueos parciales. Puede ser global para todo el consultorio o específica de un odontólogo.

Reglas:

- Recepción, administración y superusuarios pueden gestionar excepciones globales y por odontólogo.
- Un odontólogo normal solo puede gestionar excepciones de su propia agenda.
- Las excepciones activas bloquean creación, confirmación y reprogramación de turnos.
- Si una excepción afecta turnos pendientes o confirmados existentes, el formulario exige una confirmación explícita en dos pasos.
- Los turnos afectados no se cancelan, no se reprograman y no se sincronizan automáticamente por crear la excepción.
- Las excepciones no generan eventos de Google Calendar.

## Cancelación Interna

Ruta:

```text
/turnos/<id>/cancelar/
```

Abrir la ruta (`GET`) muestra una pantalla de confirmación y no cambia nada; el turno se cancela
recién con el `POST` de esa pantalla.

Servicio:

```python
cancelar_turno(turno)
```

Efectos:

- cambia estado a `cancelado`;
- sincroniza cancelación con Google Calendar;
- envía email de cancelación.

## Google Calendar

La sincronización ocurre desde servicios de turnos, no desde templates:

- `sincronizar_turno_creado`
- `sincronizar_turno_actualizado`
- `sincronizar_turno_cancelado`

Si el odontólogo no tiene conexión activa o Google falla, el turno se conserva y el error queda registrado.

## Emails

Notificaciones:

- `notificar_solicitud_turno_recibida`
- `notificar_turno_confirmado`
- `notificar_turno_cancelado`
- `notificar_turno_reprogramado`
- `notificar_recordatorio_turno`

Si el paciente no tiene email, no se intenta enviar.

## Agenda

Rutas:

```text
/turnos/agenda/dia/
/turnos/agenda/semana/
```

Los odontólogos ven su agenda limitada por las reglas de scope. Recepción y administración pueden ver el consultorio según permisos.
