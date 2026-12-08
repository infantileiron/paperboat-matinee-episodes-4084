"""晨场交接纯领域逻辑测试：相邻并段、状态保留、幂等对账、版本差异与导出。

这些用例只依赖 ``src.business.handoff``（标准库），无需数据库或 Redis。
场景口径与任务描述一一对应：PM-02/PM-03 两段间隔一个五分钟窗口，
九点后补进 PM-09（开始时刻落在两段之间），按相邻规则并为一段；
PM-02 原单保持「处理中」；新版标注新增/改时/撤销；重跑不产生重复单。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from src.business.handoff import (  # noqa: E402
    CHANGE_NEW, CHANGE_TIME, CHANGE_REVOKED, ORDER_IN_PROGRESS, ORDER_REVOKED,
    build_handoff_snapshot, build_segments, canonicalize_records,
    compute_diff, parse_window_csv, reconcile_orders, sheet_csv, sheet_markdown,
    stable_order_id,
)

DATE = "2026-12-08"
FG = ("FG-01", "固定扶栏入口")
MG = ("MG-01", "移动引导入口")
FG2 = ("FG-02", "二号固定扶栏入口")


def rec(rid, entrance=FG[0], start="08:40", anomaly=True, name=None, reason=None):
    return {
        "record_id": rid, "entrance": entrance,
        "entrance_name": name or FG[1], "start_at": start,
        "window_minutes": 5, "anomaly": anomaly, "reason": reason,
    }


def initial_records():
    """第一版：PM-02@08:40、PM-03@08:50，中间 08:45 槽位缺失。"""
    return [
        rec("W-0830", FG[0], "08:30", False),
        rec("W-0835", FG[0], "08:35", False),
        rec("PM-02", FG[0], "08:40", True, reason="读码与重扫异常"),
        # 08:45 空槽（PM-09 尚未补录）
        rec("PM-03", FG[0], "08:50", True, reason="回执异常"),
        rec("PM-05", MG[0], "08:55", True, name=MG[1], reason="回执偏高"),
    ]


def supplemented_records():
    """第二版累计：补入 PM-09@08:45 及另外两处补录窗口。"""
    return initial_records() + [
        rec("PM-09", FG[0], "08:45", True, reason="九点后补录"),
        rec("PM-08", MG[0], "09:00", True, name=MG[1]),
        rec("PM-10", FG2[0], "09:05", True, name=FG2[1]),
    ]


def test_canonicalize_accepts_chinese_csv_and_aliases():
    csv_text = (
        "记录编号,入口编号,入口名称,开始时刻,是否异常,说明\n"
        "PM-02,FG-01,固定扶栏入口,08:40,是,读码异常\n"
        "PM-09,FG-01,固定扶栏入口,08:45,异常,补录\n"
    )
    rows = parse_window_csv(csv_text, DATE)
    assert [r["record_id"] for r in rows] == ["PM-02", "PM-09"]
    assert rows[1]["anomaly"] is True
    assert rows[1]["start_time"] == "08:45"
    assert rows[0]["start_minute"] == 8 * 60 + 40


def test_duplicate_record_id_rejected():
    with pytest.raises(ValueError, match="重复"):
        canonicalize_records([rec("PM-02", start="08:40"), rec("PM-02", start="08:45")], DATE)


def test_initial_state_two_segments_separated_by_one_window():
    segments = build_segments(initial_records(), service_date=DATE)
    fg = [s for s in segments if s["entrance"] == FG[0]]
    assert [(s["start_time"], s["end_time"], s["basis_window_ids"]) for s in fg] == [
        ("08:40", "08:45", ["PM-02"]),
        ("08:50", "08:55", ["PM-03"]),
    ]
    # 两段之间恰好隔一个五分钟槽位（08:45–08:50）。
    assert fg[1]["start_minute"] - fg[0]["end_minute"] == 5


def test_late_pm09_merges_three_windows_into_one_segment():
    segments = build_segments(supplemented_records(), service_date=DATE)
    merged = next(s for s in segments if s["segment_key"] == f"{FG[0]}::PM-02")
    assert merged["start_time"] == "08:40"
    assert merged["end_time"] == "08:55"
    assert merged["window_count"] == 3
    assert merged["basis_window_ids"] == ["PM-02", "PM-09", "PM-03"]  # 按开始时刻排序
    # 固定扶栏入口只剩一段。
    assert [s for s in segments if s["entrance"] == FG[0]] == [merged]


def test_strict_adjacency_requires_consecutive_slots():
    # 间隔两个空槽不应合并。
    records = [rec("A", start="08:40"), rec("B", start="09:00")]
    segments = build_segments(records, service_date=DATE)
    assert len(segments) == 2
    # 首尾相接（相差 5 分钟）立即合并。
    records = [rec("A", start="08:40"), rec("B", start="08:45")]
    segments = build_segments(records, service_date=DATE)
    assert len(segments) == 1 and segments[0]["basis_window_ids"] == ["A", "B"]


def test_reconcile_creates_one_order_per_segment_and_is_idempotent():
    segments1 = build_segments(initial_records(), service_date=DATE)
    plan1 = reconcile_orders([], segments1, DATE)
    assert len(plan1["created"]) == 3
    store = {o["order_key"]: dict(o, id=stable_order_id(o["order_key"]))
             for o in plan1["upsert"]}
    # 同一版重跑：零新增、零变更、零撤销。
    rerun = reconcile_orders(list(store.values()), segments1, DATE)
    assert not rerun["created"] and not rerun["revoked"] and not rerun["updated"]
    assert len(rerun["unchanged"]) == 3
    assert len(store) == 3


def test_pm02_in_progress_order_survives_merge_and_pm03_revoked():
    seg1 = build_segments(initial_records(), service_date=DATE)
    p1 = reconcile_orders([], seg1, DATE)
    store = {o["order_key"]: dict(o, id=stable_order_id(o["order_key"])) for o in p1["upsert"]}
    pm02_key = f"{DATE}::{FG[0]}::PM-02"
    store[pm02_key]["status"] = ORDER_IN_PROGRESS
    store[pm02_key]["assignee"] = "值守员·林澈（已到场签到）"
    store[pm02_key]["arrival_note"] = "已到场检查提示牌"

    seg2 = build_segments(supplemented_records(), service_date=DATE)
    p2 = reconcile_orders(list(store.values()), seg2, DATE)
    for order in p2["upsert"]:
        order["id"] = store[order["order_key"]]["id"] if order["order_key"] in store \
            else stable_order_id(order["order_key"])
        store[order["order_key"]] = order
    for item in p2["revoke"]:
        store[item["order_key"]]["status"] = ORDER_REVOKED

    # PM-02 原单延续到合并段，状态与到场信息不被重置。
    pm02 = store[pm02_key]
    assert pm02["status"] == ORDER_IN_PROGRESS
    assert pm02["assignee"].startswith("值守员")
    assert pm02["start_time"] == "08:40" and pm02["end_time"] == "08:55"
    assert pm02["basis_window_ids"] == ["PM-02", "PM-09", "PM-03"]
    # PM-03 原单撤销。
    assert store[f"{DATE}::{FG[0]}::PM-03"]["status"] == ORDER_REVOKED
    # 同一入口同一段只留一张有效处置单。
    active_fg = [o for o in store.values() if o["entrance"] == FG[0]
                 and o["status"] != ORDER_REVOKED]
    assert len(active_fg) == 1 and active_fg[0]["order_key"] == pm02_key

    # 合并后的版本再跑一次对账仍然幂等。
    p2r = reconcile_orders(list(store.values()), seg2, DATE)
    assert not p2r["created"] and not p2r["revoked"] and not p2r["updated"]


def _issued_pair():
    seg1 = build_segments(initial_records(), service_date=DATE)
    p1 = reconcile_orders([], seg1, DATE)
    store = {o["order_key"]: dict(o, id=stable_order_id(o["order_key"])) for o in p1["upsert"]}
    store[f"{DATE}::{FG[0]}::PM-02"]["status"] = ORDER_IN_PROGRESS
    store[f"{DATE}::{FG[0]}::PM-02"]["assignee"] = "值守员·林澈"
    v1 = build_handoff_snapshot(
        service_date=DATE, version_no=1, batch_id="batch-1", actor="reviewer@demo.local",
        segments=seg1, orders=list(store.values()), issued_at="2026-12-08T09:15:00+08:00")
    seg2 = build_segments(supplemented_records(), service_date=DATE)
    p2 = reconcile_orders(list(store.values()), seg2, DATE)
    for order in p2["upsert"]:
        order["id"] = store[order["order_key"]]["id"] if order["order_key"] in store \
            else stable_order_id(order["order_key"])
        store[order["order_key"]] = order
    for item in p2["revoke"]:
        store[item["order_key"]]["status"] = ORDER_REVOKED
    v2 = build_handoff_snapshot(
        service_date=DATE, version_no=2, batch_id="batch-2", actor="reviewer@demo.local",
        segments=seg2, orders=list(store.values()), issued_at="2026-12-08T09:22:00+08:00",
        previous_snapshot=v1)
    return v1, v2, store


def test_version_diff_marks_added_changed_revoked():
    v1, v2, _ = _issued_pair()
    diff = v2["diff"]
    assert diff["added_count"] == 1
    assert diff["changed_count"] == 2
    assert diff["revoked_count"] == 1
    assert {x["row_key"] for x in diff["added"]} == {f"{FG2[0]}::PM-10"}
    assert {x["row_key"] for x in diff["changed"]} == {
        f"{FG[0]}::PM-02", f"{MG[0]}::PM-05"}
    assert {x["row_key"] for x in diff["revoked"]} == {f"{FG[0]}::PM-03"}
    markers = {row["row_key"]: row["change"] for row in v2["rows"]}
    assert markers[f"{FG2[0]}::PM-10"] == CHANGE_NEW
    assert markers[f"{FG[0]}::PM-02"] == CHANGE_TIME
    assert markers[f"{MG[0]}::PM-05"] == CHANGE_TIME
    revoked = {r["row_key"]: r for r in v2["revoked_rows"]}
    assert revoked[f"{FG[0]}::PM-03"]["change"] == CHANGE_REVOKED
    assert revoked[f"{FG[0]}::PM-03"]["order_status_label"] == "已撤销"
    # diff 载荷中的撤销项与导出/明细一致，均反映对账后的撤销状态。
    diff_revoked = {r["row_key"]: r for r in v2["diff"]["revoked"]}
    assert diff_revoked[f"{FG[0]}::PM-03"]["order_status_label"] == "已撤销"
    assert diff_revoked[f"{FG[0]}::PM-03"]["basis_window_ids"] == ["PM-03"]


def test_issued_v1_snapshot_is_not_rewritten_by_v2():
    v1, v2, _ = _issued_pair()
    v1_csv_before = sheet_csv(v1)
    _ = build_handoff_snapshot(  # 再构造一次新版不应改动旧快照
        service_date=DATE, version_no=3, batch_id="batch-3", actor="x",
        segments=build_segments(supplemented_records(), service_date=DATE),
        orders=[], previous_snapshot=v2)
    assert sheet_csv(v1) == v1_csv_before
    assert all(row["change_label"] == "首版" for row in v1["rows"])
    assert v1["version_no"] == 1 and v2["version_no"] == 2


def test_exports_contain_required_fields_and_markers():
    v1, v2, _ = _issued_pair()
    csv_text = sheet_csv(v2)
    for column in ("变更标记", "入口编号", "起始", "截止", "依据窗口", "处理状态", "处置单号"):
        assert column in csv_text
    assert "改时" in csv_text and "新增" in csv_text and "撤销" in csv_text
    assert "08:40,08:55" in csv_text
    assert "PM-02、PM-09、PM-03" in csv_text
    assert "处理中" in csv_text
    assert "已撤销" in csv_text
    md = sheet_markdown(v2)
    assert "PM-02、PM-09、PM-03" in md
    assert "08:40–08:55" in md
    assert "新增" in md and "改时" in md and "撤销" in md
    # V1 导出仍是两段、无补录后的合并区间。
    csv_v1 = sheet_csv(v1)
    assert "PM-09" not in csv_v1
    assert "08:40,08:45" in csv_v1 and "08:50,08:55" in csv_v1


def test_compute_diff_overlap_merge_classification():
    prev_rows = [
        {"row_key": "E::A", "entrance": "E", "start_time": "08:40", "end_time": "08:45",
         "basis_window_ids": ["A"]},
        {"row_key": "E::C", "entrance": "E", "start_time": "08:50", "end_time": "08:55",
         "basis_window_ids": ["C"]},
    ]
    curr_rows = [
        {"row_key": "E::A", "entrance": "E", "start_time": "08:40", "end_time": "08:55",
         "basis_window_ids": ["A", "B", "C"]},
    ]
    diff = compute_diff(prev_rows, curr_rows)
    assert len(diff["changed"]) == 1
    assert {r["row_key"] for r in diff["revoked"]} == {"E::C"}
    # 锚点键 E::A 直接延续为「改时」；E::C 作为被并段撤销。
    assert diff["changed"][0]["row_key"] == "E::A"
    assert "merged_from" not in diff["changed"][0]
