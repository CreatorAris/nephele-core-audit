"""
Nephele Workshop - Process Recorder Work/Sitting Archive
Developer: ArisFusion Studio

过程档案存储层。两层模型：

  作品 Work（一幅画，可跨多天）
    └── 坐画 Sitting（一次录制会话）

recordings/
  <work_id>/                 ← 作品目录（w_ 前缀）
    work.json                ← 可变清单：状态(open|done)、坐画列表。非证据。
    <sitting_id>/            ← 每场坐画
      master.mp4             ← 该场真源（fragmented mp4，中断后验证完整分片），冻结后不再写
      session.json           ← 不可变事实 + work_id + prev_sitting_sha256（哈希链）
      archive.tsr / attestation.json   ← RFC 3161 时间戳（每场独立签）
      final.png / snap_*.png / times.log / pending.json(录制中)

证据模型：每场 session.json 独立 TSA 签章，且引用上一场的档案指纹 ——
跨天的时间戳链证明作画进程的先后顺序，篡改/插队任何一场都会断链。
work.json 只是操作性清单，证据永远是被签章的 session.json 链。

生命周期：绝不自动删除。容量上限（可配，默认 20 GiB）只用于超限提醒，
清理只能由用户在历史侧栏手动逐幅删（delete_work）。
崩溃恢复：pending.json + times.log + fragmented master → recover_orphan_sittings。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
import time
import threading
from collections import deque
from functools import wraps
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

WORK_FILENAME = "work.json"
MASTER_FILENAME = "master.mp4"
META_FILENAME = "session.json"
HISTORY_FILENAME = "history.jsonl"
# 记录卡偏好（裁剪框等）。操作性数据 —— 绝不能进 session.json：
# 它是哈希链真源（compute_archive_sha256 直接哈希），写入即断链。
CARD_PREFS_FILENAME = "card_prefs.json"
PENDING_FILENAME = "pending.json"  # 开录时落，finalize 删；崩溃恢复的设置原料
TIMES_JOURNAL_FILENAME = "times.log"  # 逐笔时间戳日志（崩溃恢复的时间原料）
FINAL_PNG_FILENAME = "final.png"  # 成品帧（master 末帧）缓存，战绩卡/缩略图用
FRAME_THUMBS_DIRNAME = "frame_thumbs"  # 选帧网格的小图缓存（可随时删，重建即可）
TSR_FILENAME = "archive.tsr"  # RFC 3161 时间戳令牌（对 session.json 签发）
ATTESTATION_FILENAME = "attestation.json"  # 时间戳元数据（签发者/时间/指纹）
VIDEO_CLEANUP_FILENAME = "video_cleanup.json"  # 用户清理视频的操作记录，不改封存事实
META_VERSION = 3  # 3 = final_frame_fingerprint sealed into the attested meta
ACTIVITY_META_VERSION = 4  # 4 = activity timestamps independent of optional video
WORK_PREFIX = "w_"

# 作品名只是 work.json 里的可变展示字段（目录名恒为 w_<时间戳>），
# 重命名不动任何已封存字节，哈希链不受影响。
MAX_WORK_TITLE_LEN = 60
MAX_WORK_GROUP_LEN = 83

# master 编码参数：近无损、恒定帧率。只有我们自己解码 master，
# 不用迁就播放器兼容性（yuv444p 需要 High 4:4:4 profile）。
MASTER_FPS = 30
MASTER_CRF = 16
MASTER_PIX_FMT = "yuv444p"

# 容量上限只做提醒，绝不自动删档案——过程档案是存证真源，静默清理
# 等于替画师销毁证据。上限用户可配，存 recordings 根下的 archive_config.json。
DEFAULT_MAX_TOTAL_BYTES = 20 * 1024**3  # 20 GiB
ARCHIVE_CONFIG_FILENAME = "archive_config.json"

# 本进程进行中的坐画：录制期间 pending+master+times.log 三件俱全、无
# session.json —— 与硬崩溃孤儿一模一样。恢复扫描必须跳过它们，否则活坐画
# 被提前冻结，正常停录重冻结时 prev 会指向自己旧版本的指纹（自引用断链）。
_ACTIVE_SITTINGS: set = set()
_MISSING_TSR_LOGGED: dict[str, tuple[str, ...]] = {}
_RECOVERY_SCAN_LOCK = threading.Lock()
_RECOVERY_REQUESTED = threading.Event()
_ARCHIVE_STATE_LOCK = threading.RLock()
_RECOVERING_SITTINGS: set = set()
_RECOVERY_VERSION = 3
_RECOVERY_ACKNOWLEDGED: set[tuple] = set()


def _archive_mutation(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        with _ARCHIVE_STATE_LOCK:
            return func(*args, **kwargs)

    return guarded


def _sitting_key(sitting_dir: Path) -> str:
    """标记集合的键：resolve 归一（续录路径经 resolve、扫描路径没有）。"""
    try:
        return str(Path(sitting_dir).resolve())
    except OSError:
        return str(Path(sitting_dir))


class RecoveryRequiredError(ValueError):
    """New recording must wait for recovery or an explicit new-work decision."""

    error_code = "recorder_recovery_required"
    code = error_code


def pending_recovery_sittings() -> list[Path]:
    """Find unfinished records without reading or decoding video."""
    root = recordings_root()
    if not root.exists():
        return []
    pending = []
    for work in root.iterdir():
        if not work.name.startswith(WORK_PREFIX) or not work.is_dir():
            continue
        for sitting in work.iterdir():
            if (
                sitting.is_dir()
                and _sitting_key(sitting) not in _ACTIVE_SITTINGS
                and (sitting / PENDING_FILENAME).is_file()
                and not (sitting / META_FILENAME).exists()
            ):
                pending.append(sitting)
    return pending


def _pending_identity(sitting: Path) -> tuple:
    files = []
    for name in (
        PENDING_FILENAME,
        MASTER_FILENAME,
        TIMES_JOURNAL_FILENAME,
        "interface.mp4",
        "canvas.mp4",
        "interface.failed.mp4",
        "canvas.failed.mp4",
        "master.recovered.mp4",
        "interface.recovered.mp4",
        "canvas.recovered.mp4",
        "interface.times.log",
        "events.log",
    ):
        try:
            stat = (sitting / name).stat()
            files.append((name, stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            files.append((name, None, None))
    return _sitting_key(sitting), tuple(files)


def _pending_record_digest(sitting: Path) -> str:
    path = sitting / PENDING_FILENAME
    try:
        pending = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return hash_file(path)
    if not isinstance(pending, dict):
        return hash_file(path)
    payload = {key: value for key, value in pending.items() if key != "recovery"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _pending_recovery_detail(sitting: Path) -> dict:
    detail = {
        "work_id": sitting.parent.name,
        "sitting_id": sitting.name,
        "title": "",
        "started_at": 0,
        "state": "pending",
        "reasons": [],
    }
    try:
        pending = json.loads((sitting / PENDING_FILENAME).read_text(encoding="utf-8"))
        if not isinstance(pending, dict):
            raise ValueError("Invalid pending metadata")
        diagnostic = pending.get("recovery") or {}
        if not isinstance(diagnostic, dict):
            raise ValueError("Invalid recovery metadata")
        if diagnostic.get("state") in ("retry", "unavailable"):
            detail["state"] = diagnostic["state"]
        reasons = diagnostic.get("reasons", [])
        if isinstance(reasons, list):
            detail["reasons"] = [reason for reason in reasons if isinstance(reason, str)]
        started = pending.get("started_at")
        if isinstance(started, (int, float)) and math.isfinite(started):
            detail["started_at"] = started
    except (OSError, ValueError):
        detail.update(state="unavailable", reasons=["pending_metadata_invalid"])
    work = load_work(sitting.parent)
    if isinstance(work, dict):
        detail["title"] = str(work.get("title") or "")
    else:
        detail.update(state="unavailable", reasons=["work_metadata_invalid"])
    return detail


def recovery_diagnostics(limit: int = 20) -> dict:
    """Metadata-only feedback snapshot; omit titles, local paths and raw error text."""
    pending = pending_recovery_sittings()
    known_reasons = {
        "missing_work_entry",
        "invalid_continuation",
        "later_sealed_sitting",
        "earlier_pending_sitting",
        "journal_mapping_invalid",
        "no_journal_frames",
        "invalid_fps",
        "empty_media",
        "decode_or_timeline_invalid",
        "source_missing",
        "ffmpeg_unavailable",
        "source_changed",
        "candidate_conflict",
        "candidate_validation_failed",
        "remux_failed",
        "timeout",
        "media_io",
        "probe_output",
        "pending_metadata_invalid",
        "work_metadata_invalid",
    }
    items = []
    for sitting in sorted(pending)[: max(0, min(limit, 100))]:
        detail = _pending_recovery_detail(sitting)
        items.append(
            {
                "work_id_hash": hashlib.sha256(detail["work_id"].encode("utf-8")).hexdigest()[:24],
                "sitting_id_hash": hashlib.sha256(detail["sitting_id"].encode("utf-8")).hexdigest()[:24],
                "state": detail["state"],
                "reasons": sorted({reason if reason in known_reasons else "unknown" for reason in detail["reasons"]}),
            }
        )
    return {"count": len(pending), "items": items, "truncated": len(pending) > len(items)}


def recording_recovery_status(work_id: Optional[str] = None) -> dict:
    """Shared start gate; only an explicit risk decision can bypass unfinished records."""
    if _RECOVERY_REQUESTED.is_set() or _RECOVERY_SCAN_LOCK.locked():
        return {"blocked": True, "state": "recovering", "count": 0}
    try:
        pending = pending_recovery_sittings()
        identities = [_pending_identity(sitting) for sitting in pending]
        unacknowledged = [
            s for s, identity in zip(pending, identities, strict=True) if identity not in _RECOVERY_ACKNOWLEDGED
        ]
        revision = hashlib.sha256(
            json.dumps([_sitting_key(recordings_root()), sorted(identities)]).encode("utf-8")
        ).hexdigest()
        return {
            "blocked": bool(unacknowledged),
            "state": "pending" if pending else "ready",
            "count": len(pending),
            "work_ids": sorted({sitting.parent.name for sitting in unacknowledged}),
            "allowed_work_ids": sorted({s.parent.name for s in pending} - {s.parent.name for s in unacknowledged}),
            "revision": revision,
            "items": [_pending_recovery_detail(sitting) for sitting in pending],
        }
    except OSError:
        logger.exception("[Archive] Cannot inspect unfinished recordings")
        return {"blocked": True, "state": "error", "count": 0}


def acknowledge_pending_recovery(expected_revision: Optional[str] = None) -> dict:
    """Keep every original and allow recording after the user accepts the risk."""
    with _ARCHIVE_STATE_LOCK:
        if _RECOVERY_REQUESTED.is_set() or _RECOVERY_SCAN_LOCK.locked():
            raise RecoveryRequiredError("正在恢复未完成的记录，请稍候")
        state = recording_recovery_status()
        if state["state"] == "error" or (expected_revision is not None and state.get("revision") != expected_revision):
            raise RecoveryRequiredError("待恢复记录已变化，请重新检查后选择")
        _RECOVERY_ACKNOWLEDGED.update(_pending_identity(s) for s in pending_recovery_sittings())
        return recording_recovery_status()


def discard_pending_recovery(expected_revision: str) -> dict:
    """Discard only the unfinished records explicitly confirmed by the user."""
    with _ARCHIVE_STATE_LOCK:
        state = recording_recovery_status()
        if state.get("revision") != expected_revision or not expected_revision or state["state"] != "pending":
            raise RecoveryRequiredError("待恢复记录已变化，请重新检查后选择")
        pending = pending_recovery_sittings()
        if _ACTIVE_SITTINGS or _RECOVERING_SITTINGS:
            raise RecoveryRequiredError("记录正在处理中，请稍候")
        for sitting in pending:
            if load_work(sitting.parent) is None:
                raise RecoveryRequiredError("作品清单无法读取，请保留原件并重试")
        for sitting in pending:
            if not _remove_dir(sitting):
                raise OSError("未能丢弃未恢复的记录，请重试")
            work = load_work(sitting.parent)
            work["sittings"] = [name for name in work.get("sittings", []) if name != sitting.name]
            _save_work(sitting.parent, work)
        return recording_recovery_status()


def require_recovery_before_recording(work_id: Optional[str] = None) -> None:
    if recording_recovery_status(work_id)["blocked"]:
        raise RecoveryRequiredError("有未完成的记录，请先到过程记录中恢复后再开始录制")


def _default_recordings_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "Nephele" / "recordings"
    return Path.home() / ".nephele" / "recordings"


def _root_override_path() -> Path:
    """根目录重定向指针文件。放默认根的**外面**（archive_config.json 在根
    里面，指针不能也放里面——鸡生蛋）。"""
    return _default_recordings_root().parent / "recordings_root.json"


_root_cache: Optional[Path] = None

MOVE_PENDING_FILENAME = "recordings_move_pending.json"
PENDING_MOVE_MESSAGE = "档案迁移尚未完成，请先继续迁移后再开始记录"


def _move_pending_path() -> Path:
    return _root_override_path().parent / MOVE_PENDING_FILENAME


def get_pending_move() -> Optional[dict]:
    """Return the unfinished move for the current source, ignoring completed stale markers."""
    try:
        p = _move_pending_path()
        if p.is_file():
            with open(p, encoding="utf-8") as f:
                pending = json.load(f) or None
            if isinstance(pending, dict) and pending.get("old"):
                if Path(pending["old"]).resolve() != recordings_root().resolve():
                    return None
            return pending
    except Exception:
        logger.warning("[Archive] 迁移标记读取失败", exc_info=True)
    return None


def recordings_root() -> Path:
    """档案根目录：默认 %LOCALAPPDATA%/Nephele/recordings（无则回退
    ~/.nephele），可被 recordings_root.json 指针重定向（C 盘吃紧时挪去别的盘）。"""
    global _root_cache
    if _root_cache is not None:
        return _root_cache
    root = _default_recordings_root()
    try:
        p = _root_override_path()
        if p.is_file():
            with open(p, encoding="utf-8") as f:
                override = (json.load(f) or {}).get("root") or ""
            if override:
                root = Path(override)
    except Exception:
        logger.warning("[Archive] 根目录指针读取失败，回退默认位置", exc_info=True)
    _root_cache = root
    return root


#: Windows/Explorer 自动生成的目录元数据，迁移时既不算冲突也不搬运。
_OS_FOLDER_METADATA = frozenset({"desktop.ini", "thumbs.db", ".ds_store"})
_SESSION_DIR_RE = re.compile(r"\d{8}_\d{6}(?:_\d+)?")


def _is_volume_root(path: Path) -> bool:
    resolved = path.resolve()
    return resolved == resolved.parent


def _is_archive_entry(path: Path) -> bool:
    """Recognize archive children without probing unrelated directories."""
    is_config = path.name == ARCHIVE_CONFIG_FILENAME or bool(re.fullmatch(r"绘画统计快照_\d{8}\.json", path.name))
    is_work = path.name.startswith(WORK_PREFIX)
    is_session = bool(_SESSION_DIR_RE.fullmatch(path.name))
    if not (is_config or is_work or is_session):
        return False
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if is_config:
        return stat.S_ISREG(info.st_mode)
    if not stat.S_ISDIR(info.st_mode):
        return False
    markers = (WORK_FILENAME,) if is_work else (META_FILENAME, PENDING_FILENAME)
    return any((path / name).is_file() for name in markers)


class _ArchiveMoveProgress:
    def __init__(self, callback: Callable[[dict], None]) -> None:
        self.callback: Optional[Callable[[dict], None]] = callback
        self.bytes_done = 0
        self.bytes_total = 0
        self.items_done = 0
        self.items_total = 0
        self.current_file = ""
        self._last_emit = 0.0

    def emit(self, phase: str, *, force: bool = False) -> None:
        now = time.monotonic()
        if not self.callback or (not force and now - self._last_emit < 0.1):
            return
        self._last_emit = now
        try:
            self.callback(
                {
                    "phase": phase,
                    "bytes_done": self.bytes_done,
                    "bytes_total": self.bytes_total,
                    "items_done": self.items_done,
                    "items_total": self.items_total,
                    "current_file": self.current_file,
                }
            )
        except Exception:
            logger.warning("[Archive] Progress callback failed", exc_info=True)
            self.callback = None

    def copy_file(self, src: str, dst: str) -> str:
        self.current_file = Path(src).name
        self.emit("moving")
        with open(src, "rb") as source, open(dst, "xb") as target:
            while chunk := source.read(4 * 1024 * 1024):
                target.write(chunk)
                self.bytes_done += len(chunk)
                self.emit("moving")
        shutil.copystat(src, dst)
        return dst


def _archive_move_size(path: Path) -> int:
    if not path.is_dir():
        return path.stat().st_size

    def fail(error: OSError) -> None:
        raise error

    return sum(
        (Path(parent) / name).lstat().st_size for parent, _, files in os.walk(path, onerror=fail) for name in files
    )


@_archive_mutation
def set_recordings_root(new_root: str, on_progress: Optional[Callable[[dict], None]] = None) -> dict:
    """更改档案根目录并迁移既有档案（跨盘 = 复制后删除，shutil.move 语义）。

    不覆盖：目标里已有同名条目直接失败，档案是存证真源，宁可失败不可静默合并。
    调用方负责保证没有录制在进行中。
    """
    global _root_cache
    progress = _ArchiveMoveProgress(on_progress) if on_progress else None
    if progress:
        progress.emit("preparing", force=True)
    try:
        new = Path(new_root).expanduser()
        if not new_root.strip() or not new.is_absolute():
            return {"success": False, "message": "请选择完整的档案文件夹路径"}
        new = new.resolve()
        old = recordings_root().resolve()
        if _is_volume_root(new):
            return {"success": False, "message": "不能将磁盘根目录用作档案位置，请新建一个专用文件夹"}
        if new == old:
            return {"success": True, "message": "位置未变", "root": str(old), "moved": 0}
        pending = get_pending_move()
        if pending and Path(pending["old"]).resolve() == old:
            previous_target = Path(pending["new"]).resolve()
            if previous_target != old and new != previous_target:
                return {
                    "success": False,
                    "message": f"上次迁移尚未完成，请先选择原目标继续：{previous_target}",
                    "moved": 0,
                }
        # A previously selected volume root can recover into its own dedicated folder.
        if old.is_relative_to(new) or (new.is_relative_to(old) and not _is_volume_root(old)):
            return {"success": False, "message": "新旧目录存在包含关系，请选择独立目录"}
        entries = [child for child in sorted(old.iterdir()) if _is_archive_entry(child)] if old.exists() else []
        if any(new.is_relative_to(child) for child in entries):
            return {"success": False, "message": "目标位于现有录制档案内，请选择独立文件夹"}
        if new.exists():
            for child in new.iterdir():
                if child.name.lower() not in _OS_FOLDER_METADATA and not _is_archive_entry(child):
                    return {"success": False, "message": f"目标目录含有非录制档案（{child.name}），请选择专用文件夹"}
        for child in entries:
            if (new / child.name).exists():
                return {
                    "success": False,
                    "message": f"目标目录已有同名内容（{child.name}），已中止；请先备份并核对两处同名内容，处理冲突后重选原目标",
                    "moved": 0,
                }
        sizes = {child: _archive_move_size(child) for child in entries} if progress else {}
        if progress:
            progress.bytes_total = sum(sizes.values())
            progress.items_total = len(entries)
    except (OSError, ValueError, KeyError, TypeError) as e:
        return {"success": False, "message": f"无法检查档案目录: {e}"}
    try:
        new.mkdir(parents=True, exist_ok=True)
        probe = new / ".nephele_write_probe"
        with open(probe, "x", encoding="utf-8"):
            pass
        probe.unlink()
        _root_override_path().parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return {"success": False, "message": f"目标目录不可写: {e}"}

    # 崩溃恢复标记：搬运前落盘，全部完成才清除。中断后 UI 据此提示续传，
    # 而不是静默回到迁移前状态、已搬走的作品从列表里消失。
    moved = 0
    try:
        _write_json_atomic(_move_pending_path(), {"old": str(old), "new": str(new), "started_at": time.time()})
        if progress:
            progress.emit("moving", force=True)
        for child in entries:
            target = new / child.name
            if target.exists():
                return {
                    "success": False,
                    "message": f"目标目录已有同名内容（{child.name}），已中止；请先备份并核对两处同名内容，处理冲突后重选原目标",
                    "moved": moved,
                }
            try:
                if progress:
                    before = progress.bytes_done
                    progress.current_file = child.name
                    progress.emit("moving")
                    shutil.move(str(child), str(target), copy_function=progress.copy_file)
                    progress.bytes_done = max(progress.bytes_done, before + sizes[child])
                    progress.items_done += 1
                    progress.emit("moving")
                else:
                    shutil.move(str(child), str(target))
                moved += 1
            except OSError as e:
                # A failed cross-volume copy can leave bytes even before the first completed move.
                return {
                    "success": False,
                    "message": f"迁移中断（已移 {moved} 项，失败于 {child.name}）: {e}",
                    "moved": moved,
                }
        if progress:
            progress.current_file = ""
            progress.emit("finishing", force=True)
        _write_json_atomic(_root_override_path(), {"root": str(new)})
    except OSError as e:
        return {"success": False, "message": f"保存档案位置失败（已移 {moved} 项）: {e}", "moved": moved}
    _root_cache = new
    try:
        _move_pending_path().unlink()
    except OSError:
        pass
    if not _is_volume_root(old):
        try:
            old.rmdir()
        except OSError:
            pass
    if progress:
        progress.emit("complete", force=True)
    return {"success": True, "message": f"已迁移 {moved} 项", "root": str(new), "moved": moved}


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                total += p.stat().st_size
    except OSError:
        pass
    return total


def _remove_dir(path: Path) -> bool:
    """删除目录。大目录删除在 Windows 上偶发竞态失败，重试一次兜底。"""
    for _ in range(2):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(0.2)
    logger.warning("[Archive] 目录删除失败: %s", path)
    return False


# 目标文件被别的句柄打开（资源管理器预览窗格、杀软/索引扫描）时 Windows 拒绝替换
# （WinError 32/5），通常百毫秒级就放开。2026-09-11 用户续录因此起录失败
_REPLACE_RETRY_DELAYS_S = (0.05, 0.1, 0.2, 0.4, 0.8)


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    for delay in (*_REPLACE_RETRY_DELAYS_S, None):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if delay is None:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            time.sleep(delay)


def _unique_dir(parent: Path, stamp: str) -> Path:
    d = parent / stamp
    n = 2
    while d.exists():
        d = parent / f"{stamp}_{n}"
        n += 1
    return d


# ---------------------------------------------------------------------------
# 作品（Work）
# ---------------------------------------------------------------------------


def resolve_work_dir(work_id: str) -> Optional[Path]:
    """由 id 解析作品目录，校验确实位于 recordings 根下（防路径穿越）。"""
    root = recordings_root()
    candidate = (root / work_id).resolve()
    if candidate.parent != root.resolve() or not candidate.is_dir():
        return None
    return candidate


def load_work(work_dir: Path) -> Optional[dict]:
    try:
        with open(Path(work_dir) / WORK_FILENAME, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_work(work_dir: Path, work: dict) -> None:
    _write_json_atomic(Path(work_dir) / WORK_FILENAME, work)


def load_card_prefs(work_dir: Path) -> dict:
    try:
        with open(Path(work_dir) / CARD_PREFS_FILENAME, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_card_prefs(work_dir: Path, prefs: dict) -> None:
    _write_json_atomic(Path(work_dir) / CARD_PREFS_FILENAME, prefs)


def clean_work_title(title: str) -> str:
    """作品名规整：折叠空白、去控制字符、截断。空串 = 回到按日期显示。"""
    text = "".join(ch for ch in str(title or "") if ch.isprintable())
    return " ".join(text.split())[:MAX_WORK_TITLE_LEN]


def clean_work_group(name: str) -> str:
    """Normalize a mutable work group label; an empty label means ungrouped."""
    text = "".join(ch for ch in str(name or "") if ch.isprintable())
    return " ".join(text.split())[:MAX_WORK_GROUP_LEN]


@_archive_mutation
def set_work_group(work_id: str, group: str) -> bool:
    work_dir = resolve_work_dir(work_id)
    work = load_work(work_dir) if work_dir is not None else None
    if work is None:
        return False
    work["group"] = clean_work_group(group)
    _save_work(work_dir, work)
    return True


@_archive_mutation
def rename_work_group(old: str, new: str) -> int:
    old_name = clean_work_group(old)
    new_name = clean_work_group(new)
    if not old_name or not new_name or old_name == new_name:
        return 0
    changed = 0
    root = recordings_root()
    if not root.is_dir():
        return 0
    works = [(work_dir, load_work(work_dir)) for work_dir in root.iterdir() if work_dir.is_dir()]
    if any(work and work.get("group", "") == new_name for _, work in works):
        return -1
    for work_dir, work in works:
        if work is None or work.get("group", "") != old_name:
            continue
        work["group"] = new_name
        _save_work(work_dir, work)
        changed += 1
    return changed


@_archive_mutation
def clear_work_group(name: str) -> int:
    group = clean_work_group(name)
    if not group:
        return 0
    changed = 0
    root = recordings_root()
    if not root.is_dir():
        return 0
    for work_dir in root.iterdir():
        if not work_dir.is_dir():
            continue
        work = load_work(work_dir)
        if work is None or work.get("group", "") != group:
            continue
        work["group"] = ""
        _save_work(work_dir, work)
        changed += 1
    return changed


def rename_work(work_id: str, title: str) -> bool:
    """重命名作品（只改 work.json 的展示名，不动坐画与哈希链）。"""
    work_dir = resolve_work_dir(work_id)
    if work_dir is None:
        return False
    work = load_work(work_dir)
    if work is None:
        return False
    work["title"] = clean_work_title(title)
    _save_work(work_dir, work)
    return True


def mark_work_done(work_id: str) -> bool:
    """标记作品完结（画完了）。"""
    work_dir = resolve_work_dir(work_id)
    if work_dir is None:
        return False
    work = load_work(work_dir)
    if work is None:
        return False
    work["status"] = "done"
    _save_work(work_dir, work)
    return True


def set_work_status(work_id: str, status: str) -> bool:
    """侧栏手动切完结/进行中（不录新坐画）。status 只认 open|done。"""
    if status not in ("open", "done"):
        return False
    work_dir = resolve_work_dir(work_id)
    if work_dir is None:
        return False
    work = load_work(work_dir)
    if work is None:
        return False
    work["status"] = status
    _save_work(work_dir, work)
    return True


def work_sittings(work_dir: Path) -> list:
    """按 work.json 顺序返回已冻结（有 session.json）的坐画目录。"""
    work = load_work(work_dir) or {}
    out = []
    for sid in work.get("sittings", []):
        d = Path(work_dir) / sid
        if (d / META_FILENAME).exists():
            out.append(d)
    return out


def work_span_start(work_dir: Path) -> float:
    """作品第一次开录的墙钟秒；拿不到返回 0。

    悬浮窗的计时口径是「总跨时长」——这幅画从第一次点开始到现在，跨坐画、
    跨停录期间，而不是本场录了多久。起点优先取第一场自己的记录（冻结后的
    session.json，未冻结时是 pending.json），首场记录损坏就顺延下一场，
    全都读不到才退回 work.json 的 created_at。
    """
    work = load_work(work_dir) or {}
    for sid in work.get("sittings", []):
        sdir = Path(work_dir) / sid
        meta = load_session_meta(sdir) or {}
        started = meta.get("started_at_wall")
        if started:
            return float(started)
        try:
            with open(sdir / PENDING_FILENAME, encoding="utf-8") as f:
                started = json.load(f).get("started_at")
            if started:
                return float(started)
        except (OSError, ValueError, TypeError):
            continue
    created = work.get("created_at") or ""
    if created:
        try:
            return datetime.fromisoformat(created).timestamp()
        except ValueError:
            pass
    return 0.0


# Document matching is separate from the initial automatic start's last-work default.
DOCUMENT_EXTS = (
    ".clip",
    ".psd",
    ".psb",
    ".sai",
    ".sai2",
    ".kra",
    ".xcf",
    ".aseprite",
    ".ase",
    ".mdp",
    ".fire",
    ".ora",
    ".pdn",
    ".tif",
    ".tiff",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
)
# 还没保存的新画布。这些名字不构成身份：两幅都叫 untitled 的画分不开。
UNNAMED_TOKENS = ("untitled", "no title", "未命名", "无标题", "無標題", "新規", "새 파일", "무제")
AUTO_RESUME_MAX_AGE_DAYS = 7  # 三个月前的坑不该今天掉进去


def parse_document_name(window_title: str) -> str:
    """从窗口标题里认出正在画的文件名。认不出返回 ""。

    标题形态各家不同：CSP「龙女.clip - CLIP STUDIO PAINT」、PS「art.psd @ 100%
    (图层 1, RGB/8) *」、优动漫带方括号。统一按分隔符切段，取以已知绘画扩展名
    结尾的那段；未保存标记 * 先抹掉。
    """
    t = (window_title or "").replace("*", " ").strip()
    if not t:
        return ""
    for part in re.split(r"\s+[-—|@]\s+|[\[\]]", t):
        part = part.strip().strip('"')
        if any(part.lower().endswith(e) for e in DOCUMENT_EXTS):
            return part
    return ""


def _is_unnamed(document: str) -> bool:
    low = (document or "").lower()
    return not low or any(tok in low for tok in UNNAMED_TOKENS)


def source_hint_from(settings: dict) -> dict:
    """录制设置 → 作品身份线索。"""
    return {
        "document": parse_document_name((settings or {}).get("window_title", "")),
        "process": str((settings or {}).get("source_process") or "").lower(),
    }


def local_file_key(path: str) -> str:
    """Identify a saved local file without persisting its path."""
    if not path or not Path(path).is_absolute() or os.path.normpath(path).startswith(("\\\\", "//")):
        return ""
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or not info.st_dev or not info.st_ino:
            return ""
        identity = [os.path.normcase(os.path.normpath(path))]
        if os.name == "nt":
            # Match the 32-bit volume serial and 64-bit file index exposed by Python 3.10.
            identity.extend(
                (
                    info.st_dev & 0xFFFFFFFF,
                    info.st_ino & 0xFFFFFFFFFFFFFFFF,
                    getattr(info, "st_birthtime_ns", info.st_ctime_ns),
                )
            )
        else:
            identity.extend((info.st_dev, info.st_ino))
        return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
    except (OSError, ValueError):
        return ""


def last_recorded_file_key(directory: Path, process: Optional[str], *, work: Optional[dict] = None) -> str:
    if work is None:
        work = load_work(directory) or {}
    sittings = work.get("sittings") if isinstance(work, dict) else None
    if not isinstance(sittings, list):
        return ""
    for sid in reversed(sittings):
        if not isinstance(sid, str) or Path(sid).name != sid or sid in ("", ".", ".."):
            return ""
        sitting = directory / sid
        if (sitting / META_FILENAME).is_file():
            meta = load_session_meta(sitting)
            settings = meta.get("settings") if isinstance(meta, dict) else None
            if isinstance(settings, dict) and (
                process is None or str(settings.get("source_process") or "").casefold() == process
            ):
                return settings.get("source_file_key") or ""
            return ""
    return ""


def open_work_for_file_key(file_key: str, process: str) -> Optional[str]:
    """Return the sole open archive with a confirmed sitting for this file."""
    return work_for_file_key(file_key, process=process, open_only=True)


def work_for_file_key(file_key: str, *, process: Optional[str] = None, open_only: bool = False) -> Optional[str]:
    """Return the sole archive whose last confirmed sitting belongs to this file."""
    root = recordings_root()
    if not file_key or not root.is_dir():
        return None
    match = None
    for directory in root.glob(f"{WORK_PREFIX}*"):
        work = load_work(directory) or {}
        if not isinstance(work, dict) or (open_only and work.get("status") != "open"):
            continue
        if last_recorded_file_key(directory, process, work=work) != file_key:
            continue
        if match is not None:
            return None
        match = directory.name
    return match


def work_source_hint(work_dir: Path) -> dict:
    """作品的身份线索。老作品没有 source_hint，就从最近一场的 session.json
    反推（settings.window_title 一直都在存），别让历史档案直接失去续录能力。"""
    work = load_work(work_dir) or {}
    hint = work.get("source_hint")
    if isinstance(hint, dict) and (hint.get("document") or hint.get("process")):
        return hint
    sittings = work_sittings(work_dir)
    if not sittings:
        return {}
    meta = load_session_meta(sittings[-1]) or {}
    return source_hint_from(meta.get("settings") or {})


def source_matches(work_hint: dict, candidate: dict) -> bool:
    """这一场画的，是不是那幅作品的同一个文件。"""
    wdoc = (work_hint or {}).get("document", "")
    cdoc = (candidate or {}).get("document", "")
    wproc = (work_hint or {}).get("process", "")
    cproc = (candidate or {}).get("process", "")
    if wproc and cproc and wproc != cproc:
        return False  # 换了软件 = 换了一幅画（同名文件也不认）
    if _is_unnamed(wdoc) and _is_unnamed(cdoc):
        # 两边都没保存：两张白纸分不开，同名的 untitled 也不算同一幅，同一个
        # 软件也拿不准。拿不准一律新建（2026-09-08 实地：画完一幅新建下一张，
        # 被续进旧作品且自我延续——串进去的那场同样无名，还把旧作品的活动
        # 时间刷新到今天）。归属交给画师在悬浮窗里手选
        # （candidate_works + retarget_sitting）。
        return False
    if wdoc and cdoc:
        if _is_unnamed(wdoc):
            return True  # 上一场还叫 untitled，这一场有名字了 = 同一幅画中途被保存
        return wdoc == cdoc  # 具名文件只认完全同名；具名作品接不上一张新白纸
    return False  # 一边认得出名字一边认不出 → 当成两幅


def document_switched(start_document: str, now_document: str) -> bool:
    """录制中，目标窗口标题里的文件名从 start 变成了 now——算不算换了一幅画。

    「untitled → 具名」是同一幅画中途被保存，不算；其余任何变化（换成别的具名
    文件、具名 → 认不出名字 = 关掉后新建了白纸）都算。调用方据此问画师要不要
    把记录切到新的一幅，而不是继续往老作品里写。
    """
    if now_document == start_document:
        return False
    if _is_unnamed(start_document) and not _is_unnamed(now_document):
        return False
    return True


def match_works(
    settings: dict,
    statuses: tuple = ("open",),
    max_age_days: int = AUTO_RESUME_MAX_AGE_DAYS,
) -> dict:
    """一次扫描 → {status: 最近一幅身份对得上的作品}。要的状态全找齐就提前收工。

    分状态各扫一遍看起来更清楚，但 list_works() 要读每一场 session.json，外加
    每幅作品一次 work_source_hint()——开录前预解析每换一次窗口就跑一回，扫两遍
    在作品多的档案上是肉眼可见的卡顿。
    """
    cand = source_hint_from(settings)
    cutoff = datetime.now() - timedelta(days=max_age_days)
    remaining = set(statuses)
    out: dict = {}
    for w in list_works(include_size=False):
        status = w["status"]
        if status not in remaining or w["sitting_count"] <= 0:
            continue
        last = w.get("last_at") or w.get("created_at") or ""
        try:
            if last and datetime.fromisoformat(last) < cutoff:
                continue
        except ValueError:
            pass
        work_dir = resolve_work_dir(w["work_id"])
        if work_dir is None:
            continue
        if source_matches(work_source_hint(work_dir), cand):
            out[status] = w
            remaining.discard(status)
            if not remaining:
                break
    return out


def latest_open_work_for(settings: dict, max_age_days: int = AUTO_RESUME_MAX_AGE_DAYS) -> Optional[dict]:
    """为换作品确认框提供按窗口标题匹配的候选，供画师选择。"""
    return match_works(settings, ("open",), max_age_days).get("open")


def latest_done_work_for(settings: dict, max_age_days: int = AUTO_RESUME_MAX_AGE_DAYS) -> Optional[dict]:
    """最近一幅身份对得上、但**已完结**的作品。

    完结的作品不会被自动续上（完结就是完结），但身份对得上是「你以前画的就是
    这幅」的确证——拿它去问画师一句，好过默默新建一幅同名的。"""
    return match_works(settings, ("done",), max_age_days).get("done")


def latest_open_work() -> Optional[dict]:
    """Most recently recorded resumable work, including legacy archives."""
    eligible = (
        work
        for work in list_works(include_size=False)
        if work["status"] == "open" and work["sitting_count"] and not work["pending_count"]
    )
    return max(eligible, key=lambda w: w["last_at"] or w["created_at"], default=None)


def list_works(*, include_size: bool = True) -> list:
    """Read archive summaries without decoding or recovering media on the caller's thread."""
    _migrate_legacy()
    root = recordings_root()
    if not root.is_dir():
        return []
    out = []
    for d in root.iterdir():
        if not d.is_dir():
            continue
        work = load_work(d)
        if work is None:
            continue
        frame_count = 0
        stroke_count = 0
        event_count = 0
        first_at = ""
        last_at = ""
        width = height = 0
        sittings = [d / sid for sid in work.get("sittings", []) if (d / sid / META_FILENAME).exists()]
        metadata = {sdir: load_session_meta(sdir) or {} for sdir in sittings}
        pending_items = []
        for child in d.iterdir():
            if not child.is_dir() or (child / META_FILENAME).exists() or _sitting_key(child) in _ACTIVE_SITTINGS:
                continue
            try:
                with open(child / PENDING_FILENAME, encoding="utf-8") as fh:
                    pending_items.append(json.load(fh))
            except (OSError, ValueError):
                pass
        for sdir in sittings:
            meta = metadata[sdir]
            fc = int(meta.get("frame_count") or 0)
            frame_count += fc
            observed = int(meta.get("recovery", {}).get("observed_frame_count", fc))
            count = int(
                meta.get("event_count", max(0, observed - (1 if meta.get("final_frame_index") is not None else 0)))
            )
            stroke_count += count
            event_count += count
            created = meta.get("created_at", "")
            if created:
                first_at = min(first_at, created) if first_at else created
            # 最后活动时间 = 停录时刻而非开录时刻：通宵坐画按开录算会显示成
            # 前一天下午，崩溃恢复后用户会误以为夜里画的部分丢了
            stopped = meta.get("stopped_at_wall") or 0
            ended = datetime.fromtimestamp(stopped).isoformat(timespec="seconds") if stopped else created
            if ended:
                last_at = max(last_at, ended) if last_at else ended
            if not width:
                width = meta.get("master", {}).get("width", 0)
                height = meta.get("master", {}).get("height", 0)
        missing_tsr = [s.name for s in sittings if not (s / TSR_FILENAME).is_file()]
        missing_state = tuple(missing_tsr)
        if _MISSING_TSR_LOGGED.get(d.name) != missing_state:
            if missing_tsr:
                logger.info("[Archive] 作品部分未封存 work=%s missing_tsr=%s", d.name, missing_tsr)
            _MISSING_TSR_LOGGED[d.name] = missing_state
        out.append(
            {
                "work_id": work.get("work_id", d.name),
                "title": work.get("title", ""),
                "group": work.get("group", ""),
                "document": (work.get("source_hint") or {}).get("document", ""),
                "status": work.get("status", "open"),
                "created_at": work.get("created_at", ""),
                "first_at": first_at,
                "last_at": last_at,
                "sitting_count": len(sittings),
                "frame_count": frame_count,
                "stroke_count": stroke_count,
                "event_count": event_count,
                "width": width,
                "height": height,
                "size_bytes": _dir_size(d) if include_size else 0,
                "has_master": any(
                    (
                        video_track_path(s, metadata[s]["master"])
                        if (metadata[s].get("master") or {}).get("file")
                        else s / MASTER_FILENAME
                    ).exists()
                    for s in sittings
                )
                or any(child.is_dir() and (child / MASTER_FILENAME).exists() for child in d.iterdir()),
                "has_video": any(
                    track.get("status") == "ok"
                    and int(track.get("frame_count") or 0) > 0
                    and video_track_path(s, track).is_file()
                    for s in sittings
                    for track in video_tracks(metadata[s]).values()
                ),
                "pending_count": len(pending_items),
                "recovery_state": next(
                    (p.get("recovery", {}).get("state") for p in pending_items if p.get("recovery", {}).get("state")),
                    "pending" if pending_items else "",
                ),
                # 封存状态徽章用：已有 TSA 令牌的场数
                "attested_count": sum(1 for s in sittings if (s / TSR_FILENAME).exists()),
                "video_cleaned_count": sum(1 for s in sittings if (s / VIDEO_CLEANUP_FILENAME).is_file()),
            }
        )
    out.sort(key=lambda w: w["work_id"], reverse=True)
    return out


