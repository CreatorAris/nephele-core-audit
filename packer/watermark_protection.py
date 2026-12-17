"""Local invisible watermarks with authenticated payloads and legacy extraction."""

import hashlib
import hmac
import logging
import os
import secrets
import tempfile
from enum import Enum
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
from PIL import Image

from . import watermark_keys as keys
from .watermark_keys import WatermarkError
from .watermark_keys import export_watermark_keys as export_watermark_keys
from .watermark_keys import import_watermark_keys as import_watermark_keys

logger = logging.getLogger(__name__)

WATERMARK_BYTES = 32
WATERMARK_BITS = WATERMARK_BYTES * 8
_V2_MAGIC = b"NW\x02"
# Header (3), mark ID (12), text length (1), UTF-8 text (32), HMAC tag (16).
_V2_BYTES = 64
_V2_BITS = _V2_BYTES * 8
_LEGACY_PASSWORD_IMG = 2024
_LEGACY_PASSWORD_WM = 1314
_user_seeds_cache: Optional[Tuple[int, int]] = None


def _seed_file() -> Path:
    return keys.seed_file()


def _get_user_seeds() -> Tuple[int, int]:
    global _user_seeds_cache
    key = keys.load_store(create=True)["keys"][0]
    _user_seeds_cache = (key["password_img"], key["password_wm"])
    return _user_seeds_cache


class ProtectionLevel(Enum):
    NONE = "none"
    INVISIBLE = "invisible"


LEVEL_ALIASES = {"maximum": "invisible"}


def _label_bytes(text: str) -> bytes:
    if not text.strip() or any(not ch.isprintable() for ch in text):
        raise WatermarkError("水印署名不能为空或包含控制字符")
    raw = text.encode("utf-8")
    if len(raw) > WATERMARK_BYTES:
        raise WatermarkError("水印署名最多 32 个 UTF-8 字节（通常为 10 个汉字或 32 个英文字母）")
    return raw


def _bytes_to_bits(raw: bytes) -> list[int]:
    return np.unpackbits(np.frombuffer(raw, dtype=np.uint8)).tolist()


