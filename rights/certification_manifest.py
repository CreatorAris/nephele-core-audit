"""Versioned certification manifest binding shared by issuance and verification."""

import hashlib
import json
import re
from collections import Counter
from typing import Dict


def manifest_digest(manifest: Dict) -> str:
    """Hash the UTF-8 sorted compact JSON, excluding only its digest field."""
    body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def certification_binding(manifest: Dict) -> str:
    """Validate the binding schema; return legacy or manifest binding, else raise."""
    if manifest.get("version") == "1.0" and "timestamp_binding" not in manifest:
        return "legacy-merkle-root"
    if manifest.get("version") != "2.0" or manifest.get("timestamp_binding") != "manifest-sha256-v1":
        raise ValueError("Unsupported certification version or timestamp binding")
    hashes = manifest.get("file_hashes")
    works_map = manifest.get("works_map")
    if not isinstance(hashes, dict) or not hashes or not isinstance(works_map, dict) or not works_map:
        raise ValueError("Missing certification file hashes")
    if not all(isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes.values()):
        raise ValueError("Invalid certification file hash")
    if not all(isinstance(h, str) for h in works_map.values()) or Counter(hashes.values()) != Counter(
        works_map.values()
    ):
        raise ValueError("Certification file maps disagree")
    if not all(re.fullmatch(r"works/[0-9]{3,}_[^/\\]+", key) for key in works_map):
        raise ValueError("Invalid certification archive path")
    if type(manifest.get("total_files")) is not int or manifest["total_files"] != len(hashes):
        raise ValueError("Certification file count mismatch")
    if not isinstance(manifest.get("author"), dict) or not isinstance(manifest["author"].get("name"), str):
        raise ValueError("Missing certification author declaration")
    if not isinstance(manifest.get("works"), list) or not manifest["works"]:
        raise ValueError("Missing certification works")
    for key in ("merkle_root", "manifest_sha256"):
        if not isinstance(manifest.get(key), str) or not re.fullmatch(r"[0-9a-f]{64}", manifest[key]):
            raise ValueError("Invalid certification digest")
    if manifest_digest(manifest) != manifest["manifest_sha256"]:
        raise ValueError("Certification manifest digest mismatch")
    return "manifest-sha256-v1"
