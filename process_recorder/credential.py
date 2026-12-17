"""
Turn a process archive into a C2PA assertion.

WHAT THIS ASSERTS, EXACTLY: that a drawing session was recorded, that each
sitting's metadata was independently timestamped by an RFC3161 authority, that
the sittings form an unbroken hash chain, and that the supplied image is
structurally the picture the recording ends on.

WHAT IT DOES NOT ASSERT: how the artwork was made. A recording of someone
painting over an imported image satisfies every one of the checks above.
Screen capture cannot distinguish that case and we do not claim it can — which
is why nothing here sets digitalSourceType, and why the assertion carries a
plain-language ``statement`` saying so. The reader is handed facts and decides.

The two directions of the binding:

    archive -> image   final_frame_fingerprint is sealed into session.json
                       BEFORE the RFC3161 stamp, so the binding provably
                       predates the timestamp (tools/process_recorder/archive.py)
    image -> archive   this assertion carries each sitting's SHA-256, and the
                       whole assertion is covered by the C2PA claim signature

Swap the image and the fingerprint stops matching. Swap the archive and the
hashes stop matching. Edit the archive and its TSA imprint breaks.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any, Optional

from . import archive, fingerprint

logger = logging.getLogger(__name__)

ASSERTION_LABEL = "org.nephele.process_archive"

# Goes into the manifest verbatim, in English, because the manifest travels
# internationally and is read by validators, not only by our own UI.
STATEMENT = (
    "A drawing session for this image was recorded and each sitting was "
    "independently timestamped (RFC 3161). This records that the work was made "
    "over the sessions described here; it is not an assertion about whether the "
    "artwork is human- or AI-originated, which screen recording cannot establish."
)


def _sitting_entry(sitting_dir: Path) -> Optional[dict[str, Any]]:
    meta_path = sitting_dir / archive.META_FILENAME
    try:
        meta_bytes = meta_path.read_bytes()
    except OSError:
        return None
    entry: dict[str, Any] = {
        "sitting_id": sitting_dir.name,
        "sha256": hashlib.sha256(meta_bytes).hexdigest(),
    }
    att = archive.load_attestation(sitting_dir) or {}
    if att.get("timestamp"):
        entry["timestamp"] = str(att["timestamp"])
    if att.get("issuer"):
        entry["issuer"] = str(att["issuer"])
    return entry


def build_process_assertion(work_dir: str | Path, image_path: str | Path) -> Optional[dict[str, Any]]:
    """Assemble the assertion for ``image_path`` against the archive in ``work_dir``.

    Returns None when the archive has no readable sittings — a caller with
    nothing to show must sign without this assertion rather than with an empty
    one. A poor or absent fingerprint match is NOT an error: it is reported in
    the payload as-is, because "the archive exists but the image does not match
    it" is exactly the kind of fact a verifier needs to see.
    """
    from .stats import compute_work_stats

    work_dir = Path(work_dir)
    sittings = archive.work_sittings(work_dir)
    if not sittings:
        return None

    metas: list[dict] = []
    chain: list[dict[str, Any]] = []
    prev_fp: Optional[str] = None
    chain_intact = True
    for i, sdir in enumerate(sittings):
        meta = archive.load_session_meta(sdir)
        entry = _sitting_entry(sdir)
        if meta is None or entry is None:
            chain_intact = False
            continue
        metas.append(meta)
        prev_ref = meta.get("prev_sitting_sha256")
        if i == 0:
            if prev_ref is not None:  # earlier sittings were pruned away
                chain_intact = False
        elif prev_ref != prev_fp:
            chain_intact = False
        prev_fp = entry["sha256"]
        chain.append(entry)

    if not metas:
        return None

    stats = compute_work_stats(metas)
    last_meta = metas[-1]
    match = fingerprint.compare_to_image(last_meta.get("final_frame_fingerprint"), image_path)

    data: dict[str, Any] = {
        "work_id": work_dir.name,
        "sittings": len(chain),
        "days_span": stats.get("days_span", 1),
        "strokes": stats.get("stroke_count", 0),
        "active_minutes": round(stats.get("active_s", 0) / 60.0, 1),
        "first_date": stats.get("first_date", ""),
        "last_date": stats.get("last_date", ""),
        "chain_intact": chain_intact,
        "chain": chain,
        "final_frame_match": match,
        "statement": STATEMENT,
    }
    return {"label": ASSERTION_LABEL, "data": data}


def read_process_assertion(manifest: dict) -> Optional[dict[str, Any]]:
    """Pull our assertion back out of a parsed C2PA manifest, or None."""
    for a in manifest.get("assertions") or []:
        if a.get("label") == ASSERTION_LABEL:
            return a.get("data") or {}
    return None
