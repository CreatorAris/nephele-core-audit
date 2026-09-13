"""Persistent watermark keys, authenticated local records, and encrypted backups."""

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
from pathlib import Path

_lock = threading.RLock()


class WatermarkError(RuntimeError):
    """Watermark protection could not be completed or verified."""


def seed_file() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) / "Nephele" if base else Path.home() / ".nephele") / "watermark_seed.json"


def canonical(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".watermark-", delete=False) as stream:
            staging = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def key_id(key: dict) -> str:
    return hashlib.sha256(canonical(key)).hexdigest()[:32]


def _validate(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("invalid key store")
    if "version" not in data and "password_img" in data:
        data = {
            "version": 2,
            "keys": [{"password_img": data["password_img"], "password_wm": data["password_wm"], "auth_key": ""}],
            "records": {},
        }
    if data.get("version") != 2 or not isinstance(data.get("keys"), list) or not data["keys"]:
        raise ValueError("unsupported key store")
    keys = []
    for value in data["keys"]:
        for field in ("password_img", "password_wm"):
            if type(value[field]) is not int or not 0 < value[field] < 2**31:
                raise ValueError("invalid seed")
        secret = value["auth_key"]
        if not isinstance(secret, str) or (secret and len(bytes.fromhex(secret)) != 32):
            raise ValueError("invalid authentication key")
        keys.append({"password_img": value["password_img"], "password_wm": value["password_wm"], "auth_key": secret})
    records = data.get("records", {})
    if not isinstance(records, dict):
        raise ValueError("invalid watermark records")
    # Older clients read these two fields directly. Keep them so a rollback
    # does not mistake this store for corruption and replace the user's keys.
    return {
        "version": 2,
        "keys": keys,
        "records": records,
        "password_img": keys[0]["password_img"],
        "password_wm": keys[0]["password_wm"],
    }


def load_store(create: bool = False) -> dict | None:
    with _lock:
        path = seed_file()
        try:
            if path.exists():
                store = _validate(json.loads(path.read_text(encoding="utf-8")))
            elif not create:
                return None
            else:
                store = {
                    "version": 2,
                    "keys": [
                        {
                            "password_img": secrets.randbits(31) or 1,
                            "password_wm": secrets.randbits(31) or 1,
                            "auth_key": "",
                        }
                    ],
                    "records": {},
                }
            store = _validate(store)
            if create and not store["keys"][0]["auth_key"]:
                store["keys"][0]["auth_key"] = secrets.token_hex(32)
                atomic_write(path, canonical(store))
            return store
        except Exception as exc:
            raise WatermarkError("水印密钥无法读取或保存，请从备份恢复；原密钥文件已保留") from exc


def add_record(key: dict, record: dict) -> None:
    with _lock:
        store = load_store()
        if not store or key not in store["keys"]:
            raise WatermarkError("水印密钥已变化，请重新导出图片")
        signed = {**record, "key_id": key_id(key)}
        signature = hmac.new(bytes.fromhex(key["auth_key"]), canonical(signed), hashlib.sha256).hexdigest()
        store["records"][record["output_sha256"]] = {**signed, "signature": signature}
        try:
            atomic_write(seed_file(), canonical(store))
        except OSError as exc:
            raise WatermarkError("无法保存水印记录，图片尚未导出") from exc


def get_record(file_sha256: str) -> dict | None:
    store = load_store()
    if not store:
        return None
    record = store["records"].get(file_sha256)
    if not isinstance(record, dict):
        return None
    data = {k: v for k, v in record.items() if k != "signature"}
    for key in store["keys"]:
        if key["auth_key"] and data.get("key_id") == key_id(key):
            expected = hmac.new(bytes.fromhex(key["auth_key"]), canonical(data), hashlib.sha256).hexdigest()
            if (
                hmac.compare_digest(expected, str(record.get("signature", "")))
                and data.get("output_sha256") == file_sha256
            ):
                return {k: data[k] for k in ("mark_id", "label", "original_sha256", "output_sha256")}
    return None


def _backup_key(password: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    if not password:
        raise WatermarkError("请输入密钥备份密码")
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(password.encode("utf-8"))


def export_watermark_keys(path: str, password: str) -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        target = Path(path)
        if target.resolve() == seed_file().resolve():
            raise WatermarkError("备份文件不能覆盖正在使用的水印密钥")
        if len(password) < 8:
            raise WatermarkError("备份密码至少需要 8 个字符")
        with _lock:
            store = load_store(create=True)
            salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
            encrypted = AESGCM(_backup_key(password, salt)).encrypt(
                nonce, canonical(store), b"nephele-watermark-keys-v1"
            )
            atomic_write(
                target,
                canonical(
                    {
                        "format": "nephele-watermark-keys-v1",
                        "salt": salt.hex(),
                        "nonce": nonce.hex(),
                        "ciphertext": encrypted.hex(),
                    }
                ),
            )
    except WatermarkError:
        raise
    except Exception as exc:
        raise WatermarkError("水印密钥备份失败，请检查保存位置") from exc


def import_watermark_keys(path: str, password: str) -> int:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        envelope = json.loads(Path(path).read_text(encoding="utf-8"))
        if envelope.get("format") != "nephele-watermark-keys-v1":
            raise ValueError("unsupported backup format")
        salt, nonce = bytes.fromhex(envelope["salt"]), bytes.fromhex(envelope["nonce"])
        if len(salt) != 16 or len(nonce) != 12:
            raise ValueError("invalid backup parameters")
        decrypted = AESGCM(_backup_key(password, salt)).decrypt(
            nonce, bytes.fromhex(envelope["ciphertext"]), b"nephele-watermark-keys-v1"
        )
        incoming = _validate(json.loads(decrypted.decode("utf-8")))
    except Exception as exc:
        raise WatermarkError("备份无法解密：请检查密码和备份文件") from exc
    with _lock:
        try:
            current = load_store()
        except WatermarkError:
            # Explicit restore can recover a corrupt store, keeping its bytes.
            source = seed_file()
            backup = source.with_name(source.name + ".bak." + secrets.token_hex(6))
            try:
                atomic_write(backup, source.read_bytes())
            except OSError as exc:
                raise WatermarkError("无法保留原密钥文件，恢复已停止") from exc
            current = None
        merged = current or {"version": 2, "keys": [], "records": {}}
        for key in incoming["keys"]:
            if key not in merged["keys"]:
                merged["keys"].append(key)
        # Existing records take precedence when importing an older backup.
        merged["records"] = {**incoming["records"], **merged["records"]}
        merged = _validate(merged)
        try:
            atomic_write(seed_file(), canonical(merged))
        except OSError as exc:
            raise WatermarkError("无法保存恢复的水印密钥") from exc
        return len(merged["keys"])
