"""
Nephele Workshop - RFC 3161 令牌签名与证书链验证

补齐 tsa_client 的缺口：messageImprint 比对只能证明完整性，防伪造必须
验证 CMS 签名并将签发者证书链到受信根（resources/tsa_trust.pem）。

信任模型：
- 信任锚 = bundle 中的自签根证书（DigiCert G4 / Assured ID / IdenTrust
  Public Sector / FreeTSA），令牌内嵌的自签证书绝不作为锚——伪造者可以
  内嵌自己的根。
- 签发者证书按 SignerInfo 的 issuer+serial 在「令牌内嵌证书 + bundle
  遗留池」中查找。2026-08 前本客户端签发的令牌未设 certReq、不含证书，
  由遗留池（三家提供商的现役签名链）覆盖。

Developer: ArisFusion Studio
"""

import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Optional, Tuple

if TYPE_CHECKING:
    from asn1crypto import cms

logger = logging.getLogger(__name__)

_BUNDLE_NAME = "tsa_trust.pem"
_IS_FROZEN = getattr(sys, "frozen", False) or "__compiled__" in dir()
_MAX_CHAIN_DEPTH = 5

# (anchors, pool) as asn1crypto Certificate lists; None = not yet loaded
_bundle_cache: Optional[Tuple[list, list]] = None

_RSA_SIG_ALGS = {"rsassa_pkcs1v15", "sha1_rsa", "sha256_rsa", "sha384_rsa", "sha512_rsa"}
_ECDSA_SIG_ALGS = {"ecdsa", "sha1_ecdsa", "sha256_ecdsa", "sha384_ecdsa", "sha512_ecdsa"}


def _bundle_path() -> Optional[Path]:
    if _IS_FROZEN:
        candidate = Path(sys.executable).parent / "resources" / _BUNDLE_NAME
    else:
        candidate = Path(__file__).resolve().parent.parent.parent / "resources" / _BUNDLE_NAME
    return candidate if candidate.is_file() else None


def _load_bundle() -> Tuple[list, list]:
    """加载信任 bundle，返回 (anchors, pool)。结果缓存；文件缺失返回空表。"""
    global _bundle_cache
    if _bundle_cache is not None:
        return _bundle_cache

    anchors: list = []
    pool: list = []
    path = _bundle_path()
    if path is None:
        logger.warning("TSA trust bundle missing (resources/%s)", _BUNDLE_NAME)
        _bundle_cache = (anchors, pool)
        return _bundle_cache

    try:
        from asn1crypto import pem, x509 as a_x509

        raw = path.read_bytes()
        for _type, _headers, der in pem.unarmor(raw, multiple=True):
            cert = a_x509.Certificate.load(der)
            if cert["tbs_certificate"]["subject"].dump() == cert["tbs_certificate"]["issuer"].dump():
                anchors.append(cert)
            else:
                pool.append(cert)
    except Exception as e:
        logger.error("TSA trust bundle load failed: %s", e)

    _bundle_cache = (anchors, pool)
    return _bundle_cache


def _hash_cls(name: str):
    from cryptography.hazmat.primitives import hashes

    return {
        "sha1": hashes.SHA1,
        "sha256": hashes.SHA256,
        "sha384": hashes.SHA384,
        "sha512": hashes.SHA512,
    }[name]


def _verify_raw_signature(pub_key, signature: bytes, data: bytes, hash_name: str, sig_alg: str) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

    h = _hash_cls(hash_name)()
    try:
        if sig_alg in _RSA_SIG_ALGS and isinstance(pub_key, rsa.RSAPublicKey):
            pub_key.verify(signature, data, padding.PKCS1v15(), h)
        elif sig_alg in _ECDSA_SIG_ALGS and isinstance(pub_key, ec.EllipticCurvePublicKey):
            pub_key.verify(signature, data, ec.ECDSA(h))
        else:
            logger.warning("Unsupported signature algorithm/key combo: %s / %s", sig_alg, type(pub_key).__name__)
            return False
        return True
    except InvalidSignature:
        return False


