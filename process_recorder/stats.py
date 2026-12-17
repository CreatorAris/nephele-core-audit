"""
Nephele Workshop - Process Recorder Session Stats
Developer: ArisFusion Studio

从 session.json（过程档案 meta）计算创作战绩：给战绩卡 / 数据中心用的
可分享事实。纯函数，不碰磁盘。

口径要点：
- 笔数剔除停止时补拍的成品帧（它不是一次落笔）。
- "实际动笔时长"用帧间隔累加：相邻两笔间隔 > IDLE_GAP_S 视为离席，
  不计入。比总跨时诚实得多，也是卡上最有说服力的数字。
- 节奏曲线按总跨时等分桶（休息段自然成为低谷，不掩饰）。
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import date, datetime, time, timedelta
from itertools import chain, pairwise

# 相邻两笔间隔超过这个秒数视为离席（休息/查资料），不计入动笔时长
IDLE_GAP_S = 300.0


def active_gap(previous: float, current: float) -> float:
    """Active time represented by a pair of observed strokes."""
    delta = current - previous
    return delta if 0 < delta <= IDLE_GAP_S else 0.0


# 时间轴摸鱼折叠三参数：硬门槛以上必折；其余空档占剩余工作跨时比例过大也折
# （折叠会放大段内空白——20 分钟休息在被压缩的轴上能吃掉三成宽度）；下限兜底防鱼刷屏
COLLAPSE_GAP_HARD_S = 1800.0
COLLAPSE_GAP_MIN_S = 600.0
COLLAPSE_GAP_FRACTION = 0.15
# 节奏曲线桶数（sparkline 分辨率）
RHYTHM_BUCKETS = 64
# 峰值手速的滑动窗口（秒）
PACE_WINDOW_S = 60.0
# 连击判定：相邻两笔间隔不超过这个秒数算同一段连击
BURST_GAP_S = 2.0
# 深夜创作判定区间 [0, 5) 点
NIGHT_HOURS = range(0, 5)


def activity_times(meta: dict) -> list[float]:
    """Activity timestamps, with legacy video frames as the fallback."""
    if "event_times_wall" in meta:
        return list(meta.get("event_times_wall") or [])
    observed = meta.get("recovery", {}).get("observed_frame_times_wall")
    if observed is not None:
        return list(observed)
    times = list(meta.get("frame_times_wall") or [])
    final_idx = meta.get("final_frame_index")
    if final_idx is not None and 0 <= final_idx < len(times):
        del times[final_idx]
    return times


def parse_card_range(first: str, last: str) -> tuple[date, date] | None:
    """Read the inclusive local calendar range shared by both card dialogs."""
    if first == last == "":
        return None
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    if start.isoformat() != first or end.isoformat() != last or end < start or end == date.max:
        raise ValueError("Invalid card date range")
    return start, end


def filter_sitting(meta: dict, first_day: date, last_day: date) -> dict | None:
    """Clip a sitting in memory; retain original frame indices for verified image selection."""
    started = float(meta.get("started_at_wall") or 0)
    stopped = float(meta.get("stopped_at_wall") or 0)
    if (
        started
        and stopped
        and (datetime.fromtimestamp(started).date() > last_day or datetime.fromtimestamp(stopped).date() < first_day)
    ):
        return None
    times = sorted(activity_times(meta))
    if not started:
        try:
            started = datetime.fromisoformat(str(meta.get("created_at") or "").replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            started = times[0] if times else 0
    if times:
        started = min(started or times[0], times[0])
    stopped = max(stopped, times[-1] if times else started)
    if not started:
        return None
    first_recorded, last_recorded = datetime.fromtimestamp(started).date(), datetime.fromtimestamp(stopped).date()
    if first_recorded > last_day or last_recorded < first_day:
        return None
    # Only convert midnights that actually cut this sitting (Windows has a limited CRT timestamp range).
    lower = datetime.combine(first_day, time.min).timestamp() if first_recorded < first_day else float("-inf")
    upper = (
        datetime.combine(last_day + timedelta(days=1), time.min).timestamp()
        if last_recorded > last_day
        else float("inf")
    )
    left, right = bisect_left(times, lower), bisect_left(times, upper)
    if stopped == lower and started < lower and left == right:
        return None
    clipped = dict(
        meta,
        started_at_wall=max(started, lower),
        stopped_at_wall=min(stopped, upper),
        event_times_wall=times[left:right],
    )
    # Neighbours classify the boundary gap by its original length without adding phantom strokes.
    clipped["_card_neighbours"] = (times[left - 1] if left else None, times[right] if right < len(times) else None)
    clipped["_card_last_day"] = last_day.isoformat()
    clipped["_card_partial"] = started < lower or stopped >= upper
    if clipped["_card_partial"]:
        clipped["settings"] = dict(meta.get("settings") or {})
        clipped["settings"].pop("input_stats", None)
    return clipped


def compute_session_stats(meta: dict) -> dict:
    """从会话 meta 计算战绩。字段缺失/零帧时返回全零结构，不抛异常。

    返回：
      stroke_count        有效落笔数（剔除成品帧）
      total_span_s        总跨时（开始到停止）
      active_s            实际动笔时长（离席已扣）
      break_count         离席次数
      break_total_s       离席总时长
      longest_break_s     最长离席
      longest_focus_s     最长连续专注段
      avg_pace_per_min    平均手速（笔/分钟，按动笔时长）
      peak_pace_per_min   峰值手速（60s 滑窗）
      longest_streak      最长连击（间隔 ≤ BURST_GAP_S 的连续笔数）
      busiest_hour_clock  落笔最多的钟点（"21:00"；不足一小时数据为 ""）
      busiest_hour_count  该钟点的落笔数
      rhythm              长度 RHYTHM_BUCKETS 的落笔密度桶
      timeline            摸鱼折叠时间轴：按 COLLAPSE_GAP_* 自适应判定切段，
                          [{"kind":"seg","span_s",...,"rhythm","stroke_count","start_clock"} |
                           {"kind":"gap","span_s",...}]；没有可折叠空档时为 []
      started_wall / stopped_wall  起止墙钟时间戳（卡片画时间刻度用）
      date / start_clock / end_clock / is_night
      app_title / width / height / session_id
    """
    times = activity_times(meta)
    times.sort()

    started = float(meta.get("started_at_wall") or 0)
    if not started:
        created = str(meta.get("created_at") or "")
        if created[10:11] in ("T", " "):
            try:
                started = datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
            except (OSError, ValueError, OverflowError):
                pass
        if times:
            started = min(started, times[0]) if started else times[0]
    stopped = float(meta.get("stopped_at_wall") or (times[-1] if times else 0))
    total_span = max(0.0, stopped - started)

    stats = {
        "session_id": meta.get("session_id", ""),
        "stroke_count": len(times),
        "total_span_s": total_span,
        "active_s": 0.0,
        "break_count": 0,
        "break_total_s": 0.0,
        "longest_break_s": 0.0,
        "longest_focus_s": 0.0,
        "avg_pace_per_min": 0.0,
        "peak_pace_per_min": 0,
        "longest_streak": 0,
        "busiest_hour_clock": "",
        "busiest_hour_count": 0,
        "rhythm": [0] * RHYTHM_BUCKETS,
        "timeline": [],
        "started_wall": started,
        "stopped_wall": stopped,
        "date": "",
        "start_clock": "",
        "end_clock": "",
        "is_night": False,
        "app_title": (meta.get("settings") or {}).get("window_title", ""),
        "width": (meta.get("master") or {}).get("width", 0),
        "height": (meta.get("master") or {}).get("height", 0),
        # #47 输入统计：undo_count = -1 表示老档案没有采集（卡面藏格），
        # 0 是真实的"零次撤销"。
        "undo_count": int(((meta.get("settings") or {}).get("input_stats") or {}).get("undo_count", -1)),
        "redo_count": int(((meta.get("settings") or {}).get("input_stats") or {}).get("redo_count", -1)),
    }
    if started > 0:
        dt0 = datetime.fromtimestamp(started)
        stats["date"] = dt0.strftime("%Y-%m-%d")
        stats["start_clock"] = dt0.strftime("%H:%M")
    if stopped > 0:
        stats["end_clock"] = datetime.fromtimestamp(stopped).strftime("%H:%M")
    before, after = meta.get("_card_neighbours", (None, None))
    gap_times = chain(() if before is None else (before,), times, () if after is None else (after,))

    # ── 动笔时长 / 离席 / 专注段 / 连击：按相邻间隔切分 ──
    active = 0.0
    focus = 0.0
    longest_focus = 0.0
    daily_active = {}
    for a, b in pairwise(gap_times):
        left, right = (max(a, started), min(b, stopped)) if "_card_neighbours" in meta else (a, b)
        duration = right - left
        if duration <= 0:
            continue
        if b - a > IDLE_GAP_S:
            stats["break_count"] += 1
            stats["break_total_s"] += duration
            stats["longest_break_s"] = max(stats["longest_break_s"], duration)
            longest_focus = max(longest_focus, focus)
            focus = 0.0
        else:
            active += duration
            focus += duration
            if "_card_neighbours" in meta:
                day = datetime.fromtimestamp(left).date()
                if day == datetime.fromtimestamp(right).date():
                    daily_active[day] = daily_active.get(day, 0.0) + duration
                else:
                    next_day = day + timedelta(days=1)
                    midnight = datetime.combine(next_day, time.min).timestamp()
                    daily_active[day] = daily_active.get(day, 0.0) + (midnight - left)
                    if right > midnight:
                        daily_active[next_day] = daily_active.get(next_day, 0.0) + (right - midnight)
    if "_card_neighbours" in meta:
        stats["_card_daily_active"] = {day.isoformat(): seconds for day, seconds in daily_active.items()}
    stats["active_s"] = active
    stats["longest_focus_s"] = max(longest_focus, focus)
    if not times:
        return stats
    if active > 0:
        stats["avg_pace_per_min"] = len(times) / (active / 60.0)

    # ── 峰值手速：60s 滑窗双指针 ──
    peak = 1
    left = 0
    streak = longest_streak = 1
    for right in range(len(times)):
        while times[right] - times[left] > PACE_WINDOW_S:
            left += 1
        peak = max(peak, right - left + 1)
        if right > 0:
            streak = streak + 1 if times[right] - times[right - 1] <= BURST_GAP_S else 1
            longest_streak = max(longest_streak, streak)
    stats["longest_streak"] = longest_streak
    stats["peak_pace_per_min"] = peak

    # ── 最猛时段：按本地钟点分桶 ──
    clock, count = _busiest_hour(times)
    stats["busiest_hour_clock"] = clock
    stats["busiest_hour_count"] = count

    # ── 节奏桶：总跨时等分，休息段自然成低谷 ──
    if total_span > 0:
        stats["rhythm"] = _rhythm_buckets(times, started, total_span, RHYTHM_BUCKETS)
    else:
        stats["rhythm"][0] = len(times)

    # ── 摸鱼折叠时间轴：自适应判定哪些空档折叠成摸鱼标记 ──
    # 硬门槛以上必折；其余空档从大到小贪心，占剩余工作跨时比例过大也折
    # （每折一段剩余跨时变小，门槛随之下调，直到最大的剩余空档也够不上）
    if total_span > 0:
        lead = max(0.0, times[0] - started)
        trail = max(0.0, stopped - times[-1])
        # 候选键：-1 = 开录到首笔，i = 第 i 笔之后，len(times)-1 = 末笔到停录
        cand: list[tuple[float, int]] = []
        if lead > COLLAPSE_GAP_MIN_S:
            cand.append((lead, -1))
        for i, (a, b) in enumerate(zip(times, times[1:], strict=False)):
            if b - a > COLLAPSE_GAP_MIN_S:
                cand.append((b - a, i))
        if trail > COLLAPSE_GAP_MIN_S:
            cand.append((trail, len(times) - 1))

        folded: set[int] = set()
        work = total_span
        for g, key in sorted(cand, key=lambda x: -x[0]):
            if g >= COLLAPSE_GAP_HARD_S or g > max(COLLAPSE_GAP_MIN_S, COLLAPSE_GAP_FRACTION * (work - g)):
                folded.add(key)
                work -= g
            else:
                break  # 从大到小，这个不够格后面更小的也不够

        if folded:
            groups: list[list[float]] = [[times[0]]]
            for i, (a, b) in enumerate(zip(times, times[1:], strict=False)):
                if i in folded:
                    groups.append([b])
                else:
                    groups[-1].append(b)

            timeline: list[dict] = []
            if -1 in folded:
                timeline.append({"kind": "gap", "span_s": lead})
            for gi, g in enumerate(groups):
                # 首末段在空档没被折叠时吸收起止时刻，轴两端不丢时间
                seg_start = min(g[0], started) if gi == 0 and -1 not in folded else g[0]
                last = gi == len(groups) - 1
                seg_end = max(g[-1], stopped) if last and len(times) - 1 not in folded else g[-1]
                span = max(1.0, seg_end - seg_start)
                n = max(1, min(RHYTHM_BUCKETS, int(span // 30) + 1))
                timeline.append(
                    {
                        "kind": "seg",
                        "span_s": span,
                        "stroke_count": len(g),
                        "start_clock": datetime.fromtimestamp(seg_start).strftime("%H:%M"),
                        "started_wall": seg_start,
                        "rhythm": _rhythm_buckets(g, seg_start, span, n),
                    }
                )
                if not last:
                    timeline.append({"kind": "gap", "span_s": groups[gi + 1][0] - g[-1]})
            if len(times) - 1 in folded:
                timeline.append({"kind": "gap", "span_s": trail})
            stats["timeline"] = timeline

    stats["is_night"] = any(datetime.fromtimestamp(t).hour in NIGHT_HOURS for t in times)
    return stats


def _rhythm_buckets(times: list, start: float, span: float, n: int) -> list:
    """把落笔时间按 [start, start+span) 等分进 n 个密度桶。"""
    buckets = [0] * n
    for t in times:
        i = int((t - start) / span * n)
        buckets[min(n - 1, max(0, i))] += 1
    return buckets


def _busiest_hour(times: list) -> tuple:
    """落笔最多的本地钟点。返回 ("21:00", count)；空列表返回 ("", 0)。"""
    if not times:
        return "", 0
    hour_counts: dict[tuple, int] = {}
    for t in times:
        dt = datetime.fromtimestamp(t)
        key = (dt.date(), dt.hour)
        hour_counts[key] = hour_counts.get(key, 0) + 1
    best_key = max(hour_counts, key=hour_counts.get)  # type: ignore[arg-type]
    return f"{best_key[1]:02d}:00", hour_counts[best_key]


def compute_work_stats(metas: list) -> dict:
    """作品级聚合：多场坐画的 meta 列表（按时间顺序）→ 全程战绩。

    可加的直接求和（笔数/动笔/休息），峰值类取各场极值，最猛时段用
    全作品的落笔时间重新分桶。另出 sittings 时间线（战绩卡的坐画分布条）
    与 历时天数（首末场日历跨度）。单场输入时与 compute_session_stats
    等价（外加 work 字段），调用方不用分叉。
    """
    per = [compute_session_stats(m) for m in metas]
    per.sort(key=lambda s: s["started_wall"])
    if not per:
        base = compute_session_stats({})
        base.update({"sitting_count": 0, "days_span": 0, "first_date": "", "last_date": "", "sittings": []})
        return base

    agg = dict(per[-1])  # 元信息（app/尺寸/末场时刻）取最后一场
    agg["stroke_count"] = sum(s["stroke_count"] for s in per)
    agg["total_span_s"] = sum(s["total_span_s"] for s in per)
    agg["active_s"] = sum(s["active_s"] for s in per)
    agg["break_count"] = sum(s["break_count"] for s in per)
    agg["break_total_s"] = sum(s["break_total_s"] for s in per)
    agg["longest_break_s"] = max(s["longest_break_s"] for s in per)
    agg["longest_focus_s"] = max(s["longest_focus_s"] for s in per)
    agg["peak_pace_per_min"] = max(s["peak_pace_per_min"] for s in per)
    agg["longest_streak"] = max(s["longest_streak"] for s in per)
    agg["avg_pace_per_min"] = agg["stroke_count"] / (agg["active_s"] / 60.0) if agg["active_s"] > 0 else 0.0
    agg["is_night"] = any(s["is_night"] for s in per)
    # 输入统计：只聚合采集过的场（-1 = 老档案缺数据）；全部缺 → -1 藏格。
    _undo_known = [s["undo_count"] for s in per if s.get("undo_count", -1) >= 0]
    agg["undo_count"] = sum(_undo_known) if _undo_known else -1
    _redo_known = [s["redo_count"] for s in per if s.get("redo_count", -1) >= 0]
    agg["redo_count"] = sum(_redo_known) if _redo_known else -1
    if any(meta.get("_card_partial") for meta in metas):
        agg["undo_count"] = agg["redo_count"] = -1

    # 最猛时段跨场重算：把所有落笔时间（剔除各场成品帧）并到一起分桶
    all_times: list[float] = []
    for m in metas:
        all_times.extend(activity_times(m))
    clock, count = _busiest_hour(all_times)
    agg["busiest_hour_clock"] = clock
    agg["busiest_hour_count"] = count

    # 坐画时间线 + 历时（rhythm/span 供卡片在段内画该场的节奏天际线）
    agg["sittings"] = [
        {
            "date": s["date"],
            "start_clock": s["start_clock"],
            "end_clock": s["end_clock"],
            "started_wall": s["started_wall"],
            "stopped_wall": s["stopped_wall"],
            "active_s": s["active_s"],
            "stroke_count": s["stroke_count"],
            "rhythm": s["rhythm"],
            "timeline": s["timeline"],
            "span_s": s["total_span_s"],
        }
        for s in per
    ]
    agg["sitting_count"] = len(per)
    first = next((s for s in per if s["started_wall"] > 0), per[0])
    last = max(per, key=lambda s: s["stopped_wall"])
    agg.update(
        started_wall=first["started_wall"],
        start_clock=first["start_clock"],
        stopped_wall=last["stopped_wall"],
        end_clock=last["end_clock"],
    )
    agg["first_date"] = first["date"]
    agg["last_date"] = (
        datetime.fromtimestamp(last["stopped_wall"]).strftime("%Y-%m-%d") if last["stopped_wall"] > 0 else last["date"]
    )
    if metas and metas[0].get("_card_last_day"):
        agg["last_date"] = min(agg["last_date"], metas[0]["_card_last_day"])
    try:
        d0 = datetime.strptime(agg["first_date"], "%Y-%m-%d").date()
        d1 = datetime.strptime(agg["last_date"], "%Y-%m-%d").date()
        agg["days_span"] = (d1 - d0).days + 1
    except ValueError:
        agg["days_span"] = 1
    return agg


# ─────────────────────────────────────────────────────────────────────
# 跨作品按日聚合 —— 工作台「绘画统计」四卡（热力图/纪录/落笔无悔/作息钟）
# 的唯一数据源，记录卡的对比基线也从这里拿。
#
# 输出是纯可序列化 dict（无本机路径）：导出快照 / 手机端查看 / 将来若做
# 云备份权益都直接复用，不再造第二个 schema。
#
# 成本：全量读一遍所有 session.json。重度用户（百万笔/年）的帧时间轴很大，
# 首次扫描可能到秒级 —— 两层缓存兜住：per-sitting 摘要按 (路径, mtime)
# 进程内记忆化（重扫只 stat 不重 parse），整体结果再吃 TTL + 显式失效
# （存档/丢弃/删除时由 bridge 调 invalidate_daily_activity_cache）。
# ─────────────────────────────────────────────────────────────────────

# 里程碑阶梯（2026-08-29 拍板，按职业档 10k 笔/天校准）
MILESTONE_LADDER = [1_000, 10_000, 100_000, 500_000, 1_000_000, 5_000_000, 10_000_000]

# 夜画 = 20:00 起到次日 06:00 前
_NIGHT_HOURS = frozenset(list(range(20, 24)) + list(range(0, 6)))

_DAILY_TTL_S = 300.0
_daily_cache: dict = {}  # {"ts": float, "result": dict}
_sitting_memo: dict = {}  # {(str(path), mtime): per-sitting summary}


def invalidate_daily_activity_cache() -> None:
    """存档/丢弃/删除后调用；per-sitting 记忆化按 mtime 自失效，不清。"""
    _daily_cache.clear()


# 宿主软件识别：进程名前缀优先（新档案 settings.source_process），老档案只有
# window_title，按标题尾巴的产品名兜底。认不出 → ""（前端归"其他"）。
_HOST_BY_PROCESS = (
    ("clipstudiopaint", "CLIP STUDIO PAINT"),
    ("photoshop", "Photoshop"),
    ("sai2", "SAI 2"),
    ("sai", "SAI"),
    ("krita", "Krita"),
    ("gimp", "GIMP"),
    ("aseprite", "Aseprite"),
    ("udmpaint", "优动漫PAINT"),
    ("medibangpaint", "MediBang Paint"),
    ("firealpaca", "FireAlpaca"),
    ("azpainter", "AzPainter"),
    ("paintstorm", "Paintstorm"),
    ("opencanvas", "openCanvas"),
    ("artrage", "ArtRage"),
    ("rebelle", "Rebelle"),
    ("painter", "Corel Painter"),
    ("mypaint", "MyPaint"),
)
_HOST_BY_TITLE = (
    ("clip studio paint", "CLIP STUDIO PAINT"),
    ("paint4.", "优动漫PAINT"),
    ("paint3.", "优动漫PAINT"),
    ("photoshop", "Photoshop"),
    ("painttool sai", "SAI"),
    ("sai ver", "SAI"),
    ("krita", "Krita"),
    ("gimp", "GIMP"),
    ("aseprite", "Aseprite"),
    ("medibang", "MediBang Paint"),
    ("firealpaca", "FireAlpaca"),
    ("azpainter", "AzPainter"),
    ("paintstorm", "Paintstorm"),
    ("rebelle", "Rebelle"),
)
# 每场动笔时长分桶上沿（秒）；末桶开区间
SITTING_LENGTH_EDGES_S = (1800, 3600, 7200, 14400)


def host_app_name(settings: dict) -> str:
    """录制设置 → 宿主绘画软件的展示名，认不出返回 ""。"""
    proc = str((settings or {}).get("source_process") or "").lower()
    if proc:
        for prefix, name in _HOST_BY_PROCESS:
            if proc.startswith(prefix):
                return name
    title = str((settings or {}).get("window_title") or "").lower()
    for token, name in _HOST_BY_TITLE:
        if token in title:
            return name
    return ""


def _sitting_length_bucket(active_s: float) -> int:
    for i, edge in enumerate(SITTING_LENGTH_EDGES_S):
        if active_s < edge:
            return i
    return len(SITTING_LENGTH_EDGES_S)


def _sitting_summary(sitting_dir, first_day: date | None = None, last_day: date | None = None) -> dict | None:
    """单场坐画的聚合原料。按 (path, session.json mtime) 记忆化。"""
    from pathlib import Path

    from . import archive

    meta_path = Path(sitting_dir) / archive.META_FILENAME
    try:
        mtime = meta_path.stat().st_mtime
    except OSError:
        return None
    key = (str(meta_path), mtime)
    hit = _sitting_memo.get(key)
    if hit is not None:
        if first_day is None:
            return hit
        if hit["end_date"] < first_day.isoformat() or hit["date"] > last_day.isoformat():
            return None
        if hit["date"] == hit["end_date"]:
            return hit

    meta = archive.load_session_meta(Path(sitting_dir))
    if meta is not None and first_day is not None:
        meta = filter_sitting(meta, first_day, last_day)
    if meta is None:
        return None
    s = compute_session_stats(meta)
    times = activity_times(meta)

    # 每一笔按自身时间戳归日/归钟点（跨零点的通宵坐画各归各天）；
    # active_s 无法逐笔拆，归开录日 —— 口径差异可接受，文档已述。
    day_strokes: dict[str, int] = {}
    hours = [0] * 24
    for t in times:
        dt = datetime.fromtimestamp(t)
        d = dt.strftime("%Y-%m-%d")
        day_strokes[d] = day_strokes.get(d, 0) + 1
        hours[dt.hour] += 1

    settings = meta.get("settings") or {}
    input_stats = settings.get("input_stats") or {}
    out = {
        "date": s["date"],
        "day_strokes": day_strokes,
        "hours": hours,
        "active_s": float(s["active_s"]),
        "span_s": float(s["total_span_s"]),
        "stroke_count": int(s["stroke_count"]),
        "undo_count": int(s["undo_count"]),  # -1 = 老档案未采集
        "redo_count": int(s["redo_count"]),
        "key_press_count": int(input_stats.get("key_press_count", -1)),
        "click_count": int(input_stats.get("click_count", -1)),
        "break_count": int(s["break_count"]),
        "longest_focus_s": float(s["longest_focus_s"]),
        "peak_pace_per_min": int(s["peak_pace_per_min"]),
        "month": s["date"][:7] if s["date"] else "",
        "host_app": host_app_name(settings),
    }
    if first_day is None:
        out["end_date"] = (
            datetime.fromtimestamp(s["stopped_wall"]).date().isoformat() if s["stopped_wall"] else out["date"]
        )
        _sitting_memo[key] = out
    else:
        out["day_active"] = s["_card_daily_active"]
    return out


def daily_activity(*, first_day: date | None = None, last_day: date | None = None) -> dict:
    """Summarize the archive or an inclusive card period; only full-history reports use the dashboard TTL."""
    import time as _time

    hit = _daily_cache.get("result")
    if (first_day is None) != (last_day is None) or (first_day is not None and last_day < first_day):
        raise ValueError("Both ends of a date range are required in chronological order")
    if first_day is None and hit is not None and _time.monotonic() - _daily_cache.get("ts", 0) < _DAILY_TTL_S:
        return hit

    from . import archive

    days: dict[str, dict] = {}
    hours = [0] * 24
    total_strokes = 0
    longest_sitting = {"active_s": 0.0, "date": ""}
    monthly: dict[str, dict] = {}  # month -> {strokes(有input_stats的), undo}
    works_agg: list[dict] = []  # 最费笔作品榜的原料
    sitting_count = 0
    total_active = 0.0
    total_span = 0.0
    total_breaks = 0
    total_undo = total_redo = total_keys = total_clicks = 0
    input_coverage = {"undo": 0, "redo": 0, "key_presses": 0, "clicks": 0}
    longest_focus = {"active_s": 0.0, "date": ""}
    peak_pace = {"per_min": 0, "date": ""}
    length_buckets = [0] * (len(SITTING_LENGTH_EDGES_S) + 1)
    apps: dict[str, dict] = {}  # host_app -> {strokes, sittings, active_s}
    done_works = 0

    root = archive.recordings_root()
    if root.is_dir():
        for wdir in root.iterdir():
            if not wdir.is_dir():
                continue
            work = archive.load_work(wdir)
            if work is None:
                continue
            w_strokes = 0
            w_sittings = 0
            w_active = 0.0
            for sdir in archive.work_sittings(wdir):
                s = _sitting_summary(sdir, first_day, last_day) if first_day is not None else _sitting_summary(sdir)
                if s is None:
                    continue
                total_strokes += s["stroke_count"]
                for d, n in s["day_strokes"].items():
                    row = days.setdefault(d, {"strokes": 0, "sittings": 0, "active_s": 0.0})
                    row["strokes"] += n
                for h in range(24):
                    hours[h] += s["hours"][h]
                if s["date"]:
                    row = days.setdefault(s["date"], {"strokes": 0, "sittings": 0, "active_s": 0.0})
                    row["sittings"] += 1
                    for day, seconds in s.get("day_active", {s["date"]: s["active_s"]}).items():
                        days.setdefault(day, {"strokes": 0, "sittings": 0, "active_s": 0.0})["active_s"] += seconds
                if s["active_s"] > longest_sitting["active_s"]:
                    longest_sitting = {"active_s": s["active_s"], "date": s["date"]}
                if s["longest_focus_s"] > longest_focus["active_s"]:
                    longest_focus = {"active_s": s["longest_focus_s"], "date": s["date"]}
                if s["peak_pace_per_min"] > peak_pace["per_min"]:
                    peak_pace = {"per_min": s["peak_pace_per_min"], "date": s["date"]}
                sitting_count += 1
                total_active += s["active_s"]
                total_span += s["span_s"]
                total_breaks += s["break_count"]
                for metric, source_key in (
                    ("undo", "undo_count"),
                    ("redo", "redo_count"),
                    ("key_presses", "key_press_count"),
                    ("clicks", "click_count"),
                ):
                    if s[source_key] >= 0:
                        input_coverage[metric] += 1
                if s["undo_count"] >= 0:
                    total_undo += s["undo_count"]
                if s["redo_count"] >= 0:
                    total_redo += s["redo_count"]
                if s["key_press_count"] >= 0:
                    total_keys += s["key_press_count"]
                if s["click_count"] >= 0:
                    total_clicks += s["click_count"]
                length_buckets[_sitting_length_bucket(s["active_s"])] += 1
                app = apps.setdefault(s["host_app"], {"strokes": 0, "sittings": 0, "active_s": 0.0})
                app["strokes"] += s["stroke_count"]
                app["sittings"] += 1
                app["active_s"] += s["active_s"]
                if s["month"] and s["undo_count"] >= 0:
                    m = monthly.setdefault(s["month"], {"strokes": 0, "undo": 0})
                    m["strokes"] += s["stroke_count"]
                    m["undo"] += s["undo_count"]
                w_strokes += s["stroke_count"]
                w_sittings += 1
                w_active += s["active_s"]
            if w_strokes > 0 or (first_day is not None and w_sittings):
                if work.get("status") == "done":
                    done_works += 1
                works_agg.append(
                    {
                        "work_id": work.get("work_id", wdir.name),
                        "title": str(work.get("title") or ""),
                        "strokes": w_strokes,
                        "sittings": w_sittings,
                        "active_s": round(w_active, 1),
                        "status": work.get("status", "open"),
                    }
                )

    # streak（自然日连续），PB
    from datetime import date as _date, timedelta as _td

    stroke_days = sorted(d for d, v in days.items() if v["strokes"] > 0)
    longest_run = run = 0
    prev = None
    for ds in stroke_days:
        d = _date.fromisoformat(ds)
        run = run + 1 if (prev is not None and (d - prev).days == 1) else 1
        longest_run = max(longest_run, run)
        prev = d
    current = 0
    cursor = last_day or _date.today()
    day_set = set(stroke_days)
    # 今天还没画不打断连续：从今天或昨天起算
    if cursor.isoformat() not in day_set and cursor > _date.min:
        cursor -= _td(days=1)
    while cursor.isoformat() in day_set:
        current += 1
        cursor -= _td(days=1)

    pb = {"date": "", "strokes": 0}
    for d, v in days.items():
        if v["strokes"] > pb["strokes"]:
            pb = {"date": d, "strokes": v["strokes"]}

    # 星期分布（周一=0），按笔所在自然日归星期
    weekday_strokes = [0] * 7
    for d, v in days.items():
        try:
            weekday_strokes[_date.fromisoformat(d).weekday()] += v["strokes"]
        except ValueError:
            continue

    night = sum(hours[h] for h in _NIGHT_HOURS)
    all_h = sum(hours)
    busiest = max(range(24), key=lambda h: hours[h]) if all_h else -1

    # 周末倍数：窗口 = 全历史自然日跨度太飘，按最近 26 周日历天算
    wk_end = last_day or _date.today()
    wk_start = wk_end - min(_td(weeks=26), wk_end - (first_day or _date.min))
    wknd_sum = wkday_sum = 0
    wknd_n = wkday_n = 0
    c = wk_start
    while c <= wk_end:
        n = days.get(c.isoformat(), {}).get("strokes", 0)
        if c.weekday() >= 5:
            wknd_sum += n
            wknd_n += 1
        else:
            wkday_sum += n
            wkday_n += 1
        c += _td(days=1)
    wknd_avg = wknd_sum / wknd_n if wknd_n else 0.0
    wkday_avg = wkday_sum / wkday_n if wkday_n else 0.0

    # 落笔无悔月度序列 = 落笔 ÷（落笔 + 撤销），只算有 input_stats 的坐画
    no_regret = [
        {
            "month": m,
            "pct": round(v["strokes"] / (v["strokes"] + v["undo"]) * 100.0, 1)
            if (v["strokes"] + v["undo"]) > 0
            else None,
        }
        for m, v in sorted(monthly.items())
    ]

    achieved = [m for m in MILESTONE_LADDER if total_strokes >= m]
    next_ms = next((m for m in MILESTONE_LADDER if total_strokes < m), None)

    result = {
        "days": {
            d: {"strokes": v["strokes"], "sittings": v["sittings"], "active_s": round(v["active_s"], 1)}
            for d, v in days.items()
        },
        "total_strokes": total_strokes,
        "active_day_count": len(stroke_days),
        "current_streak": current,
        "longest_streak_days": longest_run,
        "pb": pb,
        "longest_sitting": {"active_s": round(longest_sitting["active_s"], 1), "date": longest_sitting["date"]},
        "hour_strokes": hours,
        "busiest_hour": busiest,
        "night_ratio": round(night / all_h, 3) if all_h else 0.0,
        "weekend_factor": round(wknd_avg / wkday_avg, 2) if wkday_avg > 0 else None,
        "no_regret_monthly": no_regret,
        "milestones": {"ladder": list(MILESTONE_LADDER), "achieved": achieved, "next": next_ms},
        # 最费笔作品榜（数据中心绘画页）
        "top_works": sorted(works_agg, key=lambda w: -w["strokes"])[:5],
        "work_count": len(works_agg),
        "done_work_count": done_works,
        # 累计 / 节奏（数据中心绘画页扩展，2026-09-09）
        "sitting_count": sitting_count,
        "total_active_s": round(total_active, 1),
        "total_span_s": round(total_span, 1),
        "focus_ratio": round(total_active / total_span, 3) if total_span > 0 else None,
        "avg_pace_per_min": round(total_strokes / (total_active / 60.0), 1) if total_active > 0 else 0.0,
        "avg_sitting_active_s": round(total_active / sitting_count, 1) if sitting_count else 0.0,
        "breaks_per_sitting": round(total_breaks / sitting_count, 1) if sitting_count else 0.0,
        "longest_focus": {"active_s": round(longest_focus["active_s"], 1), "date": longest_focus["date"]},
        "peak_pace": peak_pace,
        "total_undo": total_undo,
        "total_redo": total_redo,
        "total_key_presses": total_keys,
        "total_clicks": total_clicks,
        "input_coverage": input_coverage,
        "weekday_strokes": weekday_strokes,
        "sitting_length_edges_s": list(SITTING_LENGTH_EDGES_S),
        "sitting_length_buckets": length_buckets,
        "apps": sorted(
            (
                {"name": name, "strokes": v["strokes"], "sittings": v["sittings"], "active_s": round(v["active_s"], 1)}
                for name, v in apps.items()
            ),
            key=lambda a: -a["strokes"],
        ),
    }
    if first_day is None:
        _daily_cache["result"] = result
        _daily_cache["ts"] = _time.monotonic()
    else:
        for key, covered in input_coverage.items():
            if covered < sitting_count:
                result["total_" + key] = None
    return result
