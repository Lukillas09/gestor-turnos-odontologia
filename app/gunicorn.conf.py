"""Gunicorn lee este archivo solo, porque `scripts/start.sh` lo arranca desde `app/`."""

import socket
import struct

# Con hilos, gunicorn espera sin límite el resto de un pedido que llegó a medias. Railway deja pasar
# esos pedidos, así que unas pocas conexiones cortadas alcanzarían para frenar la web.
SEGUNDOS_SIN_RECIBIR_NADA = 20


def when_ready(server):
    # Las conexiones heredan estos límites del socket que las acepta (Linux).
    limite = struct.pack("ll", SEGUNDOS_SIN_RECIBIR_NADA, 0)
    for escucha in server.LISTENERS:
        escucha.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, limite)
        escucha.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, limite)