def _bits_to_bytes(bits: list) -> bytes:
    values = np.asarray(bits).reshape(-1) > 0.5
    return np.packbits(values[: len(values) // 8 * 8]).tobytes()


def _text_to_bits(text: str) -> list[int]:
    return _bytes_to_bits(_label_bytes(text).ljust(WATERMARK_BYTES, b"\x00"))


def _bits_to_text(bits: list) -> str:
    return _bits_to_bytes(bits).rstrip(b"\x00").decode("utf-8", errors="replace")


def _bits_to_valid_text(bits: list) -> Optional[str]:
    """Best-effort legacy text; this format has no authentication."""
    prefix = _bits_to_bytes(bits).split(b"\x00", 1)[0]
    if len(prefix) < 2:
        return None
    try:
        text = prefix.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return text if text and all(ch.isprintable() for ch in text) else None


def _make_payload(text: str, key: dict) -> bytes:
    label = _label_bytes(text)
    body = _V2_MAGIC + secrets.token_bytes(12) + bytes([len(label)]) + label.ljust(WATERMARK_BYTES, b"\x00")
    tag = hmac.new(bytes.fromhex(key["auth_key"]), body, hashlib.sha256).digest()[:16]
    return body + tag


def _read_payload(raw: bytes, key: dict) -> dict | None:
    if len(raw) != _V2_BYTES or not raw.startswith(_V2_MAGIC) or not key.get("auth_key"):
        return None
    expected = hmac.new(bytes.fromhex(key["auth_key"]), raw[:48], hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(raw[48:], expected):
        return None
    size = raw[15]
    if not 0 < size <= WATERMARK_BYTES or any(raw[16 + size : 48]):
        return None
    try:
        label = raw[16 : 16 + size].decode("utf-8")
        _label_bytes(label)
    except (UnicodeDecodeError, WatermarkError):
        return None
    return {
        "status": "verified",
        "text": label,
        "mark_id": raw[3:15].hex(),
        "message": "水印认证校验通过；该结果不代表原创或作者身份认证",
    }


def _bgr(image: Image.Image) -> np.ndarray:
    # OpenCV's filename APIs cannot read Windows CJK paths.
    return np.asarray(image.convert("RGB"))[:, :, ::-1].copy()


def _extract_bits(image: Image.Image, key: dict, bit_count: int) -> list:
    from blind_watermark import WaterMark

    engine = WaterMark(password_img=key["password_img"], password_wm=key["password_wm"])
    return engine.extract(embed_img=_bgr(image), wm_shape=bit_count, mode="bit")


def _capacity(image: Image.Image) -> int:
    return ((image.width + 1) // 8) * ((image.height + 1) // 8)


def _rgb_icc_profile(image: Image.Image) -> bytes | None:
    profile = image.info.get("icc_profile")
    return profile if profile and profile[16:20] == b"RGB " else None


class WatermarkEngine:
    def embed(self, image: Image.Image, text: str) -> Image.Image:
        """Authenticate the quantized pixels; never return an unmarked fallback."""
        _label_bytes(text)
        if _capacity(image) <= _V2_BITS:
            raise WatermarkError("图片尺寸不足以嵌入隐形水印，请使用更大的图片")
        try:
            from blind_watermark import WaterMark

            key = keys.load_store(create=True)["keys"][0]
            payload = _make_payload(text, key)
            engine = WaterMark(password_img=key["password_img"], password_wm=key["password_wm"])
            engine.read_img(img=_bgr(image))
            engine.read_wm(np.asarray(_bytes_to_bits(payload)), mode="bit")
            pixels = np.rint(engine.embed()).clip(0, 255).astype(np.uint8)
            result = Image.fromarray(pixels[:, :, ::-1].copy())
            if image.mode == "RGBA":
                result = result.convert("RGBA")
                result.putalpha(image.getchannel("A"))
            recovered = _bits_to_bytes(_extract_bits(result, key, _V2_BITS))
            if not hmac.compare_digest(recovered, payload):
                raise WatermarkError("隐形水印回读校验失败，图片未导出")
            profile = _rgb_icc_profile(image)
            if profile:
                result.info["icc_profile"] = profile
            result.info["nephele_watermark"] = {"payload": payload, "key": key}
            return result
        except WatermarkError:
            raise
        except Exception as exc:
            logger.exception("Invisible watermark embedding failed")
            raise WatermarkError("隐形水印嵌入失败，图片未导出") from exc

    def extract(self, image: Image.Image) -> Optional[str]:
        result = inspect_watermark(image)
        return result["text"] or None


def inspect_watermark(image: Image.Image) -> dict:
    try:
        store = keys.load_store()
    except WatermarkError as exc:
        return {"status": "key_unavailable", "text": "", "mark_id": "", "message": str(exc)}
    candidates = list(store["keys"]) if store else []
    candidates.append({"password_img": _LEGACY_PASSWORD_IMG, "password_wm": _LEGACY_PASSWORD_WM, "auth_key": ""})
    legacy = None
    damaged = False
    try:
        for key in candidates:
            if key.get("auth_key") and _capacity(image) > _V2_BITS:
                raw = _bits_to_bytes(_extract_bits(image, key, _V2_BITS))
                result = _read_payload(raw, key)
                if result:
                    return result
                damaged = damaged or raw.startswith(_V2_MAGIC)
            if _capacity(image) > WATERMARK_BITS and legacy is None:
                legacy = _bits_to_valid_text(_extract_bits(image, key, WATERMARK_BITS))
    except Exception as exc:
        logger.exception("Invisible watermark extraction failed")
        raise WatermarkError("水印提取器运行失败，无法判断图片是否含有水印") from exc
    if damaged:
        return {"status": "invalid", "text": "", "mark_id": "", "message": "水印校验未通过，内容可能受损"}
    if legacy:
        return {"status": "legacy", "text": legacy, "mark_id": "", "message": "读取到旧版水印文本，未经认证校验"}
    if not store:
        return {
            "status": "key_unavailable",
            "text": "",
            "mark_id": "",
            "message": "本机没有水印密钥，请恢复备份后再提取",
        }
    return {
        "status": "not_found",
        "text": "",
        "mark_id": "",
        "message": "使用现有密钥未识别到水印；其他设备的水印需先恢复对应密钥",
    }


def protect_image(image: Image.Image, level: str = "none", copyright_info: str = "ARIS") -> Image.Image:
    level = LEVEL_ALIASES.get(level, level)
    if level == "invisible":
        return WatermarkEngine().embed(image, copyright_info)
    if level != "none":
        raise WatermarkError("不支持的水印保护级别")
    return image


def extract_watermark(image: Image.Image) -> Optional[str]:
    return WatermarkEngine().extract(image)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def save_with_watermark(image: Image.Image, output_path: str) -> bool:
    """Verify the final PNG before replacing the destination."""
    target = Path(output_path)
    staging = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".watermark-", suffix=".png", delete=False
        ) as stream:
            staging = Path(stream.name)
            image.save(stream, format="PNG", icc_profile=_rgb_icc_profile(image))
            stream.flush()
            os.fsync(stream.fileno())
        expected = image.info.get("nephele_watermark")
        if expected:
            with Image.open(staging) as saved:
                recovered = _bits_to_bytes(_extract_bits(saved, expected["key"], _V2_BITS))
            if not hmac.compare_digest(recovered, expected["payload"]):
                raise WatermarkError("导出文件的水印校验失败，原有文件已保留")
            verified = _read_payload(recovered, expected["key"])
            keys.add_record(
                expected["key"],
                {
                    "mark_id": verified["mark_id"],
                    "label": verified["text"],
                    "original_sha256": image.info.get("nephele_original_sha256", ""),
                    "output_sha256": file_sha256(staging),
                },
            )
        os.replace(staging, target)
        return True
    except WatermarkError:
        raise
    except Exception as exc:
        raise WatermarkError("图片保存失败，请检查输出位置；原有文件已保留") from exc
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def get_watermark_record(file_sha256: str) -> dict | None:
    return keys.get_record(file_sha256)
