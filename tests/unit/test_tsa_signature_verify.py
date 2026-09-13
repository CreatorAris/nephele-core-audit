"""TSA 令牌签名与证书链验证（tools/rights/tsa_verify.py）。

核心是对抗用例：结构完全合法、自签根自洽的伪造令牌必须被拒——
2026-08 之前所有验证面只比哈希，这类令牌全部能拿绿勾（评论区实锤）。

fixtures:
- digicert_sha256.tsr: 无内嵌证书的历史令牌（certReq 修复前签发），
  走 resources/tsa_trust.pem 遗留池验证
- *_embedded.tsr: 三家提供商 certReq=true 的真令牌（签合成 payload）
"""

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from asn1crypto import algos, cms, core, tsp, x509 as a_x509
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tools.rights.tsa_client import TSAClient
from tools.rights.tsa_verify import verify_token_signature

FIXTURES = Path(__file__).parent.parent / "fixtures" / "tsa"
EMBEDDED_PAYLOAD = (FIXTURES / "embedded_payload.bin").read_bytes()
LEGACY_TSR = FIXTURES / "digicert_sha256.tsr"
LEGACY_PAYLOAD = FIXTURES / "signed_payload.json"


# ---------------------------------------------------------------- forged token


def _build_forged_token(payload_digest: bytes, embed_certs: bool = True) -> bytes:
    """构造结构合法的伪造令牌：自签「根」+ 正确签名的 CMS，genTime 任意。

    签名本身密码学上成立（伪造者当然签得对自己的私钥），唯一的破绽是
    证书链到不了受信锚——验证器必须靠这一点拒绝它。
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Totally Real TSA")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=365))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_der = cert.public_bytes(serialization.Encoding.DER)
    a_cert = a_x509.Certificate.load(cert_der)

    tst_info = tsp.TSTInfo(
        {
            "version": "v1",
            "policy": "1.2.3.4.1",
            "message_imprint": tsp.MessageImprint(
                {
                    "hash_algorithm": algos.DigestAlgorithm({"algorithm": "sha256"}),
                    "hashed_message": payload_digest,
                }
            ),
            "serial_number": 12345,
            # 伪造的签发时间放在伪造证书有效期内，确保唯一破绽是证书链
            # （2026-08 前的验证器对伪造令牌毫无抵抗力，genTime 可任意回签）
            "gen_time": now - timedelta(days=30),
        }
    )
    tst_der = tst_info.dump()

    signed_attrs = cms.CMSAttributes(
        [
            cms.CMSAttribute({"type": "content_type", "values": ["tst_info"]}),
            cms.CMSAttribute({"type": "message_digest", "values": [hashlib.sha256(tst_der).digest()]}),
        ]
    )
    signed_der = b"\x31" + signed_attrs.dump()[1:]
    from cryptography.hazmat.primitives.asymmetric import padding

    signature = key.sign(signed_der, padding.PKCS1v15(), hashes.SHA256())

    signer_info = cms.SignerInfo(
        {
            "version": "v1",
            "sid": cms.SignerIdentifier(
                {
                    "issuer_and_serial_number": cms.IssuerAndSerialNumber(
                        {
                            "issuer": a_cert["tbs_certificate"]["issuer"],
                            "serial_number": a_cert["tbs_certificate"]["serial_number"],
                        }
                    )
                }
            ),
            "digest_algorithm": algos.DigestAlgorithm({"algorithm": "sha256"}),
            "signed_attrs": signed_attrs,
            "signature_algorithm": algos.SignedDigestAlgorithm({"algorithm": "rsassa_pkcs1v15"}),
            "signature": signature,
        }
    )
    signed_data = cms.SignedData(
        {
            "version": "v3",
            "digest_algorithms": [algos.DigestAlgorithm({"algorithm": "sha256"})],
            "encap_content_info": cms.EncapsulatedContentInfo(
                {"content_type": "tst_info", "content": core.ParsableOctetString(tst_der)}
            ),
            "certificates": [cms.CertificateChoices({"certificate": a_cert})] if embed_certs else None,
            "signer_infos": [signer_info],
        }
    )
    return cms.ContentInfo({"content_type": "signed_data", "content": signed_data}).dump()


# ------------------------------------------------------------------ 对抗用例


def test_forged_self_signed_token_rejected(tmp_path):
    """自签伪造令牌：签名自洽、结构合法，必须因链不达受信锚被拒。"""
    payload = b"artwork the forger claims existed in 2020"
    token = _build_forged_token(hashlib.sha256(payload).digest())

    sig = verify_token_signature(token)
    assert sig["signature"] == "failed"
    assert "受信根" in sig["message"]

    # 完整验证路径同样必须拒绝（哈希是匹配的——2026-08 前这里会给绿勾）
    forged = tmp_path / "forged.tsr"
    forged.write_bytes(token)
    res = TSAClient(provider="digicert").verify_tsr(forged, data=payload)
    assert res["valid"] is False

    # 结构路径（不带原始数据，UI「验证时间戳文件」走的路）也必须拒绝
    res2 = TSAClient(provider="digicert").verify_tsr(forged)
    assert res2["valid"] is False


def test_forged_certless_token_unknown_signer():
    """不带证书、SignerInfo 指向未知签发者 → unknown_signer（同样不放行）。"""
    token = _build_forged_token(hashlib.sha256(b"x").digest(), embed_certs=False)
    sig = verify_token_signature(token)
    assert sig["signature"] == "unknown_signer"


def test_tampered_signature_rejected():
    """真令牌翻转签名字节 → 验签失败。"""
    token = bytearray((FIXTURES / "digicert_embedded.tsr").read_bytes())
    token[-8] ^= 0xFF  # signature 位于结构尾部
    sig = verify_token_signature(bytes(token))
    assert sig["signature"] in ("failed", "error")


def test_parse_tsr_rejects_forged_token(tmp_path):
    """rights/logic.parse_tsr（UI + agent 的验证入口）拒绝伪造令牌。"""
    from tools.rights.logic import parse_tsr

    forged = tmp_path / "forged.tsr"
    forged.write_bytes(_build_forged_token(hashlib.sha256(b"y").digest()))
    result = parse_tsr(forged)
    assert result["valid"] is False


# ------------------------------------------------------------------ 真令牌


@pytest.mark.parametrize(
    "fixture,root_cn",
    [
        ("digicert_embedded.tsr", "DigiCert Trusted Root G4"),
        ("freetsa_embedded.tsr", "www.freetsa.org"),
        ("identrust_embedded.tsr", "IdenTrust Public Sector Root CA 1"),
    ],
)
def test_genuine_embedded_tokens_verify(fixture, root_cn):
    sig = verify_token_signature((FIXTURES / fixture).read_bytes())
    assert sig["signature"] == "verified", sig["message"]
    assert sig["chain_root"] == root_cn


def test_genuine_embedded_tokens_full_verify(tmp_path):
    res = TSAClient(provider="digicert").verify_tsr(FIXTURES / "digicert_embedded.tsr", data=EMBEDDED_PAYLOAD)
    assert res["valid"] is True
    assert res["signature"] == "verified"


def test_legacy_certless_token_verifies_via_pool():
    """certReq 修复前的无证书令牌走 tsa_trust.pem 遗留池，仍可完整验证。"""
    sig = verify_token_signature(LEGACY_TSR.read_bytes())
    assert sig["signature"] == "verified", sig["message"]
    assert sig["chain_root"] == "DigiCert Trusted Root G4"

    res = TSAClient(provider="digicert").verify_tsr(LEGACY_TSR, data=LEGACY_PAYLOAD.read_bytes())
    assert res["valid"] is True
    assert res["signature"] == "verified"