@_archive_mutation
def merge_works(src_work_id: str, dst_work_id: str) -> dict:
    """把 src 整幅并入 dst（同一幅画被拆成了两个档案时用）。

    **session.json 一个字节不动**：链是证据，为了让合并后"看起来连续"而重排
    prev 等于伪造连续性，而且改了 session.json 就得重签 TSA、时间戳全变成合并
    当天（2026-07-26 断链修复的代价就是这个）。所以合并后这幅作品内部有多条
    链，verify 按 prev 指针分段校验，如实呈现"两段各自完整"。
    """
    if src_work_id == dst_work_id:
        return {"success": False, "message": "不能合并到自己"}
    src = resolve_work_dir(src_work_id)
    dst = resolve_work_dir(dst_work_id)
    if src is None or dst is None:
        return {"success": False, "message": "作品不存在"}
    for d in (src, dst):
        if any(_sitting_key(x) in _ACTIVE_SITTINGS for x in d.iterdir() if x.is_dir()):
            return {"success": False, "message": "有正在进行的坐画，先停止录制再合并"}

    src_work = load_work(src) or {}
    sittings = work_sittings(src)
    source_dirs = {x for x in src.iterdir() if x.is_dir()}
    if source_dirs != set(sittings) or any(load_session_meta(x) is None for x in source_dirs):
        return {"success": False, "message": "源作品有未封存或未归档的坐画，请先恢复后再合并"}
    if not sittings:
        return {"success": False, "message": "这幅作品没有已存档的坐画"}

    original_dst = load_work(dst) or {"work_id": dst.name, "sittings": []}
    reserved = {x.name for x in dst.iterdir()} | set(original_dst.get("sittings", []))
    planned = []
    for sdir in sittings:
        name, suffix = sdir.name, 0
        while name in reserved:
            suffix += 1
            name = f"{sdir.name}_{suffix}"
        reserved.add(name)
        planned.append((sdir, dst / name))

    moved = []
    dst_work = dict(original_dst)
    # 目录名 = 开录时间戳，字典序即时间序
    dst_work["sittings"] = sorted(set(list(dst_work.get("sittings", [])) + [p.name for _, p in planned]))
    dst_work["status"] = "done" if dst_work.get("status") == "done" and src_work.get("status") == "done" else "open"
    audit = {
        "work_id": src_work_id,
        "title": src_work.get("title", ""),
        "at": datetime.now().isoformat(timespec="seconds"),
        "sittings": [p.name for _, p in planned],
        "pending": True,
    }
    dst_work["merged_from"] = [*original_dst.get("merged_from", []), audit]
    # 源作品若是从别处移出来的段（split_work），来源声明要跟着坐画走，否则
    # 并入后 verify 找不到段首的 prev 会把它判成断裂
    if src_work.get("split_from"):
        dst_work["split_from"] = [*original_dst.get("split_from", []), *src_work["split_from"]]
    try:
        # Register targets first: even a process crash between renames leaves
        # each sitting discoverable in either the source or destination list.
        _save_work(dst, dst_work)
        for sdir, target in planned:
            sdir.rename(target)
            moved.append((sdir, target))
        audit["pending"] = False
        _save_work(dst, dst_work)
    except OSError as exc:
        logger.warning("作品合并中断，恢复已移动的坐画: %s", exc)
        for sdir, target in reversed(moved):
            try:
                target.rename(sdir)
            except OSError:
                logger.exception("坐画回移失败，保留目标清单中的记录: %s", target)
        remaining = [target.name for _, target in planned if (target / META_FILENAME).is_file()]
        if remaining:
            dst_work["sittings"] = sorted(set(list(original_dst.get("sittings", [])) + remaining))
            audit.update(sittings=remaining, pending=True)
        try:
            _save_work(dst, dst_work if remaining else original_dst)
        except OSError:
            logger.exception("合并恢复清单写入失败，预登记清单仍保留坐画位置")
        return {"success": False, "message": "合并中断，档案已保留，请稍后重试"}

    # Never recursively remove residual evidence or a newly created sitting.
    known_files = {WORK_FILENAME, CARD_PREFS_FILENAME}
    if all(not p.is_dir() and p.name in known_files for p in src.iterdir()):
        try:
            for p in src.iterdir():
                p.unlink()
            src.rmdir()
        except OSError:
            logger.warning("坐画已合并，源作品目录暂时无法清理: %s", src, exc_info=True)
    return {"success": True, "work_id": dst_work.get("work_id", dst.name), "moved": len(moved)}


