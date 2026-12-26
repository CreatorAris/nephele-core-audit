"""Offline certification issuance, metadata binding and browser verification."""

import copy
import hashlib
import json
import shutil
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from tools.rights.certification_manifest import certification_binding, manifest_digest
from tools.rights.logic import batch_protect_works, verify_evidence_package
from tools.rights.tsa_client import TSAClient

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def issued(tmp_path, monkeypatch):
    source = tmp_path / "作品原稿.txt"
    source.write_text("有栖的作品\n", encoding="utf-8")
    calls = []

    def timestamp(_self, digest, output):
        calls.append(digest)
        output.write_bytes(bytes.fromhex(digest))
        return {
            "success": True,
            "timestamp": "2026-09-13T00:00:00Z",
            "issuer": "Offline test TSA",
            "algorithm": "SHA256",
        }

    monkeypatch.setattr(TSAClient, "timestamp_hash", timestamp)
    monkeypatch.setattr("tools.rights.pdf_generator.PDFGenerator.generate", lambda *a, **k: None)
    result = batch_protect_works([source], "有栖", output_dir=tmp_path / "版权存证")
    assert result["success"]
    return result, source, calls


def test_issuance_timestamps_final_manifest_and_preserves_file_identity(issued):
    result, source, calls = issued
    with zipfile.ZipFile(result["nep_path"]) as package:
        manifest = json.loads(package.read("manifest.json"))
        assert package.read("works/000_作品原稿.txt") == source.read_bytes()
    assert calls == [manifest_digest(manifest)]
    assert calls[0] != result["root_hash"]
    assert result["root_hash"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert certification_binding(manifest) == "manifest-sha256-v1"


def test_desktop_rejects_author_edit_even_after_rehash(issued, monkeypatch):
    result, source, calls = issued
    manifest = copy.deepcopy(result["manifest"])
    proof = Path(result["timestamp_info"]["tsr_path"])
    monkeypatch.setattr(TSAClient, "verify_tsr", lambda self, path, digest: {"valid": digest.hex() == calls[0]})
    monkeypatch.setattr("tools.rights.logic.parse_tsr", lambda path: {"timestamp": "2026-09-13", "issuer": "Offline"})
    assert verify_evidence_package(proof, [source], manifest)[0]
    manifest["author"]["name"] = "冒名者"
    manifest["manifest_sha256"] = manifest_digest(manifest)
    assert not verify_evidence_package(proof, [source], manifest)[0]


@pytest.mark.parametrize(
    "mutation",
    [
        {"version": "3.0"},
        {"version": "1.0"},
        {"timestamp_binding": "merkle-root"},
        {"works_map": {}},
        {"manifest_sha256": "0" * 64},
        {"total_files": True},
    ],
)
def test_invalid_or_downgraded_schema_rejected(issued, mutation):
    manifest = {**issued[0]["manifest"], **mutation}
    with pytest.raises(ValueError):
        certification_binding(manifest)


def test_real_legacy_timestamp_only_proves_files():
    fixtures = ROOT / "tests/fixtures/tsa"
    valid, result = verify_evidence_package(fixtures / "digicert_embedded.tsr", [fixtures / "embedded_payload.bin"])
    assert valid and result["metadata_bound"] is False
    assert "未覆盖" in result["message"]


def test_missing_encryption_library_fails_without_changing_signed_manifest(tmp_path):
    from tools.rights.rights_packer import RightsPacker

    manifest = {"manifest_sha256": "a" * 64}
    with patch("tools.rights.rights_packer.PYZIPPER_AVAILABLE", False), pytest.raises(RuntimeError):
        RightsPacker(tmp_path / "加密.nep", password="secret").pack(manifest)
    assert manifest == {"manifest_sha256": "a" * 64}
    assert not (tmp_path / "加密.nep").exists()


def test_watermark_association_is_part_of_timestamped_manifest(issued):
    result, source, calls = issued
    record = {
        "mark_id": "a1b2c3d4e5f60718",
        "label": "有栖",
        "original_sha256": "1" * 64,
        "output_sha256": result["root_hash"],
    }
    with patch("tools.packer.watermark_protection.get_watermark_record", return_value=record, create=True):
        bound = batch_protect_works([source], "有栖", output_dir=source.parent / "水印存证")
    assert bound["success"]
    assert bound["manifest"]["watermarks"] == [record]
    assert calls[-1] == manifest_digest(bound["manifest"])
    edited = copy.deepcopy(bound["manifest"])
    edited["watermarks"][0]["original_sha256"] = "2" * 64
    assert manifest_digest(edited) != calls[-1]


def test_browser_binding_and_verdicts(issued):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for browser verifier regression")
    result, source, calls = issued
    page = (ROOT / "deploy/verify/index.html").read_text(encoding="utf-8")
    script = "const crypto = require('node:crypto').webcrypto;\n"
    for start, end in [
        ("async function sha256bytes", "async function verifyNep"),
        ("function certificationBinding", "async function verifyEvidenceNep"),
        ("async function sha256hex", "function parseTSAToken"),
        ("async function applyTSASignature", "// Returns { status: 'verified'"),
        ("function renderCertificationResults", "function renderEvidenceResults"),
    ]:
        script += page[page.index(start) : page.index(end)] + "\n"
    script += r"""
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
let tokenHash = input.digest;
const currentLang = 'zh';
function parseTSAToken() { return {valid:true, messageHash:tokenHash}; }
async function verifyTSASignature() { return {status:'verified', tst:{messageHash:tokenHash}}; }
function t(key) { return key; }
function esc(value) { return String(value); }
function formatDate(value) { return value; }
function buildDetailCard() { return ''; }
function buildTSACard() { return ''; }
function buildVerdict(type, title, desc) { return JSON.stringify({type,desc}); }
const worksName = Object.keys(input.manifest.works_map)[0];
const entries = {'proof.tsa':Buffer.from('test'), [worksName]:Buffer.from(input.source, 'base64')};
const zip = {
  files: Object.fromEntries(Object.keys(entries).map(name => [name,{name,dir:false}])),
  file(name) { return entries[name] ? {async:async () => entries[name]} : null; },
};
async function check(manifest) {
  try {
    const result = await verifyCertificationNep(zip, manifest);
    const verdict = {};
    renderCertificationResults(result, verdict, {}, {});
    return {...JSON.parse(verdict.innerHTML), binding:result.tsaBinding, selfHash:result.manifestHashVerification};
  } catch(e) { return {type:'error',message:String(e)}; }
}
(async () => {
  const original = await check(input.manifest);
  const edited = structuredClone(input.manifest);
  edited.author.name = '冒名者';
  delete edited.manifest_sha256;
  edited.manifest_sha256 = await sha256bytes(new TextEncoder().encode(jsonStringifySorted(edited)));
  const tampered = await check(edited);
  const downgrade = await check({...input.manifest, version:'1.0'});
  const wrongBinding = await check({...input.manifest,timestamp_binding:'merkle-root'});
  const legacy = {...input.manifest,version:'1.0'};
  delete legacy.timestamp_binding;
  delete legacy.manifest_sha256;
  legacy.manifest_sha256 = await sha256bytes(new TextEncoder().encode(jsonStringifySorted(legacy)));
  tokenHash = legacy.merkle_root;
  const old = await check(legacy);
  const unicodeDigest = await sha256bytes(new TextEncoder().encode(jsonStringifySorted(input.unicode)));
  process.stdout.write(JSON.stringify({original,tampered,downgrade,wrongBinding,old,unicodeDigest}));
})().catch(error => {process.stderr.write(String(error));process.exit(1);});
"""
    import base64

    unicode_body = {"𠀀": "扩展汉字", "\uffff": "末尾", "有栖": "署名"}
    completed = subprocess.run(
        [node, "-e", script],
        input=json.dumps(
            {
                "manifest": result["manifest"],
                "digest": calls[0],
                "source": base64.b64encode(source.read_bytes()).decode("ascii"),
                "unicode": unicode_body,
            },
            ensure_ascii=False,
        ),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )
    browser = json.loads(completed.stdout)
    assert browser["original"]["type"] == "pass"
    assert browser["tampered"]["selfHash"]["match"] is True
    assert browser["tampered"]["type"] == "fail"
    assert browser["downgrade"]["type"] == browser["wrongBinding"]["type"] == "error"
    assert browser["old"]["type"] == "partial" and "未被时间戳绑定" in browser["old"]["desc"]
    assert browser["unicodeDigest"] == manifest_digest(unicode_body)
