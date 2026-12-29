from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.db.models.functions import Lower
from django.utils import timezone

from .normalizacion import normalizar_documento, validar_dni


class PacienteQuerySet(models.QuerySet):
    CAMPOS_DE_BUSQUEDA = ("nombre", "apellido", "documento", "telefono", "email")
    MAXIMO_PALABRAS_DE_BUSQUEDA = 6

    def activos(self):
        return self.filter(activo=True)

    def archivados(self):
        return self.filter(activo=False)

    def buscar(self, texto, *otros_campos):
        """Cada palabra tiene que estar en algún dato: "Ana Pérez" une nombre y apellido."""
        queryset = self
        # PostgreSQL rechaza el carácter nulo. La coma es la de "Pérez, Ana", como se muestra.
        palabras = texto.replace("\x00", "").replace(",", " ").split()
        for palabra in palabras[: self.MAXIMO_PALABRAS_DE_BUSQUEDA]:
            # El DNI se guarda sin puntos: "30.111.222" tiene que encontrarlo.
            condicion = Q(documento__icontains=normalizar_documento(palabra) or palabra)
            for campo in (*self.CAMPOS_DE_BUSQUEDA, *otros_campos):
                condicion |= Q(**{f"{campo}__icontains": palabra})
            queryset = queryset.filter(condicion)
        return queryset

    def delete(self):
        raise ProtectedError(
            "Los pacientes no se borran fisicamente; deben archivarse.",
            self,
        )