@_archive_mutation
def delete_work(work_id: str) -> bool:
    """删除整幅作品（含所有坐画的 master，不可恢复）。"""
    work_dir = resolve_work_dir(work_id)
    if work_dir is None:
        return False
    return _remove_dir(work_dir)


@_archive_mutation
def clean_work_videos(work_id: str) -> dict:
    """Remove recorded MP4 tracks while retaining sealed activity and work metadata."""
    work_dir = resolve_work_dir(work_id)
    if work_dir is None or load_work(work_dir) is None:
        return {"success": False, "message": "作品不存在"}
    for child in work_dir.iterdir():
        if not child.is_dir():
            continue
        if _sitting_key(child) in _ACTIVE_SITTINGS:
            return {"success": False, "message": "这幅作品正在录制，请停录后再清理"}
        if (child / PENDING_FILENAME).is_file() and not (child / META_FILENAME).is_file():
            return {"success": False, "message": "这幅作品有待恢复的坐画，请先处理后再清理"}

    removed_bytes = 0
    removed_files = 0
    cleaned_sittings = 0
    video_names = (
        "master.mp4",
        "interface.mp4",
        "canvas.mp4",
        "master.recovered.mp4",
        "interface.recovered.mp4",
        "canvas.recovered.mp4",
        "interface.failed.mp4",
        "canvas.failed.mp4",
    )
    for sitting_dir in work_sittings(work_dir):
        paths = [sitting_dir / name for name in video_names if (sitting_dir / name).is_file()]
        if not paths:
            continue
        planned_bytes = sum(path.stat().st_size for path in paths)
        _write_json_atomic(
            sitting_dir / VIDEO_CLEANUP_FILENAME,
            {
                "cleaned_at": datetime.now().isoformat(timespec="seconds"),
                "video_files": sorted(cleaned_video_files(sitting_dir) | {path.name for path in paths}),
                "planned_bytes": planned_bytes,
            },
        )
        sitting_bytes = 0
        sitting_files = 0
        for path in paths:
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                logger.exception(
                    "[Archive] 清理视频失败 work=%s sitting=%s file=%s", work_id, sitting_dir.name, path.name
                )
                return {
                    "success": False,
                    "message": "部分视频清理失败，请关闭正在使用档案的程序后重试",
                    "removed_bytes": removed_bytes + sitting_bytes,
                }
            sitting_bytes += size
            sitting_files += 1
        removed_bytes += sitting_bytes
        removed_files += sitting_files
        cleaned_sittings += 1
    logger.info(
        "[Archive] 视频清理完成 work=%s sittings=%d files=%d bytes=%d",
        work_id,
        cleaned_sittings,
        removed_files,
        removed_bytes,
    )
    return {
        "success": True,
        "cleaned_sittings": cleaned_sittings,
        "removed_files": removed_files,
        "removed_bytes": removed_bytes,
    }


