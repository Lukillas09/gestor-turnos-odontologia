from dataclasses import dataclass

from django.core.exceptions import ValidationError

from .domain import (
    A_TRATAR,
    PIEZAS_FDI,
    REALIZADO,
    RETIRADO,
    TIPOS,
    calcular_vigentes,
    normalizar_caras,
    quita_pieza,
)
from .models import LARGO_OBSERVACION, RegistroDental
from .selectors import registros_finalizados


class RegistroDentalError(ValidationError):
    pass


@dataclass(frozen=True)
class DatosRegistro:
    pieza: int
    tipo: str
    situacion: str
    caras: str = ""
    observacion: str = ""
    anterior_id: int | None = None


def interpretar_registros(items):
    """Convierte lo que envía el editor en datos con forma válida, sin mirar al paciente."""
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise RegistroDentalError("No se pudieron leer los cambios del odontograma.")
    return [_interpretar_registro(item) for item in items]


def _interpretar_registro(item):
    pieza = item.get("pieza")
    tipo = item.get("tipo")
    situacion = item.get("situacion")
    caras = item.get("caras") or ""
    observacion = item.get("observacion") or ""
    anterior_id = item.get("anterior")

    if type(pieza) is not int or pieza not in PIEZAS_FDI:
        raise RegistroDentalError("Hay una pieza dental que no existe.")
    if not isinstance(tipo, str) or tipo not in TIPOS:
        raise RegistroDentalError(f"Pieza {pieza}: el tipo de registro no es válido.")
    if anterior_id is not None and (type(anterior_id) is not int or anterior_id < 1):
        raise RegistroDentalError(f"Pieza {pieza}: el registro anterior no es válido.")
    if not isinstance(caras, str) or not isinstance(observacion, str):
        raise RegistroDentalError(f"Pieza {pieza}: los datos no son válidos.")

    observacion = " ".join(observacion.split())
    if len(observacion) > LARGO_OBSERVACION:
        raise RegistroDentalError(
            f"Pieza {pieza}: la nota no puede superar los {LARGO_OBSERVACION} caracteres."
        )

    definicion = TIPOS[tipo]
    if situacion != RETIRADO and situacion not in definicion.situaciones:
        raise RegistroDentalError(
            f"Pieza {pieza}: {definicion.nombre.lower()} no admite esa situación."
        )

    try:
        caras = normalizar_caras(caras)
    except ValueError as error:
        raise RegistroDentalError(f"Pieza {pieza}: {error}") from error
    if definicion.por_cara and not caras and situacion != RETIRADO:
        raise RegistroDentalError(
            f"Pieza {pieza}: indicá en qué cara está {definicion.nombre.lower()}."
        )

    return DatosRegistro(
        pieza=pieza,
        tipo=tipo,
        situacion=situacion,
        caras=caras if definicion.por_cara else "",
        observacion=observacion,
        anterior_id=anterior_id,
    )


def guardar_registros_borrador(*, historia, registros):
    """Deja en el borrador exactamente estos registros. Devuelve si hubo cambios.

    La llaman los servicios de historia clínica, que ya tienen el borrador bloqueado, validaron
    el permiso y después sellan una versión nueva.
    """
    vigentes = calcular_vigentes(registros_finalizados(historia.paciente))
    nuevos = _validar_registros(registros, vigentes)
    actuales = {
        _datos_de(registro): registro
        for registro in historia.registros_dentales.select_related("historia")
    }

    sobrantes = [registro.pk for datos, registro in actuales.items() if datos not in nuevos]
    faltantes = [datos for datos in nuevos if datos not in actuales]
    if sobrantes:
        historia.registros_dentales.filter(pk__in=sobrantes).delete()
    for datos in faltantes:
        RegistroDental.objects.create(
            historia=historia,
            pieza=datos.pieza,
            tipo=datos.tipo,
            situacion=datos.situacion,
            caras=datos.caras,
            observacion=datos.observacion,
            anterior_id=datos.anterior_id,
        )
    return bool(sobrantes or faltantes)