class Paciente(models.Model):
    class Genero(models.TextChoices):
        FEMENINO = "femenino", "Femenino"
        MASCULINO = "masculino", "Masculino"
        OTRO = "otro", "Otro"
        PREFIERE_NO_DECIR = "prefiere_no_decir", "Prefiere no decir"

    class EstadoValidacionDatos(models.TextChoices):
        PENDIENTE = "pendiente", "Pendiente"
        VALIDADO = "validado", "Validado"

    class OrigenAlta(models.TextChoices):
        INTERNO = "interno", "Carga interna"
        SOLICITUD_PUBLICA = "solicitud_publica", "Solicitud publica"

    nombre = models.CharField(max_length=100)
    apellido = models.CharField(max_length=100)
    documento = models.CharField(max_length=20, unique=True, null=True, blank=True)
    telefono = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    email_verificado_en = models.DateTimeField(null=True, blank=True)
    telefono_verificado_en = models.DateTimeField(null=True, blank=True)
    estado_validacion_datos = models.CharField(
        max_length=20,
        choices=EstadoValidacionDatos.choices,
        default=EstadoValidacionDatos.VALIDADO,
    )
    origen_alta = models.CharField(
        max_length=30,
        choices=OrigenAlta.choices,
        default=OrigenAlta.INTERNO,
    )
    validado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pacientes_validados",
    )
    validado_en = models.DateTimeField(null=True, blank=True)
    fecha_nacimiento = models.DateField(null=True, blank=True)
    genero = models.CharField(max_length=30, choices=Genero.choices, blank=True)
    domicilio = models.CharField(max_length=200, blank=True)
    localidad = models.CharField(max_length=100, blank=True)
    obra_social = models.CharField(max_length=100, blank=True)
    numero_afiliado = models.CharField(max_length=50, blank=True)
    contacto_emergencia = models.CharField(max_length=150, blank=True)
    observaciones = models.TextField(blank=True)
    activo = models.BooleanField(default=True)
    archivado_en = models.DateTimeField(null=True, blank=True)
    archivado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pacientes_archivados",
    )
    motivo_archivado = models.TextField(blank=True)
    # `db_default`: si se revierte el código, el anterior tiene que poder crear pacientes.
    acepta_avisos_retorno = models.BooleanField(default=True, db_default=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    objects = PacienteQuerySet.as_manager()

    class Meta:
        ordering = ["apellido", "nombre"]
        verbose_name = "Paciente"
        verbose_name_plural = "Pacientes"
        indexes = [
            models.Index(fields=["activo", "apellido", "nombre"]),
            models.Index(fields=["activo", "documento"]),
            models.Index(fields=["archivado_en"]),
        ]
        constraints = [
            models.CheckConstraint(
                name="paciente_archivo_consistente",
                condition=(
                    Q(
                        activo=True,
                        archivado_en__isnull=True,
                        archivado_por__isnull=True,
                        motivo_archivado="",
                    )
                    | (Q(activo=False, archivado_en__isnull=False) & ~Q(motivo_archivado=""))
                ),
            )
        ]

    @property
    def nombre_completo(self):
        return f"{self.apellido}, {self.nombre}"

    @property
    def datos_para_identificar(self):
        documento = f"DNI {self.documento}" if self.documento else "Sin DNI"
        return " · ".join(filter(None, (documento, self.telefono)))

    def clean(self):
        self.documento = self._normalizar_documento(self.documento)
        errors = {}

        if self.documento:
            try:
                validar_dni(self.documento)
            except ValidationError as error:
                errors["documento"] = error

        if self.activo:
            if self.archivado_en is not None:
                errors["archivado_en"] = "Un paciente activo no puede tener fecha de archivo."
            if self.archivado_por_id is not None:
                errors["archivado_por"] = "Un paciente activo no puede tener usuario de archivo."
            if self.motivo_archivado:
                errors["motivo_archivado"] = "Un paciente activo no puede tener motivo de archivo."
        else:
            if self.archivado_en is None:
                errors["archivado_en"] = "Un paciente archivado debe tener fecha de archivo."
            if not self.motivo_archivado.strip():
                errors["motivo_archivado"] = "Ingresá el motivo de archivo del paciente."

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.documento = self._normalizar_documento(self.documento)
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ProtectedError(
            "Los pacientes no se borran fisicamente; deben archivarse.",
            self,
        )

    @property
    def esta_archivado(self):
        return not self.activo

    def archivar_en_memoria(self, usuario, motivo):
        self.activo = False
        self.archivado_en = timezone.now()
        self.archivado_por = usuario if usuario and usuario.is_authenticated else None
        self.motivo_archivado = motivo.strip()

    def reactivar_en_memoria(self):
        self.activo = True
        self.archivado_en = None
        self.archivado_por = None
        self.motivo_archivado = ""

    @staticmethod
    def _normalizar_documento(documento):
        return normalizar_documento(documento)

    def __str__(self):
        return self.nombre_completo


class FichaOdontologica(models.Model):
    class RespuestaClinica(models.TextChoices):
        SIN_DATOS = "", "Sin datos"
        SI = "si", "Si"
        NO = "no", "No"

    paciente = models.OneToOneField(
        Paciente,
        on_delete=models.CASCADE,
        related_name="ficha_odontologica",
    )
    antecedentes_medicos = models.TextField(blank=True)
    alergias = models.TextField(blank=True)
    medicacion_actual = models.TextField(blank=True)
    enfermedades_relevantes = models.TextField(blank=True)
    embarazo = models.CharField(
        max_length=10,
        choices=RespuestaClinica.choices,
        blank=True,
    )
    hipertension = models.CharField(
        max_length=10,
        choices=RespuestaClinica.choices,
        blank=True,
    )
    diabetes = models.CharField(
        max_length=10,
        choices=RespuestaClinica.choices,
        blank=True,
    )
    problemas_cardiacos = models.CharField(
        max_length=10,
        choices=RespuestaClinica.choices,
        blank=True,
    )
    observaciones_generales = models.TextField(blank=True)
    actualizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="fichas_odontologicas_actualizadas",
    )
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Ficha odontológica"
        verbose_name_plural = "Fichas odontológicas"

    def __str__(self):
        return f"Ficha odontológica de {self.paciente}"


