"""Der Foto-Editor speichert im Format der Datei (30.11.2026).

Bis dahin schrieb apply_transforms immer JPEG: eine .png trug danach
JPEG-Daten, Transparenz war weg, und das Farbprofil (ICC) fiel bei
jedem Format weg — ein Display-P3-Foto wurde danach als sRGB gelesen.
"""
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageCms

from core import photo_edit


def _bild(pfad: Path, fmt: str, modus: str = "RGB", **save):
    farbe = (200, 80, 40, 255) if modus == "RGBA" else (200, 80, 40)
    img = Image.new(modus, (40, 20), farbe)
    if modus == "RGBA":
        # linke Haelfte durchsichtig
        for x in range(20):
            for y in range(20):
                img.putpixel((x, y), (0, 0, 0, 0))
    img.save(pfad, fmt, **save)
    return pfad


def _icc() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _lies(daten: bytes) -> Image.Image:
    img = Image.open(BytesIO(daten))
    img.load()
    return img


def test_jpeg_bleibt_jpeg_und_behaelt_das_farbprofil(tmp_path):
    icc = _icc()
    p = _bild(tmp_path / "a.jpg", "JPEG", icc_profile=icc)
    out = _lies(photo_edit.apply_transforms(p, {"brightness": 10}))
    assert out.format == "JPEG"
    assert out.info.get("icc_profile") == icc


def test_png_bleibt_png_mit_transparenz(tmp_path):
    p = _bild(tmp_path / "a.png", "PNG", "RGBA")
    out = _lies(photo_edit.apply_transforms(p, {"brightness": 30, "contrast": 20}))
    assert out.format == "PNG"
    assert out.mode == "RGBA"
    assert out.getpixel((5, 5))[3] == 0        # durchsichtig bleibt durchsichtig
    assert out.getpixel((30, 5))[3] == 255     # deckend bleibt deckend


def test_webp_bleibt_webp(tmp_path):
    p = _bild(tmp_path / "a.webp", "WEBP")
    out = _lies(photo_edit.apply_transforms(p, {"rotation": 90}))
    assert out.format == "WEBP"
    assert out.size == (20, 40)


def test_heic_bleibt_heic(tmp_path):
    p = _bild(tmp_path / "a.heic", "HEIF")
    out = _lies(photo_edit.apply_transforms(p, {"rotation": 90}))
    assert out.format == "HEIF"
    assert out.size == (20, 40)


def test_palettenbild_mit_tonwerten(tmp_path):
    # ImageEnhance kannte Modus P nicht; vorher brach das mit einem Fehler ab
    p = tmp_path / "a.gif"
    Image.new("RGB", (40, 20), (200, 80, 40)).convert("P").save(p, "GIF")
    out = _lies(photo_edit.apply_transforms(p, {"brightness": 20}))
    assert out.format == "GIF"


def test_rgb_rechnung_unveraendert(tmp_path):
    # Vertrag mit der App (Tonwerte.kt): fuer RGB bleibt die Kette gleich
    from PIL import ImageEnhance
    p = _bild(tmp_path / "a.png", "PNG")
    out = _lies(photo_edit.apply_transforms(p, {"brightness": 20, "contrast": 30, "saturation": -40}))
    ref = Image.open(p).convert("RGB")
    ref = ImageEnhance.Brightness(ref).enhance(1.2)
    ref = ImageEnhance.Contrast(ref).enhance(1.3)
    ref = ImageEnhance.Color(ref).enhance(0.6)
    assert out.convert("RGB").getpixel((30, 10)) == ref.getpixel((30, 10))