def validar_registros_para_finalizar(historia):
    """Otro asiento pudo finalizarse mientras este era borrador: se vuelve a comprobar."""
    vigentes = calcular_vigentes(registros_finalizados(historia.paciente))
    _validar_registros(
        [_datos_de(registro) for registro in historia.registros_dentales.all()],
        vigentes,
    )


def _datos_de(registro):
    return DatosRegistro(
        pieza=registro.pieza,
        tipo=registro.tipo,
        situacion=registro.situacion,
        caras=registro.caras,
        observacion=registro.observacion,
        anterior_id=registro.anterior_id,
    )


def _validar_registros(registros, vigentes):
    por_id = {registro.pk: registro for lista in vigentes.values() for registro in lista}
    validados = []
    cerrados = set()

    for datos in registros:
        if datos.anterior_id is not None:
            if datos.anterior_id in cerrados:
                raise RegistroDentalError(
                    f"Pieza {datos.pieza}: hay dos cambios sobre el mismo registro."
                )
            datos = _validar_cierre(datos, por_id.get(datos.anterior_id))
            cerrados.add(datos.anterior_id)
        elif datos.situacion == RETIRADO:
            raise RegistroDentalError(f"Pieza {datos.pieza}: falta indicar qué se quita.")
        validados.append(datos)

    for pieza in {datos.pieza for datos in validados}:
        _validar_pieza(
            pieza,
            [d for d in validados if d.pieza == pieza and d.situacion != RETIRADO],
            [r for r in vigentes.get(pieza, []) if r.pk not in cerrados],
        )
    return validados


def _validar_cierre(datos, anterior):
    if anterior is None or anterior.pieza != datos.pieza:
        raise RegistroDentalError(
            f"Pieza {datos.pieza}: ese registro ya no está vigente. "
            "Revisá el odontograma actualizado."
        )
    if datos.situacion == RETIRADO:
        if not datos.observacion:
            raise RegistroDentalError(f"Pieza {datos.pieza}: explicá por qué se quita.")
        # Lo que se quita es lo que está guardado, no lo que diga el navegador.
        return DatosRegistro(
            pieza=anterior.pieza,
            tipo=anterior.tipo,
            situacion=RETIRADO,
            caras=anterior.caras,
            observacion=datos.observacion,
            anterior_id=anterior.pk,
        )
    if (
        datos.situacion != REALIZADO
        or anterior.situacion != A_TRATAR
        or datos.tipo not in TIPOS[anterior.tipo].resultados
    ):
        raise RegistroDentalError(
            f"Pieza {datos.pieza}: {TIPOS[datos.tipo].nombre.lower()} no resuelve "
            f"{TIPOS[anterior.tipo].nombre.lower()}."
        )
    return datos


def _validar_pieza(pieza, nuevos, previos):
    falta = [r for r in [*previos, *nuevos] if quita_pieza(r.tipo, r.situacion)]
    if len(falta) > 1:
        raise RegistroDentalError(f"La pieza {pieza} ya figura como ausente o extraída.")
    if falta:
        for datos in nuevos:
            if datos is not falta[0] and not TIPOS[datos.tipo].sin_pieza:
                raise RegistroDentalError(
                    f"La pieza {pieza} no está en la boca: no se le puede registrar "
                    f"{TIPOS[datos.tipo].nombre.lower()}."
                )

    anteriores = [] if any(r in nuevos for r in falta) else list(previos)
    for indice, datos in enumerate(nuevos):
        # Repetir algo ya realizado es válido: una obturación se puede rehacer.
        comparables = nuevos[:indice]
        if datos.situacion != REALIZADO:
            comparables = [*anteriores, *comparables]
        for otro in comparables:
            if (
                otro.tipo == datos.tipo
                and otro.situacion == datos.situacion
                and (not datos.caras or set(otro.caras) & set(datos.caras))
            ):
                raise RegistroDentalError(
                    f"Pieza {pieza}: {TIPOS[datos.tipo].nombre.lower()} ya está registrada."
                )
