"""盲水印 per-user seed 机制（2026-08 修复全体用户共享硬编码 seed）。

关键性质：
- 嵌入用本机私有随机 seed，别人（其他安装）提不出、也伪造不了"你的"水印
- 旧版本（legacy 共享 seed）嵌的存量图仍可提取
- 无水印图不产生假阳性（strict 解码挡随机位）
"""

import json
from pathlib import Path

import pytest
from PIL import Image

from tools.packer import watermark_protection as wp

pytestmark = pytest.mark.filterwarnings("ignore")


@pytest.fixture()
def seed_home(tmp_path, monkeypatch):
    """Isolate the seed file under tmp and reset the module cache."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    wp._user_seeds_cache = None
    yield tmp_path
    wp._user_seeds_cache = None


def _test_image(seed: int = 7) -> Image.Image:
    """Noise image large enough to carry the 256-bit payload."""
    import numpy as np

    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 255, size=(384, 384, 3), dtype="uint8")
    return Image.fromarray(arr, "RGB")


def test_seeds_generated_once_and_persisted(seed_home):
    s1 = wp._get_user_seeds()
    wp._user_seeds_cache = None
    s2 = wp._get_user_seeds()
    assert s1 == s2
    data = json.loads((seed_home / "Nephele" / "watermark_seed.json").read_text(encoding="utf-8"))
    assert (data["keys"][0]["password_img"], data["keys"][0]["password_wm"]) == s1
    # and they are NOT the legacy shared constants
    assert s1 != (wp._LEGACY_PASSWORD_IMG, wp._LEGACY_PASSWORD_WM)


def test_embed_extract_roundtrip_with_user_seeds(seed_home):
    img = _test_image()
    marked = wp.WatermarkEngine().embed(img, "ARIS2026")
    assert wp.extract_watermark(marked) == "ARIS2026"


def test_legacy_marks_still_extract(seed_home):
    """Images watermarked by pre-fix builds (shared seeds) must stay readable."""
    from blind_watermark import WaterMark
    import numpy as np
    import tempfile

    img = _test_image(11)
    with tempfile.TemporaryDirectory() as tmpdir:
        orig = str(Path(tmpdir) / "o.png")
        out = str(Path(tmpdir) / "w.png")
        img.save(orig, format="PNG")
        bwm = WaterMark(password_img=wp._LEGACY_PASSWORD_IMG, password_wm=wp._LEGACY_PASSWORD_WM)
        bwm.read_img(orig)
        bwm.read_wm(np.array(wp._text_to_bits("OLDMARK")), mode="bit")
        bwm.embed(out)
        legacy_marked = Image.open(out).convert("RGB")

    assert wp.extract_watermark(legacy_marked) == "OLDMARK"


def test_other_install_cannot_extract_my_mark(seed_home, tmp_path, monkeypatch):
    """The anti-forgery property: a different install (different seeds) gets
    nothing out of my watermark — and thus can't attribute or forge it."""
    img = _test_image(23)
    marked = wp.WatermarkEngine().embed(img, "MINE")
    assert wp.extract_watermark(marked) == "MINE"

    other_home = tmp_path / "other_machine"
    monkeypatch.setenv("LOCALAPPDATA", str(other_home))
    wp._user_seeds_cache = None
    assert wp.extract_watermark(marked) is None


def test_unwatermarked_image_extracts_none(seed_home):
    assert wp.extract_watermark(_test_image(31)) is None


def test_padding_bit_flip_still_decodes():
    """A bit error in the zero-padding tail (75% of the payload for a short
    ID) must not discard a perfectly-readable mark — recompressed re-uploads
    are the primary extraction scenario."""
    bits = wp._text_to_bits("ARIS2026")
    bits[8 * 12 + 3] = 1  # flip one bit inside the padding region
    assert wp._bits_to_valid_text(bits) == "ARIS2026"


def test_text_bit_flip_rejected():
    """Corruption that breaks UTF-8 inside the text bytes → None (prefer a
    miss over asserting a mangled attribution). Note: not every text-region
    bit flip breaks UTF-8 — flipping the lead byte's high bit reliably does
    (leaves orphan continuation bytes)."""
    bits = wp._text_to_bits("画师阿狸")
    bits[0] = 1 - bits[0]  # 0xE7 lead byte -> 0x67, following 0x94 becomes orphan
    assert wp._bits_to_valid_text(bits) is None


def test_random_noise_bits_rejected():
    import numpy as np

    rng = np.random.default_rng(5)
    for _ in range(50):
        noise = rng.integers(0, 2, size=wp.WATERMARK_BITS).tolist()
        assert wp._bits_to_valid_text(noise) is None


def test_corrupt_seed_file_preserved_and_embedding_blocked(seed_home):
    path = seed_home / "Nephele" / "watermark_seed.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(wp.WatermarkError):
        wp._get_user_seeds()
    assert path.read_text(encoding="utf-8") == "{not json"