# ---------------------------------------------------------------------------
# 坐画编辑（2026-09-07）。自动续录串了作品（0.7.5 不比身份）之后用户没有任何
# 坐画粒度的出口——只能删整幅。两个动作都只动末尾段：链是每场引用前一场，
# 摘掉末尾不会让任何一场的 prev 悬空；摘中间一场，后面那场就真的断链了
# （session.json 不可改，重排 prev = 伪造连续性，见 merge_works）。
# ---------------------------------------------------------------------------


def list_sittings(work_id: str) -> Optional[list]:
    """一幅作品的坐画清单（按时间序），供坐画编辑弹窗展示。作品不存在返回 None。"""
    work_dir = resolve_work_dir(work_id)
    if work_dir is None:
        return None
    out = []
    for sdir in work_sittings(work_dir):
        meta = load_session_meta(sdir) or {}
        fc = int(meta.get("frame_count") or 0)
        strokes = int(meta.get("event_count", max(0, fc - (1 if meta.get("final_frame_index") is not None else 0))))
        started = float(meta.get("started_at_wall") or 0)
        stopped = float(meta.get("stopped_at_wall") or 0)
        out.append(
            {
                "sitting_id": sdir.name,
                "created_at": meta.get("created_at", ""),
                "duration_s": max(0.0, stopped - started) if started and stopped else 0.0,
                "frame_count": fc,
                "stroke_count": strokes,
                "video_enabled": meta.get("video_enabled", (meta.get("settings") or {}).get("video_enabled", True))
                is not False,
                "document": parse_document_name((meta.get("settings") or {}).get("window_title", "")),
                "attested": (sdir / TSR_FILENAME).exists(),
            }
        )
    return out


