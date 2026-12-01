from uuid import uuid4

import pymupdf
import pytest
import zxingcpp
from PIL import Image
from qms_common.company_profile import CompanyProfile
from reportlab.lib.units import mm

from material_certificates.labels import (
    CERT_SIZE, HEADER_SIZE, HEADER_TEXT, HEAT_SIZE, LABEL_DPI, LABEL_HEIGHT, LABEL_WIDTH,
    MATERIAL_TAG_SIZE, QR_ERROR_CORRECTION, QR_SIZE, SCAN_PREFIX, SUPPLIER_SIZE,
    certificate_id_from_scan, material_tag_fit, material_tag_lines, scan_payload,
    write_label_pdf, write_label_png,
)
from material_certificates import labels
from material_certificates.persistence import Certificate

TAG = "1144 Carbon Steel, 3/4\u201d Sq Bar, Extreme-Strength"


def _record(**changes) -> Certificate:
    values = dict(
        cert_number="328\u20138009", supplier="McMaster-Carr", heat_number="H-12345",
        material="Extreme-Strength Highly Machinable 1144 Carbon Steel, 1\u201d Diameter",
        material_tag=TAG,
    )
    values.update(changes)
    return Certificate(**values)


def _spans(page):
    return [
        span for block in page.get_text("dict")["blocks"]
        for line in block.get("lines", []) for span in line["spans"]
    ]


@pytest.mark.parametrize("suffix", ["", "\r", "\n", "\r\n", "\t"])
def test_scanner_payload_round_trips_uuid_not_supplier_number(suffix):
    record = Certificate(cert_number="Repeated")
    text = scan_payload(record)
    assert text == SCAN_PREFIX + record.entity_id
    assert certificate_id_from_scan(text + suffix) == record.entity_id


@pytest.mark.parametrize("text", [
    "", "266-0158", "https://example.com", SCAN_PREFIX + "invalid",
    SCAN_PREFIX + "1234", SCAN_PREFIX + str(uuid4()) + ":extra",
    SCAN_PREFIX + uuid4().hex,
])
def test_invalid_tags_are_explicit_errors(text):
    with pytest.raises(ValueError):
        certificate_id_from_scan(text)


@pytest.mark.parametrize("tag", ["304 SS", TAG])
def test_fixed_layout_sizes_order_and_full_width_level_h_qr(tmp_path, tag):
    record = _record(material_tag=tag)
    with pymupdf.open(write_label_pdf(record, tmp_path / "label.pdf")) as document:
        assert len(document) == 1
        page = document[0]
        assert page.rect.width == pytest.approx(LABEL_WIDTH, abs=0.001)
        assert page.rect.height == pytest.approx(LABEL_HEIGHT, abs=0.001)
        spans = _spans(page)
        sizes = {span["text"]: (round(span["size"], 1), span["font"]) for span in spans}
        assert sizes[HEADER_TEXT] == (HEADER_SIZE, "Helvetica-Bold")
        assert sizes["Supplier: McMaster-Carr"] == (SUPPLIER_SIZE, "Helvetica")
        assert sizes["Cert: 328\u20138009"] == (CERT_SIZE, "Helvetica")
        assert sizes["Heat / Lot: H-12345"] == (HEAT_SIZE, "Helvetica")
        material = [span for span in spans if span["size"] == MATERIAL_TAG_SIZE]
        assert material[0]["text"].startswith("Mat: ")
        assert " ".join(span["text"] for span in material) == f"Mat: {tag}"
        assert len(material) == (1 if tag == "304 SS" else 2)
        order = [span["text"].split(":")[0] for span in spans]
        assert order.index(HEADER_TEXT) < order.index("Mat") < order.index("Supplier")
        assert order.index("Supplier") < order.index("Cert") < order.index("Heat / Lot")
        text = page.get_text()
        assert record.material not in text and "Material:" not in text
        assert record.entity_id not in text and "Scan in" not in text
        for span in spans:
            bounds = pymupdf.Rect(span["bbox"])
            assert page.rect.contains(bounds)
            assert bounds.x0 >= 2.9 * mm and bounds.x1 <= LABEL_WIDTH - 2.9 * mm
        pixmap = page.get_pixmap(dpi=LABEL_DPI, colorspace=pymupdf.csRGB, alpha=False)
        image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
        decoded = zxingcpp.read_barcodes(image)
        assert len(decoded) == 1
        assert decoded[0].format == zxingcpp.BarcodeFormat.QRCode
        assert decoded[0].text == scan_payload(record)
        assert decoded[0].ec_level == QR_ERROR_CORRECTION == "H"
        assert QR_SIZE == pytest.approx(56 * mm)
        position = decoded[0].position
        symbol_px = position.top_right.x - position.top_left.x
        # Symbol excludes the four-module quiet zone; 41 of 49 modules of the QR area.
        assert symbol_px / LABEL_DPI * 25.4 == pytest.approx(56 * 41 / 49, abs=1.0)
        quiet_zone_px = 4 * symbol_px / 41
        top_px = min(position.top_left.y, position.top_right.y)
        assert (top_px - quiet_zone_px) / LABEL_DPI * 72 >= max(span["bbox"][3] for span in spans)


