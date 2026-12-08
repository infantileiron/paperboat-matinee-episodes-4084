"""晨场窗口故障时段合并、处置单对账与交接单版本差异（纯领域逻辑）。

业务规则（任务口径）：

1. 五分钟窗口记录按开始时刻排序；九点后仍可能补录迟到窗口。
2. 同一入口的异常窗口按槽位相邻规则归并为一个故障时段：
   两个异常窗口的开始时刻相差恰好一个窗口时长（首尾相接）才算相邻；
   中间空出一个五分钟槽位时，在该槽位的补录异常窗口到达前保持两段。
3. 补录窗口把两段之间的空槽补齐后，三段（PM-02、PM-09、PM-03）
   按相邻规则并为一段，起止取最早窗口开始到最晚窗口结束。
4. 同一入口同一时段只保留一张有效处置单。合并时以最早窗口（锚点）
   对应的原单延续，处理状态与到场信息原样保留；被并掉的原单撤销。
5. 已签发交接单是不可变快照；补录后签发新版，与上一签发版逐行比对，
   标出「新增 / 改时 / 撤销」。
6. 同一记录版本重复重跑只做幂等对账，不新增重复处置单。

本模块不依赖数据库与 Web 框架，既可被 API/脚本调用，也可直接被测试引用。
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from typing import Any, Iterable

WINDOW_MINUTES = 5
SERVICE_DATE = "2026-12-08"
TZ_SHANGHAI = "+08:00"

# 处置单状态码 -> 中文状态
ORDER_PENDING = "pending"        # 待处理
ORDER_IN_PROGRESS = "in_progress"  # 处理中（已有人到场）
ORDER_DONE = "done"              # 已完成
ORDER_REVOKED = "revoked"        # 已撤销（被合并/时段消失）

ORDER_STATUS_LABELS = {
    ORDER_PENDING: "待处理",
    ORDER_IN_PROGRESS: "处理中",
    ORDER_DONE: "已完成",
    ORDER_REVOKED: "已撤销",
}
# 值守操作允许手动流转的状态；撤销只能由对账（合并/消失）产生。
OPERATOR_STATUSES = (ORDER_PENDING, ORDER_IN_PROGRESS, ORDER_DONE)
ACTIVE_ORDER_STATUSES = (ORDER_PENDING, ORDER_IN_PROGRESS, ORDER_DONE)

# 交接单行变更标记
CHANGE_BASELINE = "baseline"      # 首版，无上一签发版
CHANGE_NEW = "new"                # 新增
CHANGE_TIME = "changed_time"      # 改时（起止或依据窗口变化）
CHANGE_REVOKED = "revoked"        # 撤销
CHANGE_SAME = "same"              # 无变化

CHANGE_LABELS = {
    CHANGE_BASELINE: "首版",
    CHANGE_NEW: "新增",
    CHANGE_TIME: "改时",
    CHANGE_REVOKED: "撤销",
    CHANGE_SAME: "",
}

# 输入字段别名：兼容不同采集端/测试夹具的命名。
RECORD_ID_KEYS = ("record_id", "case_id", "window_id", "id", "code", "pm_id")
ENTRANCE_KEYS = ("entrance", "entrance_id", "entrance_code", "gate", "entry",
                 "entrance_name", "setup", "lane")
ENTRANCE_NAME_KEYS = ("entrance_name", "gate_name", "entry_name", "name", "setup_name",
                      "location", "venue")
START_KEYS = ("start_at", "start_time", "window_start", "start", "begin_at", "time",
              "started_at")
START_MINUTE_KEYS = ("start_minute", "start_minutes", "start_slot", "slot_minute")
DURATION_KEYS = ("window_minutes", "duration_minutes", "duration_min", "duration",
                 "window_len")
ANOMALY_KEYS = ("anomaly", "is_anomaly", "anomaly_flag", "fault", "is_fault",
                "abnormal", "is_abnormal", "flagged", "is_flagged", "exception")
REASON_KEYS = ("reason", "note", "remark", "action", "evidence", "detail")

_TRUE_TOKENS = {"1", "true", "t", "yes", "y", "是", "异常", "故障", "有", "真"}
_FALSE_TOKENS = {"0", "false", "f", "no", "n", "否", "正常", "无", "常规", "假"}

_CLOCK_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")


# ---------------------------------------------------------------------------
# 时间与记录规范化
# ---------------------------------------------------------------------------

def parse_clock(value: Any, service_date: str | None = SERVICE_DATE) -> tuple[int, str, str]:
    """把窗口开始时刻解析为 ``(当日分钟数, "HH:MM", ISO 字符串)``。

    支持 ``"08:40"``、``"08:40:00"``、``"2026-12-08 08:40:00"``、
    带时区的 ISO 串，以及纯数字的当日分钟数（如 520 表示 08:40）。
    """
    if value is None or value == "":
        raise ValueError("窗口缺少开始时刻")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minutes = int(value)
        if not 0 <= minutes < 24 * 60:
            raise ValueError(f"开始分钟数越界: {value}")
        return minutes, _hhmm(minutes), _iso(service_date, minutes)
    text = str(value).strip()
    if re.fullmatch(r"\d{3,4}", text):  # 如 840 / 0840
        minutes = int(text[:-2]) * 60 + int(text[-2:])
        return minutes, _hhmm(minutes), _iso(service_date, minutes)
    match = _CLOCK_RE.match(text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour >= 24 or minute >= 60:
            raise ValueError(f"非法时刻: {value}")
        minutes = hour * 60 + minute
        return minutes, _hhmm(minutes), _iso(service_date, minutes)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"无法解析开始时刻: {value}") from exc
    # 业务时间均为本剧场本地墙钟时间；带时区时换算到 +08:00 取墙钟。
    if parsed.tzinfo is not None:
        offset = parsed.utcoffset()
        if offset is not None and offset.total_seconds() != 8 * 3600:
            parsed = parsed.astimezone(_shanghai_tz())
    minutes = parsed.hour * 60 + parsed.minute
    iso = parsed.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:00+08:00")
    return minutes, _hhmm(minutes), iso


def _shanghai_tz():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Shanghai")
    except Exception:  # pragma: no cover - 极简环境无 tzdata 时的兜底
        from datetime import timezone, timedelta

        return timezone(timedelta(hours=8))


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _iso(service_date: str | None, minutes: int) -> str:
    day = service_date or date.today().isoformat()
    return f"{day}T{_hhmm(minutes)}:00{TZ_SHANGHAI}"


def parse_anomaly(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    text = str(value).strip().lower()
    if text in _TRUE_TOKENS:
        return True
    if text in _FALSE_TOKENS:
        return False
    # 形如 "异常(读码)" 的中文描述也视为异常。
    if any(token in text for token in ("异常", "故障", "告警", "越限")):
        return True
    raise ValueError(f"无法识别异常标记: {value!r}")


def _first_key(row: dict, keys: Iterable[str], default: Any = None) -> Any:
    for key in keys:
        if key in row and row[key] is not None and str(row[key]).strip() != "":
            return row[key]
    return default


@dataclass(frozen=True)
class WindowRecord:
    record_id: str
    entrance: str
    start_minute: int
    start_time: str
    start_at: str
    window_minutes: int
    anomaly: bool
    entrance_name: str | None = None
    reason: str | None = None
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "entrance": self.entrance,
            "entrance_name": self.entrance_name,
            "start_minute": self.start_minute,
            "start_time": self.start_time,
            "start_at": self.start_at,
            "window_minutes": self.window_minutes,
            "anomaly": self.anomaly,
            "reason": self.reason,
        }


def normalize_record(row: dict[str, Any], service_date: str | None = SERVICE_DATE,
                     default_window_minutes: int = WINDOW_MINUTES) -> WindowRecord:
    if not isinstance(row, dict):
        raise ValueError("窗口记录必须是对象")
    record_id = str(_first_key(row, RECORD_ID_KEYS, "")).strip()
    if not record_id:
        raise ValueError("窗口记录缺少 record_id（或 case_id）")
    entrance = str(_first_key(row, ENTRANCE_KEYS, "")).strip()
    if not entrance:
        raise ValueError(f"窗口记录 {record_id} 缺少入口标识 entrance")
    entrance_name = _first_key(row, ENTRANCE_NAME_KEYS)
    entrance_name = str(entrance_name).strip() if entrance_name is not None else None

    duration_raw = _first_key(row, DURATION_KEYS, default_window_minutes)
    try:
        window_minutes = int(float(duration_raw))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"窗口记录 {record_id} 的窗口时长非法: {duration_raw}") from exc
    if not 1 <= window_minutes <= 120:
        raise ValueError(f"窗口记录 {record_id} 的窗口时长须在 1–120 分钟")

    start_minute_raw = _first_key(row, START_MINUTE_KEYS)
    if start_minute_raw is not None:
        start_minute, start_time, start_at = parse_clock(start_minute_raw, service_date)
    else:
        start_raw = _first_key(row, START_KEYS)
        if start_raw is None:
            raise ValueError(f"窗口记录 {record_id} 缺少开始时刻 start_at")
        start_minute, start_time, start_at = parse_clock(start_raw, service_date)

    anomaly_raw = _first_key(row, ANOMALY_KEYS)
    if anomaly_raw is None:
        # 没有显式标记时，若给了中文状态字段且含异常语义也可识别；否则按正常窗口。
        status_text = str(row.get("status", "") or "")
        anomaly = any(token in status_text for token in ("异常", "故障", "告警"))
    else:
        anomaly = parse_anomaly(anomaly_raw)

    reason = _first_key(row, REASON_KEYS)
    reason = str(reason).strip() if reason is not None and str(reason).strip() else None

    return WindowRecord(
        record_id=record_id, entrance=entrance, entrance_name=entrance_name,
        start_minute=start_minute, start_time=start_time, start_at=start_at,
        window_minutes=window_minutes, anomaly=anomaly, reason=reason, raw=dict(row),
    )


def canonicalize_records(rows: Iterable[dict[str, Any]],
                         service_date: str | None = SERVICE_DATE,
                         window_minutes: int = WINDOW_MINUTES) -> list[dict[str, Any]]:
    """规范化并按 (入口, 开始时刻, 编号) 排序，校验编号唯一。"""
    records = [normalize_record(row, service_date, window_minutes) for row in rows]
    ids = [record.record_id for record in records]
    if len(set(ids)) != len(ids):
        dupes = sorted({rid for rid in ids if ids.count(rid) > 1})
        raise ValueError(f"窗口记录编号重复: {', '.join(dupes)}")
    records.sort(key=lambda r: (r.entrance, r.start_minute, r.record_id))
    return [record.to_dict() for record in records]


def parse_window_csv(raw: bytes | str, service_date: str | None = SERVICE_DATE) -> list[dict]:
    """解析窗口记录 CSV，表头支持英文规范字段与常见中文列名。"""
    text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    header = reader.fieldnames or []
    if not header:
        raise ValueError("CSV 缺少表头")
    chinese_aliases = {
        "记录编号": "record_id", "窗口编号": "record_id", "编号": "record_id",
        "入口": "entrance", "入口编号": "entrance", "入口代码": "entrance",
        "入口名称": "entrance_name", "布置类型": "entrance",
        "开始时刻": "start_at", "窗口开始": "start_at", "开始时间": "start_at",
        "窗口时长(分钟)": "window_minutes", "窗口时长": "window_minutes",
        "是否异常": "anomaly", "异常": "anomaly", "故障": "anomaly",
        "异常标记": "anomaly", "说明": "reason", "依据": "reason", "备注": "reason",
    }
    mapped_header = [chinese_aliases.get(h.strip(), h.strip()) for h in header]
    rows: list[dict] = []
    for line, raw_row in enumerate(reader, start=2):
        if None in raw_row or any(value is None for value in raw_row.values()):
            raise ValueError(f"CSV 第 {line} 行列数与表头不一致")
        row = {mapped_header[i]: value for i, value in enumerate(raw_row.values())
               if mapped_header[i] and value is not None}
        rows.append(row)
    if not rows:
        raise ValueError("CSV 没有窗口记录")
    return canonicalize_records(rows, service_date=service_date)


# ---------------------------------------------------------------------------
# 相邻归并：异常窗口 -> 故障时段
# ---------------------------------------------------------------------------

def segment_key(entrance: str, anchor_record_id: str) -> str:
    """时段稳定身份：入口 + 段内最早窗口（锚点）编号。

    补录窗口插在两段之间时，合并后最早窗口仍是 PM-02，因此身份不变，
    从而可以在版本比对中识别为「改时」而不是「新增 + 撤销」。
    """
    return f"{entrance}::{anchor_record_id}"


def order_key(service_date: str, entrance: str, anchor_record_id: str) -> str:
    return f"{service_date}::{segment_key(entrance, anchor_record_id)}"


def build_segments(records: Iterable[dict[str, Any]],
                   window_minutes: int = WINDOW_MINUTES,
                   service_date: str | None = SERVICE_DATE) -> list[dict[str, Any]]:
    """把异常窗口按入口分组、按槽位相邻规则归并为故障时段。

    返回按时段起始排序的明细字典列表，每个时段含起止、依据窗口编号（按时间
    排序）、稳定 segment_key 与锚点编号。
    """
    normalized = canonicalize_records(records, service_date=service_date,
                                      window_minutes=window_minutes)
    by_entrance: dict[str, list[dict]] = {}
    names: dict[str, str | None] = {}
    for record in normalized:
        by_entrance.setdefault(record["entrance"], []).append(record)
        if record.get("entrance_name") and not names.get(record["entrance"]):
            names[record["entrance"]] = record["entrance_name"]

    segments: list[dict[str, Any]] = []
    for entrance in sorted(by_entrance):
        anomaly_windows = [r for r in by_entrance[entrance] if r["anomaly"]]
        anomaly_windows.sort(key=lambda r: (r["start_minute"], r["record_id"]))
        runs: list[list[dict]] = []
        current: list[dict] | None = None
        last_slot_start: int | None = None
        for window in anomaly_windows:
            duration = int(window.get("window_minutes") or window_minutes)
            start = int(window["start_minute"])
            if current is None:
                current = [window]
                runs.append(current)
                last_slot_start = start
                continue
            assert last_slot_start is not None
            if start == last_slot_start:
                # 同一槽位的重复/订正记录：并入依据，不延长时段。
                current.append(window)
            elif start == last_slot_start + duration:
                # 首尾相接的相邻五分钟槽位 -> 同一段。
                current.append(window)
                last_slot_start = start
            else:
                # 中间存在空槽（例如补录前缺失的五分钟窗口）-> 另起一段。
                current = [window]
                runs.append(current)
                last_slot_start = start
        for run in runs:
            run.sort(key=lambda r: (r["start_minute"], r["record_id"]))
            anchor = run[0]
            last = run[-1]
            duration = int(last.get("window_minutes") or window_minutes)
            start_minute = int(anchor["start_minute"])
            end_minute = int(last["start_minute"]) + duration
            basis_ids = [w["record_id"] for w in run]
            segments.append({
                "segment_key": segment_key(entrance, anchor["record_id"]),
                "entrance": entrance,
                "entrance_name": names.get(entrance) or anchor.get("entrance_name"),
                "service_date": service_date or date.today().isoformat(),
                "start_minute": start_minute,
                "end_minute": end_minute,
                "start_time": _hhmm(start_minute),
                "end_time": _hhmm(end_minute),
                "start_at": _iso(service_date, start_minute),
                "end_at": _iso(service_date, end_minute),
                "window_minutes": duration,
                "window_count": len(run),
                "basis_window_ids": basis_ids,
                "basis_windows": [
                    {"record_id": w["record_id"], "start_time": w["start_time"],
                     "start_at": w["start_at"], "reason": w.get("reason")}
                    for w in run
                ],
                "anchor_record_id": anchor["record_id"],
                "last_record_id": last["record_id"],
                "reasons": [w["reason"] for w in run if w.get("reason")],
            })
    segments.sort(key=lambda s: (s["entrance"], s["start_minute"], s["segment_key"]))
    return segments


# 语义别名，便于不同调用习惯引用。
merge_anomaly_windows = build_segments
segments_from_records = build_segments
merge_segments = build_segments


# ---------------------------------------------------------------------------
# 处置单对账（纯函数）
# ---------------------------------------------------------------------------

def _order_interval(order: dict[str, Any]) -> tuple[int, int] | None:
    if order.get("start_minute") is not None and order.get("end_minute") is not None:
        return int(order["start_minute"]), int(order["end_minute"])
    start = _clock_to_minutes(order.get("start_time") or order.get("start_at"))
    end = _clock_to_minutes(order.get("end_time") or order.get("end_at"))
    if start is None or end is None:
        return None
    return start, end


def _clock_to_minutes(value: Any) -> int | None:
    if value is None:
        return None
    try:
        minutes, _, _ = parse_clock(value)
        return minutes
    except ValueError:
        return None


def _intervals_overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def reconcile_orders(existing_orders: Iterable[dict[str, Any]],
                     segments: Iterable[dict[str, Any]],
                     service_date: str = SERVICE_DATE) -> dict[str, Any]:
    """按当前时段集合对账处置单，返回幂等的写入计划。

    返回::

        {
          "upsert": [order_dict, ...],   # 需要插入或更新的完整单据（含既有状态）
          "revoke": [{"id": ..., "order_key": ..., "reason": ...}],
          "created": [order_key...], "updated": [order_key...],
          "unchanged": [order_key...], "revoked": [order_key...],
        }

    状态保留原则：命中的既有单（无论精确键还是合并继承）原样保留
    ``status/assignee/arrival_note``；新单默认 ``pending``。
    """
    existing = [dict(o) for o in existing_orders]
    segments = list(segments)
    active = [o for o in existing if o.get("status") in ACTIVE_ORDER_STATUSES]
    revoked = [o for o in existing if o.get("status") == ORDER_REVOKED]

    by_key: dict[str, dict] = {}
    for order in active:
        key = order.get("order_key") or order_key(
            order.get("service_date", service_date), order["entrance"],
            order.get("anchor_record_id") or _anchor_from_key(order.get("segment_key", "")),
        )
        order["order_key"] = key
        by_key[key] = order

    upsert: list[dict[str, Any]] = []
    created: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    revoke: list[dict[str, str]] = []
    revoked_keys: list[str] = []
    claimed: set[str] = set()  # 已被某个时段继承/命中的既有 order_key

    for seg in segments:
        key = order_key(service_date, seg["entrance"], seg["anchor_record_id"])
        exact = by_key.get(key)
        survivor = exact
        inherited_from = None
        if survivor is None:
            # 键因锚点变化而对不上时（理论上锚点取最早窗口，合并后仍稳定，
            # 这里再做一层重叠继承，保证任意合并方向都只留一张有效单）。
            seg_interval = (seg["start_minute"], seg["end_minute"])
            candidates = []
            for order in active:
                if order["order_key"] in claimed:
                    continue
                if order.get("entrance") != seg["entrance"]:
                    continue
                interval = _order_interval(order)
                basis = set(order.get("basis_window_ids") or [])
                if (interval and _intervals_overlap(interval, seg_interval)) or \
                        basis & set(seg["basis_window_ids"]):
                    candidates.append(order)
            if candidates:
                # 最早开始的原单作为延续单（PM-02 早于 PM-03，故保留 PM-02 原单）。
                candidates.sort(key=lambda o: (
                    _order_interval(o)[0] if _order_interval(o) else 10**6,
                    str(o.get("created_at") or ""), str(o.get("id") or o.get("order_key"))))
                survivor = candidates[0]
                inherited_from = survivor["order_key"]

        if survivor is not None:
            claimed.add(survivor["order_key"])
            new_order = _order_from_segment(seg, service_date, survivor=survivor)
            new_order["id"] = survivor.get("id")
            new_order["order_no"] = survivor.get("order_no") or new_order["order_no"]
            # 状态与到场信息绝不被对账重置。
            new_order["status"] = survivor.get("status") or ORDER_PENDING
            new_order["assignee"] = survivor.get("assignee")
            new_order["arrival_note"] = survivor.get("arrival_note")
            new_order["created_at"] = survivor.get("created_at")
            new_order["source_batch_id"] = survivor.get("source_batch_id")
            upsert.append(new_order)
            if _order_fields_equal(survivor, new_order):
                unchanged.append(new_order["order_key"])
            else:
                updated.append(new_order["order_key"])
        else:
            new_order = _order_from_segment(seg, service_date, survivor=None)
            upsert.append(new_order)
            created.append(new_order["order_key"])

        # 同入口与本时段重叠、但未被选为延续单的其他有效单 -> 撤销（被并掉）。
        seg_interval = (seg["start_minute"], seg["end_minute"])
        for order in active:
            if order["order_key"] in claimed:
                continue
            if order.get("entrance") != seg["entrance"]:
                continue
            interval = _order_interval(order)
            basis = set(order.get("basis_window_ids") or [])
            overlaps = (interval and _intervals_overlap(interval, seg_interval)) or \
                bool(basis & set(seg["basis_window_ids"]))
            if overlaps:
                claimed.add(order["order_key"])
                revoke.append({
                    "id": order.get("id"), "order_key": order["order_key"],
                    "reason": f"相邻补录后并入时段 {seg['segment_key']}",
                })
                revoked_keys.append(order["order_key"])

    # 既有的有效单若已不对应任何当前时段（记录被撤回/订正消失），也撤销。
    for order in active:
        if order["order_key"] in claimed:
            continue
        revoke.append({
            "id": order.get("id"), "order_key": order["order_key"],
            "reason": "当前窗口版本中该故障时段已不存在",
        })
        revoked_keys.append(order["order_key"])

    return {
        "upsert": upsert,
        "revoke": revoke,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "revoked": revoked_keys,
        "inherited": [inherited_from] if inherited_from else [],
        "already_revoked": [o["order_key"] for o in revoked],
    }


def _anchor_from_key(segment_key: str) -> str:
    return segment_key.split("::", 1)[1] if "::" in segment_key else segment_key


def _order_from_segment(seg: dict[str, Any], service_date: str,
                        survivor: dict[str, Any] | None) -> dict[str, Any]:
    key = order_key(service_date, seg["entrance"], seg["anchor_record_id"])
    compact = service_date.replace("-", "")
    return {
        "order_key": key,
        "order_no": f"DO-{compact}-{seg['entrance']}-{seg['anchor_record_id']}",
        "service_date": service_date,
        "entrance": seg["entrance"],
        "entrance_name": seg.get("entrance_name"),
        "segment_key": seg["segment_key"],
        "anchor_record_id": seg["anchor_record_id"],
        "start_minute": seg["start_minute"],
        "end_minute": seg["end_minute"],
        "start_time": seg["start_time"],
        "end_time": seg["end_time"],
        "basis_window_ids": list(seg["basis_window_ids"]),
        "status": (survivor or {}).get("status") or ORDER_PENDING,
        "assignee": (survivor or {}).get("assignee"),
        "arrival_note": (survivor or {}).get("arrival_note"),
    }


def _order_fields_equal(old: dict[str, Any], new: dict[str, Any]) -> bool:
    fields = ("service_date", "entrance", "entrance_name", "segment_key",
              "anchor_record_id", "start_minute", "end_minute", "start_time",
              "end_time", "basis_window_ids", "status", "assignee", "arrival_note")
    return all(old.get(field) == new.get(field) for field in fields)


def stable_order_id(order_key: str) -> str:
    """纯脚本/无 DB 场景下由业务键派生稳定 32 位 hex 单据 ID（重跑不变）。"""
    return sha256(order_key.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# 交接单快照与版本差异
# ---------------------------------------------------------------------------

def _time_signature(row: dict[str, Any]) -> tuple:
    return (row.get("start_time"), row.get("end_time"),
            tuple(row.get("basis_window_ids") or []))


def compute_diff(previous_rows: list[dict[str, Any]],
                 current_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """比对两版签发快照的明细行，返回新增/改时/撤销及逐行标记。

    行身份为 ``segment_key``（入口::锚点窗口）。合并场景下当前行与多个旧行
    时间重叠时，最早的旧行计为「改时」延续，其余旧行计为「撤销（并入）」。
    """
    prev = {row["row_key"]: row for row in previous_rows}
    curr = {row["row_key"]: row for row in current_rows}
    added, changed, revoked = [], [], []
    marked_current: dict[str, str] = {}
    absorbed: dict[str, str] = {}

    for key, row in curr.items():
        if key in prev:
            if _time_signature(prev[key]) != _time_signature(row):
                marked_current[key] = CHANGE_TIME
                changed.append({
                    "row_key": key, "entrance": row.get("entrance"),
                    "entrance_name": row.get("entrance_name"),
                    "before": _row_time_brief(prev[key]),
                    "after": _row_time_brief(row),
                    "reason": "补录相邻窗口后时段起止/依据窗口更新",
                })
            else:
                marked_current[key] = CHANGE_SAME
            continue
        overlap_prev = [
            p for p in previous_rows
            if p.get("entrance") == row.get("entrance")
            and _intervals_overlap(
                (_clock_to_minutes(p.get("start_time")) or -1,
                 _clock_to_minutes(p.get("end_time")) or 10**6),
                (_clock_to_minutes(row.get("start_time")) or -1,
                 _clock_to_minutes(row.get("end_time")) or 10**6))
            or set(p.get("basis_window_ids") or []) & set(row.get("basis_window_ids") or [])
        ]
        if overlap_prev:
            overlap_prev.sort(key=lambda p: _clock_to_minutes(p.get("start_time")) or 10**6)
            primary = overlap_prev[0]
            marked_current[key] = CHANGE_TIME
            changed.append({
                "row_key": key, "entrance": row.get("entrance"),
                "entrance_name": row.get("entrance_name"),
                "before": _row_time_brief(primary),
                "after": _row_time_brief(row),
                "merged_from": [p["row_key"] for p in overlap_prev],
                "reason": "相邻补录窗口到达，多段合并为一段",
            })
            for extra in overlap_prev[1:]:
                absorbed[extra["row_key"]] = key
        else:
            marked_current[key] = CHANGE_NEW
            added.append({"row_key": key, "entrance": row.get("entrance"),
                          "entrance_name": row.get("entrance_name"),
                          "time": _row_time_brief(row)})

    matched_prev = set()
    for item in changed:
        matched_prev.add(item["row_key"])
        for merged_key in item.get("merged_from", []):
            matched_prev.add(merged_key)
    for key, row in prev.items():
        if key in curr:
            matched_prev.add(key)
        if key not in matched_prev:
            revoked.append({
                "row_key": key, "entrance": row.get("entrance"),
                "entrance_name": row.get("entrance_name"),
                "time": _row_time_brief(row),
                "basis_window_ids": row.get("basis_window_ids") or [],
                "order_no": row.get("order_no"),
                "order_status": row.get("order_status"),
                "order_status_label": row.get("order_status_label"),
                "merged_into": absorbed.get(key),
                "reason": ("并入新时段 " + absorbed[key]) if key in absorbed else "当前版本不再包含该时段",
            })
    return {"added": added, "changed": changed, "revoked": revoked,
            "markers": marked_current}


def _row_time_brief(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "start_time": row.get("start_time"), "end_time": row.get("end_time"),
        "basis_window_ids": list(row.get("basis_window_ids") or []),
    }


def build_sheet_rows(segments: list[dict[str, Any]],
                     orders: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """把时段与当前有效处置单装配成交接单明细行。"""
    order_by_key = {o["order_key"]: o for o in orders}
    rows = []
    for seg in segments:
        key = order_key(seg["service_date"], seg["entrance"], seg["anchor_record_id"])
        order = order_by_key.get(key)
        rows.append({
            "row_key": seg["segment_key"],
            "segment_key": seg["segment_key"],
            "entrance": seg["entrance"],
            "entrance_name": seg.get("entrance_name"),
            "service_date": seg["service_date"],
            "start_time": seg["start_time"],
            "end_time": seg["end_time"],
            "start_at": seg["start_at"],
            "end_at": seg["end_at"],
            "window_count": seg["window_count"],
            "basis_window_ids": list(seg["basis_window_ids"]),
            "basis_windows_text": "、".join(seg["basis_window_ids"]),
            "anchor_record_id": seg["anchor_record_id"],
            "order_id": (order or {}).get("id"),
            "order_key": key,
            "order_no": (order or {}).get("order_no") or f"DO-{seg['service_date'].replace('-', '')}-{seg['entrance']}-{seg['anchor_record_id']}",
            "order_status": (order or {}).get("status") or ORDER_PENDING,
            "order_status_label": ORDER_STATUS_LABELS.get(
                (order or {}).get("status") or ORDER_PENDING, str((order or {}).get("status"))),
            "assignee": (order or {}).get("assignee"),
            "arrival_note": (order or {}).get("arrival_note"),
            "reasons": seg.get("reasons") or [],
            "change": CHANGE_BASELINE,
            "change_label": CHANGE_LABELS[CHANGE_BASELINE],
        })
    return rows


def build_handoff_snapshot(*, service_date: str, version_no: int, batch_id: str,
                           actor: str, segments: list[dict[str, Any]],
                           orders: Iterable[dict[str, Any]],
                           issued_at: str | None = None, note: str | None = None,
                           previous_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """生成一份不可变交接单快照（含与上一签发版的差异标记）。"""
    rows = build_sheet_rows(segments, orders)
    previous_rows = (previous_snapshot or {}).get("rows") or []
    diff = compute_diff(previous_rows, rows) if previous_snapshot else {
        "added": [], "changed": [], "revoked": [], "markers": {}
    }
    for row in rows:
        marker = diff["markers"].get(row["row_key"], CHANGE_BASELINE if not previous_snapshot
                                      else CHANGE_SAME)
        row["change"] = marker
        row["change_label"] = CHANGE_LABELS.get(marker, "")
    revoked_rows = []
    order_by_key = {o["order_key"]: o for o in orders}
    for item in diff["revoked"]:
        flat = dict(item)
        brief = item.get("time") or {}
        flat.setdefault("start_time", brief.get("start_time"))
        flat.setdefault("end_time", brief.get("end_time"))
        flat.setdefault("segment_key", item.get("row_key"))
        flat.setdefault("window_count", len(item.get("basis_window_ids") or []))
        flat.setdefault("change", CHANGE_REVOKED)
        flat.setdefault("change_label", CHANGE_LABELS[CHANGE_REVOKED])
        old_order_key = order_key(service_date, item["entrance"],
                                  item["row_key"].split("::", 1)[-1])
        order = order_by_key.get(old_order_key)
        if order is not None and order.get("status") == ORDER_REVOKED:
            flat["order_status"] = ORDER_REVOKED
            flat["order_status_label"] = ORDER_STATUS_LABELS[ORDER_REVOKED]
            flat["order_no"] = order.get("order_no")
            flat["assignee"] = order.get("assignee")
        revoked_rows.append(flat)
    entrance_summary: dict[str, dict[str, int]] = {}
    for row in rows:
        bucket = entrance_summary.setdefault(row["entrance"], {
            "entrance_name": row.get("entrance_name") or row["entrance"],
            "segments": 0, "in_progress": 0, "pending": 0, "done": 0, "new": 0,
            "changed_time": 0,
        })
        bucket["segments"] += 1
        bucket[row["order_status"] if row["order_status"] in
              ("pending", "in_progress", "done") else "pending"] += 1
        if row["change"] == CHANGE_NEW:
            bucket["new"] += 1
        elif row["change"] == CHANGE_TIME:
            bucket["changed_time"] += 1
    snapshot = {
        "service_date": service_date,
        "version_no": version_no,
        "version_label": f"V{version_no}",
        "batch_id": batch_id,
        "issued_by": actor,
        "issued_at": issued_at or datetime.now().astimezone().isoformat(timespec="seconds"),
        "note": note or "",
        "rows": rows,
        "revoked_rows": revoked_rows,
        "diff": {
            "added_count": len(diff["added"]),
            "changed_count": len(diff["changed"]),
            "revoked_count": len(revoked_rows),
            "added": diff["added"],
            "changed": diff["changed"],
            "revoked": revoked_rows,
        },
        "entrance_summary": entrance_summary,
        "generated_by": "paperboat-matinee-handoff",
    }
    return snapshot


# ---------------------------------------------------------------------------
# 交接单导出（CSV / Markdown）
# ---------------------------------------------------------------------------

SHEET_CSV_COLUMNS = [
    ("change_label", "变更标记"),
    ("entrance", "入口编号"),
    ("entrance_name", "入口名称"),
    ("segment_key", "故障段标识"),
    ("start_time", "起始"),
    ("end_time", "截止"),
    ("basis_windows_text", "依据窗口"),
    ("window_count", "依据窗口数"),
    ("order_no", "处置单号"),
    ("order_status_label", "处理状态"),
    ("assignee", "到场处理人"),
    ("arrival_note", "到场/处理说明"),
    ("reasons_text", "异常依据"),
]


def _csv_escape(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if value is None:
        return ""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def sheet_csv(snapshot: dict[str, Any]) -> str:
    """把交接单快照导出为 UTF-8-BOM CSV（现行明细 + 撤销行）。"""
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow([label for _, label in SHEET_CSV_COLUMNS] + ["版本", "签发时间"])
    version = snapshot.get("version_label", f"V{snapshot.get('version_no')}")
    issued_at = snapshot.get("issued_at", "")

    def write_row(row: dict[str, Any], *, revoked: bool = False) -> None:
        payload = dict(row)
        payload["reasons_text"] = "；".join(row.get("reasons") or [])
        if not payload.get("basis_windows_text") and payload.get("basis_window_ids"):
            payload["basis_windows_text"] = "、".join(payload["basis_window_ids"])
        if revoked:
            payload.setdefault("change_label", CHANGE_LABELS[CHANGE_REVOKED])
            payload["order_status_label"] = row.get("order_status_label") or \
                ORDER_STATUS_LABELS[ORDER_REVOKED]
        writer.writerow([
            _csv_escape(payload.get(key)) for key, _ in SHEET_CSV_COLUMNS
        ] + [version, issued_at])

    for row in snapshot.get("rows", []):
        write_row(row)
    for item in snapshot.get("revoked_rows", []):
        write_row(item, revoked=True)
    return stream.getvalue()


def sheet_markdown(snapshot: dict[str, Any]) -> str:
    """生成可读的中文交接单 Markdown。"""
    date = snapshot["service_date"]
    lines = [
        f"# 纸舟童剧场·晨场故障时段交接单（{snapshot.get('version_label')}）",
        "",
        f"- 场次日期：{date}（晨场）",
        f"- 交接单版本：第 {snapshot['version_no']} 版（{snapshot.get('version_label')}）",
        f"- 依据窗口版本：`{snapshot['batch_id']}`",
        f"- 签发人：{snapshot['issued_by']}",
        f"- 签发时间：{snapshot['issued_at']}",
    ]
    if snapshot.get("note"):
        lines.append(f"- 签发说明：{snapshot['note']}")
    diff = snapshot.get("diff") or {}
    lines.append(
        f"- 本版变更：新增 {diff.get('added_count', 0)} 段、改时 "
        f"{diff.get('changed_count', 0)} 段、撤销 {diff.get('revoked_count', 0)} 段"
    )
    lines += ["", "## 一、本晨故障时段明细（按入口）", ""]
    lines.append("| 变更 | 入口 | 起止 | 依据窗口 | 处置单 | 处理状态 | 到场/处理人 |")
    lines.append("|---|---|---|---|---|---|---|")
    for row in snapshot.get("rows", []):
        period = f"{row['start_time']}–{row['end_time']}"
        basis = "、".join(row.get("basis_window_ids") or [])
        status = row.get("order_status_label") or row.get("order_status")
        assignee = row.get("assignee") or "—"
        marker = row.get("change_label") or ""
        lines.append(
            f"| {marker} | {row.get('entrance_name') or row['entrance']}"
            f"（{row['entrance']}） | {period} | {basis} | "
            f"{row.get('order_no') or '—'} | {status} | {assignee} |"
        )
    lines.append("")
    lines.append("## 二、本版变更标注")
    lines.append("")
    if diff.get("added"):
        lines.append("### 新增")
        for item in diff["added"]:
            t = item.get("time") or {}
            lines.append(f"- **新增** {item.get('entrance_name') or item['entrance']}"
                         f"（{item['entrance']}） {t.get('start_time')}–{t.get('end_time')} "
                         f"时段 `{item['row_key']}`")
        lines.append("")
    if diff.get("changed"):
        lines.append("### 改时")
        for item in diff["changed"]:
            before, after = item.get("before") or {}, item.get("after") or {}
            lines.append(
                f"- **改时** {item.get('entrance_name') or item['entrance']}"
                f"（{item['entrance']}） `{item['row_key']}`："
                f"{before.get('start_time')}–{before.get('end_time')}"
                f"（依据 {'、'.join(before.get('basis_window_ids') or [])}）"
                f" → {after.get('start_time')}–{after.get('end_time')}"
                f"（依据 {'、'.join(after.get('basis_window_ids') or [])}）"
            )
            if item.get("reason"):
                lines.append(f"  - 原因：{item['reason']}")
        lines.append("")
    if diff.get("revoked"):
        lines.append("### 撤销")
        for item in diff["revoked"]:
            t = item.get("time") or {}
            merged = f"，并入 `{item['merged_into']}`" if item.get("merged_into") else ""
            lines.append(
                f"- **撤销** {item.get('entrance_name') or item['entrance']}"
                f"（{item['entrance']}） {t.get('start_time')}–{t.get('end_time')} "
                f"（依据 {'、'.join(item.get('basis_window_ids') or [])}）"
                f"，原单 {item.get('order_no') or '—'} 置为已撤销{merged}；"
                f"原因：{item.get('reason', '')}"
            )
        lines.append("")
    if not any(diff.get(key) for key in ("added", "changed", "revoked")):
        lines.append("（首版交接单，无上一签发版可比对。）")
        lines.append("")
    lines += [
        "## 三、交接与签署",
        "",
        "- 同一入口同一时段仅保留一张有效处置单；合并后延续最早锚点原单，处理状态不重置。",
        "- 本单为签发时刻快照，后续补录生成新版，不改写本版。",
        "- 值守组交接签字：____________　　复核签发：____________　　时间：____________",
        "",
    ]
    return "\n".join(lines)


def snapshot_checksum(snapshot: dict[str, Any]) -> str:
    """快照内容哈希（用于校验已签发版本未被改写）。"""
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False)
    return sha256(payload.encode("utf-8")).hexdigest()
