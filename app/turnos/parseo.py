from django.utils.dateparse import parse_date, parse_time


def parsear_fecha(valor):
    """Devuelve la fecha o None. parse_date lanza ValueError con fechas inexistentes."""
    try:
        return parse_date(valor)
    except ValueError:
        return None


def parsear_hora(valor):
    """Devuelve la hora o None. parse_time lanza ValueError con horas fuera de rango."""
    try:
        return parse_time(valor)
    except ValueError:
        return None
