from io import BytesIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image, ImageOps

# El doble de lo que ocupa la imagen más grande del sitio, para pantallas de alta densidad.
LADO_MAXIMO = 800
# Un archivo liviano puede ocupar gigas al abrirse.
MEGAPIXELES_MAXIMOS = 50


def validar_imagen(archivo):
    """Rechaza al subirla una imagen que `achicar_imagen` no podría procesar."""
    if not getattr(archivo, "_committed", False):
        _leer_imagen(archivo)
        archivo.seek(0)


def achicar_imagen(archivo):
    """Versión liviana en WEBP y sin metadatos (una foto de celular puede llevar su ubicación)."""
    imagen, perfil_color = _leer_imagen(archivo)
    imagen.thumbnail((LADO_MAXIMO, LADO_MAXIMO))
    salida = BytesIO()
    ImageOps.exif_transpose(imagen).save(
        salida, "WEBP", quality=85, icc_profile=perfil_color, exif=b""
    )
    nombre = Path(archivo.name).with_suffix(".webp").name
    return SimpleUploadedFile(nombre, salida.getvalue(), content_type="image/webp")


def _leer_imagen(archivo):
    try:
        archivo.seek(0)
        with Image.open(archivo, formats=("JPEG", "PNG", "WEBP")) as original:
            if original.width * original.height > MEGAPIXELES_MAXIMOS * 1_000_000:
                raise Image.DecompressionBombError

            # En los modos I y F (grises de 16 o 32 bits) convertir a RGB arruina la imagen.
            if original.mode[0] in "IF":
                raise ValueError(original.mode)

            es_rgb = original.mode in ("RGB", "RGBA")
            perfil_color = original.info.get("icc_profile") if es_rgb else None
            original.draft("RGB", (LADO_MAXIMO * 2, LADO_MAXIMO * 2))
            return (
                original.convert("RGBA" if original.has_transparency_data else "RGB"),
                perfil_color,
            )
    except Image.DecompressionBombError as error:
        raise ValidationError(
            f"La imagen no puede superar los {MEGAPIXELES_MAXIMOS} megapíxeles. "
            "Probá con una versión más chica."
        ) from error
    except Exception as error:
        # Pillow lanza errores de muchos tipos ante un archivo dañado.
        raise ValidationError(
            "No pudimos leer la imagen. Probá guardarla de nuevo como JPG o PNG."
        ) from error
