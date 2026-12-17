"""The archive -> image binding, end to end on a synthetic two-sitting work.

What has to hold: the assertion states facts a reader can re-check (per-sitting
hashes, timestamps, an intact chain, a fingerprint score) and never states how
the artwork was made. Swapping the image has to show up as a failed match; an
archive predating the fingerprint has to read as "unknown", not as a mismatch.
"""

import hashlib
import json

import pytest
from PIL import Image

from tools.process_recorder import archive, credential, fingerprint


def _artwork(path, seed=0):
    im = Image.new("RGB", (240, 300), (238, 234, 226))
    px = im.load()
    for y in range(300):
        for x in range(240):
            if (x // (11 + seed) + y // 17) % 3 == 0:
                px[x, y] = (40 + (x * 5 + seed * 60) % 200, 70, 170 - (y * 3) % 140)
    im.save(path)
    return path


def _sitting(work_dir, sid, started, *, with_fingerprint=True, seed=0):
    """Freeze one sitting the way agent_api does: frame, fingerprint, then meta."""
    sdir = work_dir / sid
    sdir.mkdir(parents=True, exist_ok=True)
    archive.master_path(sdir).write_bytes(b"fake master mp4 " + sid.encode())
    final = archive.final_frame_path(sdir)
    _artwork(final, seed=seed)
    fp = fingerprint.compute(final) if with_fingerprint else None
    archive.finalize_sitting(
        sdir,
        work_dir=work_dir,
        frame_count=120,
        width=240,
        height=300,
        frame_times_wall=[started + i * 3.0 for i in range(120)],
        frame_times_mono=[float(i * 3) for i in range(120)],
        started_at=started,
        stopped_at=started + 360.0,
        settings={},
        final_frame_index=119,
        final_frame_fingerprint=fp,
    )
    return sdir


@pytest.fixture
def work(tmp_path):
    """Two sittings a day apart, chained, the second holding the final artwork."""
    wdir = tmp_path / "w_20260820_100000"
    wdir.mkdir()
    (wdir / archive.WORK_FILENAME).write_text(
        json.dumps({"work_id": wdir.name, "status": "done", "sittings": ["20260820_100000", "20260821_100000"]}),
        encoding="utf-8",
    )
    _sitting(wdir, "20260820_100000", 1787000000.0, seed=0)
    _sitting(wdir, "20260821_100000", 1787086400.0, seed=0)
    return wdir


def test_assertion_reports_the_evidence_a_reader_can_recheck(work):
    a = credential.build_process_assertion(work, archive.final_frame_path(work / "20260821_100000"))
    d = a["data"]
    assert a["label"] == "org.nephele.process_archive"
    assert d["work_id"] == work.name
    assert d["sittings"] == 2 and d["days_span"] == 2
    assert d["strokes"] > 0 and d["active_minutes"] > 0
    assert d["chain_intact"] is True
    # every listed hash must be independently reproducible from the archive
    for entry in d["chain"]:
        meta_bytes = (work / entry["sitting_id"] / archive.META_FILENAME).read_bytes()
        assert entry["sha256"] == hashlib.sha256(meta_bytes).hexdigest()


def test_assertion_never_claims_how_the_art_was_made(work):
    a = credential.build_process_assertion(work, archive.final_frame_path(work / "20260821_100000"))
    blob = json.dumps(a)
    assert "digitalSourceType" not in blob
    assert "human" not in blob.lower().replace("human- or ai-originated", "")
    assert "not an assertion about whether" in a["data"]["statement"]


def test_matching_image_scores_a_match(work):
    a = credential.build_process_assertion(work, archive.final_frame_path(work / "20260821_100000"))
    m = a["data"]["final_frame_match"]
    assert m["available"] and m["matched"]
    assert m["structure"] == 1.0


def test_a_different_image_fails_the_match(work, tmp_path):
    """The whole point: an archive plus somebody else's picture must not pass."""
    other = _artwork(tmp_path / "other.png", seed=9)
    a = credential.build_process_assertion(work, other)
    m = a["data"]["final_frame_match"]
    assert m["available"] and not m["matched"]
    # the rest of the evidence is still reported — the reader sees both
    assert a["data"]["chain_intact"] is True


def test_fingerprint_is_sealed_before_the_timestamp(work):
    """It lives inside session.json, which is what gets hashed and TSA-stamped.

    Computing it afterwards would make it a self-assertion; being inside the
    stamped bytes is what makes the binding predate the timestamp.
    """
    meta = archive.load_session_meta(work / "20260821_100000")
    assert meta["final_frame_fingerprint"]["algo"] == fingerprint.ALGO
    assert meta["version"] >= 3


def test_archive_without_a_fingerprint_reads_as_unknown(tmp_path):
    """Sittings recorded before META_VERSION 3 must not read as a mismatch."""
    wdir = tmp_path / "w_20260101_000000"
    wdir.mkdir()
    (wdir / archive.WORK_FILENAME).write_text(
        json.dumps({"work_id": wdir.name, "status": "done", "sittings": ["20260101_000000"]}),
        encoding="utf-8",
    )
    sdir = _sitting(wdir, "20260101_000000", 1767225600.0, with_fingerprint=False)
    a = credential.build_process_assertion(wdir, archive.final_frame_path(sdir))
    m = a["data"]["final_frame_match"]
    assert m["available"] is False and m["matched"] is False


def test_empty_archive_yields_no_assertion(tmp_path):
    """Nothing to show → sign without the assertion, never with an empty one."""
    wdir = tmp_path / "w_empty"
    wdir.mkdir()
    assert credential.build_process_assertion(wdir, tmp_path / "x.png") is None


def test_broken_chain_is_reported_not_hidden(work):
    """A tampered sitting must surface as chain_intact=False, still signed."""
    victim = work / "20260821_100000" / archive.META_FILENAME
    meta = json.loads(victim.read_text(encoding="utf-8"))
    meta["prev_sitting_sha256"] = "0" * 64
    victim.write_text(json.dumps(meta), encoding="utf-8")
    a = credential.build_process_assertion(work, archive.final_frame_path(work / "20260821_100000"))
    assert a["data"]["chain_intact"] is False


def test_round_trip_through_a_manifest(work):
    from tools.validator.c2pa_signer import build_manifest

    a = credential.build_process_assertion(work, archive.final_frame_path(work / "20260821_100000"))
    m = build_manifest(author="Aris", extra_assertions=[a], generator_version="0.0.0")
    assert credential.read_process_assertion(m)["work_id"] == work.name
