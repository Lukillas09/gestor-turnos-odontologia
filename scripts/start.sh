#!/usr/bin/env bash
set -o errexit

cd app

# Borra codigos, permisos, limites y sesiones vencidos: al rato de arrancar y despues una vez por dia.
# Va aca porque el plan gratis de Railway no tiene tareas programadas. Si falla, la web sigue.
(
    while sleep 30; do
        for comando in limpiar_desafios_acceso_publico limpiar_protecciones_publicas clearsessions; do
            python manage.py "$comando" || true
        done
        sleep 86400
    done
) &

# GUNICORN_TIMEOUT tambien lo lee config/settings.py: statement_timeout + lock_timeout deben ser
# menores, asi la base corta una consulta o una espera de lock antes de que gunicorn mate al worker
# a mitad de una transaccion. --max-requests recicla los workers (0 lo desactiva).
# Los hilos evitan que un celular lento o una subida pesada ocupe un proceso entero; app/gunicorn.conf.py
# limita cuanto se espera a una conexion cortada. Cada hilo usa una conexion a la base: ver
# docs/deploy.md antes de subirlos. --keep-alive 0 cierra cada conexion, igual que los workers sync.
python -m gunicorn config.wsgi:application \
    --bind 0.0.0.0:${PORT:-8000} \
    --workers ${WEB_CONCURRENCY:-2} \
    --worker-class gthread \
    --threads ${GUNICORN_THREADS:-3} \
    --keep-alive 0 \
    --timeout ${GUNICORN_TIMEOUT:-30} \
    --graceful-timeout ${GUNICORN_TIMEOUT:-30} \
    --max-requests ${GUNICORN_MAX_REQUESTS:-1000} \
    --max-requests-jitter ${GUNICORN_MAX_REQUESTS_JITTER:-100}
