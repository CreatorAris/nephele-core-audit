"""The binding between a finished artwork and the recording it came from.

Calibration this file locks in (measured against real platform re-encodes,
2026-08-21): the same picture through a different pipeline scores >= 0.968 on
all three signals, while a different picture scores 0.40-0.56 on structure.
The thresholds sit in the gap. If a change narrows that gap, these fail.
"""

import pytest
from PIL import Image, ImageEnhance

from tools.process_recorder import fingerprint as fp


@pytest.fixture
def artwork(tmp_path):
    """A picture with structure, colour and edges — a flat fill fingerprints
    like every other flat fill and would prove nothing."""
    im = Image.new("RGB", (400, 500), (240, 236, 228))
    px = im.load()
    for y in range(500):
        for x in range(400):
            if (x // 23 + y // 31) % 3 == 0:
                px[x, y] = (30 + (x * 7) % 200, 60, 180 - (y * 5) % 150)
            elif y > 400:
                px[x, y] = (200, 40 + (x % 90), 90)
    p = tmp_path / "art.png"
    im.save(p)
    return p


def test_identical_image_scores_perfect(artwork):
    r = fp.compare(fp.compute(artwork), fp.compute(artwork))
    assert r["matched"]
    assert r["structure"] == r["colour"] == r["edge"] == 1.0


def test_survives_the_rescale_and_recompress_a_platform_applies(artwork, tmp_path):
    """final.png comes out of a video encode at screen resolution; the export
    is a different size entirely. The fingerprint has to ride through that."""
    out = tmp_path / "variant.jpg"
    Image.open(artwork).convert("RGB").resize((260, 325), Image.LANCZOS).save(out, quality=45)
    r = fp.compare(fp.compute(artwork), fp.compute(out))
    assert r["matched"], r


def test_survives_a_modest_colour_grade(artwork, tmp_path):
    out = tmp_path / "graded.png"
    ImageEnhance.Brightness(Image.open(artwork)).enhance(1.12).save(out)
    r = fp.compare(fp.compute(artwork), fp.compute(out))
    assert r["matched"], r


def test_different_picture_is_rejected(artwork, tmp_path):
    other = tmp_path / "other.png"
    im = Image.new("RGB", (400, 500), (20, 30, 60))
    px = im.load()
    for y in range(0, 500, 2):
        for x in range(0, 400, 3):
            px[x, y] = (250, 250, 200)
    im.save(other)
    r = fp.compare(fp.compute(artwork), fp.compute(other))
    assert not r["matched"]
    assert r["structure"] < 0.85


def test_mirrored_image_is_rejected_on_structure(artwork, tmp_path):
    """A flip leaves the palette almost untouched — colour alone would wave it
    through, which is exactly why all three signals must pass."""
    out = tmp_path / "flip.png"
    Image.open(artwork).transpose(Image.FLIP_LEFT_RIGHT).save(out)
    r = fp.compare(fp.compute(artwork), fp.compute(out))
    assert not r["matched"]
    assert r["structure"] < 0.85


def test_crop_is_rejected(artwork, tmp_path):
    out = tmp_path / "crop.png"
    Image.open(artwork).crop((0, 0, 400, 300)).save(out)
    assert not fp.compare(fp.compute(artwork), fp.compute(out))["matched"]


def test_missing_fingerprint_is_unknown_not_a_mismatch(artwork):
    """Archives recorded before this feature have no fingerprint. That must read
    as 'cannot tell', never as evidence against the image."""
    r = fp.compare(None, fp.compute(artwork))
    assert r["available"] is False and r["matched"] is False
    assert "structure" not in r  # no score invented out of nothing


def test_unreadable_file_returns_none(tmp_path):
    bad = tmp_path / "broken.png"
    bad.write_bytes(b"not actually a png")
    assert fp.compute(bad) is None


def test_algorithm_mismatch_refuses_to_compare(artwork):
    a = fp.compute(artwork)
    b = dict(a, algo="some-future-algo")
    assert fp.compare(a, b)["available"] is False


def test_fingerprint_is_compact_enough_to_seal_in_meta(artwork):
    """It rides inside session.json, which is hashed and TSA-stamped whole."""
    f = fp.compute(artwork)
    assert len(f["structure"]) == 16
    assert len(f["colour"]) == 8 * 8 * 3 * 2
    assert len(f["edge"]) == 8 * 8 * 2
