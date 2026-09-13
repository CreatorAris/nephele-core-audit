"""verify_tsr 数据完整性路径回归测试。

fixture = 真实 DigiCert RFC 3161 令牌（签的是合成测试 payload，无隐私）。
历史 bug：rfc3161ng.check_timestamp 默认 sha1 且对 DigiCert 令牌抛
TypeError，带 data/digest 的验证路径从未工作过——现改为 asn1crypto
自解析 messageImprint 比对，本测试钉死该行为。
"""

import hashlib
from pathlib import Path

import pytest

from tools.rights.tsa_client import TSAClient

FIXTURES = Path(__file__).parent.parent / "fixtures" / "tsa"
TSR = FIXTURES / "digicert_sha256.tsr"
PAYLOAD = FIXTURES / "signed_payload.json"


@pytest.fixture()
def client():
    return TSAClient(provider="digicert")


def test_verify_tsr_with_data_passes(client):
    res = client.verify_tsr(TSR, data=PAYLOAD.read_bytes())
    assert res["valid"] is True
    assert "DigiCert" in res["issuer"]
    assert res["algorithm"] == "SHA256"
    assert res["timestamp"].startswith("2026-07-10")


def test_verify_tsr_with_digest_passes(client):
    digest = hashlib.sha256(PAYLOAD.read_bytes()).digest()
    assert client.verify_tsr(TSR, digest=digest)["valid"] is True


def test_verify_tsr_tampered_data_fails(client):
    res = client.verify_tsr(TSR, data=PAYLOAD.read_bytes() + b"x")
    assert res["valid"] is False


def test_verify_tsr_wrong_digest_fails(client):
    assert client.verify_tsr(TSR, digest=b"\x00" * 32)["valid"] is False


def test_verify_tsr_garbage_token(client, tmp_path):
    bad = tmp_path / "bad.tsr"
    bad.write_bytes(b"0" * 64)
    res = client.verify_tsr(bad, data=b"whatever")
    assert res["valid"] is False


def test_extract_tst_info_fields(client):
    hashname, hashed, gen_time = client._extract_tst_info(TSR.read_bytes())
    assert hashname == "sha256"
    assert hashed == hashlib.sha256(PAYLOAD.read_bytes()).digest()
    assert gen_time is not None
