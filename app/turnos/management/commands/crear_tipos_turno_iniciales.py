from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db import transaction

from turnos.models import Odontologo, TipoTurno, TipoTurnoOdontologo

# (nombre, slug, descripción pública, icono, orden, módulos que ocupa)
TIPOS_INICIALES = (
    ("Control", "control", "Revisión general, sin molestias.", "check", 10, 1),
    ("Consulta", "consulta", "Primera visita o una duda para evaluar.", "info", 20, 1),
    (
        "Dolor o molestia",
        "dolor-o-molestia",
        "Algo te duele o se rompió. Si es urgente, llamá al consultorio.",
        "clock",
        30,
        1,
    ),
    ("Limpieza", "limpieza", "Limpieza dental.", "clinical", 40, 2),
    (
        "Tratamiento ya indicado",
        "tratamiento-ya-indicado",
        "Tu odontólogo ya te dijo qué hay que hacer.",
        "appointments",
        50,
        2,
    ),
)


class Command(BaseCommand):
    help = (
        "Crea el catálogo inicial de motivos. Sin opciones no habilita nada para reserva online; "
        "con --publicar los ofrece para cada odontólogo activo según su módulo."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Informa qué haría sin modificar la base de datos.",
        )
        parser.add_argument(
            "--publicar",
            action="store_true",
            help=(
                "Publica los motivos y crea los que falten para cada odontólogo activo. "
                "No cambia las configuraciones existentes."
            ),
        )

    def handle(self, *args, **options):
        with transaction.atomic():
            creados = self._crear_tipos()
            publicados = self._publicar_tipos() if options["publicar"] else 0
            if options["dry_run"]:
                transaction.set_rollback(True)

        modo = "Simulación" if options["dry_run"] else "Resultado"
        self.stdout.write(
            self.style.SUCCESS(
                f"{modo}: {creados} motivos creados; "
                f"{len(TIPOS_INICIALES) - creados} ya existentes; "
                f"{publicados} publicados para odontólogos."
            )
        )

    @staticmethod
    def _crear_tipos():
        creados = 0
        for nombre, slug, descripcion, icono, orden, _modulos in TIPOS_INICIALES:
            if TipoTurno.objects.filter(slug=slug).exists():
                continue
            TipoTurno.objects.create(
                nombre=nombre,
                slug=slug,
                descripcion_publica=descripcion,
                icono=icono,
                orden_publico=orden,
                activo=True,
                visible_publicamente=False,
            )
            creados += 1
        return creados

    def _publicar_tipos(self):
        publicados = 0
        odontologos = list(Odontologo.objects.filter(activo=True).select_related("usuario"))
        for _nombre, slug, _descripcion, _icono, _orden, modulos in TIPOS_INICIALES:
            tipo = TipoTurno.objects.get(slug=slug)
            if not tipo.visible_publicamente:
                # Oculto y ya en uso (o desactivado) es una decisión del consultorio: se respeta.
                if not tipo.activo or tipo.configuraciones_odontologos.exists():
                    self.stdout.write(f"Se omite {tipo.nombre}: está oculto en el catálogo.")
                    continue
                tipo.visible_publicamente = True
                tipo.save(update_fields=["visible_publicamente"])

            for odontologo in odontologos:
                if tipo.configuraciones_odontologos.filter(odontologo=odontologo).exists():
                    continue
                try:
                    TipoTurnoOdontologo.objects.create(
                        odontologo=odontologo,
                        tipo_turno=tipo,
                        duracion_atencion_minutos=modulos * odontologo.duracion_turno_minutos,
                        reserva_publica=True,
                    )
                except ValidationError as error:
                    self.stdout.write(
                        f"Se omite {tipo.nombre} para el odontólogo {odontologo.pk}: "
                        f"{' '.join(error.messages)}"
                    )
                    continue
                publicados += 1
        return publicados
