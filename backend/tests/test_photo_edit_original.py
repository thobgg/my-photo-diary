"""Foto-Editor: das bearbeitete Bild ist das neue Original (30.11.2026).

- Bearbeitbar ist nur JPEG (media_types.EDITABLE_EXTS).
- Das Farbprofil (ICC) des Originals bleibt erhalten; vorher fiel es weg,
  und ein Display-P3-Foto wurde danach als sRGB gelesen.
- Genau eine Sicherung (.bak) — der Stand vor dem letzten Speichern.
  Vorher fuenf, erreichbar war davon ohnehin nur .bak.
"""
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageCms, ImageEnhance

from core import media_types, photo_edit


def _jpeg(pfad: Path, farbe=(200, 80, 40), modus="RGB", **save) -> Path:
    Image.new(modus, (40, 20), farbe).save(pfad, "JPEG", **save)
    return pfad


def _lies(daten: bytes) -> Image.Image:
    img = Image.open(BytesIO(daten))
    img.load()
    return img


def test_nur_jpeg_ist_bearbeitbar():
    for name in ("a.jpg", "a.JPEG", "a.jfif"):
        assert media_types.is_editable(name)
    for name in ("a.png", "a.heic", "a.gif", "a.webp", "a.tif"):
        assert not media_types.is_editable(name)


def test_farbprofil_bleibt(tmp_path):
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    p = _jpeg(tmp_path / "a.jpg", icc_profile=icc)
    out = _lies(photo_edit.apply_transforms(p, {"brightness": 10}))
    assert out.format == "JPEG"
    assert out.info.get("icc_profile") == icc


def test_cmyk_jpeg_mit_tonwerten(tmp_path):
    p = _jpeg(tmp_path / "a.jpg", farbe=(0, 50, 80, 0), modus="CMYK")
    out = _lies(photo_edit.apply_transforms(p, {"contrast": 20}))
    assert out.mode == "RGB"


def test_rgb_rechnung_unveraendert(tmp_path):
    # Vertrag mit der App (Tonwerte.kt): Helligkeit → Kontrast → Saettigung
    p = _jpeg(tmp_path / "a.jpg")
    params = {"brightness": 20, "contrast": 30, "saturation": -40}
    out = _lies(photo_edit.apply_transforms(p, params))
    ref = Image.open(p).convert("RGB")
    ref = ImageEnhance.Brightness(ref).enhance(1.2)
    ref = ImageEnhance.Contrast(ref).enhance(1.3)
    ref = ImageEnhance.Color(ref).enhance(0.6)
    buf = BytesIO()
    ref.save(buf, "JPEG", quality=photo_edit.JPEG_QUALITY, optimize=True)
    assert out.getpixel((30, 10)) == _lies(buf.getvalue()).getpixel((30, 10))


def test_genau_eine_sicherung_mit_dem_vorigen_stand(tmp_path):
    album = tmp_path / "Album"
    album.mkdir()
    foto = _jpeg(album / "a.jpg")
    photo_edit.save_edit(tmp_path, "Album", "a.jpg", {"rotation": 90})
    stand_nach_erstem = foto.read_bytes()
    photo_edit.save_edit(tmp_path, "Album", "a.jpg", {"rotation": 90})
    baks = sorted(p.name for p in album.iterdir() if ".bak" in p.name)
    assert baks == ["a.jpg.bak"]
    assert (album / "a.jpg.bak").read_bytes() == stand_nach_erstem


def test_zuruecksetzen_holt_den_stand_vor_dem_letzten_speichern(tmp_path):
    album = tmp_path / "Album"
    album.mkdir()
    foto = _jpeg(album / "a.jpg")
    original = foto.read_bytes()
    photo_edit.save_edit(tmp_path, "Album", "a.jpg", {"rotation": 90})
    photo_edit.reset_to_original(tmp_path, "Album", "a.jpg")
    assert foto.read_bytes() == original
    # Die Sicherung ist verbraucht: nichts mehr zurueckzunehmen
    assert photo_edit.latest_backup(foto) is None


def test_umbenennen_nimmt_auch_alte_sicherungen_mit(tmp_path):
    album = tmp_path / "Album"
    album.mkdir()
    _jpeg(album / "a.jpg")
    (album / "a.jpg.bak").write_bytes(b"x")
    (album / "a.jpg.bak3").write_bytes(b"y")   # aus der Zeit mit fuenf Staenden
    r = photo_edit.rename_photo(tmp_path, "Album", "a.jpg", "b")
    neu = r["renamed"]
    assert (album / f"{neu}.bak").is_file()
    assert (album / f"{neu}.bak3").is_file()
    assert not (album / "a.jpg.bak3").exists()