def _verify_cert_issued_by(child_der: bytes, parent_der: bytes) -> bool:
    from cryptography import x509 as c_x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

    child = c_x509.load_der_x509_certificate(child_der)
    parent = c_x509.load_der_x509_certificate(parent_der)
    pub = parent.public_key()
    try:
        if isinstance(pub, rsa.RSAPublicKey):
            pub.verify(child.signature, child.tbs_certificate_bytes, padding.PKCS1v15(), child.signature_hash_algorithm)
        elif isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(child.signature, child.tbs_certificate_bytes, ec.ECDSA(child.signature_hash_algorithm))
        else:
            return False
        return True
    except InvalidSignature:
        return False


def _cert_cn(cert) -> str:
    try:
        cn = cert.subject.native.get("common_name")
        return str(cn) if cn else cert.subject.human_friendly
    except Exception:
        return "?"


def _validity_covers(cert, moment: Optional[datetime]) -> bool:
    """证书有效期须覆盖签发时刻（长期时间戳按 genTime 而非当前时间判定）。"""
    if moment is None:
        return True
    try:
        validity = cert["tbs_certificate"]["validity"]
        return validity["not_before"].native <= moment <= validity["not_after"].native
    except Exception:
        return False


def load_signed_data(token: bytes) -> "Optional[cms.SignedData]":
    """从 TSR/令牌解出 CMS SignedData。兼容 TimeStampResp 与裸 ContentInfo；失败返回 None。"""
    from asn1crypto import cms, tsp

    try:
        ts_resp = tsp.TimeStampResp.load(token)
        sd = ts_resp["time_stamp_token"]["content"]
        # 触发解析确认结构成立
        sd["signer_infos"]  # noqa: B018
        return sd
    except (ValueError, KeyError, TypeError):
        pass
    try:
        ci = cms.ContentInfo.load(token)
        if ci["content_type"].native == "signed_data":
            return ci["content"]
    except (ValueError, KeyError, TypeError):
        pass
    return None