def _tail_sittings(work_dir: Path, sitting_ids: list) -> tuple:
    """校验 sitting_ids 恰好是作品末尾的连续一段。返回 (目录列表, 错误信息)。"""
    wanted = [str(s) for s in sitting_ids if str(s)]
    if not wanted:
        return [], "没有选中坐画"
    sittings = work_sittings(work_dir)
    names = [s.name for s in sittings]
    if any(w not in names for w in wanted):
        return [], "坐画不存在或尚未封存"
    tail = names[len(names) - len(wanted) :]
    if sorted(wanted) != sorted(tail):
        return [], "只能操作作品末尾连续的坐画，中间摘走一场会让后面的哈希链断裂"
    chosen = sittings[len(names) - len(wanted) :]
    if any(_sitting_key(x) in _ACTIVE_SITTINGS for x in work_dir.iterdir() if x.is_dir()):
        return [], "有正在进行的坐画，先停止录制"
    return chosen, ""


def _drop_sittings_from_work(work_dir: Path, names: set) -> Optional[dict]:
    """从 work.json 清单里摘掉坐画；作品因此变空则整幅清掉，返回 None。"""
    work = load_work(work_dir) or {"work_id": work_dir.name, "sittings": []}
    work["sittings"] = [s for s in work.get("sittings", []) if s not in names]
    if not work_sittings(work_dir) and not work["sittings"]:
        leftovers = [p for p in work_dir.iterdir() if p.is_dir()]
        if not leftovers:
            _remove_dir(work_dir)
            return None
    _save_work(work_dir, work)
    return work


def delete_sittings(work_id: str, sitting_ids: list) -> dict:
    """删除作品末尾的若干场坐画（含 master，不可恢复）。作品因此变空则整幅清掉。"""
    work_dir = resolve_work_dir(work_id)
    if work_dir is None:
        return {"success": False, "message": "作品不存在"}
    chosen, err = _tail_sittings(work_dir, sitting_ids)
    if err:
        return {"success": False, "message": err}
    removed = []
    for sdir in chosen:
        if _remove_dir(sdir):
            removed.append(sdir.name)
        else:
            logger.warning("坐画目录删除失败: %s", sdir)
    work = _drop_sittings_from_work(work_dir, set(removed))
    if len(removed) != len(chosen):
        return {"success": False, "message": "部分坐画删除失败，请稍后重试", "removed": len(removed)}
    return {"success": True, "removed": len(removed), "work_removed": work is None}


@_archive_mutation
def split_work(work_id: str, sitting_ids: list) -> dict:
    """把作品末尾的若干场坐画移出成一幅新作品（merge_works 的逆操作）。

    session.json 一字节不动：被移走的头一场 prev 仍指向老作品的末场，新作品
    work.json 记 split_from 声明来源，verify 据此把它当段首而非断裂。
    """
    src = resolve_work_dir(work_id)
    if src is None:
        return {"success": False, "message": "作品不存在"}
    chosen, err = _tail_sittings(src, sitting_ids)
    if err:
        return {"success": False, "message": err}
    if len(chosen) == len(work_sittings(src)):
        return {"success": False, "message": "这已经是整幅作品，不需要移出"}

    root = recordings_root()
    src_work = load_work(src) or {}
    head_meta = load_session_meta(chosen[0]) or {}
    dst = _unique_dir(root, WORK_PREFIX + chosen[0].name)
    dst.mkdir(parents=True)
    dst_work = {
        "version": 1,
        "work_id": dst.name,
        "title": "",
        "group": src_work.get("group", ""),
        "status": "open",
        "created_at": head_meta.get("created_at") or datetime.now().isoformat(timespec="seconds"),
        "sittings": [s.name for s in chosen],
        "source_hint": source_hint_from(head_meta.get("settings") or {}),
        "split_from": [
            {
                "work_id": src.name,
                "title": src_work.get("title", ""),
                "at": datetime.now().isoformat(timespec="seconds"),
                "sittings": [s.name for s in chosen],
            }
        ],
    }
    moved = []
    try:
        # 先在新作品登记再搬：搬到一半崩溃，每场仍在两份清单之一里可被找到
        _save_work(dst, dst_work)
        for sdir in chosen:
            target = dst / sdir.name
            sdir.rename(target)
            moved.append((sdir, target))
    except OSError as exc:
        logger.warning("坐画移出中断，恢复已移动的坐画: %s", exc)
        for sdir, target in reversed(moved):
            try:
                target.rename(sdir)
            except OSError:
                logger.exception("坐画回移失败，保留在新作品清单中: %s", target)
        # 回移干净才清掉新目录；有坐画留在里面就让它以新作品的身份继续可见，
        # 两边清单都按目录实际所在重写（同 merge_works 的中断处理）
        stranded = [t.name for _, t in moved if (t / META_FILENAME).is_file()]
        if not stranded and not any(p.is_dir() for p in dst.iterdir()):
            _remove_dir(dst)
        else:
            dst_work["sittings"] = stranded
            dst_work["split_from"][0]["sittings"] = stranded
            _save_work(dst, dst_work)
            _drop_sittings_from_work(src, set(stranded))
        return {"success": False, "message": "移出中断，档案已保留，请稍后重试"}
    _drop_sittings_from_work(src, {s.name for s in chosen})
    return {"success": True, "work_id": dst.name, "moved": len(moved)}


#: 弹窗 / 胶囊里最多列这么多候选；更多的靠历史侧栏。多产画师 7 天内十几幅是真实的。
CANDIDATE_LIMIT = 8


def manual_work_choices(settings: dict) -> list:
    """All resumable archives. A caption match only affects display order."""
    caption = settings.get("window_title", "")
    document = parse_document_name(caption)
    if not document:
        match = re.match(r"^(.+?)\*?\s+\(\d+\s*x\s*\d+px\b.*\)\s*-\s*优动漫", caption, re.I)
        document = match.group(1).strip() if match else ""
    name = Path(document).stem.casefold()
    choices = [
        {key: work[key] for key in ("work_id", "title", "document", "last_at", "sitting_count")}
        for work in list_works(include_size=False)
        if work["status"] == "open" and work["sitting_count"] and not work["pending_count"]
    ]
    choices.sort(
        key=lambda w: (
            bool(name and name in (w["title"].casefold(), Path(w["document"]).stem.casefold())),
            w["last_at"],
        ),
        reverse=True,
    )
    return choices


def candidate_works(settings: dict, max_age_days: int = AUTO_RESUME_MAX_AGE_DAYS) -> list:
    """自动开录拿不准归属时，供画师手选的作品：同一软件、近期有活动、未完结，
    **最近画过的在前**（按 last_at，不是按建档时间）。同时开工几幅画的画师靠这个
    把本场归到对的那幅。调用方按 CANDIDATE_LIMIT 截断。"""
    cand = source_hint_from(settings)
    cutoff = datetime.now() - timedelta(days=max_age_days)
    out = []
    for w in list_works():
        if w["status"] != "open" or w["sitting_count"] <= 0:
            continue
        last = w.get("last_at") or w.get("created_at") or ""
        try:
            if last and datetime.fromisoformat(last) < cutoff:
                continue
        except ValueError:
            pass
        work_dir = resolve_work_dir(w["work_id"])
        if work_dir is None:
            continue
        hint = work_source_hint(work_dir)
        if cand["process"] and hint.get("process") and hint["process"] != cand["process"]:
            continue
        out.append(
            {
                "work_id": w["work_id"],
                "title": w.get("title", ""),
                "document": hint.get("document", ""),
                "last_at": last,
                "sitting_count": w["sitting_count"],
            }
        )
    out.sort(key=lambda c: c["last_at"], reverse=True)
    return out


