from .services import configuracion_del_pedido


def configuracion_por_pedido(get_response):
    """Lee la configuración del consultorio una sola vez por página.

    Solo al mostrar (GET y HEAD): los envíos la vuelven a leer cada vez que validan.
    """

    def middleware(request):
        if request.method not in {"GET", "HEAD"}:
            return get_response(request)

        token = configuracion_del_pedido.set({})
        try:
            return get_response(request)
        finally:
            configuracion_del_pedido.reset(token)

    return middleware
