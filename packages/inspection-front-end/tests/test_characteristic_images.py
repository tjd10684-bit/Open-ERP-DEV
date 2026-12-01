import os
from pathlib import Path
import struct

import fitz
import pytest

from inspection_front_end.modules import characteristic_images as images
from inspection_front_end.modules.excel_storage import Characteristic, InspectionPlan
from qms_common import document_store as ds


def make_image(path, *, color=(0, 0, 1), width=120, height=60):
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as document:
        page = document.new_page(width=width, height=height)
        page.draw_rect(page.rect, color=color, fill=color)
        page.get_pixmap().save(path)
    return path


def test_seed_preserves_edits_deletions_and_unrelated_files_but_adds_new_starters(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    first = make_image(bundled / "Caliper" / "Outside.png")
    make_image(bundled / "Caliper" / "Depth.png")
    monkeypatch.setattr(images, "BUNDLED_IMAGES", bundled)
    root = tmp_path / "documents"
    library = images.seed_stock_images(root)
    replacement = make_image(library / "Caliper" / "Outside.png", color=(1, 0, 0)).read_bytes()
    (library / "Caliper" / "Depth.png").unlink()
    custom = make_image(library / "shop photo.png")
    added = make_image(bundled / "Height Gauge" / "Height.png")

    assert images.seed_stock_images(root) == library
    assert (library / "Caliper" / "Outside.png").read_bytes() == replacement != first.read_bytes()
    assert not (library / "Caliper" / "Depth.png").exists()
    assert (library / "Height Gauge" / added.name).read_bytes() == added.read_bytes()
    assert custom in images.image_files(library)
    assert library / images.SEED_MARKER not in ds.list_documents(library)


def test_stock_fallback_only_for_an_unconfigured_root(tmp_path, monkeypatch):
    def unconfigured():
        raise ds.DocumentRootNotConfigured("No document folder selected.")

    monkeypatch.setattr(images, "current_document_root", unconfigured)
    assert images.stock_image_folder() == images.BUNDLED_IMAGES

    def unavailable():
        raise ds.DocumentRootUnavailable("Locate the shared document folder.")

    monkeypatch.setattr(images, "current_document_root", unavailable)
    with pytest.raises(ds.DocumentRootUnavailable, match="Locate"):
        images.stock_image_folder()


def test_suggestions_match_method_and_feature_without_crossing_categories(tmp_path):
    for folder, names in (
        ("Caliper", ("Outside Measurement (OD-Length)", "Inside Measurement (ID)", "Depth Measurement", "Step Measurement")),
        ("Pin Gauge - Gauge Pin Set", ("Hole Size",)),
        ("Height Gauge", ("Height",)),
    ):
        for name in names:
            make_image(tmp_path / folder / f"{name}.png")
    assert images.suggested_images(tmp_path, "caliper", "Through bores")[0].name == "Inside Measurement (ID).png"
    assert images.suggested_images(tmp_path, "Caliper", "Slot depth")[0].name == "Depth Measurement.png"
    assert images.suggested_images(tmp_path, "Caliper", "Overall length")[0].name.startswith("Outside")
    assert images.suggested_images(tmp_path, "Pin Gauge / Gauge Pin Set", "Holes")[0].name == "Hole Size.png"
    assert images.suggested_images(tmp_path, "OD Micrometer", "Diameter") == []


def test_upload_copies_valid_images_without_overwrite_and_rejects_bad_files(tmp_path):
    source = make_image(tmp_path / "Downloads" / "setup.png")
    folder = tmp_path / "REV A" / "INSPECTION PLAN"
    first = images.upload_image(source, folder)
    original = first.read_bytes()
    assert first != source and source.read_bytes() == original
    assert images.upload_image(source, folder) == first
    make_image(source, color=(1, 0, 0))
    second = images.upload_image(source, folder)
    assert second != first and second.read_bytes() == source.read_bytes()
    assert first.read_bytes() == original
    bad = tmp_path / "broken.png"
    bad.write_bytes(b"not an image")
    with pytest.raises(images.ImageError, match="Could not display"):
        images.upload_image(bad, folder)
    assert not (folder / bad.name).exists()
    with pytest.raises(images.ImageError, match="not found"):
        images.upload_image(tmp_path / "missing.png", folder)


def test_plan_filing_keeps_shared_and_custom_images_and_preserves_missing_links(tmp_path, monkeypatch):
    root = tmp_path / "documents"
    monkeypatch.setattr(images, "current_document_root", lambda: root)
    revision = root / "REV A"
    folder = images.custom_image_folder(revision)
    assert images.custom_image_folder(folder) == folder
    stock = make_image(root / images.STOCK_IMAGE_FOLDER / "Caliper" / "OD.png")
    custom = make_image(folder / "setup.png")
    outside = make_image(tmp_path / "Downloads" / "new.png")
    missing = folder / "offline.png"
    plan = InspectionPlan(characteristics=[
        Characteristic(number, image=str(path) if path else "")
        for number, path in enumerate((stock, custom, outside, missing, None), 1)
    ])
    filed = images.prepare_plan_images(plan, revision)
    assert [item.image for item in filed.characteristics] == [
        str(stock), str(custom), str(folder / outside.name), str(missing), "",
    ]
    assert (folder / outside.name).read_bytes() == outside.read_bytes()
    assert plan.characteristics[2].image == str(outside)
    assert images.image_label(str(missing)).startswith("Missing:")


def test_standalone_plan_files_bundled_images_instead_of_linking_to_the_install(tmp_path, monkeypatch):
    def unconfigured():
        raise ds.DocumentRootNotConfigured("No root.")

    monkeypatch.setattr(images, "current_document_root", unconfigured)
    source = make_image(tmp_path / "installed" / "height.png")
    folder = tmp_path / "standalone"
    filed = images.prepare_plan_images(
        InspectionPlan(characteristics=[Characteristic(1, image=str(source))]), folder,
    )
    assert Path(filed.characteristics[0].image) == folder / "INSPECTION PLAN" / source.name


def test_render_fits_without_stretching_and_refreshes_when_file_changes(tmp_path):
    source = make_image(tmp_path / "image.png")
    first = images.render_image(source, 90, 90)
    pixmap = fitz.Pixmap(first)
    assert (pixmap.width, pixmap.height) == (90, 45)
    assert images.render_image(source, 90, 90) == first
    stamp = source.stat().st_mtime_ns
    make_image(source, color=(1, 0, 0))
    os.utime(source, ns=(stamp + 1_000_000, stamp + 1_000_000))
    assert images.render_image(source, 90, 90) != first


def test_render_honors_phone_photo_exif_orientation(tmp_path):
    source = make_image(tmp_path / "portrait.jpg", width=400, height=200)
    jpeg = source.read_bytes()
    exif = (b"Exif\x00\x00II" + struct.pack("<HIH", 42, 8, 1)
            + struct.pack("<HHIH", 0x0112, 3, 1, 6) + b"\x00\x00" + struct.pack("<I", 0))
    source.write_bytes(jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif + jpeg[2:])
    pixmap = fitz.Pixmap(images.render_image(source, 240, 240))
    assert (pixmap.width, pixmap.height) == (120, 240)


@pytest.mark.parametrize("source", images.image_files(images.BUNDLED_IMAGES), ids=lambda path: path.name)
def test_bundled_images_can_be_rendered(source):
    pixmap = fitz.Pixmap(images.render_image(source, 360, 240))
    assert 0 < pixmap.width <= 360 and 0 < pixmap.height <= 240