def test_qr_position_is_identical_for_short_and_two_line_material(tmp_path):
    positions = []
    for tag in ("304 SS", TAG):
        record = _record(material_tag=tag)
        with Image.open(write_label_png(record, tmp_path / f"{len(tag)}.png")) as image:
            position = zxingcpp.read_barcodes(image)[0].position
            positions.append((position.top_left.x, position.top_left.y, position.bottom_right.y))
    assert positions[0] == pytest.approx(positions[1], abs=2)


def test_header_uses_company_colour_only_in_colour_mode(tmp_path):
    record = _record()
    for mode, expected in (("Color", (0xD7, 0x19, 0x20)), ("Monochrome", (0, 0, 0))):
        company = CompanyProfile(report_color="#D71920", packing_label_mode=mode)
        with pymupdf.open(write_label_pdf(record, tmp_path / f"{mode}.pdf", company)) as document:
            for span in _spans(document[0]):
                colour = span["color"]
                rgb = (colour >> 16 & 255, colour >> 8 & 255, colour & 255)
                assert rgb == (expected if span["text"] == HEADER_TEXT else (0, 0, 0))


def test_material_tag_is_limited_to_two_lines_at_twelve_point():
    assert len(material_tag_lines("304 SS")) == 1
    assert len(material_tag_lines(TAG)) == 2
    with pytest.raises(ValueError, match="needs 3 lines"):
        material_tag_lines(TAG + " Machinable Rod Stock")
    assert material_tag_fit(TAG).startswith("Fits: 2 of 2 lines")
    assert "too long" in material_tag_fit(TAG + " Machinable Rod Stock")
    assert material_tag_fit("").startswith("Required")


@pytest.mark.parametrize("tag", ["", "   "])
def test_label_refuses_empty_material_tag_line_even_when_spec_exists(tmp_path, tag):
    target = tmp_path / "label.png"
    target.write_bytes(b"keep existing")
    with pytest.raises(ValueError, match="Enter a Material Tag Line"):
        write_label_png(_record(material_tag=tag), target)
    assert target.read_bytes() == b"keep existing"


@pytest.mark.parametrize("field", ["supplier", "cert_number"])
def test_long_supplier_and_cert_shrink_to_stay_on_one_line(tmp_path, field):
    record = _record(**{field: "Very Long Name Materials Distribution Company"})
    with pymupdf.open(write_label_pdf(record, tmp_path / "label.pdf")) as document:
        spans = _spans(document[0])
        label = "Supplier" if field == "supplier" else "Cert"
        line = [span for span in spans if span["text"].startswith(label + ":")]
        assert len(line) == 1
        assert 6 <= line[0]["size"] < 10
        assert line[0]["bbox"][2] <= LABEL_WIDTH - 2.9 * mm


@pytest.mark.parametrize("field", ["supplier", "cert_number", "heat_number"])
def test_fields_too_long_for_one_line_are_rejected_without_truncation(tmp_path, field):
    with pytest.raises(ValueError, match="too long to fit on one line"):
        write_label_png(_record(**{field: "X" * 200}), tmp_path / "label.png")
    assert not (tmp_path / "label.png").exists()


def test_heat_lot_does_not_shrink_below_six_point(tmp_path):
    with pytest.raises(ValueError, match="Heat / Lot is too long"):
        write_label_pdf(_record(heat_number="H" * 60), tmp_path / "label.pdf")


@pytest.mark.parametrize("value", ["\u03b1 steel", "A\x00B", "A\x80B"])
def test_unprintable_material_tag_reports_error(tmp_path, value):
    target = tmp_path / "label.pdf"
    with pytest.raises(ValueError, match="character"):
        write_label_pdf(_record(material_tag=value), target)
    assert not target.exists()


@pytest.mark.parametrize("field", ["cert_number", "material_tag", "supplier"])
def test_label_prints_supported_unicode_punctuation_without_changing_saved_fields(tmp_path, field):
    value = "328\u20138009 \u201cSteel\u201d \u2014 \u20ac"
    record = _record(**{field: value})
    with pymupdf.open(write_label_pdf(record, tmp_path / "label.pdf")) as document:
        text = document[0].get_text()
        assert "".join(value.split()) in "".join(text.split())
        assert "\ufffd" not in text
    with Image.open(write_label_png(record, tmp_path / "label.png")) as image:
        decoded = zxingcpp.read_barcodes(image)
        assert len(decoded) == 1 and decoded[0].text == scan_payload(record)
    assert getattr(record, field) == value


