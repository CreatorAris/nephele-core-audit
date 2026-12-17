"""
Nephele Workshop - Process Archive Local Verification
Developer: ArisFusion Studio

过程档案本地核验：在本机重算证据链并逐项比对，出结构化报告给核验弹窗
（与 verify.arisfusion.com 的浏览器端核验同一套证据模型）：

  1. 档案指纹 = SHA-256(session.json) vs archive.tsr 的 messageImprint
  2. 录像指纹 = SHA-256(master.mp4) vs session.json 封存的 master_sha256
  3. 跨场哈希链 = 每场 prev_sitting_sha256 vs 上一场档案指纹

master 哈希是 GB 级 IO，调用方必须放后台线程。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from . import archive

logger = logging.getLogger(__name__)


def verify_work_dir(work_dir: Path) -> dict:
    """逐场核验一幅作品的过程档案。返回：

    {
      "work_id": str,
      "verdict": "pass" | "partial" | "fail",
      "evidence_dir": str,
      "sittings": [{
        "sitting_id", "date", "fingerprint",
        "tsr_present": bool,
        "imprint_match": bool | None,   # None = 无令牌可比
        "issuer": str, "timestamp": str,
        "master_match": bool | None,    # None = master 文件缺失
        "chain": "genesis" | True | False,
      }, ...],
    }
    """
    work_dir = Path(work_dir)
    report: dict = {
        "work_id": work_dir.name,
        "verdict": "pass",
        "evidence_dir": str(work_dir),
        "sittings": [],
    }

    # 先把全作品的档案指纹算出来：合并过的作品内部有多条链（merge_works 不
    # 重排 prev，见那里的注释），逐场只跟"上一场"比会把两段都判成断裂。
    # 判据改成：本场声明的前驱必须真实存在于这幅作品内、且没被别人引用过。
    sittings = archive.work_sittings(work_dir)
    all_prints = {}
    for sdir in sittings:
        try:
            all_prints[sdir.name] = hashlib.sha256((sdir / archive.META_FILENAME).read_bytes()).hexdigest()
        except OSError as e:
            logger.warning("读档案失败 (%s): %s", sdir.name, e)
    known = set(all_prints.values())
    used: set = set()
    # 从别的作品移出来的段（archive.split_work）：头一场的 prev 指向老作品的
    # 末场，本作品内自然找不到。work.json 的 split_from 声明了来源，按段首
    # 处理——这是如实呈现"这段是从哪儿来的"，不是伪造连续性。
    split_heads = set()
    for batch in (archive.load_work(work_dir) or {}).get("split_from", []) or []:
        names = batch.get("sittings") or []
        if names:
            split_heads.add(str(names[0]))

    for sdir in sittings:
        meta = archive.load_session_meta(sdir) or {}
        meta_bytes = (sdir / archive.META_FILENAME).read_bytes()
        fingerprint = hashlib.sha256(meta_bytes).hexdigest()
        entry: dict = {
            "sitting_id": sdir.name,
            "date": str(meta.get("created_at") or "")[:10],
            "fingerprint": fingerprint,
            "tsr_present": False,
            "imprint_match": None,
            "issuer": "",
            "timestamp": "",
            "master_match": None,
            "video_cleaned": (sdir / archive.VIDEO_CLEANUP_FILENAME).is_file(),
            "video_enabled": meta.get("video_enabled", (meta.get("settings") or {}).get("video_enabled", True))
            is not False,
            "chain": None,
        }

        # 1) 档案指纹 vs TSA 令牌 imprint
        tsr = sdir / archive.TSR_FILENAME
        if tsr.exists():
            entry["tsr_present"] = True
            try:
                from tools.rights.tsa_client import TSAClient

                res = TSAClient(provider="digicert").verify_tsr(tsr, data=meta_bytes)
                entry["imprint_match"] = bool(res.get("valid"))
                entry["issuer"] = res.get("issuer") or ""
                entry["timestamp"] = str(res.get("timestamp") or "")
            except Exception as e:
                logger.warning("TSR 核验异常 (%s): %s", sdir.name, e)
                entry["imprint_match"] = False
        att = archive.load_attestation(sdir)
        if att:
            entry["timestamp"] = entry["timestamp"] or str(att.get("timestamp") or "")
            entry["issuer"] = entry["issuer"] or str(att.get("issuer") or "")

        # 2) 录像指纹
        expected_master = str(meta.get("master_sha256") or "")
        if expected_master and archive.master_path(sdir).exists():
            try:
                entry["master_match"] = archive.compute_master_sha256(sdir) == expected_master
            except OSError as e:
                logger.warning("master 哈希失败 (%s): %s", sdir.name, e)
                entry["master_match"] = False

        # 3) 跨场链（段首 = genesis；其余必须指向本作品内某一场且不重复引用）
        if "video_tracks" in meta:
            matches = {}
            for mode, track in archive.video_tracks(meta).items():
                try:
                    path = archive.video_track_path(sdir, track)
                    expected = track.get("master_sha256")
                    if entry["video_cleaned"] and not path.exists():
                        match = None
                    else:
                        match = path.exists() and archive.hash_file(path) == expected if expected else None
                    if track.get("status") != "ok":
                        entry["capture_incomplete"] = True
                    elif not expected:
                        match = False
                    if track.get("final_file"):
                        name = track["final_file"]
                        final_match = name in ("interface.final.png", "canvas.final.png") and archive.hash_file(
                            sdir / name
                        ) == track.get("final_sha256")
                        if not final_match:
                            match = False
                    matches[mode] = match
                except (OSError, ValueError):
                    matches[mode] = False
            entry["track_matches"] = matches
            if not matches or any(match is False for match in matches.values()):
                entry["master_match"] = False

        if meta.get("history_sha256"):
            entry["history_gaps"] = bool(meta.get("history_gaps"))
            try:
                entry["history_match"] = archive.hash_file(sdir / archive.HISTORY_FILENAME) == meta["history_sha256"]
            except OSError:
                entry["history_match"] = False

        prev_ref = meta.get("prev_sitting_sha256")
        if prev_ref is None or (sdir.name in split_heads and prev_ref not in known):
            entry["chain"] = "genesis"
        elif prev_ref in known and prev_ref not in used:
            entry["chain"] = True
            used.add(prev_ref)
        else:
            # 指向不存在的档案（前场被清理）或重复引用（分叉）都是断裂
            entry["chain"] = False

        report["sittings"].append(entry)

    fail = any(
        s["imprint_match"] is False
        or s["master_match"] is False
        or s["chain"] is False
        or s.get("history_match") is False
        for s in report["sittings"]
    )
    warn = any(
        not s["tsr_present"]
        or s.get("capture_incomplete")
        or s.get("history_gaps")
        or s["video_cleaned"]
        or (s["video_enabled"] and s["master_match"] is None)
        for s in report["sittings"]
    )
    if fail:
        report["verdict"] = "fail"
    elif warn or not report["sittings"]:
        report["verdict"] = "partial"
    return report


def attest_pending(work_dir: Path) -> int:
    """给还没有 TSA 令牌的坐画补签（用户显式重试，绕过进程内失败记忆）。
    返回本次成功补签的场数。"""
    done = 0
    for sdir in archive.work_sittings(Path(work_dir)):
        if (sdir / archive.TSR_FILENAME).exists():
            continue
        if archive.attest_session(sdir, force_retry=True) is not None:
            done += 1
    logger.info("[Archive] 补签完成 work=%s newly_attested=%d", Path(work_dir).name, done)
    return done
