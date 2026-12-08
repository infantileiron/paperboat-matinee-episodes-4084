#!/usr/bin/env python3
"""本晨故障时段交接场景的可复现执行脚本。

按任务口径完整走一遍：

1. 08:30 起的五分钟窗口记录按开始时刻陆续到齐，形成「第一版窗口记录」
   （固定扶栏入口 FG-01 上 PM-02@08:40、PM-03@08:50 各为一段，
   中间 08:45 槽位的记录尚未到齐）。
2. 对第一版对账生成处置单；PM-02 原单已有值守人员到场，置为「处理中」；
   签发交接单 V1（快照落盘，此后不再改写）。
3. 九点后补录迟到窗口 PM-09@08:45（正落在两段之间），连同其他补录
   形成「第二版窗口记录」；按相邻规则 PM-02、PM-09、PM-03 并为一段。
4. 再次对账：PM-02 原单延续并保留「处理中」，PM-03 原单撤销，
   同一入口同一段仅一张有效处置单；同一版重跑不产生重复单。
5. 签发交接单 V2，与 V1 比对标出新增/改时/撤销，并导出 CSV/Markdown/JSON。

默认纯本地运行（只依赖标准库与 src.business.handoff），产物写入
``<仓库>/output``；加 ``--db`` 且设置 ``DATABASE_URL`` 时同时走持久化层。

用法：
    python backend/scripts/morning_handoff.py
    python backend/scripts/morning_handoff.py --out-dir /tmp/handoff
    DATABASE_URL=postgresql+psycopg://... python backend/scripts/morning_handoff.py --db
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from src.business.handoff import (  # noqa: E402
    CHANGE_NEW, CHANGE_TIME, ORDER_IN_PROGRESS, SERVICE_DATE,
    build_handoff_snapshot, build_segments, canonicalize_records,
    reconcile_orders, sheet_csv, sheet_markdown, stable_order_id,
)

DATE = SERVICE_DATE  # 2026-12-08（本晨）
FG01 = ("FG-01", "固定扶栏入口")
MG01 = ("MG-01", "移动引导入口")
FG02 = ("FG-02", "二号固定扶栏入口")

V1_ISSUED_AT = "2026-12-08T09:15:00+08:00"
V2_ISSUED_AT = "2026-12-08T09:22:00+08:00"
ISSUER = "reviewer@demo.local"


def window(record_id, entrance, start, anomaly=False, name=None, reason=None):
    return {
        "record_id": record_id, "entrance": entrance[0],
        "entrance_name": name or entrance[1], "start_at": start,
        "window_minutes": 5, "anomaly": anomaly, "reason": reason,
    }


def build_batch_one() -> list[dict]:
    """第一版到齐记录：覆盖 08:00–08:50 网格，缺 08:45 槽位（PM-09 迟到）。"""
    records = [
        window("W-0800", FG01, "08:00"),
        window("W-0805", FG01, "08:05"),
        window("W-0810", FG01, "08:10"),
        window("W-0815", FG01, "08:15"),
        window("W-0820", FG01, "08:20"),
        window("W-0825", FG01, "08:25"),
        window("W-0830", FG01, "08:30"),
        window("W-0835", FG01, "08:35"),
        # PM-02：固定扶栏入口第一段异常（读码 + 重扫）。
        window("PM-02", FG01, "08:40", True,
               reason="读码 p90 1120ms、重扫 15 次，指向入口提示牌/机位"),
        # 08:45 槽位记录迟到，九点后以 PM-09 补进。
        # PM-03：同一入口第二段异常（间隔一个五分钟窗口）。
        window("PM-03", FG01, "08:50", True,
               reason="回执 p90 1100ms，需复查链路回执"),
        # 移动引导入口 PM-05 段（V1 已有）。
        window("PM-05", MG01, "08:55", True,
               reason="回执链路时延偏高，保留补参考任务"),
        window("W-M0900", MG01, "09:00"),
    ]
    return canonicalize_records(records, service_date=DATE)


def build_batch_two(batch_one: list[dict]) -> list[dict]:
    """第二版累计记录：补录 PM-09 与另外两处九点后窗口。"""
    extra = [
        # 关键补录：开始时刻 08:45，正落在 PM-02 段与 PM-03 段之间的空槽。
        window("PM-09", FG01, "08:45", True,
               reason="九点后补录迟到窗口：读码时延尖峰、重扫增多"),
        # MG-01 与 PM-05 相邻的补录异常窗口 -> PM-05 段改时延长。
        window("PM-08", MG01, "09:00", True,
               reason="补录：回执时延持续偏高，与 PM-05 相邻"),
        # 二号固定扶栏入口九点后新异常段 -> 新版「新增」。
        window("PM-10", FG02, "09:05", True,
               reason="九点后补录：新入口读码异常"),
    ]
    return canonicalize_records([*batch_one, *extra], service_date=DATE)


def write_csv_bytes(path: Path, text: str) -> None:
    """以 UTF-8-BOM + 原始 CSV 文本（含 csv 模块的 CRLF）写字节，避免换行转译。"""
    path.write_bytes(("﻿" + text).encode("utf-8"))  # ﻿ = U+FEFF BOM


def write_window_csv(path: Path, records: list[dict]) -> None:
    headers = ["记录编号", "入口编号", "入口名称", "开始时刻", "窗口时长(分钟)", "是否异常", "说明"]
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=headers, lineterminator="\r\n")
    writer.writeheader()
    for row in records:
        writer.writerow({
            "记录编号": row["record_id"], "入口编号": row["entrance"],
            "入口名称": row.get("entrance_name") or "", "开始时刻": row["start_time"],
            "窗口时长(分钟)": row.get("window_minutes", 5),
            "是否异常": "是" if row["anomaly"] else "否",
            "说明": row.get("reason") or "",
        })
    write_csv_bytes(path, stream.getvalue())


class OrderStore:
    """模拟处置单表：order_key -> 单据 dict（带稳定 id）。"""

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}

    def apply_plan(self, plan: dict) -> None:
        for order in plan["upsert"]:
            key = order["order_key"]
            if key in self.orders:
                order["id"] = self.orders[key].get("id")
            else:
                order["id"] = stable_order_id(key)
            self.orders[key] = order
        for item in plan["revoke"]:
            key = item["order_key"]
            if key in self.orders:
                self.orders[key].update({
                    "status": "revoked", "revoke_reason": item["reason"],
                })

    def values(self) -> list[dict]:
        return list(self.orders.values())

    def active_for(self, entrance: str) -> list[dict]:
        return [o for o in self.orders.values()
                if o["entrance"] == entrance and o["status"] != "revoked"]


def run_pipeline(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    checks: dict = {"date": DATE, "artifacts": {}}

    batch1 = build_batch_one()
    batch2 = build_batch_two(batch1)
    write_window_csv(out_dir / "morning-windows-batch-1.csv", batch1)
    write_window_csv(out_dir / "morning-windows-batch-2.csv", batch2)

    # ---- 第一版：并段 + 建单 + PM-02 到场处理中 + 签发 V1 ----
    segments1 = build_segments(batch1, service_date=DATE)
    store = OrderStore()
    plan1 = reconcile_orders([], segments1, DATE)
    store.apply_plan(plan1)

    pm02_key = f"{DATE}::{FG01[0]}::PM-02"
    pm02_order = store.orders[pm02_key]
    pm02_order["status"] = ORDER_IN_PROGRESS
    pm02_order["assignee"] = "值守员·林澈（已到场签到）"
    pm02_order["arrival_note"] = "已到 PM-02 入口，回看提示牌并检查读码机位"

    snapshot1 = build_handoff_snapshot(
        service_date=DATE, version_no=1, batch_id="batch-1-initial",
        actor=ISSUER, segments=segments1, orders=store.values(),
        issued_at=V1_ISSUED_AT, note="08:30 首轮到齐记录，按当班工单签发",
        previous_snapshot=None,
    )
    csv1 = sheet_csv(snapshot1)
    md1 = sheet_markdown(snapshot1)
    v1_csv_path = out_dir / "paperboat-handoff-2026-12-08-V1.csv"
    write_csv_bytes(v1_csv_path, csv1)
    (out_dir / "paperboat-handoff-2026-12-08-V1.md").write_text(md1, encoding="utf-8")
    (out_dir / "paperboat-handoff-2026-12-08-V1.json").write_text(
        json.dumps(snapshot1, ensure_ascii=False, indent=2), encoding="utf-8")
    checks["v1"] = {
        "segments": [{"key": s["segment_key"], "start": s["start_time"], "end": s["end_time"],
                      "basis": s["basis_window_ids"]} for s in segments1],
        "orders": sorted(store.orders.keys()),
        "pm02_status": store.orders[pm02_key]["status"],
    }

    # ---- 第二版：补录 PM-09 后并段，幂等对账，签发 V2 ----
    segments2 = build_segments(batch2, service_date=DATE)
    plan2_first = reconcile_orders(store.values(), segments2, DATE)
    store.apply_plan(plan2_first)

    # 重跑同一版：对账计划应全部 unchanged，不新增/撤销/更新任何单。
    plan2_rerun = reconcile_orders(store.values(), segments2, DATE)
    rerun_clean = (not plan2_rerun["created"] and not plan2_rerun["revoked"]
                   and not plan2_rerun["updated"])

    snapshot2 = build_handoff_snapshot(
        service_date=DATE, version_no=2, batch_id="batch-2-supplement-pm09",
        actor=ISSUER, segments=segments2, orders=store.values(),
        issued_at=V2_ISSUED_AT,
        note="九点后补录 PM-09 等迟到窗口；PM-02/PM-09/PM-03 相邻并段",
        previous_snapshot=snapshot1,
    )
    csv2 = sheet_csv(snapshot2)
    md2 = sheet_markdown(snapshot2)
    write_csv_bytes(out_dir / "paperboat-handoff-2026-12-08-V2.csv", csv2)
    (out_dir / "paperboat-handoff-2026-12-08-V2.md").write_text(md2, encoding="utf-8")
    (out_dir / "paperboat-handoff-2026-12-08-V2.json").write_text(
        json.dumps(snapshot2, ensure_ascii=False, indent=2), encoding="utf-8")
    checks["v2"] = {
        "segments": [{"key": s["segment_key"], "start": s["start_time"], "end": s["end_time"],
                      "basis": s["basis_window_ids"]} for s in segments2],
        "first_reconcile": {
            "created": plan2_first["created"], "updated": plan2_first["updated"],
            "revoked": plan2_first["revoked"], "unchanged": plan2_first["unchanged"],
        },
        "rerun": {
            "created": plan2_rerun["created"], "updated": plan2_rerun["updated"],
            "revoked": plan2_rerun["revoked"], "unchanged": plan2_rerun["unchanged"],
            "idempotent": rerun_clean,
        },
        "diff": snapshot2["diff"],
        "pm02_status_after_merge": store.orders[pm02_key]["status"],
        "pm02_assignee": store.orders[pm02_key]["assignee"],
        "pm03_status": store.orders[f"{DATE}::{FG01[0]}::PM-03"]["status"],
        "fg01_active_order_keys": [o["order_key"] for o in store.active_for(FG01[0])],
    }

    # ---- 已签发 V1 不被改写：重新生成的 V1 导出与落盘字节逐字节一致 ----
    csv1_rebuilt = sheet_csv(snapshot1)
    v1_bytes = v1_csv_path.read_bytes()
    checks["immutability"] = {
        "v1_csv_unchanged": v1_bytes == ("﻿" + csv1_rebuilt).encode("utf-8"),
        "v1_sha256": __import__("hashlib").sha256(v1_bytes).hexdigest(),
    }

    (out_dir / "idempotency-check.json").write_text(
        json.dumps(checks, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    # ---- 断言任务口径 ----
    merged = next(s for s in segments2 if s["segment_key"] == f"{FG01[0]}::PM-02")
    assert (merged["start_time"], merged["end_time"], merged["basis_window_ids"]) == \
        ("08:40", "08:55", ["PM-02", "PM-09", "PM-03"]), merged
    assert store.orders[pm02_key]["status"] == ORDER_IN_PROGRESS
    assert store.orders[f"{DATE}::{FG01[0]}::PM-03"]["status"] == "revoked"
    assert len(store.active_for(FG01[0])) == 1
    assert checks["v2"]["diff"]["added_count"] == 1
    assert checks["v2"]["diff"]["changed_count"] == 2
    assert checks["v2"]["diff"]["revoked_count"] == 1
    assert rerun_clean
    assert checks["immutability"]["v1_csv_unchanged"]
    assert "改时" in csv2 and "新增" in csv2 and "撤销" in csv2 and "处理中" in csv2

    checks["artifacts"] = {
        "batch1_csv": str(out_dir / "morning-windows-batch-1.csv"),
        "batch2_csv": str(out_dir / "morning-windows-batch-2.csv"),
        "v1_csv": str(out_dir / "paperboat-handoff-2026-12-08-V1.csv"),
        "v1_md": str(out_dir / "paperboat-handoff-2026-12-08-V1.md"),
        "v2_csv": str(out_dir / "paperboat-handoff-2026-12-08-V2.csv"),
        "v2_md": str(out_dir / "paperboat-handoff-2026-12-08-V2.md"),
        "v2_json": str(out_dir / "paperboat-handoff-2026-12-08-V2.json"),
        "checks": str(out_dir / "idempotency-check.json"),
    }
    return checks


def print_summary(checks: dict) -> None:
    print("=" * 78)
    print("纸舟童剧场 · 2026-12-08 晨场故障时段交接（场景复现）")
    print("=" * 78)
    print("\n【第一版窗口记录 → 交接单 V1（09:15 签发，已冻结）】")
    for seg in checks["v1"]["segments"]:
        print(f"  {seg['key']:<28} {seg['start']}–{seg['end']}  依据窗口: {'、'.join(seg['basis'])}")
    print(f"  PM-02 原单状态: {checks['v1']['pm02_status']}（已有人到场）")

    print("\n【第二版窗口记录（九点后补录 PM-09）→ 交接单 V2】")
    for seg in checks["v2"]["segments"]:
        print(f"  {seg['key']:<28} {seg['start']}–{seg['end']}  依据窗口: {'、'.join(seg['basis'])}")
    d = checks["v2"]["diff"]
    print(f"\n  版本差异: 新增 {d['added_count']} / 改时 {d['changed_count']} / 撤销 {d['revoked_count']}")
    for item in d["added"]:
        print(f"    [新增] {item['row_key']}")
    for item in d["changed"]:
        print(f"    [改时] {item['row_key']}: {item['before']['start_time']}–{item['before']['end_time']}"
              f" → {item['after']['start_time']}–{item['after']['end_time']}")
    for item in d["revoked"]:
        print(f"    [撤销] {item['row_key']}（{item.get('reason')}）")
    print(f"\n  合并后 PM-02 原单延续，状态保持: {checks['v2']['pm02_status_after_merge']}"
          f"（{checks['v2']['pm02_assignee']}）")
    print(f"  PM-03 原单状态: {checks['v2']['pm03_status']}")
    print(f"  固定扶栏入口有效处置单: {checks['v2']['fg01_active_order_keys']}")
    rerun = checks["v2"]["rerun"]
    print(f"  同一版重跑: created={len(rerun['created'])} updated={len(rerun['updated'])} "
          f"revoked={len(rerun['revoked'])} unchanged={len(rerun['unchanged'])} "
          f"→ 幂等={rerun['idempotent']}")
    print(f"  V1 签发后未被改写: {checks['immutability']['v1_csv_unchanged']}")
    print("\n【导出文件】")
    for label, path in checks["artifacts"].items():
        print(f"  {label:<12} {path}")
    print("\n全部口径断言通过 ✔")


def run_db(out_dir: Path) -> None:
    """可选：把同一场景写入 PostgreSQL 并通过持久化层签发两版。"""
    from src import handoffs
    from src.storage import engine, initialize

    initialize()
    batch1 = build_batch_one()
    batch2 = build_batch_two(batch1)
    with engine.begin() as conn:
        b1, created1 = handoffs.save_batch(
            conn, service_date=DATE, name="晨场窗口-第一版（08:30 到齐）",
            records=batch1, actor=ISSUER, note="场景脚本")
        handoffs.reconcile_batch(conn, b1["id"], ISSUER)
        orders = handoffs.list_orders(conn, service_date=DATE, entrance=FG01[0])
        pm02 = next(o for o in orders if o["anchor_record_id"] == "PM-02")
        handoffs.update_order_status(
            conn, pm02["id"], ORDER_IN_PROGRESS, ISSUER,
            assignee="值守员·林澈（已到场签到）", note="已到 PM-02 入口检查提示牌与机位")
        v1 = handoffs.issue_version(conn, batch_id=b1["id"], actor=ISSUER,
                                     note="首版交接单", issued_at=V1_ISSUED_AT)
        b2, created2 = handoffs.save_batch(
            conn, service_date=DATE, name="晨场窗口-第二版（九点后补录 PM-09）",
            records=batch2, actor=ISSUER, note="补录并段")
        v2 = handoffs.issue_version(conn, batch_id=b2["id"], actor=ISSUER,
                                    note="补录 PM-09 后并段，新版标注差异",
                                    issued_at=V2_ISSUED_AT)
    print(f"[db] batches: {b1['id']}({'new' if created1 else 'existing'}), "
          f"{b2['id']}({'new' if created2 else 'existing'})")
    print(f"[db] issued V{v1['version_no']} ({v1['id']}) and V{v2['version_no']} ({v2['id']})")
    (out_dir / "db-version-v2.json").write_text(
        json.dumps(v2["snapshot"], ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="晨场故障时段交接场景复现与交接单导出")
    parser.add_argument("--out-dir", default=str(BACKEND_DIR.parent / "output"),
                        help="产物目录（默认 /workspace/output）")
    parser.add_argument("--db", action="store_true", help="同时写入 DATABASE_URL 指向的 PostgreSQL")
    args = parser.parse_args()
    out_dir = Path(args.out_dir)
    checks = run_pipeline(out_dir)
    print_summary(checks)
    if args.db:
        try:
            run_db(out_dir)
        except Exception as exc:  # noqa: BLE001
            print(f"[db] 持久化步骤跳过/失败: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
