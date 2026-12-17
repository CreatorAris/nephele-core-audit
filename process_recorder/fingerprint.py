"""
Perceptual fingerprint binding a finished artwork to the recording it came from.

WHY NOT A HASH: final.png is a frame lifted out of the screen recording — the
canvas as it appeared on a monitor, through a yuv444/crf16 encode, at whatever
zoom the artist was working at. The file they export from CSP is a different
set of pixels at a different size. A byte hash can never match; the question is
only whether the two images are structurally the same picture.

THREE SIGNALS, REPORTED SEPARATELY. A single pHash is not hard to collide, and
each of these breaks under different edits, so they are never averaged into one
number — the verifier sees all three and judges:

  structure  64-bit DCT hash of the 32x32 luma. Survives rescaling and
             recolouring; collapses if the composition differs.
  colour     8x8 grid of block mean RGB. Survives rescaling and resampling;
             moves under a colour grade (which is legitimate, hence separate).
  edge       8x8 grid of gradient energy. Survives recolouring; tracks where
             the detail sits rather than what colour it is.

WHAT A MATCH MEANS: that this file is the picture the recording ends on. It says
nothing about how the picture was made — a recording of someone painting over an
imported image scores exactly as well. See build_process_assertion().
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

ALGO = "nephele-pf1"

_DCT_SIDE = 32  # luma is reduced to this before the DCT
_DCT_KEEP = 8  # top-left block of DCT coefficients kept (minus DC)
_GRID = 8  # colour / edge grids are _GRID x _GRID


def _load_gray_and_rgb(path: str | Path):
    from PIL import Image

    with Image.open(path) as im:
        rgb = im.convert("RGB")
        rgb.load()
    return rgb


def _dct2(block):
    """2-D DCT-II via numpy only (scipy is not a dependency)."""
    import numpy as np

    n = block.shape[0]
    k = np.arange(n)
    basis = np.cos(np.pi * (2 * k[:, None] + 1) * k[None, :] / (2 * n))
    basis[:, 0] *= 1 / np.sqrt(2)
    return basis.T @ block @ basis


def _structure_hash(rgb) -> str:
    import numpy as np
    from PIL import Image

    small = rgb.convert("L").resize((_DCT_SIDE, _DCT_SIDE), Image.LANCZOS)
    coeffs = _dct2(np.asarray(small, dtype=np.float64))[:_DCT_KEEP, :_DCT_KEEP]
    flat = coeffs.flatten()[1:]  # drop DC: it only carries overall brightness
    bits = flat > np.median(flat)
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
    return f"{value:016x}"


def _colour_grid(rgb) -> str:
    from PIL import Image

    small = rgb.resize((_GRID, _GRID), Image.LANCZOS)  # area-average per cell
    return bytes(small.tobytes()).hex()


def _edge_grid(rgb) -> str:
    import numpy as np
    from PIL import Image

    side = _GRID * 8
    lum = np.asarray(rgb.convert("L").resize((side, side), Image.LANCZOS), dtype=np.float64)
    gy, gx = np.gradient(lum)
    energy = np.hypot(gx, gy)
    cells = energy.reshape(_GRID, 8, _GRID, 8).mean(axis=(1, 3))
    peak = cells.max()
    scaled = (cells / peak * 255.0) if peak > 0 else cells
    return bytes(scaled.round().astype(np.uint8).flatten().tolist()).hex()


def compute(path: str | Path) -> Optional[dict[str, Any]]:
    """Fingerprint one image. None when it cannot be read — callers treat a
    missing fingerprint as "unknown", never as a mismatch."""
    try:
        rgb = _load_gray_and_rgb(path)
        w, h = rgb.size
        return {
            "algo": ALGO,
            "structure": _structure_hash(rgb),
            "colour": _colour_grid(rgb),
            "edge": _edge_grid(rgb),
            "width": w,
            "height": h,
        }
    except Exception as e:
        logger.warning("fingerprint of %s failed: %s", path, e)
        return None


def _structure_score(a: str, b: str) -> float:
    bits = bin(int(a, 16) ^ int(b, 16)).count("1")
    return round(1.0 - bits / 63.0, 4)  # 63 bits: the DC coefficient was dropped


def _grid_score(a: str, b: str) -> float:
    import numpy as np

    va = np.frombuffer(bytes.fromhex(a), dtype=np.uint8).astype(np.float64)
    vb = np.frombuffer(bytes.fromhex(b), dtype=np.uint8).astype(np.float64)
    if va.size != vb.size or va.size == 0:
        return 0.0
    # Mean absolute difference over the byte range — linear and readable, unlike
    # cosine similarity which reads high for any two mostly-mid-grey images.
    return round(1.0 - float(np.abs(va - vb).mean()) / 255.0, 4)


def compare(a: Optional[dict], b: Optional[dict]) -> dict[str, Any]:
    """Score two fingerprints. Returns per-signal scores in 0..1 plus ``matched``.

    ``matched`` requires ALL three thresholds — a picture that keeps the
    composition but not the palette (or vice versa) is reported honestly as a
    partial match rather than waved through.
    """
    if not a or not b:
        return {"algo": ALGO, "available": False, "matched": False}
    if a.get("algo") != b.get("algo"):
        return {"algo": a.get("algo") or "", "available": False, "matched": False}
    structure = _structure_score(a["structure"], b["structure"])
    colour = _grid_score(a["colour"], b["colour"])
    edge = _grid_score(a["edge"], b["edge"])
    return {
        "algo": ALGO,
        "available": True,
        "structure": structure,
        "colour": colour,
        "edge": edge,
        "matched": structure >= 0.85 and colour >= 0.85 and edge >= 0.80,
    }


def compare_to_image(reference: Optional[dict], image_path: str | Path) -> dict[str, Any]:
    """compare() against a freshly computed fingerprint of ``image_path``."""
    return compare(reference, compute(image_path))