class PacienteOdontologo(models.Model):
    paciente = models.ForeignKey(
        Paciente,
        on_delete=models.CASCADE,
        related_name="odontologos_asociados",
    )
    odontologo = models.ForeignKey(
        "turnos.Odontologo",
        on_delete=models.CASCADE,
        related_name="pacientes_asociados",
    )
    asignado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="asignaciones_pacientes_odontologos",
    )
    motivo = models.TextField(blank=True)
    activo = models.BooleanField(default=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["paciente__apellido", "paciente__nombre", "odontologo"]
        verbose_name = "Asociación paciente-odontólogo"
        verbose_name_plural = "Asociaciones paciente-odontólogo"
        indexes = [
            models.Index(fields=["paciente", "activo"]),
            models.Index(fields=["odontologo", "activo"]),
            models.Index(fields=["paciente", "odontologo", "activo"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["paciente", "odontologo"],
                condition=Q(activo=True),
                name="uniq_paciente_odontologo_activo",
            )
        ]

    def clean(self):
        if self.activo and self.paciente_id and self.paciente and not self.paciente.activo:
            raise ValidationError(
                "No se pueden crear asociaciones activas para pacientes archivados."
            )

        if not self.activo:
            return

        if not self.paciente_id or not self.odontologo_id:
            return

        asociaciones = PacienteOdontologo.objects.filter(
            paciente=self.paciente,
            odontologo=self.odontologo,
            activo=True,
        )

        if self.pk:
            asociaciones = asociaciones.exclude(pk=self.pk)

        if asociaciones.exists():
            raise ValidationError(
                "Ya existe una asociación activa entre este paciente y odontólogo."
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.paciente} - {self.odontologo}"


class TratamientoRetorno(models.Model):
    """Tratamiento que se repite y el plazo habitual de cada odontólogo para volver a citar."""

    odontologo = models.ForeignKey(
        "turnos.Odontologo",
        on_delete=models.CASCADE,
        related_name="tratamientos_retorno",
    )
    nombre = models.CharField(max_length=80)
    meses = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(60)]
    )
    activo = models.BooleanField(default=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["nombre"]
        verbose_name = "Tratamiento para volver a citar"
        verbose_name_plural = "Tratamientos para volver a citar"
        constraints = [
            models.UniqueConstraint(
                "odontologo",
                Lower("nombre"),
                name="uniq_tratamiento_retorno_por_odontologo",
                violation_error_message="Ya tenés un tratamiento con ese nombre.",
            )
        ]

    def __str__(self):
        return self.nombre


class RetornoPaciente(models.Model):
    """Cuándo conviene volver a citar a un paciente por un tratamiento ya hecho."""

    class Estado(models.TextChoices):
        ACTIVO = "activo", "Activo"
        REEMPLAZADO = "reemplazado", "Reemplazado por uno más nuevo"
        DESCARTADO = "descartado", "Descartado"
        SIN_RETORNO = "sin_retorno", "No hace falta que vuelva"
        AUSENTE = "ausente", "No vino"

    # Solo dejan constancia de que el turno ya se resolvió: no llevan tratamiento ni fecha.
    ESTADOS_SIN_FECHA = (Estado.SIN_RETORNO, Estado.AUSENTE)

    paciente = models.ForeignKey(Paciente, on_delete=models.PROTECT, related_name="retornos")
    odontologo = models.ForeignKey(
        "turnos.Odontologo",
        on_delete=models.PROTECT,
        related_name="retornos",
    )
    turno = models.ForeignKey(
        "turnos.Turno",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="retornos",
    )
    tratamiento = models.ForeignKey(
        TratamientoRetorno,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="retornos",
    )
    fecha_tratamiento = models.DateField()
    fecha_retorno = models.DateField(null=True, blank=True)
    mostrar_desde = models.DateField(null=True, blank=True)
    estado = models.CharField(max_length=20, choices=Estado.choices, default=Estado.ACTIVO)
    # Cuenta cuántas veces se abrió WhatsApp: el sistema no puede saber si el mensaje se envió.
    avisos = models.PositiveSmallIntegerField(default=0)
    ultimo_aviso_en = models.DateTimeField(null=True, blank=True)
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="retornos_creados",
    )
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["fecha_retorno", "pk"]
        verbose_name = "Paciente para volver a citar"
        verbose_name_plural = "Pacientes para volver a citar"
        indexes = [
            models.Index(fields=["odontologo", "estado", "mostrar_desde"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["paciente", "odontologo", "tratamiento"],
                condition=Q(estado="activo"),
                name="uniq_retorno_activo",
            ),
            models.UniqueConstraint(
                fields=["turno"],
                condition=Q(estado__in=["sin_retorno", "ausente"]),
                name="uniq_turno_sin_retorno",
            ),
            models.CheckConstraint(
                name="retorno_datos_consistentes",
                condition=(
                    Q(
                        estado__in=["sin_retorno", "ausente"],
                        tratamiento__isnull=True,
                        fecha_retorno__isnull=True,
                        mostrar_desde__isnull=True,
                    )
                    | Q(
                        estado__in=["activo", "reemplazado", "descartado"],
                        tratamiento__isnull=False,
                        fecha_retorno__gt=models.F("fecha_tratamiento"),
                        mostrar_desde__isnull=False,
                    )
                ),
            ),
        ]

    def __str__(self):
        return f"Retorno {self.pk} ({self.get_estado_display()})"
