from pathlib import Path
import random

from PIL import Image
from pypdf import PdfReader, PdfWriter
import pytest

from services import (
    ProcessingError,
    compress_image,
    convert_image,
    images_to_pdf,
    merge_pdfs,
)


def _create_image(path: Path, mode: str = "RGB", size=(120, 80), color=(20, 120, 220)):
    img = Image.new(mode, size, color)
    img.save(path)
    img.close()


def _create_noisy_jpeg(path: Path, size=(300, 300)):
    rng = random.Random(42)
    img = Image.new("RGB", size)
    pixels = [
        (rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255))
        for _ in range(size[0] * size[1])
    ]
    img.putdata(pixels)
    img.save(path, format="JPEG", quality=98)
    img.close()


def _create_pdf(path: Path, num_pages: int = 1, password: str | None = None):
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=200, height=200)
    if password:
        writer.encrypt(password)
    with open(path, "wb") as f:
        writer.write(f)
    writer.close()


def test_convert_rgba_png_to_jpeg_flattens_transparency(tmp_path: Path):
    src = tmp_path / "alpha.png"
    dst = tmp_path / "out.jpg"
    _create_image(src, mode="RGBA", color=(255, 0, 0, 0))

    convert_image(src, dst, "jpeg")

    assert dst.exists()
    with Image.open(dst) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        # Transparent pixel composited onto white background
        assert out.getpixel((0, 0)) == (255, 255, 255)


def test_convert_rgba_png_to_webp_preserves_alpha(tmp_path: Path):
    src = tmp_path / "alpha.png"
    dst = tmp_path / "out.webp"
    _create_image(src, mode="RGBA", color=(10, 20, 30, 128))

    convert_image(src, dst, "webp")

    with Image.open(dst) as out:
        assert out.format == "WEBP"
        assert "A" in out.mode


def test_convert_respects_exif_orientation(tmp_path: Path):
    src = tmp_path / "rotated.jpg"
    dst = tmp_path / "out.png"
    img = Image.new("RGB", (40, 80), (10, 20, 30))
    exif = img.getexif()
    exif[274] = 6  # Rotate 90 CW -> expected display size becomes 80x40
    img.save(src, format="JPEG", exif=exif)
    img.close()

    convert_image(src, dst, "png")

    with Image.open(dst) as out:
        assert out.size == (80, 40)


def test_convert_invalid_format_raises(tmp_path: Path):
    src = tmp_path / "img.png"
    _create_image(src)
    with pytest.raises(ProcessingError):
        convert_image(src, tmp_path / "out.bmp", "bmp")


def test_convert_corrupt_image_raises(tmp_path: Path):
    src = tmp_path / "broken.jpg"
    src.write_bytes(b"not an image")
    with pytest.raises(ProcessingError):
        convert_image(src, tmp_path / "out.png", "png")


def test_compress_jpeg_reduces_size(tmp_path: Path):
    src = tmp_path / "noisy.jpg"
    dst = tmp_path / "compressed.jpg"
    _create_noisy_jpeg(src)

    result = compress_image(src, dst, quality=25)

    assert not result.used_original
    assert result.output_bytes < result.original_bytes
    assert dst.stat().st_size == result.output_bytes


def test_compress_png_handles_rgba_quantization(tmp_path: Path):
    src = tmp_path / "sample.png"
    dst = tmp_path / "sample_out.png"
    _create_image(src, mode="RGBA", size=(200, 200), color=(0, 128, 255, 180))

    result = compress_image(src, dst, quality=25)

    assert result.output_path.exists()
    with Image.open(result.output_path) as out:
        assert out.format == "PNG"


def test_compress_invalid_quality_raises(tmp_path: Path):
    src = tmp_path / "sample.jpg"
    _create_image(src)
    with pytest.raises(ProcessingError):
        compress_image(src, tmp_path / "out.jpg", quality=0)


def test_images_to_pdf_handles_rgb_and_rgba(tmp_path: Path):
    img1 = tmp_path / "one.jpg"
    img2 = tmp_path / "two.png"
    out_pdf = tmp_path / "combined.pdf"
    _create_image(img1, mode="RGB")
    _create_image(img2, mode="RGBA", color=(0, 255, 0, 100))

    images_to_pdf([img1, img2], out_pdf)

    reader = PdfReader(str(out_pdf))
    assert len(reader.pages) == 2


def test_images_to_pdf_requires_at_least_one_image(tmp_path: Path):
    with pytest.raises(ProcessingError):
        images_to_pdf([], tmp_path / "empty.pdf")


def test_merge_pdfs_combines_pages(tmp_path: Path):
    pdf1 = tmp_path / "a.pdf"
    pdf2 = tmp_path / "b.pdf"
    merged = tmp_path / "merged.pdf"
    _create_pdf(pdf1, num_pages=2)
    _create_pdf(pdf2, num_pages=3)

    merge_pdfs([pdf1, pdf2], merged)

    reader = PdfReader(str(merged))
    assert len(reader.pages) == 5


def test_merge_pdfs_rejects_encrypted_pdf(tmp_path: Path):
    pdf1 = tmp_path / "a.pdf"
    pdf2 = tmp_path / "locked.pdf"
    _create_pdf(pdf1, num_pages=1)
    _create_pdf(pdf2, num_pages=1, password="secret")

    with pytest.raises(ProcessingError, match="password-protected"):
        merge_pdfs([pdf1, pdf2], tmp_path / "merged.pdf")


def test_merge_pdfs_rejects_corrupt_pdf(tmp_path: Path):
    pdf1 = tmp_path / "a.pdf"
    pdf2 = tmp_path / "bad.pdf"
    _create_pdf(pdf1, num_pages=1)
    pdf2.write_bytes(b"%PDF-broken")

    with pytest.raises(ProcessingError, match="corrupted or invalid"):
        merge_pdfs([pdf1, pdf2], tmp_path / "merged.pdf")


def test_merge_pdfs_requires_two_files(tmp_path: Path):
    pdf1 = tmp_path / "a.pdf"
    _create_pdf(pdf1, num_pages=1)
    with pytest.raises(ProcessingError):
        merge_pdfs([pdf1], tmp_path / "merged.pdf")
