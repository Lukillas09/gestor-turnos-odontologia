# Odontograma

Registro por pieza dental, integrado a la historia clínica. Está desactivado por defecto con
`ODONTOGRAMA_FEATURE_ENABLED=False`.

## Cómo se usa

1. Desde la ficha del paciente, **Odontograma** muestra el estado de la boca, lo que falta hacer y
   el historial de cada pieza. Es de solo lectura.
2. **Registrar cambios** abre una entrada de historia clínica (o el borrador que ya tenga el
   profesional).
3. En el editor se elige la situación (*A tratar*, *Hecho acá*, *Ya existía*) y qué registrar.
   Después se tocan las caras o la pieza; tocar otra vez deshace.
4. Lo pendiente de atenciones anteriores se resuelve con **Hecho: …**. Lo cargado por error se saca
   con **Quitar**, que pide el motivo.
5. Los cambios pasan al estado de la boca al **finalizar** la entrada.

En el celular las caras se marcan en la pieza ampliada, que se abre debajo de su fila. Con teclado,
las flechas recorren piezas y caras, y Enter marca.

## Convenciones

- Numeración FDI de dos dígitos, con dentición permanente y temporal.
- **Rojo:** existente o realizado. **Azul rayado:** a tratar. Es la convención del
  [Círculo Odontológico de Mendoza](https://circulo.com.org.ar/wp-content/uploads/2024/12/MANUAL-ODONTO-20242025-3.pdf)
  (01.01: «en azul lo que debe realizarse, en rojo, lo ya realizado»). Muchas guías de otros países
  usan los colores al revés.
- Mesial mira siempre a la línea media y vestibular hacia afuera, así que su lugar en el dibujo
  cambia según el cuadrante.
- El color no se guarda: sale de la situación. Los colores están en `odontograma.css`.

La [Ley 26.529](https://www.argentina.gob.ar/normativa/nacional/ley-26529-160432/actualizacion),
modificada por la 26.812, pide que la historia odontológica individualice las piezas con el sistema
de dos dígitos. No se encontró la reglamentación que fija marcas y colores: hace falta revisión
profesional y legal.

## Datos

`RegistroDental` pertenece a una `HistoriaClinica`:

| Campo | Contenido |
| --- | --- |
| `pieza` | Número FDI |
| `tipo` | Caries, obturación, corona… (`TIPOS` en `domain.py`) |
| `situacion` | `a_tratar`, `realizado`, `existente` o `retirado` |
| `caras` | `MODVL` en ese orden; vacío si es la pieza entera |
| `anterior` | Registro finalizado que este da por hecho o quita |
| `observacion` | Nota breve; obligatoria al quitar |

El estado de la boca no se guarda: `calcular_vigentes` lo obtiene de los asientos finalizados. Una
pieza ausente o extraída deja sin efecto lo que tenía antes.

## Integridad

- Mientras la entrada es borrador, los registros se agregan y se sacan; cada guardado crea una
  versión sellada con la lista completa.
- Al finalizar se vuelve a comprobar que lo que se resuelve o se quita siga vigente. Si otro asiento
  lo cambió antes, la entrada queda en borrador con un aviso.
- Después no se modifican ni se borran: lo impiden el modelo y un trigger de PostgreSQL.
- Los asientos sin odontograma conservan el formato de snapshot anterior, así que los sellos
  existentes siguen verificando.
- La exportación de la historia clínica incluye los registros.

## Primera versión

`Odontograma` y `EstadoDental` quedan de solo lectura. Sus marcas aparecen en una lista aparte y no
en el dibujo: aquella versión mostraba mesial y distal cruzadas del lado derecho, y no hay forma de
saber qué cara se quiso marcar. No se borran porque los snapshots sellados las mencionan.

## Migración y vuelta atrás

Las migraciones `0003` y `0004` crean una tabla y su trigger; no modifican datos. Para apagar el
módulo alcanza con `ODONTOGRAMA_FEATURE_ENABLED=False`.

Revertir la migración `0003` **borra los registros cargados**, y los asientos que los tengan dejan
de verificar. Una vez en uso, no la reviertas.

## Antes de activarlo

- [ ] Hacer un backup y probar la restauración.
- [ ] Que cada odontólogo cargue un caso ficticio completo en staging.
- [ ] Confirmar con ellos los colores, los símbolos y la lista de tipos.
- [ ] Comparar el dibujo con una ficha en blanco de cada obra social que usen.
- [ ] Revisar si hay marcas de la primera versión para volver a cargar.

## Fuera de alcance por ahora

Impresión en la ficha de cada obra social, prótesis por tramo, periodontograma, presupuesto y dientes
supernumerarios.
