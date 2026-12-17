"""Authenticated marks, recoverable keys, and failure propagation using real CJK paths."""

import json

import numpy as np
import pytest
from PIL import Image

from tools.packer import watermark_keys as keys
from tools.packer import watermark_protection as wm
from tools.packer.agent_api import generate_preview, pack_image
from tools.packer.logic import DeliveryPacker, PackerError


@pytest.fixture(autouse=True)
def isolated_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "画师甲"))
    wm._user_seeds_cache = None


def image(seed=17):
    return Image.fromarray(np.random.default_rng(seed).integers(0, 255, (384, 384, 3), dtype=np.uint8))


def test_authenticated_cjk_export_and_record(tmp_path):
    source = tmp_path / "原作品.png"
    image().save(source)
    _, outputs = DeliveryPacker(protection_level="invisible", copyright_info="画师甲·版权").process_image(
        source, output_dir=tmp_path / "发布图"
    )
    with Image.open(outputs["output"]) as saved:
        assert "nephele_watermark" not in saved.info
        result = wm.inspect_watermark(saved)
    assert result["status"] == "verified"
    assert result["text"] == "画师甲·版权"
    digest = wm.file_sha256(outputs["output"])
    assert wm.get_watermark_record(digest) == {
        "mark_id": result["mark_id"],
        "label": result["text"],
        "original_sha256": wm.file_sha256(source),
        "output_sha256": digest,
    }


def test_invisible_export_preserves_embedded_icc_profile(tmp_path):
    from PIL import ImageCms

    source = tmp_path / "带色彩配置原稿.png"
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    original = image()
    original.save(source, icc_profile=profile)
    _, outputs = DeliveryPacker(protection_level="invisible", copyright_info="画师(主号)").process_image(
        source, output_dir=tmp_path / "发布图"
    )
    with Image.open(outputs["output"]) as saved:
        assert saved.info["icc_profile"] == profile
        assert wm.inspect_watermark(saved)["status"] == "verified"


@pytest.mark.parametrize("invisible", [False, True])
def test_rgb_export_does_not_reuse_a_cmyk_profile(tmp_path, invisible):
    from PIL import ImageCms

    original = image()
    profile = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    profile[16:20] = b"CMYK"
    original.info["icc_profile"] = bytes(profile)
    marked = wm.protect_image(original, "invisible", "画师") if invisible else original
    destination = tmp_path / "转换后作品.png"
    wm.save_with_watermark(marked, str(destination))
    with Image.open(destination) as saved:
        assert saved.mode == "RGB"
        assert not saved.info.get("icc_profile")
        if invisible:
            assert wm.inspect_watermark(saved)["status"] == "verified"


def test_payload_tamper_wrong_key_and_random_id():
    key = keys.load_store(create=True)["keys"][0]
    payload = wm._make_payload("ARIS2026", key)
    assert len(payload) == 64
    assert payload != wm._make_payload("ARIS2026", key)
    for position in (3, 15, 16, 47, 48, 63):
        altered = bytearray(payload)
        altered[position] ^= 1
        assert wm._read_payload(bytes(altered), key) is None
    other = {**key, "auth_key": "12" * 32}
    assert wm._read_payload(payload, other) is None


@pytest.mark.parametrize("label", ["画" * 11, "A" * 33, "", "hello\x00world"])
def test_invalid_label_rejected_before_key_creation(label):
    with pytest.raises(wm.WatermarkError):
        wm.protect_image(image(), "invisible", label)
    assert not keys.seed_file().exists()


