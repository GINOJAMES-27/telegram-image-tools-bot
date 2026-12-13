from dataclasses import dataclass
from pathlib import Path
import os
import tempfile
import img2pdf
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError

from config import SUPPORTED_IMAGE_FORMATS


class ProcessingError(Exception):
    """User-facing error raised when an input file cannot be processed."""


@dataclass(frozen=True)
class CompressionResult:
    output_path: Path
    original_bytes: int
    output_bytes: int
    used_original: bool


def _has_transparency(img: Image.Image) -> bool:
    """Return True if the image has an alpha channel or transparent palette index."""
    if img.mode in ("RGBA", "LA", "PA"):
        return True
    if img.mode == "P" and "transparency" in img.info:
        return True
    return False


def _flatten_to_rgb(img: Image.Image) -> Image.Image:
    """Convert an image to RGB, compositing transparency onto a white background."""
    if _has_transparency(img):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _open_oriented_image(path: Path) -> Image.Image:
    """Open an image and apply EXIF orientation if present."""
    try:
        with Image.open(path) as img:
            oriented = ImageOps.exif_transpose(img)
            # Load pixels into memory so the underlying file handle closes cleanly
            oriented.load()
            return oriented
    except (UnidentifiedImageError, OSError) as exc:
        raise ProcessingError("Could not read image. Please upload a valid PNG, JPEG, or WEBP file.") from exc


def convert_image(input_path: Path, output_path: Path, target_format: str) -> Path:
    """Convert an image file to the requested format (png, jpeg, or webp)."""
    fmt = target_format.lower()
    if fmt not in SUPPORTED_IMAGE_FORMATS:
        raise ProcessingError(f"Unsupported output format: {target_format}")

    img = _open_oriented_image(input_path)
    try:
        if fmt == "jpeg":
            img_to_save = _flatten_to_rgb(img)
            img_to_save.save(output_path, format="JPEG", quality=95, optimize=True)
        elif fmt == "png":
            img_to_save = img.convert("RGBA") if _has_transparency(img) else (
                img if img.mode in ("RGB", "L", "RGBA") else img.convert("RGB")
            )
            img_to_save.save(output_path, format="PNG", optimize=True)
        else:  # webp
            img_to_save = img.convert("RGBA") if _has_transparency(img) else (
                img if img.mode in ("RGB", "RGBA") else img.convert("RGB")
            )
            img_to_save.save(output_path, format="WEBP", quality=90, method=6)
    finally:
        img.close()

    return output_path


def compress_image(input_path: Path, output_path: Path, quality: int) -> CompressionResult:
    """Compress an image while preserving format where possible."""
    if not 1 <= quality <= 100:
        raise ProcessingError("Compression quality must be between 1 and 100.")

    original_bytes = input_path.stat().st_size
    ext = input_path.suffix.lower()

    img = _open_oriented_image(input_path)
    try:
        if ext == ".png":
            # PNG ignores JPEG quality; use adaptive palette quantization for stronger compression
            if quality <= 50:
                colors = 128 if quality <= 25 else 256
                quantized = img.convert("RGBA").quantize(colors=colors, method=Image.Quantize.FASTOCTREE)
                quantized.save(output_path, format="PNG", optimize=True, compress_level=9)
            else:
                img_to_save = img.convert("RGBA") if _has_transparency(img) else _flatten_to_rgb(img)
                img_to_save.save(output_path, format="PNG", optimize=True, compress_level=9)
        elif ext == ".webp":
            img_to_save = img.convert("RGBA") if _has_transparency(img) else _flatten_to_rgb(img)
            img_to_save.save(output_path, format="WEBP", quality=quality, method=6)
        else:
            img_to_save = _flatten_to_rgb(img)
            img_to_save.save(output_path, format="JPEG", optimize=True, quality=quality)
    finally:
        img.close()

    output_bytes = output_path.stat().st_size
    if output_bytes >= original_bytes:
        # Avoid returning a larger file than the input
        output_path.write_bytes(input_path.read_bytes())
        return CompressionResult(
            output_path=output_path,
            original_bytes=original_bytes,
            output_bytes=original_bytes,
            used_original=True,
        )

    return CompressionResult(
        output_path=output_path,
        original_bytes=original_bytes,
        output_bytes=output_bytes,
        used_original=False,
    )


def _needs_normalization_for_pdf(img: Image.Image) -> bool:
    """Return True if img2pdf cannot embed the image directly without preprocessing."""
    if _has_transparency(img):
        return True
    if img.mode not in ("RGB", "L", "1", "CMYK"):
        return True
    exif = img.getexif()
    orientation = exif.get(274, 1) if exif else 1
    return orientation != 1


def images_to_pdf(image_paths: list[Path], output_path: Path) -> Path:
    """Combine one or more images into a single PDF file."""
    if not image_paths:
        raise ProcessingError("Please upload at least one image.")

    temp_files: list[Path] = []
    prepared_paths: list[str] = []

    try:
        for idx, path in enumerate(image_paths, start=1):
            try:
                with Image.open(path) as img:
                    if _needs_normalization_for_pdf(img):
                        oriented = ImageOps.exif_transpose(img)
                        flattened = _flatten_to_rgb(oriented)
                        fd, tmp_name = tempfile.mkstemp(suffix=".jpg", dir=output_path.parent)
                        os.close(fd)
                        tmp_path = Path(tmp_name)
                        temp_files.append(tmp_path)
                        flattened.save(tmp_path, format="JPEG", quality=95)
                        prepared_paths.append(str(tmp_path))
                    else:
                        prepared_paths.append(str(path))
            except (UnidentifiedImageError, OSError) as exc:
                raise ProcessingError(f"Image #{idx} could not be read as a valid image.") from exc

        pdf_bytes = img2pdf.convert(prepared_paths)
        output_path.write_bytes(pdf_bytes)
    except ProcessingError:
        raise
    except Exception as exc:
        raise ProcessingError("Failed to generate PDF from the uploaded images.") from exc
    finally:
        for tmp_path in temp_files:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    return output_path


def merge_pdfs(pdf_paths: list[Path], output_path: Path) -> Path:
    """Merge two or more PDFs into a single PDF file."""
    if len(pdf_paths) < 2:
        raise ProcessingError("Please upload at least two PDF files to merge.")

    writer = PdfWriter()
    try:
        for idx, pdf_path in enumerate(pdf_paths, start=1):
            try:
                reader = PdfReader(str(pdf_path))
                if reader.is_encrypted:
                    raise ProcessingError(
                        f"PDF #{idx} is password-protected and cannot be merged."
                    )
                if len(reader.pages) == 0:
                    raise ProcessingError(f"PDF #{idx} contains no pages.")
                writer.append(reader)
            except ProcessingError:
                raise
            except (PdfReadError, OSError, ValueError) as exc:
                raise ProcessingError(f"PDF #{idx} appears to be corrupted or invalid.") from exc

        with open(output_path, "wb") as out_file:
            writer.write(out_file)
    finally:
        writer.close()

    return output_path
