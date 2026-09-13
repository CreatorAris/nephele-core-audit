"""
Nephele Workshop - RFC 3161 Time Stamp Authority (TSA) 客户端
支持 FreeTSA 和其他 RFC 3161 兼容的时间戳服务

Developer: ArisFusion Studio
"""

import hashlib
import time
from pathlib import Path
from typing import Dict, List, Optional
from datetime import datetime

# 禁用 SSL 警告（仅用于兼容性，不影响安全性）
try:
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    pass

try:
    import rfc3161ng

    RFC3161_AVAILABLE = True
except ImportError:
    RFC3161_AVAILABLE = False


class TSAClient:
    """
    RFC 3161 时间戳服务客户端

    支持的服务：
    - FreeTSA (https://freetsa.org/tsr) - 免费，无需注册
    - DigiCert (http://timestamp.digicert.com)
    - IdenTrust (http://timestamp.identrust.com)
    - 其他 RFC 3161 兼容服务
    """

    # 预定义的 TSA 服务提供商
    PROVIDERS = {
        "freetsa": {
            "name": "FreeTSA",
            "url": "https://freetsa.org/tsr",
            "hashname": "sha256",
            "description": "免费时间戳服务，国际标准 RFC 3161",
            "requires_auth": False,
            "legal_strength": 3,  # 1-5 评分
            "price": 0,
        },
        "digicert": {
            "name": "DigiCert",
            "url": "http://timestamp.digicert.com",
            "hashname": "sha256",
            "description": "DigiCert 免费时间戳服务",
            "requires_auth": False,
            "legal_strength": 4,
            "price": 0,
        },
        "identrust": {
            "name": "IdenTrust",
            "url": "http://timestamp.identrust.com",
            "hashname": "sha256",
            "description": "IdenTrust 免费时间戳服务",
            "requires_auth": False,
            "legal_strength": 4,
            "price": 0,
        },
    }

    def __init__(
        self, provider: str = "freetsa", custom_url: Optional[str] = None, hashname: str = "sha256", timeout: int = 30
    ):
        """
        初始化 TSA 客户端

        Args:
            provider: 预定义的服务提供商名称 ('freetsa', 'digicert', 'identrust')
            custom_url: 自定义 TSA URL（如果指定，则忽略 provider）
            hashname: 哈希算法 ('sha256', 'sha512' 等)
            timeout: 请求超时时间（秒）
        """
        if not RFC3161_AVAILABLE:
            raise ImportError("rfc3161ng 库未安装。请运行: pip install rfc3161ng")

        if custom_url:
            self.url = custom_url
            self.provider_name = "Custom TSA"
            self.provider_key = None
        elif provider in self.PROVIDERS:
            config = self.PROVIDERS[provider]
            self.url = config["url"]
            self.provider_name = config["name"]
            self.provider_key = provider
            hashname = config["hashname"]
        else:
            raise ValueError(f"未知的 TSA 提供商: {provider}。支持的提供商: {', '.join(self.PROVIDERS.keys())}")

        self.hashname = hashname
        self.timeout = timeout

        # 初始化 rfc3161ng 时间戳器
        # 注意：某些环境可能遇到 SSL 握手问题，这是正常的
        # 我们的设计会自动降级到本地哈希
        try:
            # include_tsa_certificate (certReq)：令牌必须自带签名证书链，
            # 否则验证方（尤其 verify.arisfusion.com 拿到的孤令牌）无从验签
            self.stamper = rfc3161ng.RemoteTimestamper(
                url=self.url, hashname=self.hashname, timeout=self.timeout, include_tsa_certificate=True
            )
        except Exception as e:
            # 如果初始化失败，记录错误但不抛出异常
            # 后续调用时会返回失败状态
            self.stamper = None
            self._init_error = str(e)

    FAILOVER_ORDER: List[str] = ["digicert", "freetsa", "identrust"]

    def _call_with_retry(self, hash_bytes: bytes, max_retries: int = 3) -> bytes:
        """
        带指数退避和提供商故障转移的 TSA 调用

        Args:
            hash_bytes: 要签名的哈希值（二进制）
            max_retries: 每个提供商的最大重试次数

        Returns:
            TSR 令牌（二进制）

        Raises:
            Exception: 所有提供商均失败
        """
        # 构建尝试顺序：当前提供商优先，然后是其他提供商
        providers_to_try = []
        if self.provider_key:
            providers_to_try.append(self.provider_key)
            for p in self.FAILOVER_ORDER:
                if p != self.provider_key:
                    providers_to_try.append(p)
        else:
            # 自定义 URL，无故障转移
            providers_to_try = [None]

        last_error = None
        for provider_key in providers_to_try:
            if provider_key is not None:
                config = self.PROVIDERS[provider_key]
                url = config["url"]
                hashname = config["hashname"]
                provider_name = config["name"]
            else:
                url = self.url
                hashname = self.hashname
                provider_name = self.provider_name

            for attempt in range(max_retries):
                try:
                    stamper = rfc3161ng.RemoteTimestamper(
                        url=url, hashname=hashname, timeout=self.timeout, include_tsa_certificate=True
                    )
                    tsr_token = stamper(digest=hash_bytes)
                    # 成功后更新当前提供商信息
                    if provider_key is not None:
                        self.provider_name = provider_name
                        self.provider_key = provider_key
                        self.url = url
                        self.stamper = stamper
                    return tsr_token
                except Exception as e:
                    last_error = e
                    if attempt < max_retries - 1:
                        time.sleep(2**attempt)

        raise Exception(
            f"所有 TSA 提供商均失败 (尝试: {', '.join(p or 'custom' for p in providers_to_try)}): {last_error}"
        )

    def timestamp_data(self, data: bytes) -> bytes:
        """
        对原始数据生成时间戳

        Args:
            data: 要加时间戳的数据（二进制）

        Returns:
            TSR (Time-Stamp Response) 二进制令牌

        Raises:
            Exception: 时间戳请求失败
        """
        try:
            # 计算数据的哈希值
            hash_obj = hashlib.new(self.hashname)
            hash_obj.update(data)
            data_hash = hash_obj.digest()

            # 调用 TSA 服务获取时间戳（带重试和故障转移）
            tsr_token = self._call_with_retry(data_hash)

            return tsr_token
        except Exception as e:
            raise Exception(f"时间戳请求失败: {str(e)}")

    def timestamp_file(self, file_path: Path, output_path: Optional[Path] = None) -> Dict:
        """
        为文件生成时间戳（流式处理，不将整个文件载入内存）

        Args:
            file_path: 要加时间戳的文件路径
            output_path: TSR 文件输出路径（可选，默认为 file_path.tsr）

        Returns:
            包含时间戳信息的字典
        """
        file_path = Path(file_path)

        if not file_path.exists():
            return {"success": False, "message": f"文件不存在: {file_path}"}

        try:
            # 流式计算文件哈希（8KB 分块，避免大文件内存溢出）
            hash_obj = hashlib.new(self.hashname)
            with open(file_path, "rb") as f:
                while True:
                    chunk = f.read(8192)
                    if not chunk:
                        break
                    hash_obj.update(chunk)

            file_hash = hash_obj.hexdigest()

            # 确定输出路径
            if output_path is None:
                output_path = file_path.parent / f"{file_path.stem}.tsr"
            else:
                output_path = Path(output_path)

            # 委托给 timestamp_hash（处理 TSA 调用、重试和文件写入）
            result = self.timestamp_hash(file_hash, output_path)

            # 确保返回文件哈希
            if result.get("success"):
                result["hash"] = file_hash

            return result

        except Exception as e:
            return {"success": False, "message": f"时间戳生成失败: {str(e)}"}

    def timestamp_hash(self, hash_value: str, output_path: Path) -> Dict:
        """
        为已知的哈希值生成时间戳（用于 Merkle Root 等场景）

        Args:
            hash_value: 十六进制哈希值字符串
            output_path: TSR 文件输出路径

        Returns:
            包含时间戳信息的字典
        """
        try:
            # 将十六进制哈希值转换为二进制
            hash_bytes = bytes.fromhex(hash_value)

            # 获取时间戳令牌（带重试和故障转移）
            tsr_token = self._call_with_retry(hash_bytes)

            # 保存 TSR 文件
            output_path = Path(output_path)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, "wb") as f:
                f.write(tsr_token)

            # 从 TSR 令牌中提取 TSA 认证时间（而非本机时钟）
            tsa_timestamp = datetime.now().isoformat()  # fallback
            tsa_issuer = self.provider_name
            try:
                from asn1crypto import tsp, cms

                # Try TimeStampResp first, then ContentInfo
                signed_data = None
                try:
                    ts_resp = tsp.TimeStampResp.load(tsr_token)
                    signed_data = ts_resp["time_stamp_token"]["content"]
                except (ValueError, KeyError, TypeError):
                    try:
                        ci = cms.ContentInfo.load(tsr_token)
                        if ci["content_type"].native == "signed_data":
                            signed_data = ci["content"]
                    except (ValueError, KeyError, TypeError):
                        pass

                if signed_data:
                    tst_info = signed_data["encap_content_info"]["content"].parsed
                    gen_time = tst_info["gen_time"].native
                    if gen_time:
                        tsa_timestamp = gen_time.isoformat()

                    # Extract issuer CN from signer info
                    try:
                        signer_infos = signed_data["signer_infos"]
                        if signer_infos:
                            sid = signer_infos[0]["sid"]
                            if sid.name == "issuer_and_serial_number":
                                for rdn in sid.chosen["issuer"].chosen:
                                    for attr in rdn:
                                        if attr["type"].dotted == "2.5.4.3":
                                            tsa_issuer = attr["value"].native
                                            break
                    except (KeyError, IndexError, ValueError):
                        pass
            except ImportError:
                pass  # asn1crypto not available, use fallback values

            return {
                "success": True,
                "timestamp": tsa_timestamp,
                "hash": hash_value,
                "issuer": tsa_issuer,
                "tsr_path": str(output_path),
                "algorithm": self.hashname.upper(),
                "message": f"时间戳生成成功，TSR 文件: {output_path.name}",
            }

        except Exception as e:
            return {"success": False, "message": f"时间戳生成失败: {str(e)}"}

    def verify_tsr(
        self,
        tsr_path: Path,
        data: Optional[bytes] = None,
        digest: Optional[bytes] = None,
    ) -> Dict:
        """
        验证 TSR 时间戳令牌

        Args:
            tsr_path: TSR 文件路径
            data: 原始数据（可选，库内部计算哈希后比对）
            digest: 预计算的哈希值（可选，直接与 TSR 中记录的哈希比对）
                    data 和 digest 二选一；都不传则仅验证 TSR 结构

        Returns:
            验证结果字典，包含 'valid', 'message', 'issuer' 等字段。
            当 data/digest 未提供时，结果包含 'partial_verification': True 标志。
        """
        tsr_path = Path(tsr_path)

        if not tsr_path.exists():
            return {"valid": False, "message": f"TSR 文件不存在: {tsr_path}"}

        try:
            with open(tsr_path, "rb") as f:
                tsr_token = f.read()

            if digest is None and data is None:
                # 结构验证：无原始数据时，验证 TSR 文件结构有效性
                return self._verify_tsr_structure(tsr_token)

            # messageImprint 比对走 asn1crypto 自解析。不用 rfc3161ng.check_timestamp：
            # 它默认 sha1、且对 DigiCert 令牌在 load_certificate 处抛 TypeError，
            # 带 data/digest 的验证路径实际从未工作过。
            info = self._extract_tst_info(tsr_token)
            if info is None:
                res = self._verify_tsr_structure(tsr_token)
                res["valid"] = False
                res["message"] = "无法解析时间戳令牌中的 messageImprint"
                return res
            hashname, hashed_message, gen_time = info

            if digest is None:
                digest = hashlib.new(hashname, data).digest()
            if digest != hashed_message:
                return {"valid": False, "message": "时间戳验证失败：哈希值不匹配"}

            # 完整性通过后必须验签——messageImprint 比对只防误改，不防伪造：
            # 自造令牌可以写任意哈希和时间。签名+证书链才把令牌钉到真实 TSA。
            from .tsa_verify import verify_token_signature

            sig = verify_token_signature(tsr_token)
            base = {
                "issuer": self._extract_issuer_from_tsr(tsr_token),
                "algorithm": hashname.upper(),
                "timestamp": gen_time.isoformat() if gen_time else "",
                "signature": sig["signature"],
                "signer": sig.get("signer"),
                "chain_root": sig.get("chain_root"),
            }
            if sig["signature"] == "verified":
                return {
                    "valid": True,
                    "message": f"时间戳验证通过（数据完整性、TSA 签名与证书链均已确认，根: {sig['chain_root']}）",
                    **base,
                }
            if sig["signature"] == "unknown_signer":
                return {
                    "valid": False,
                    "message": "数据完整性匹配，但无法本地验证 TSA 签名（未知签发者）。"
                    "可用 openssl ts -verify 独立验证该令牌。",
                    **base,
                }
            return {
                "valid": False,
                "message": f"时间戳验证失败：{sig['message']}",
                **base,
            }

        except Exception as e:
            return {"valid": False, "message": f"时间戳验证失败: {str(e)}"}

    def _extract_tst_info(self, tsr_token: bytes):
        """从 TSR/令牌中解出 (hash 算法名, messageImprint 哈希, 签发时间)。
        兼容 TimeStampResp 与裸 ContentInfo/SignedData 两种落盘格式；
        解析失败返回 None。"""
        try:
            from asn1crypto import cms, tsp

            signed_data = None
            try:
                ts_resp = tsp.TimeStampResp.load(tsr_token)
                signed_data = ts_resp["time_stamp_token"]["content"]
            except (ValueError, KeyError, TypeError):
                try:
                    ci = cms.ContentInfo.load(tsr_token)
                    if ci["content_type"].native == "signed_data":
                        signed_data = ci["content"]
                except (ValueError, KeyError, TypeError):
                    pass
            if signed_data is None:
                return None

            econtent = signed_data["encap_content_info"]["content"]
            tst = None
            if isinstance(econtent, tsp.TSTInfo):
                tst = econtent
            else:
                try:
                    parsed = econtent.parsed
                    if isinstance(parsed, tsp.TSTInfo):
                        tst = parsed
                except (ValueError, AttributeError):
                    pass
                if tst is None:
                    raw = econtent.native
                    if isinstance(raw, bytes):
                        tst = tsp.TSTInfo.load(raw)
            if tst is None:
                return None

            imprint = tst["message_imprint"]
            hashname = imprint["hash_algorithm"]["algorithm"].native
            hashed_message = imprint["hashed_message"].native
            gen_time = None
            try:
                gen_time = tst["gen_time"].native
            except (ValueError, KeyError):
                pass
            return hashname, hashed_message, gen_time
        except Exception:
            return None

    def _extract_issuer_from_tsr(self, tsr_token: bytes) -> str:
        """Extract the actual issuer CN from a TSR token using asn1crypto.

        Falls back to self.provider_name if parsing fails or asn1crypto
        is unavailable.  This ensures verify_tsr() reports the real issuer
        even after failover to a different TSA provider.
        """
        try:
            from asn1crypto import tsp, cms

            signed_data = None
            try:
                ts_resp = tsp.TimeStampResp.load(tsr_token)
                signed_data = ts_resp["time_stamp_token"]["content"]
            except (ValueError, KeyError, TypeError):
                try:
                    ci = cms.ContentInfo.load(tsr_token)
                    if ci["content_type"].native == "signed_data":
                        signed_data = ci["content"]
                except (ValueError, KeyError, TypeError):
                    pass

            if signed_data:
                signer_infos = signed_data["signer_infos"]
                if signer_infos:
                    sid = signer_infos[0]["sid"]
                    if sid.name == "issuer_and_serial_number":
                        for rdn in sid.chosen["issuer"].chosen:
                            for attr in rdn:
                                if attr["type"].dotted == "2.5.4.3":  # CN
                                    return attr["value"].native
        except (ImportError, Exception):
            pass

        return self.provider_name

    def _verify_tsr_structure(self, tsr_token: bytes) -> Dict:
        """验证 TSR 令牌的结构 + TSA 签名与证书链（不验证数据完整性——
        无原始数据可比时，签名仍是自包含可验的）"""
        if len(tsr_token) < 20:
            return {"valid": False, "message": "TSR 文件过小，可能已损坏"}

        if tsr_token[0] != 0x30:
            return {"valid": False, "message": "TSR 文件不是有效的 ASN.1 DER 格式"}

        try:
            from asn1crypto import tsp

            try:
                ts_resp = tsp.TimeStampResp.load(tsr_token)
                status = ts_resp["status"]["status"].native
                if status not in ("granted", "granted_with_mods"):
                    return {"valid": False, "message": f"TSR 状态异常: {status}"}
            except (ValueError, KeyError, TypeError):
                pass  # 裸 ContentInfo/SignedData 格式，交给验签统一解析
        except ImportError:
            return {"valid": False, "message": "asn1crypto 不可用，无法验证时间戳"}

        from .tsa_verify import load_signed_data, verify_token_signature

        if load_signed_data(tsr_token) is None:
            return {"valid": False, "message": "无法解析 TSR 结构"}

        sig = verify_token_signature(tsr_token)
        base = {
            "issuer": self._extract_issuer_from_tsr(tsr_token),
            "signature": sig["signature"],
            "signer": sig.get("signer"),
            "chain_root": sig.get("chain_root"),
            "partial_verification": True,
        }
        if sig["signature"] == "verified":
            return {
                "valid": True,
                "message": f"TSA 签名与证书链验证通过（根: {sig['chain_root']}；未比对原始文件）",
                **base,
            }
        if sig["signature"] == "unknown_signer":
            return {
                "valid": False,
                "message": "无法本地验证 TSA 签名（未知签发者）。可用 openssl ts -verify 独立验证该令牌。",
                **base,
            }
        return {"valid": False, "message": f"时间戳验证失败：{sig['message']}", **base}

    @classmethod
    def get_provider_info(cls, provider: str) -> Optional[Dict]:
        """获取预定义服务提供商的信息"""
        return cls.PROVIDERS.get(provider)

    @classmethod
    def list_providers(cls) -> Dict[str, Dict]:
        """列出所有预定义的服务提供商"""
        return cls.PROVIDERS.copy()