def test_legacy_migration_preserves_seeds_and_readability(tmp_path):
    from blind_watermark import WaterMark

    path = keys.seed_file()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"password_img": 77, "password_wm": 91}), encoding="utf-8")
    legacy = WaterMark(password_img=77, password_wm=91)
    legacy.read_img(img=wm._bgr(image()))
    legacy.read_wm(np.asarray(wm._text_to_bits("OLD2026")), mode="bit")
    pixels = np.rint(legacy.embed()).clip(0, 255).astype(np.uint8)
    marked = Image.fromarray(pixels[:, :, ::-1].copy())
    before = path.read_bytes()
    assert wm.inspect_watermark(marked)["status"] == "legacy"
    assert path.read_bytes() == before  # Inspection never creates/rotates secrets.
    assert wm._get_user_seeds() == (77, 91)
    migrated = json.loads(path.read_text(encoding="utf-8"))
    assert (migrated["password_img"], migrated["password_wm"]) == (77, 91)
    assert wm.inspect_watermark(marked)["text"] == "OLD2026"


def test_small_image_fails_through_agent_without_output(tmp_path):
    source = tmp_path / "小图.png"
    Image.new("RGB", (64, 64)).save(source)
    output = tmp_path / "导出"
    result = pack_image(str(source), output_dir=str(output), protection_level="invisible")
    assert result["success"] is False
    assert not list(output.glob("*.png"))


def test_preview_export_honors_invisible_protection(tmp_path):
    source = tmp_path / "原稿.png"
    destination = tmp_path / "预览.png"
    image().save(source)
    result = generate_preview(str(source), str(destination), protection_level="invisible", copyright_info="作者")
    assert result["success"] is True
    with Image.open(destination) as saved:
        assert wm.inspect_watermark(saved)["status"] == "verified"
    assert wm.get_watermark_record(wm.file_sha256(destination))["original_sha256"] == wm.file_sha256(source)


def test_preview_checks_source_after_pixel_decode(tmp_path, monkeypatch):
    source = tmp_path / "原稿.png"
    destination = tmp_path / "预览.png"
    image().save(source)
    opened = Image.open(source)
    decode = opened.load

    def load_and_change_source(*args, **kwargs):
        pixels = decode(*args, **kwargs)
        source.write_bytes(b"source changed during decode")
        return pixels

    monkeypatch.setattr(opened, "load", load_and_change_source)
    monkeypatch.setattr(DeliveryPacker, "load_image", lambda *args: opened)
    result = generate_preview(str(source), str(destination), protection_level="invisible")
    assert result["success"] is False
    assert "发生变化" in result["message"]
    assert not destination.exists()


def test_rgba_alpha_survives_embedding_and_save(tmp_path):
    original = image().convert("RGBA")
    alpha = Image.fromarray(np.tile(np.arange(384, dtype=np.uint16) % 256, (384, 1)).astype(np.uint8))
    original.putalpha(alpha)
    marked = wm.protect_image(original, "invisible", "透明图")
    destination = tmp_path / "透明图.png"
    wm.save_with_watermark(marked, str(destination))
    with Image.open(destination) as saved:
        assert saved.getchannel("A").tobytes() == alpha.tobytes()
        assert wm.inspect_watermark(saved)["status"] == "verified"