def verify_token_signature(token: bytes) -> Dict:
    """
    验证 RFC 3161 令牌的 CMS 签名与证书链。

    Returns:
        {
          "signature": "verified" | "failed" | "unknown_signer" | "error",
          "signer": str|None,      # 签名证书 CN
          "chain_root": str|None,  # 链终止的信任锚 CN（verified 时）
          "message": str,
        }
    签名密码学上不成立 / 链断 / 证书用途或有效期不符 → "failed"（按伪造处理）。
    SignerInfo 指向的证书在令牌与本地池中都找不到 → "unknown_signer"
    （无法本地验签，不等于伪造——建议独立用 openssl 验证）。
    """
    result: Dict = {"signature": "error", "signer": None, "chain_root": None, "message": ""}
    try:
        sd = load_signed_data(token)
        if sd is None:
            result["message"] = "无法解析令牌的 CMS 结构"
            return result

        signer_infos = sd["signer_infos"]
        if not signer_infos:
            result["signature"] = "failed"
            result["message"] = "令牌不含签名者信息"
            return result
        si = signer_infos[0]

        # ── TSTInfo 原始字节（messageDigest 的计算对象）──
        econtent = sd["encap_content_info"]["content"]
        tst_der = econtent.parsed.dump() if hasattr(econtent, "parsed") else bytes(econtent)
        tst_info = econtent.parsed
        gen_time = None
        try:
            gen_time = tst_info["gen_time"].native
        except (ValueError, KeyError):
            pass

        digest_alg = si["digest_algorithm"]["algorithm"].native
        sig_alg = si["signature_algorithm"]["algorithm"].native

        # ── signed attrs：content_type 与 messageDigest ──
        sattrs = si["signed_attrs"]
        if sattrs is None or len(sattrs) == 0:
            result["signature"] = "failed"
            result["message"] = "令牌缺少签名属性（signedAttrs）"
            return result
        attr_map = {a["type"].native: a["values"] for a in sattrs}
        if attr_map.get("content_type") and attr_map["content_type"][0].native != "tst_info":
            result["signature"] = "failed"
            result["message"] = "签名属性中的内容类型不是 TSTInfo"
            return result
        import hashlib as _hashlib

        md_attr = attr_map.get("message_digest")
        if not md_attr or md_attr[0].native != _hashlib.new(digest_alg, tst_der).digest():
            result["signature"] = "failed"
            result["message"] = "签名属性中的 messageDigest 与 TSTInfo 不符"
            return result

        # ── 定位签名证书（issuer + serial）──
        sid = si["sid"]
        if sid.name != "issuer_and_serial_number":
            result["signature"] = "failed"
            result["message"] = f"不支持的签名者标识类型: {sid.name}"
            return result
        want_issuer = sid.chosen["issuer"].dump()
        want_serial = sid.chosen["serial_number"].native

        anchors, bundle_pool = _load_bundle()
        embedded = [c.chosen for c in sd["certificates"]] if sd["certificates"] else []
        search_pool = embedded + bundle_pool

        signer = next(
            (
                c
                for c in search_pool
                if c["tbs_certificate"]["issuer"].dump() == want_issuer and c.serial_number == want_serial
            ),
            None,
        )
        if signer is None:
            result["signature"] = "unknown_signer"
            result["message"] = "未找到签名者证书（令牌未内嵌且不在本地信任池），无法本地验签"
            return result
        result["signer"] = _cert_cn(signer)

        # ── 验签：签名覆盖 signedAttrs 的 DER（implicit [0] 还原为 SET OF）──
        raw = sattrs.dump()
        signed_der = b"\x31" + raw[1:]
        from cryptography import x509 as c_x509

        pub = c_x509.load_der_x509_certificate(signer.dump()).public_key()
        if not _verify_raw_signature(pub, si["signature"].native, signed_der, digest_alg, sig_alg):
            result["signature"] = "failed"
            result["message"] = "令牌签名验证失败"
            return result

        # ── 签名证书用途与有效期 ──
        try:
            eku = signer.extended_key_usage_value
            eku_list = eku.native if eku else []
        except Exception:
            eku_list = []
        if "time_stamping" not in eku_list:
            result["signature"] = "failed"
            result["message"] = "签名证书不具备时间戳用途（EKU）"
            return result
        if not _validity_covers(signer, gen_time):
            result["signature"] = "failed"
            result["message"] = "签名证书有效期不覆盖令牌签发时间"
            return result

        # ── 证书链：走内嵌 + 池，终止于 bundle 信任锚 ──
        if not anchors:
            result["signature"] = "error"
            result["message"] = "本地 TSA 信任锚缺失（resources/tsa_trust.pem），无法验证证书链"
            return result

        cur = signer
        for _depth in range(_MAX_CHAIN_DEPTH):
            cur_issuer = cur["tbs_certificate"]["issuer"].dump()
            anchor = next(
                (
                    a
                    for a in anchors
                    if a["tbs_certificate"]["subject"].dump() == cur_issuer
                    and _verify_cert_issued_by(cur.dump(), a.dump())
                ),
                None,
            )
            if anchor is not None:
                if not _validity_covers(anchor, gen_time):
                    result["signature"] = "failed"
                    result["message"] = "根证书有效期不覆盖令牌签发时间"
                    return result
                result["signature"] = "verified"
                result["chain_root"] = _cert_cn(anchor)
                result["message"] = f"签名与证书链验证通过（根: {result['chain_root']}）"
                return result

            parent = next(
                (
                    p
                    for p in search_pool
                    if p["tbs_certificate"]["subject"].dump() == cur_issuer
                    and p.dump() != cur.dump()
                    and _verify_cert_issued_by(cur.dump(), p.dump())
                ),
                None,
            )
            if parent is None or not _validity_covers(parent, gen_time):
                result["signature"] = "failed"
                result["message"] = f"证书链无法追溯到受信根（断于 {_cert_cn(cur)}）"
                return result
            cur = parent

        result["signature"] = "failed"
        result["message"] = "证书链过深，无法追溯到受信根"
        return result

    except ImportError as e:
        result["message"] = f"验签依赖缺失: {e}"
        return result
    except Exception as e:
        logger.warning("Token signature verification error: %s", e, exc_info=True)
        result["message"] = f"验签过程异常: {e}"
        return result