@_archive_mutation
def retarget_sitting(sitting_dir: Path, target_work_id: Optional[str]) -> tuple:
    """把一场**已停表、尚未冻结**的坐画挪到另一幅作品名下；target 为空 = 挪成
    一幅新作品。返回 (work_dir, sitting_dir)。

    只能在编码器已关、finalize 之前调用：prev 链是 finalize 时按所在作品算的，
    先挪再冻结，链自然接在目标作品的末场之后，session.json 从头到尾只写一次。
    """
    sitting_dir = Path(sitting_dir)
    src = sitting_dir.parent
    if (sitting_dir / META_FILENAME).exists():
        raise RuntimeError("坐画已冻结，不能再改归属")
    if target_work_id:
        dst = resolve_work_dir(target_work_id)
        if dst is None:
            raise FileNotFoundError(f"作品不存在: {target_work_id}")
        if dst == src:
            return src, sitting_dir
        work = load_work(dst)
        if work is None:
            raise FileNotFoundError(f"作品清单缺失: {target_work_id}")
    else:
        if not work_sittings(src) and not any(
            child != sitting_dir and (child / PENDING_FILENAME).is_file() for child in src.iterdir()
        ):
            return src, sitting_dir  # 本来就是新建的空作品，无需再挪
        dst = _unique_dir(recordings_root(), WORK_PREFIX + sitting_dir.name)
        dst.mkdir(parents=True)
        work = {
            "version": 1,
            "work_id": dst.name,
            "title": "",
            "status": "open",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "sittings": [],
        }

    pending = {}
    try:
        with open(sitting_dir / PENDING_FILENAME, encoding="utf-8") as f:
            pending = json.load(f) or {}
    except (OSError, ValueError):
        pass
    hint = source_hint_from(pending.get("settings") or {})

    target = _unique_dir(dst, sitting_dir.name)
    # 先在目标作品登记再搬（同 merge_works）：搬到一半进程被杀，坐画仍在
    # 两份清单之一里可被找到；孤儿恢复只补 session.json，不会补清单
    work["sittings"] = sorted(set(list(work.get("sittings", [])) + [target.name]))
    work["status"] = "open"
    cur = work.get("source_hint") or {}
    if not cur or (hint.get("document") and _is_unnamed(cur.get("document", ""))):
        work["source_hint"] = {**cur, **{k: v for k, v in hint.items() if v}}
    _save_work(dst, work)
    old_key = _sitting_key(sitting_dir)
    try:
        sitting_dir.rename(target)
    except OSError:
        work["sittings"] = [n for n in work["sittings"] if n != target.name]
        if work["sittings"] or target_work_id:
            _save_work(dst, work)
        else:
            _remove_dir(dst)  # 刚为它建的新作品目录，搬不动就撤掉
        raise
    _ACTIVE_SITTINGS.discard(old_key)
    _ACTIVE_SITTINGS.add(_sitting_key(target))
    if pending:
        pending["work_id"] = dst.name
        _write_json_atomic(target / PENDING_FILENAME, pending)
    _drop_sittings_from_work(src, {sitting_dir.name})
    return dst, target


def _archive_config_path() -> Path:
    return recordings_root() / ARCHIVE_CONFIG_FILENAME


def get_capacity_limit_bytes() -> int:
    """用户可配的档案容量上限（字节）。超限只提醒，绝不自动删档案。"""
    try:
        with open(_archive_config_path(), encoding="utf-8") as f:
            limit = int(json.load(f).get("max_total_bytes", 0))
        if limit > 0:
            return limit
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return DEFAULT_MAX_TOTAL_BYTES


def set_capacity_limit_bytes(limit: int) -> None:
    root = recordings_root()
    root.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(_archive_config_path(), {"max_total_bytes": int(limit)})


# ---------------------------------------------------------------------------
# 坐画（Sitting）
# ---------------------------------------------------------------------------


@_archive_mutation
def begin_sitting(work_id: Optional[str], settings: dict, started_at: float, *, resume_latest: bool = False) -> tuple:
    """开一场坐画。work_id=None 新建作品，否则续录进既有作品。

    返回 (work_dir, sitting_dir)。落 pending.json（崩溃恢复的设置原料，
    finalize 时删除 —— 它的存在即"这场没走完收尾"的标记）。
    """
    if get_pending_move():
        raise ValueError(PENDING_MOVE_MESSAGE)
    if resume_latest and not work_id:
        latest = latest_open_work()
        if latest:
            key = settings.get("source_file_key")
            directory = resolve_work_dir(latest["work_id"])
            if directory and (not key or last_recorded_file_key(directory, None) in ("", key)):
                work_id = latest["work_id"]
    require_recovery_before_recording(work_id)
    root = recordings_root()
    if _is_volume_root(root):
        raise ValueError("当前档案位置是磁盘根目录，请在过程记录中更改为专用文件夹")
    root.mkdir(parents=True, exist_ok=True)
    _migrate_legacy()

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if work_id:
        work_dir = resolve_work_dir(work_id)
        if work_dir is None:
            raise FileNotFoundError(f"作品不存在: {work_id}")
        work = load_work(work_dir)
        if work is None:
            raise FileNotFoundError(f"作品清单缺失: {work_id}")
    else:
        work_dir = _unique_dir(root, WORK_PREFIX + stamp)
        work_dir.mkdir(parents=True)
        work = {
            "version": 1,
            "work_id": work_dir.name,
            "title": "",
            "status": "open",
            "created_at": datetime.fromtimestamp(started_at).isoformat(timespec="seconds"),
            "sittings": [],
        }

    predecessors = {}
    for child in pending_recovery_sittings():
        if _pending_identity(child) in _RECOVERY_ACKNOWLEDGED:
            predecessors[f"{child.parent.name}/{child.name}"] = _pending_record_digest(child)
    hint = source_hint_from(settings)
    if work_id:
        cur = work.get("source_hint") or {}
        # untitled 保存成了正式文件名：同一幅画，把身份升级上去
        if hint.get("document") and _is_unnamed(cur.get("document", "")):
            work["source_hint"] = {**cur, **{k: v for k, v in hint.items() if v}}
    else:
        work["source_hint"] = hint

    sitting_dir = _unique_dir(work_dir, stamp)
    sitting_dir.mkdir(parents=True)
    work.setdefault("sittings", []).append(sitting_dir.name)
    previous_status = work.get("status", "open")
    work["status"] = "open"  # 完结后续录 = 重新打开
    try:
        _save_work(work_dir, work)
        _write_json_atomic(
            sitting_dir / PENDING_FILENAME,
            {
                "work_id": work_dir.name,
                "started_at": started_at,
                "settings": settings,
                **({"unrecovered_predecessors": predecessors} if predecessors else {}),
            },
        )
    except OSError:
        # 建档没写全：本场目录（新建作品则整幅）只是空壳，别留给孤儿恢复扫描；
        # 续录的作品把清单恢复原样（清单本来就没写进去时这一步等于原样重写）
        _remove_dir(sitting_dir)
        if not work_id:
            _remove_dir(work_dir)
        else:
            work["sittings"] = [s for s in work.get("sittings", []) if s != sitting_dir.name]
            work["status"] = previous_status
            try:
                _save_work(work_dir, work)
            except OSError:
                logger.warning("建档失败后恢复作品清单失败: %s", work_dir.name, exc_info=True)
        raise
    _ACTIVE_SITTINGS.add(_sitting_key(sitting_dir))
    return work_dir, sitting_dir


def release_sitting(sitting_dir: Path) -> None:
    """撤销 begin_sitting 的进行中标记（不经 finalize 的路径：空坐画丢弃等）。"""
    _ACTIVE_SITTINGS.discard(_sitting_key(sitting_dir))


def update_pending(sitting_dir: Path, *, stopped_at: Optional[float] = None, settings: Optional[dict] = None) -> None:
    """退出路径的恢复原料补写：把真实停止时刻 / 最新 settings 原子并入 pending.json。

    pending 的存在本身仍是「这场没走完收尾」的标记 —— 只更新内容不改变语义，
    finalize 成功照旧删除它。teardown 先调这里再做慢收尾：即便随后被硬杀，
    recover_orphan_sittings 也拿得到 input_stats 与真实 stopped_at。
    """
    pending_file = Path(sitting_dir) / PENDING_FILENAME
    try:
        with open(pending_file, encoding="utf-8") as f:
            pending = json.load(f)
    except (OSError, ValueError):
        return
    if stopped_at is not None:
        pending["stopped_at"] = stopped_at
    if settings is not None:
        pending["settings"] = settings
    _write_json_atomic(pending_file, pending)


def master_path(sitting_dir: Path) -> Path:
    meta = load_session_meta(sitting_dir)
    if meta and meta.get("master", {}).get("file"):
        return video_track_path(sitting_dir, meta["master"])
    return Path(sitting_dir) / MASTER_FILENAME


def final_frame_path(sitting_dir: Path) -> Path:
    return Path(sitting_dir) / FINAL_PNG_FILENAME


def frame_thumb_path(sitting_dir: Path, frame_index: int) -> Path:
    """选帧网格用的小图缓存路径。纯派生数据，不进哈希链、可随时清。"""
    return Path(sitting_dir) / FRAME_THUMBS_DIRNAME / f"f_{int(frame_index)}.jpg"


def times_journal_path(sitting_dir: Path) -> Path:
    return Path(sitting_dir) / TIMES_JOURNAL_FILENAME


def compute_master_sha256(sitting_dir: Path) -> str:
    """流式计算 master.mp4 的 SHA-256。"""
    return hash_file(master_path(sitting_dir))


def hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _history_digest(path: Path) -> tuple[str, bool]:
    digest = hashlib.sha256()
    baseline = gap = False
    kind = None
    with path.open("rb") as stream:
        for line in stream:
            digest.update(line)
            try:
                event = json.loads(line)
                kind = event.get("kind") if isinstance(event, dict) else None
            except (ValueError, RecursionError):
                kind = None
            baseline |= kind == "baseline"
            gap |= not kind or kind == "gap"
    return digest.hexdigest(), gap or not baseline or kind != "end"


def video_tracks(meta: dict) -> dict:
    if "video_tracks" in meta:
        return meta["video_tracks"]
    if meta.get("video_enabled") is False or meta.get("settings", {}).get("video_enabled") is False:
        return {}
    mode = meta.get("settings", {}).get("video_mode", "interface")
    return {
        mode: {
            **meta.get("master", {}),
            "file": meta.get("master", {}).get("file", MASTER_FILENAME),
            "status": "ok",
            "frame_count": meta.get("frame_count", 0),
            "master_sha256": meta.get("master_sha256"),
        }
    }


def cleaned_video_files(sitting_dir: Path) -> set[str]:
    """Read the per-file cleanup record without changing sealed session metadata."""
    try:
        with (Path(sitting_dir) / VIDEO_CLEANUP_FILENAME).open(encoding="utf-8") as stream:
            record = json.load(stream)
    except (OSError, ValueError):
        return set()
    names = record.get("video_files") if isinstance(record, dict) else None
    return {name for name in names if isinstance(name, str)} if isinstance(names, list) else set()


def video_track_path(sitting_dir: Path, track: dict) -> Path:
    name = track.get("file")
    if name not in (
        "master.mp4",
        "interface.mp4",
        "canvas.mp4",
        "canvas.failed.mp4",
        "interface.failed.mp4",
        "master.recovered.mp4",
        "interface.recovered.mp4",
        "canvas.recovered.mp4",
    ):
        raise ValueError("Invalid recording track filename")
    return Path(sitting_dir) / name


def compute_archive_sha256(sitting_dir: Path) -> str:
    """档案指纹 = SHA-256(session.json)。meta 内含 master_sha256，传递覆盖 master。"""
    h = hashlib.sha256()
    h.update((Path(sitting_dir) / META_FILENAME).read_bytes())
    return h.hexdigest()


def prev_sitting_fingerprint(work_dir: Path) -> Optional[str]:
    """作品内最后一场已冻结坐画的档案指纹（哈希链的上一环）。"""
    sittings = work_sittings(work_dir)
    if not sittings:
        return None
    return compute_archive_sha256(sittings[-1])