def test_persist_failure_blocks_before_embedding(monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError("cannot save")

    monkeypatch.setattr(keys, "atomic_write", denied)
    with pytest.raises(wm.WatermarkError):
        wm.protect_image(image(), "invisible", "ARIS2026")
    assert not keys.seed_file().exists()


def test_embed_readback_failure_does_not_return_original(monkeypatch):
    monkeypatch.setattr(wm, "_extract_bits", lambda *args: [0] * 512)
    with pytest.raises(wm.WatermarkError, match="回读"):
        wm.protect_image(image(), "invisible", "ARIS2026")


def test_final_png_readback_failure_preserves_existing_file(tmp_path, monkeypatch):
    marked = wm.protect_image(image(), "invisible", "ARIS2026")
    destination = tmp_path / "已有作品.png"
    destination.write_bytes(b"original output")
    monkeypatch.setattr(wm, "_extract_bits", lambda *args: [0] * 512)
    with pytest.raises(wm.WatermarkError):
        wm.save_with_watermark(marked, str(destination))
    assert destination.read_bytes() == b"original output"
    assert not list(tmp_path.glob(".watermark-*"))


def test_save_error_propagates_through_packer(tmp_path):
    source = tmp_path / "原作品.png"
    image().save(source)
    destination = tmp_path / "原作品_pack.png"
    destination.mkdir()
    with pytest.raises(PackerError):
        DeliveryPacker().process_image(source, output_dir=tmp_path)
    assert destination.is_dir()
    assert not list(tmp_path.glob(".watermark-*"))


def test_backup_restore_preserves_both_installations_and_records(tmp_path, monkeypatch):
    marked_a = wm.protect_image(image(), "invisible", "画师甲")
    out_a = tmp_path / "甲.png"
    wm.save_with_watermark(marked_a, str(out_a))
    original = keys.load_store()
    backup = tmp_path / "密钥备份.nepkeys"
    wm.export_watermark_keys(str(backup), "中文备份密码123")
    assert original["keys"][0]["auth_key"] not in backup.read_text(encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "画师乙"))
    marked_b = wm.protect_image(image(21), "invisible", "画师乙")
    key_b = keys.load_store()["keys"][0]
    assert wm.import_watermark_keys(str(backup), "中文备份密码123") == 2
    assert keys.load_store()["keys"][0] == key_b
    legacy_client_data = json.loads(keys.seed_file().read_text(encoding="utf-8"))
    assert (legacy_client_data["password_img"], legacy_client_data["password_wm"]) == (
        key_b["password_img"],
        key_b["password_wm"],
    )
    assert wm.inspect_watermark(marked_a)["status"] == "verified"
    assert wm.inspect_watermark(marked_b)["status"] == "verified"
    assert wm.get_watermark_record(wm.file_sha256(out_a))["label"] == "画师甲"
    assert wm.import_watermark_keys(str(backup), "中文备份密码123") == 2


def test_bad_password_or_tampered_backup_never_changes_store(tmp_path):
    backup = tmp_path / "备份.nepkeys"
    wm.export_watermark_keys(str(backup), "a long password")
    before = keys.seed_file().read_bytes()
    with pytest.raises(wm.WatermarkError):
        wm.import_watermark_keys(str(backup), "wrong password")
    envelope = json.loads(backup.read_text(encoding="utf-8"))
    envelope["ciphertext"] = "ff" + envelope["ciphertext"][2:]
    backup.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(wm.WatermarkError):
        wm.import_watermark_keys(str(backup), "a long password")
    assert keys.seed_file().read_bytes() == before


def test_explicit_restore_recovers_corrupt_store_preserving_bytes(tmp_path):
    backup = tmp_path / "备份.nepkeys"
    wm.export_watermark_keys(str(backup), "a long password")
    original = keys.seed_file().read_bytes()
    keys.seed_file().write_text("broken", encoding="utf-8")
    assert wm.import_watermark_keys(str(backup), "a long password") == 1
    assert keys.seed_file().read_bytes() == original
    assert next(keys.seed_file().parent.glob("watermark_seed.json.bak.*")).read_text(encoding="utf-8") == "broken"


def test_no_key_inspection_does_not_create_keys():
    assert wm.inspect_watermark(image())["status"] == "key_unavailable"
    assert not keys.seed_file().exists()


def test_extractor_error_is_not_reported_as_absent(monkeypatch):
    keys.load_store(create=True)

    def broken(*args):
        raise RuntimeError("dependency failed")

    monkeypatch.setattr(wm, "_extract_bits", broken)
    with pytest.raises(wm.WatermarkError, match="提取器"):
        wm.inspect_watermark(image())


def test_record_tampering_cannot_change_declared_label(tmp_path):
    marked = wm.protect_image(image(), "invisible", "画师甲")
    target = tmp_path / "发布.png"
    wm.save_with_watermark(marked, str(target))
    digest = wm.file_sha256(target)
    store = keys.load_store()
    store["records"][digest]["label"] = "换署名"
    keys.seed_file().write_text(json.dumps(store), encoding="utf-8")
    assert wm.get_watermark_record(digest) is None
