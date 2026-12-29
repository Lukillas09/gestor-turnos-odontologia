from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from pacientes.models import Paciente
from turnos.models import Odontologo

from .domain import (
    A_TRATAR,
    EXISTENTE,
    PIEZAS_FDI,
    REALIZADO,
    RETIRADO,
    SITUACIONES,
    TIPOS,
    nombre_cara,
    siglas_caras,
)

LARGO_OBSERVACION = 200


class RegistroDentalQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Los registros del odontograma no se modifican.")

    def delete(self):
        if self.filter(historia__bloqueada_para_edicion=True).exists():
            raise ProtectedError("El odontograma de un asiento finalizado no se borra.", set(self))
        return super().delete()


class RegistroDental(models.Model):
    """Algo que se vio o se hizo en una pieza durante una atención.

    Pertenece a una entrada de historia clínica: cambia mientras es borrador y queda fijo al
    finalizarla. El estado de la boca no se guarda; se calcula con `domain.calcular_vigentes`.
    El color tampoco: depende de la situación y lo decide la interfaz.
    """

    historia = models.ForeignKey(
        "historias.HistoriaClinica",
        on_delete=models.PROTECT,
        related_name="registros_dentales",
    )
    pieza = models.PositiveSmallIntegerField()
    tipo = models.CharField(
        max_length=20,
        choices=[(codigo, tipo.nombre) for codigo, tipo in TIPOS.items()],
    )
    situacion = models.CharField("situación", max_length=10, choices=list(SITUACIONES.items()))
    caras = models.CharField(max_length=5, blank=True)
    observacion = models.CharField("observación", max_length=LARGO_OBSERVACION, blank=True)
    anterior = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="posteriores",
        help_text="Registro que este da por hecho o quita.",
    )
    creado_en = models.DateTimeField(auto_now_add=True)

    objects = RegistroDentalQuerySet.as_manager()

    class Meta:
        ordering = ["pk"]
        verbose_name = "Registro dental"
        verbose_name_plural = "Registros dentales"
        indexes = [models.Index(fields=["historia", "pieza"])]
        constraints = [
            models.CheckConstraint(
                name="registro_dental_pieza_fdi",
                condition=Q(pieza__in=sorted(PIEZAS_FDI)),
            ),
            models.CheckConstraint(
                name="registro_dental_anterior_coherente",
                condition=(
                    Q(situacion__in=[EXISTENTE, A_TRATAR], anterior__isnull=True)
                    | Q(situacion=REALIZADO)
                    | (Q(situacion=RETIRADO, anterior__isnull=False) & ~Q(observacion=""))
                ),
            ),
            models.UniqueConstraint(
                name="registro_dental_cierre_unico_por_historia",
                fields=["historia", "anterior"],
                condition=Q(anterior__isnull=False),
            ),
        ]

    def __str__(self):
        return f"{self.pieza} · {self.descripcion}"

    @property
    def descripcion(self):
        siglas = siglas_caras(self.pieza, self.caras)
        return f"{self.get_tipo_display()} {siglas}".strip()

    @property
    def nombres_caras(self):
        return ", ".join(nombre_cara(self.pieza, cara) for cara in self.caras)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Los registros del odontograma no se modifican.")
        if self.historia.bloqueada_para_edicion:
            raise ValidationError("El odontograma de un asiento finalizado no se modifica.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.historia.bloqueada_para_edicion:
            raise ProtectedError("El odontograma de un asiento finalizado no se borra.", {self})
        return super().delete(*args, **kwargs)


class Odontograma(models.Model):
    """Primera versión del módulo. Solo se conserva para leer lo que ya se había cargado."""

    paciente = models.OneToOneField(
        Paciente,
        on_delete=models.PROTECT,
        related_name="odontograma",
    )
    observaciones_generales = models.TextField(blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["paciente__apellido", "paciente__nombre"]
        verbose_name = "Odontograma anterior"
        verbose_name_plural = "Odontogramas anteriores"

    def __str__(self):
        return f"Odontograma anterior de {self.paciente}"


class EstadoDental(models.Model):
    """Marca de la primera versión, de solo lectura.

    No se convierte a `RegistroDental`: aquel dibujo mostraba mesial y distal cruzadas del lado
    derecho, así que la cara guardada puede no ser la que se quiso marcar. Tampoco se borra: los
    snapshots sellados de la historia clínica hacen referencia a estas filas.
    """

    class EstadoClinico(models.TextChoices):
        SANO = "sano", "Sano"
        CARIES = "caries", "Caries"
        RESTAURACION_NECESARIA = "restauracion_necesaria", "Restauración necesaria"
        EXTRACCION_INDICADA = "extraccion_indicada", "Extracción indicada"
        OBTURACION = "obturacion", "Obturación"
        CORONA = "corona", "Corona"
        IMPLANTE = "implante", "Implante"
        CONDUCTO = "conducto", "Conducto"
        FRACTURA = "fractura", "Fractura"
        SELLADOR = "sellador", "Sellador"
        PROTESIS = "protesis", "Prótesis"
        TEMPORAL = "temporal", "Temporal"
        CONTROL = "control", "Control"
        AUSENTE = "ausente", "Ausente"
        EXTRAIDO = "extraido", "Extraído"
        OBSERVACION_ESPECIAL = "observacion_especial", "Observación especial"

    class CaraDental(models.TextChoices):
        VESTIBULAR = "vestibular", "Vestibular"
        LINGUAL_PALATINA = "lingual_palatina", "Lingual / palatina"
        MESIAL = "mesial", "Mesial"
        DISTAL = "distal", "Distal"
        OCLUSAL_INCISAL = "oclusal_incisal", "Oclusal / incisal"

    class ColorClinico(models.TextChoices):
        AZUL = "azul", "Azul"
        ROJO = "rojo", "Rojo"
        VERDE = "verde", "Verde"
        NEGRO = "negro", "Negro"
        NEUTRO = "neutro", "Sin color"

    odontograma = models.ForeignKey(
        Odontograma,
        on_delete=models.PROTECT,
        related_name="estados_dentales",
    )
    historia_clinica = models.ForeignKey(
        "historias.HistoriaClinica",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="estados_dentales",
    )
    diente = models.PositiveSmallIntegerField()
    cara = models.CharField(max_length=30, choices=CaraDental.choices)
    estado_clinico = models.CharField(max_length=40, choices=EstadoClinico.choices)
    color = models.CharField(
        max_length=20,
        choices=ColorClinico.choices,
        default=ColorClinico.NEUTRO,
    )
    observacion = models.TextField(blank=True)
    odontologo = models.ForeignKey(
        Odontologo,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="estados_dentales_registrados",
    )
    registrado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="estados_dentales_registrados",
    )
    fecha = models.DateField(default=timezone.localdate)
    realizado = models.BooleanField(default=False)
    activo = models.BooleanField(default=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-fecha", "-creado_en"]
        verbose_name = "Estado dental"
        verbose_name_plural = "Estados dentales"
        indexes = [
            models.Index(fields=["odontograma", "diente", "cara", "activo"]),
            models.Index(fields=["odontograma", "fecha"]),
            models.Index(fields=["historia_clinica", "-creado_en"]),
            models.Index(fields=["odontologo", "fecha"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["odontograma", "diente", "cara"],
                condition=Q(activo=True),
                name="uniq_estado_dental_activo_por_cara",
            ),
        ]

    def __str__(self):
        return f"{self.diente} {self.get_cara_display()} - {self.get_estado_clinico_display()}"