@_archive_mutation
def finalize_sitting(
    sitting_dir: Path,
    *,
    work_dir: Path,
    frame_count: int,
    width: int,
    height: int,
    frame_times_wall: list,
    frame_times_mono: list,
    started_at: float,
    stopped_at: float,
    settings: dict,
    final_frame_index: Optional[int] = None,
    final_frame_fingerprint: Optional[dict] = None,
    recovered: bool = False,
    event_times_wall: Optional[list] = None,
    event_times_mono: Optional[list] = None,
    tracks: Optional[dict] = None,
    master_file: str = MASTER_FILENAME,
    master_sha256: Optional[str] = None,
    recovery: Optional[dict] = None,
) -> dict:
    """坐画结束时冻结事实，写 session.json（原子替换），删 pending.json。

    prev_sitting_sha256 = 本作品上一场的档案指纹 —— 跨天哈希链：
    每场引用前一场、每场独立 TSA 签章，任何一场被改都会断链。
    session.json 写完即不可变。

    final_frame_fingerprint 必须由调用方在本函数之前算好（tools.process_recorder
    .fingerprint.compute）：它要跟着 session.json 一起被 TSA 盖章，才能证明
    「成品图 ↔ 这场录像」的绑定早于时间戳，而不是事后补上去的。
    """
    sitting_dir = Path(sitting_dir)
    try:
        from _version import __version__
    except ImportError:
        __version__ = "unknown"

    # 重冻结（meta 已存在，如被提前恢复后正常停录）：沿用已封存的链引用。
    # 现算会把本场自己旧版本的指纹当 prev —— 自引用断链。
    existing = load_session_meta(sitting_dir)
    if existing is not None:
        prev_ref = existing.get("prev_sitting_sha256")
    else:
        prev_ref = prev_sitting_fingerprint(work_dir)

    video_enabled = settings.get("video_enabled", True) is not False
    if video_enabled and settings.get("initial_frame") and event_times_wall is None:
        end = final_frame_index if final_frame_index is not None else frame_count
        event_times_wall = frame_times_wall[1:end]
        event_times_mono = frame_times_mono[1:end]
    has_events = event_times_wall is not None or not video_enabled
    meta = {
        "version": ACTIVITY_META_VERSION if has_events else META_VERSION,
        "session_id": sitting_dir.name,
        "work_id": Path(work_dir).name,
        "prev_sitting_sha256": prev_ref,
        "app_version": __version__,
        # 秒级 ISO：QML 侧 new Date() 解析不了 Python 默认的 6 位微秒
        "created_at": datetime.fromtimestamp(started_at).isoformat(timespec="seconds"),
        "started_at_wall": started_at,
        "stopped_at_wall": stopped_at,
        "settings": settings,
        "master": {
            "file": master_file,
            "fps": MASTER_FPS,
            "crf": MASTER_CRF,
            "pix_fmt": MASTER_PIX_FMT,
            "width": width,
            "height": height,
        }
        if video_enabled
        else {},
        "frame_count": frame_count if video_enabled else 0,
        # 停止时补拍的成品帧帧号（0-based，通常 = frame_count-1）；未补拍为 None
        "final_frame_index": final_frame_index if video_enabled else None,
        # 成品帧的三信号感知指纹，成品图与本场录像的绑定锚点（None = 抽帧失败）
        "final_frame_fingerprint": final_frame_fingerprint,
        "frame_times_wall": frame_times_wall if video_enabled else [],
        "frame_times_mono": frame_times_mono if video_enabled else [],
        "master_sha256": (master_sha256 or hash_file(video_track_path(sitting_dir, {"file": master_file})))
        if video_enabled
        else None,
    }
    history = sitting_dir / HISTORY_FILENAME
    if history.is_file():
        try:
            meta["history_sha256"], meta["history_gaps"] = _history_digest(history)
        except OSError:
            logger.warning("Unable to seal CSP history", exc_info=True)
    if recovery is not None:
        meta["recovery"] = recovery
    pending_path = sitting_dir / PENDING_FILENAME
    if pending_path.is_file():
        with pending_path.open(encoding="utf-8") as fh:
            pending = json.load(fh)
        predecessors = pending.get("unrecovered_predecessors") if isinstance(pending, dict) else None
        if isinstance(predecessors, dict) and predecessors:
            meta["unrecovered_predecessors"] = predecessors
    if has_events:
        meta["video_enabled"] = video_enabled
        meta["event_times_wall"] = list(event_times_wall or [])
        meta["event_times_mono"] = list(event_times_mono or [])
        meta["event_count"] = len(meta["event_times_wall"])
    if recovered:
        meta["recovered"] = True
    if tracks is not None:
        meta["version"] = 5
        meta["video_tracks"] = tracks

    _write_json_atomic(sitting_dir / META_FILENAME, meta)
    _ACTIVE_SITTINGS.discard(_sitting_key(sitting_dir))
    try:
        (sitting_dir / PENDING_FILENAME).unlink(missing_ok=True)
    except OSError:
        pass
    return meta