def test_unsupported_label_character_error_identifies_field_and_codepoint(tmp_path):
    with pytest.raises(ValueError, match=r"Cert.*U\+03B1"):
        write_label_png(_record(cert_number="123\u03b1"), tmp_path / "label.png")
    with pytest.raises(ValueError, match=r"Heat / Lot.*U\+03B1"):
        write_label_png(_record(heat_number="\u03b1"), tmp_path / "label.png")
    assert not (tmp_path / "label.png").exists()


def test_multiline_material_tag_is_normalised_to_spaces(tmp_path):
    record = _record(material_tag="1144 Carbon Steel,\n3/4\u201d Sq Bar")
    with pymupdf.open(write_label_pdf(record, tmp_path / "label.pdf")) as document:
        assert "Mat: 1144 Carbon Steel, 3/4\u201d Sq Bar" in document[0].get_text().replace("\n", " ")
    assert "\n" in record.material_tag


def test_empty_supplier_cert_and_heat_remain_visible(tmp_path):
    record = _record(supplier="", cert_number="", heat_number="")
    with pymupdf.open(write_label_pdf(record, tmp_path / "label.pdf")) as document:
        text = document[0].get_text()
        for label in ("Supplier", "Cert", "Heat / Lot"):
            assert f"{label}: Not recorded" in text


def test_png_is_300_dpi_62_by_88_mm_and_matches_pdf(tmp_path):
    record = _record()
    with Image.open(write_label_png(record, tmp_path / "label.png")) as image:
        assert image.format == "PNG" and image.mode == "RGB"
        assert image.size == (733, 1040)
        assert image.info["dpi"] == pytest.approx((LABEL_DPI, LABEL_DPI), abs=0.01)
        decoded = zxingcpp.read_barcodes(image)
        assert len(decoded) == 1 and certificate_id_from_scan(decoded[0].text) == record.entity_id
        with pymupdf.open(write_label_pdf(record, tmp_path / "reference.pdf")) as document:
            assert image.tobytes() == document[0].get_pixmap(dpi=LABEL_DPI, alpha=False).samples


def test_managed_and_download_labels_reuse_identical_images_and_preserve_previous_versions(tmp_path, monkeypatch):
    record = _record(cert_number="123", material_tag="304", heat_number="Heat 77")
    certificate = tmp_path / "certificates" / "supplier cert.pdf"
    certificate.parent.mkdir()
    certificate.write_bytes(b"immutable certificate")
    monkeypatch.setattr(labels.CertificateStore, "pdf", lambda selected: certificate)
    monkeypatch.setattr(labels, "downloads_folder", lambda: tmp_path / "redirected-downloads")
    first = labels.save_material_label(record)
    assert first.parent == certificate.parent / "Labels"
    assert record.entity_id in first.name
    original = first.read_bytes()
    download = labels.copy_label_to_downloads(first)
    assert download.parent == tmp_path / "redirected-downloads" / "Open ERP - Material Labels"
    assert download.read_bytes() == original
    assert labels.save_material_label(record) == first
    assert labels.copy_label_to_downloads(first) == download
    record.material_tag = "Corrected material"
    second = labels.save_material_label(record)
    assert second != first
    assert first.read_bytes() == original
    assert second.read_bytes() != original
    second_download = labels.copy_label_to_downloads(second)
    assert second_download != download
    assert download.read_bytes() == original
    assert second_download.read_bytes() == second.read_bytes()
    other = _record(cert_number="123", material_tag="304", heat_number="Heat 77")
    assert labels.save_material_label(other) not in (first, second)
    assert certificate.read_bytes() == b"immutable certificate"
    assert not list(certificate.parent.glob("Labels/*.pdf"))
    assert not list(first.parent.glob(".open-erp-copy-*"))


def test_managed_label_never_replaces_existing_unrelated_file(tmp_path, monkeypatch):
    record = _record(cert_number="123")
    certificate = tmp_path / "cert.pdf"
    certificate.write_bytes(b"immutable certificate")
    folder = tmp_path / "Labels"
    folder.mkdir()
    existing = folder / f"Material Tag {record.entity_id}.png"
    existing.write_bytes(b"do not replace")
    monkeypatch.setattr(labels.CertificateStore, "pdf", lambda selected: certificate)
    output = labels.save_material_label(record)
    assert output != existing
    assert existing.read_bytes() == b"do not replace"
    assert certificate.read_bytes() == b"immutable certificate"