def load_session_meta(sitting_dir: Path) -> Optional[dict]:
    """读坐画 meta；不存在或损坏返回 None。"""
    try:
        with open(Path(sitting_dir) / META_FILENAME, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def resolve_sitting_dir(work_id: str, sitting_id: str) -> Optional[Path]:
    """解析坐画目录（双段校验防路径穿越）。"""
    work_dir = resolve_work_dir(work_id)
    if work_dir is None:
        return None
    candidate = (work_dir / sitting_id).resolve()
    if candidate.parent != work_dir.resolve() or not candidate.is_dir():
        return None
    return candidate


# ---------------------------------------------------------------------------
# 崩溃恢复 + 旧目录迁移
# ---------------------------------------------------------------------------


class _JournalMappingError(ValueError):
    pass


def _journal_times(path: Path) -> list:
    if not path.exists():
        return []
    result = []
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for index, line in enumerate(lines):
        try:
            mono, wall = map(float, line.strip().split(","))
        except ValueError as exc:
            if index == len(lines) - 1 and not line.endswith("\n"):
                break  # An interrupted final append cannot shift earlier frame indices.
            raise _JournalMappingError("journal_mapping_invalid") from exc
        if not math.isfinite(mono) or not math.isfinite(wall) or (result and mono < result[-1][0]):
            raise _JournalMappingError("journal_mapping_invalid")
        result.append((mono, wall))
    return result


_RECOVERY_REVISION = 0
_RECOVERY_OUTCOMES: deque = deque(maxlen=100)


def recovery_revision() -> int:
    return _RECOVERY_REVISION


def _recovery_fingerprint(sitting_dir: Path, pending: dict) -> dict:
    payload = {k: v for k, v in pending.items() if k != "recovery"}
    files = {}
    names = {
        MASTER_FILENAME,
        "interface.mp4",
        "canvas.mp4",
        TIMES_JOURNAL_FILENAME,
        "interface.times.log",
        "events.log",
    }
    for source in (pending.get("settings", {}).get("video_track_sources") or {}).values():
        names.add(video_track_path(sitting_dir, source).name)
    for name in sorted(names):
        try:
            stat = (sitting_dir / name).stat()
            files[name] = [stat.st_size, stat.st_mtime_ns]
        except FileNotFoundError:
            files[name] = None
    work_stat = (sitting_dir.parent / WORK_FILENAME).stat()
    return {
        "version": _RECOVERY_VERSION,
        "files": files,
        "work": [work_stat.st_size, work_stat.st_mtime_ns],
        "pending": hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest(),
    }


def _recovery_eligible(sitting_dir: Path, root: Path) -> bool:
    if _sitting_key(recordings_root()) != _sitting_key(root):
        return False
    if not (sitting_dir / PENDING_FILENAME).is_file() or (sitting_dir / META_FILENAME).exists():
        return False
    work_key = _sitting_key(sitting_dir.parent)
    return not any(_sitting_key(Path(key).parent) == work_key for key in _ACTIVE_SITTINGS)


def _recovery_chain_block(sitting_dir: Path, pending: dict) -> str:
    work = load_work(sitting_dir.parent) or {}
    names = work.get("sittings", [])
    if sitting_dir.name not in names:
        return "missing_work_entry"
    position = names.index(sitting_dir.name)
    predecessors = pending.get("unrecovered_predecessors") or {}
    if not isinstance(predecessors, dict):
        return "invalid_continuation"
    for child in sitting_dir.parent.iterdir():
        if child.name not in names or child == sitting_dir:
            continue
        index = names.index(child.name)
        if index > position and (child / META_FILENAME).exists():
            return "later_sealed_sitting"
        if index < position and (child / PENDING_FILENAME).exists() and not (child / META_FILENAME).exists():
            if predecessors.get(f"{child.parent.name}/{child.name}") == _pending_record_digest(child):
                continue
            return "earlier_pending_sitting"
    return ""


def _prepare_recovery(sitting_dir: Path, pending: dict) -> tuple:
    from .recovery import recover_video

    settings = dict(pending.get("settings") or {})
    video_enabled = settings.get("video_enabled", True) is not False
    sources = settings.get("video_track_sources") or {}
    multi = bool(sources)
    if not multi and video_enabled:
        sources = {
            settings.get("video_mode", "interface"): {
                "file": MASTER_FILENAME,
                "width": settings.get("capture_width", 0),
                "height": settings.get("capture_height", 0),
            }
        }
    tracks, timelines, observed, originals, outcomes = {}, {}, {}, {}, []
    for mode, source in sources.items():
        if mode not in ("canvas", "interface"):
            raise ValueError("Invalid recording track")
        original = video_track_path(sitting_dir, source)
        journal = "interface.times.log" if multi and mode == "interface" else TIMES_JOURNAL_FILENAME
        try:
            times = _journal_times(sitting_dir / journal)
        except (_JournalMappingError, UnicodeError) as exc:
            if not multi:
                raise _JournalMappingError("journal_mapping_invalid") from exc
            times = []
            originals[journal] = hash_file(sitting_dir / journal)
            result = {
                "status": "unavailable",
                "reason": "journal_mapping_invalid",
                "frame_count": 0,
                "path": str(original),
            }
        else:
            result = recover_video(original, len(times), float(source.get("fps") or MASTER_FPS))
        observed[mode] = times
        outcomes.append(result)
        count = int(result.get("frame_count") or 0)
        good = result["status"] in ("ok", "partial") and 0 < count <= len(times)
        selected = Path(result["path"]) if good else original
        if selected.parent.resolve() != sitting_dir.resolve():
            raise ValueError("Recovery output escaped the sitting")
        video_track_path(sitting_dir, {"file": selected.name})
        times = times[:count] if good else []
        digest = hash_file(selected) if selected.is_file() else None
        if selected != original and original.is_file():
            originals[original.name] = hash_file(original)
        track = {k: v for k, v in source.items() if k != "failed"}
        tracks[mode] = {
            **track,
            "file": selected.name,
            "status": "ok" if good else "failed",
            "fps": source.get("fps") or MASTER_FPS,
            "width": int(result.get("width") or source.get("width") or 0),
            "height": int(result.get("height") or source.get("height") or 0),
            "frame_count": len(times),
            "frame_times_mono": [t[0] for t in times],
            "frame_times_wall": [t[1] for t in times],
            "final_frame_index": None,
            "master_sha256": digest,
            **({"error": result.get("reason", "")} if not good else {}),
        }
        timelines[mode] = times
    events = (
        _journal_times(sitting_dir / ("events.log" if multi else TIMES_JOURNAL_FILENAME))
        if multi or not video_enabled
        else []
    )
    diagnostic = {
        "state": "unavailable",
        "observed_frame_count": sum(map(len, observed.values())),
        "reasons": sorted({r.get("reason", "") for r in outcomes if r.get("reason")}),
    }
    if any(r["status"] == "retry" for r in outcomes):
        diagnostic["state"] = "retry"
        return None, diagnostic
    usable = [mode for mode, track in tracks.items() if track["status"] == "ok"]
    if not usable and not events and (video_enabled or not pending.get("stopped_at")):
        return None, diagnostic
    primary = settings.get("video_mode", "canvas" if multi else "interface")
    if usable and primary not in usable:
        primary = usable[0]
    times = timelines.get(primary, []) if usable else []
    reference = events or observed.get(primary, []) or times
    settings["video_enabled"] = bool(usable)
    settings["video_mode"] = primary
    recovery = {
        "version": _RECOVERY_VERSION,
        "original_sha256": originals,
        "outcome": "complete" if all(r["status"] == "ok" for r in outcomes) else "partial",
    }
    reasons = sorted({r["reason"] for r in outcomes if r["status"] != "ok" and r.get("reason")})
    if reasons:
        recovery["reasons"] = reasons
    if not multi and video_enabled:
        original_times = observed.get(primary, [])
        recovery["observed_frame_count"] = len(original_times)
        if len(times) != len(original_times):
            recovery["observed_frame_times_wall"] = [t[1] for t in original_times]
    primary_track = tracks.get(primary, {}) if usable else {}
    kwargs = {
        "frame_count": len(times),
        "width": primary_track.get("width", 0),
        "height": primary_track.get("height", 0),
        "frame_times_wall": [t[1] for t in times],
        "frame_times_mono": [t[0] for t in times],
        "started_at": float(pending.get("started_at") or (reference[0][1] if reference else pending["stopped_at"])),
        "stopped_at": float(pending.get("stopped_at") or reference[-1][1]),
        "settings": settings,
        "final_frame_index": None,
        "recovered": True,
        "tracks": tracks if multi else None,
        "recovery": recovery,
        "master_file": primary_track.get("file", MASTER_FILENAME),
        "master_sha256": primary_track.get("master_sha256"),
    }
    if multi or not video_enabled:
        kwargs.update(event_times_wall=[t[1] for t in events], event_times_mono=[t[0] for t in events])
    return kwargs, diagnostic


def telemetry_id(value: str) -> str:
    """Correlate sessions without exposing renamed archive directories."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24] if value else ""


def _note_recovery_outcome(sitting_dir: Path, kwargs: Optional[dict], diagnostic: dict, elapsed_s: float) -> None:
    """Counts and reason codes only; the bridge drains these for telemetry."""
    _RECOVERY_OUTCOMES.append(
        {
            "sitting_id": telemetry_id(sitting_dir.name),
            "work_id": telemetry_id(sitting_dir.parent.name),
            "state": kwargs["recovery"]["outcome"] if kwargs is not None else diagnostic.get("state", ""),
            "reasons": ",".join(diagnostic.get("reasons") or []),
            "frame_count": int(kwargs["frame_count"]) if kwargs is not None else 0,
            "observed_frame_count": int(diagnostic.get("observed_frame_count") or 0),
            "elapsed_ms": int(elapsed_s * 1000),
        }
    )


def take_recovery_outcomes() -> list[dict]:
    """Return and clear what the last recovery scans did to each sitting."""
    outcomes = []
    while _RECOVERY_OUTCOMES:
        outcomes.append(_RECOVERY_OUTCOMES.popleft())
    return outcomes


def recover_orphan_sittings(attest: bool = True, *, force: bool = False) -> int:
    """Validate pending media in a worker; retain unreadable originals without sealing success."""
    global _RECOVERY_REVISION
    if not _RECOVERY_SCAN_LOCK.acquire(blocking=False):
        return 0
    recovered_dirs = []
    try:
        root = recordings_root()
        if not root.is_dir():
            return 0
        # Settle destinations before sealing anything, then scan each final work in chain order.
        for sitting_dir in pending_recovery_sittings():
            if not _ARCHIVE_STATE_LOCK.acquire(blocking=False):
                continue
            try:
                if load_work(sitting_dir.parent) is None or not _recovery_eligible(sitting_dir, root):
                    continue
                with open(sitting_dir / PENDING_FILENAME, encoding="utf-8") as fh:
                    pending = json.load(fh)
                if not force and _pending_identity(sitting_dir) in _RECOVERY_ACKNOWLEDGED:
                    continue
                settings = pending.get("settings") or {}
                if "shutdown_target_work_id" not in settings:
                    continue
                _, sitting_dir = retarget_sitting(sitting_dir, settings["shutdown_target_work_id"])
                release_sitting(sitting_dir)
                settings.pop("shutdown_target_work_id")
                update_pending(sitting_dir, settings=settings)
            except Exception:
                logger.exception("[Archive] Pending recovery target failed: %s", sitting_dir)
            finally:
                _ARCHIVE_STATE_LOCK.release()
        for work_dir in list(root.iterdir()):
            if not work_dir.is_dir() or load_work(work_dir) is None:
                continue
            order = (load_work(work_dir) or {}).get("sittings", [])
            children = sorted(work_dir.iterdir(), key=lambda p: order.index(p.name) if p.name in order else len(order))
            for sitting_dir in children:
                if not sitting_dir.is_dir() or not _recovery_eligible(sitting_dir, root):
                    continue
                key = _sitting_key(sitting_dir)
                try:
                    with open(sitting_dir / PENDING_FILENAME, encoding="utf-8") as fh:
                        pending = json.load(fh)
                    if not force and _pending_identity(sitting_dir) in _RECOVERY_ACKNOWLEDGED:
                        continue
                    settings = pending.get("settings") or {}
                    if "shutdown_target_work_id" in settings:
                        continue
                    fingerprint = _recovery_fingerprint(sitting_dir, pending)
                    chain_block = _recovery_chain_block(sitting_dir, pending)
                    if chain_block == "earlier_pending_sitting":
                        continue
                    previous = pending.get("recovery") or {}
                    if not force and previous.get("fingerprint") == fingerprint:
                        if previous.get("state") == "unavailable" or previous.get("retry_after", 0) > time.time():
                            continue
                    _RECOVERING_SITTINGS.add(key)
                    recovery_started = time.monotonic()
                    try:
                        if chain_block:
                            kwargs = None
                            diagnostic = {"state": "unavailable", "reasons": [chain_block]}
                        else:
                            kwargs, diagnostic = _prepare_recovery(sitting_dir, pending)
                    except _JournalMappingError:
                        kwargs = None
                        diagnostic = {"state": "unavailable", "reasons": ["journal_mapping_invalid"]}
                    if not _ARCHIVE_STATE_LOCK.acquire(blocking=False):
                        continue
                    try:
                        if not _recovery_eligible(sitting_dir, root):
                            continue
                        with open(sitting_dir / PENDING_FILENAME, encoding="utf-8") as fh:
                            latest = json.load(fh)
                        if _recovery_fingerprint(sitting_dir, latest) != fingerprint:
                            continue
                        if kwargs is not None:
                            finalize_sitting(sitting_dir, work_dir=sitting_dir.parent, **kwargs)
                            recovered_dirs.append(sitting_dir)
                        else:
                            diagnostic.update(fingerprint=fingerprint, retry_after=time.time() + 300)
                            latest["recovery"] = diagnostic
                            _write_json_atomic(sitting_dir / PENDING_FILENAME, latest)
                        _RECOVERY_REVISION += 1
                        _note_recovery_outcome(sitting_dir, kwargs, diagnostic, time.monotonic() - recovery_started)
                    finally:
                        _ARCHIVE_STATE_LOCK.release()
                except Exception:
                    logger.exception("[Archive] Pending recovery failed: %s", sitting_dir)
                finally:
                    _RECOVERING_SITTINGS.discard(key)
    finally:
        _RECOVERY_SCAN_LOCK.release()
    if attest and recovered_dirs:

        def attest_recovered() -> None:
            for sitting in recovered_dirs:
                try:
                    attest_session(sitting)
                except Exception:
                    logger.exception("[Archive] Recovered attestation failed: %s", sitting)

        threading.Thread(target=attest_recovered, name="RecoveredSittingAttest", daemon=True).start()
    return len(recovered_dirs)


@_archive_mutation
def _migrate_legacy() -> None:
    """把旧的平铺 session 目录（recordings/<sitting>/session.json）包进作品层。

    不改写旧 session.json（可能已被 TSA 签章，必须字节不动）——
    归属关系由新建的 work.json 承载。
    """
    root = recordings_root()
    if not root.is_dir():
        return
    for d in list(root.iterdir()):
        if not _SESSION_DIR_RE.fullmatch(d.name):
            continue
        try:
            if not _is_archive_entry(d) or (d / WORK_FILENAME).exists() or not (d / META_FILENAME).is_file():
                continue
            work_dir = _unique_dir(root, WORK_PREFIX + d.name)
            work_dir.mkdir(parents=True)
            target = work_dir / d.name
            os.replace(d, target)
            meta = load_session_meta(target) or {}
            _save_work(
                work_dir,
                {
                    "version": 1,
                    "work_id": work_dir.name,
                    "title": "",
                    "status": "done",
                    "created_at": meta.get("created_at", ""),
                    "sittings": [d.name],
                },
            )
            logger.info("[Archive] 旧档案已迁移进作品层: %s", work_dir.name)
        except OSError:
            logger.exception("[Archive] 旧档案迁移失败: %s", d)


# ---------------------------------------------------------------------------
# RFC 3161 存证（坐画级）
# ---------------------------------------------------------------------------


def attestation_path(sitting_dir: Path) -> Path:
    return Path(sitting_dir) / ATTESTATION_FILENAME


def load_attestation(sitting_dir: Path) -> Optional[dict]:
    """读时间戳存证元数据；未存证/损坏返回 None。"""
    try:
        with open(attestation_path(sitting_dir), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# 本次进程内已失败的坐画：别在每次出卡时反复重试 TSA（下次启动会再试）
_ATTEST_FAILED: set = set()


def attest_session(sitting_dir: Path, timeout: int = 8, force_retry: bool = False) -> Optional[dict]:
    """对 session.json 申请 RFC 3161 可信时间戳（DigiCert 优先，自动故障转移）。

    一场只签一次：已有 attestation.json 直接复用（TSA 时间戳的意义就在
    "签发那一刻"，重签反而毁证据链）。网络/依赖失败一律 fail-open 返回
    None —— 卡片与导出不因存证失败受阻。
    force_retry = 用户显式补签：绕过进程内失败记忆再试一次。
    """
    sitting_dir = Path(sitting_dir)
    existing = load_attestation(sitting_dir)
    if existing and (sitting_dir / TSR_FILENAME).is_file():
        return existing
    if existing:
        logger.warning("[Archive] 时间戳元数据存在但令牌缺失 sitting=%s", sitting_dir.name)
    key = str(sitting_dir)
    if key in _ATTEST_FAILED:
        if not force_retry:
            return None
        _ATTEST_FAILED.discard(key)
    meta_file = sitting_dir / META_FILENAME
    if not meta_file.exists():
        return None
    try:
        from tools.rights.tsa_client import TSAClient

        client = TSAClient(provider="digicert", timeout=timeout)
        res = client.timestamp_file(meta_file, sitting_dir / TSR_FILENAME)
        if not res.get("success"):
            logger.warning("[Archive] TSA 存证失败（fail-open） sitting=%s: %s", sitting_dir.name, res.get("message"))
            _ATTEST_FAILED.add(key)
            return None
        att = {
            "version": 1,
            "hashed_file": META_FILENAME,
            "sha256": res.get("hash", ""),
            "algorithm": res.get("algorithm", "SHA256"),
            "issuer": res.get("issuer", ""),
            "timestamp": res.get("timestamp", ""),
            "tsr_file": TSR_FILENAME,
        }
        _write_json_atomic(sitting_dir / ATTESTATION_FILENAME, att)
        logger.info("[Archive] TSA 存证完成: %s @ %s", att["issuer"], att["timestamp"])
        return att
    except Exception as e:
        logger.warning("[Archive] TSA 存证异常（fail-open） sitting=%s: %s", sitting_dir.name, e)
        _ATTEST_FAILED.add(key)
        return None
