"""晨场交接子系统的持久化：窗口记录版本、处置单、交接单版本。

表结构沿用仓库既有 SQLAlchemy Core + PostgreSQL 风格：
- ``handoff_window_batches``：按内容哈希去重的窗口记录版本（同一版重传不新增）。
- ``handoff_disposal_orders``：处置单，``order_key`` 唯一保证
  「同一日期、同一入口、同一段锚点」只有一张单；对账幂等 upsert。
- ``handoff_versions``：已签发交接单快照，只追加不改写；
  ``(service_date, version_no)`` 唯一保证版本号连续不重复。
"""

import json
from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import (Column, DateTime, ForeignKey, Integer, JSON, String, Table,
                        Text, UniqueConstraint, func, select)
from sqlalchemy.dialects.postgresql import insert

from src.audit import record
from src.business.handoff import (ACTIVE_ORDER_STATUSES, ORDER_REVOKED,
                                  build_handoff_snapshot, build_segments,
                                  canonicalize_records, reconcile_orders,
                                  snapshot_checksum)
from src.storage import metadata

window_batches = Table(
    "handoff_window_batches", metadata,
    Column("id", String(32), primary_key=True),
    Column("service_date", String(10), nullable=False, index=True),
    Column("name", String(150), nullable=False),
    Column("checksum", String(64), unique=True, nullable=False),
    Column("record_count", Integer, nullable=False),
    Column("payload", JSON, nullable=False),
    Column("note", Text),
    Column("created_by", String(150), nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)

disposal_orders = Table(
    "handoff_disposal_orders", metadata,
    Column("id", String(32), primary_key=True),
    Column("order_key", String(160), unique=True, nullable=False),
    Column("order_no", String(80), nullable=False),
    Column("service_date", String(10), nullable=False, index=True),
    Column("entrance", String(60), nullable=False, index=True),
    Column("entrance_name", String(150)),
    Column("segment_key", String(160), nullable=False, index=True),
    Column("anchor_record_id", String(60), nullable=False),
    Column("start_minute", Integer),
    Column("end_minute", Integer),
    Column("start_time", String(8)),
    Column("end_time", String(8)),
    Column("basis_window_ids", JSON, nullable=False),
    Column("status", String(20), nullable=False, index=True),
    Column("assignee", String(150)),
    Column("arrival_note", Text),
    Column("revoke_reason", Text),
    Column("source_batch_id", String(32), ForeignKey(window_batches.c.id)),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("updated_at", DateTime(timezone=True), server_default=func.now(),
           onupdate=func.now(), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
)

handoff_versions = Table(
    "handoff_versions", metadata,
    Column("id", String(32), primary_key=True),
    Column("service_date", String(10), nullable=False),
    Column("version_no", Integer, nullable=False),
    Column("batch_id", String(32), ForeignKey(window_batches.c.id), nullable=False),
    Column("actor", String(150), nullable=False),
    Column("note", Text),
    Column("snapshot", JSON, nullable=False),
    Column("checksum", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    UniqueConstraint("service_date", "version_no", name="uq_handoff_version_date_no"),
)

BATCH_SUMMARY = ("id", "service_date", "name", "checksum", "record_count",
                 "note", "created_by", "created_at")
VERSION_SUMMARY = ("id", "service_date", "version_no", "batch_id", "actor",
                   "note", "checksum", "created_at")


# ---------------------------------------------------------------------------
# 窗口记录版本
# ---------------------------------------------------------------------------

def batch_checksum(service_date: str, records: list[dict]) -> str:
    canonical = canonicalize_records(records, service_date=service_date)
    payload = json.dumps(
        {"service_date": service_date, "records": canonical},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return sha256(payload.encode("utf-8")).hexdigest(), canonical


def save_batch(conn, *, service_date: str, name: str, records: list[dict],
                actor: str, note: str | None = None) -> tuple[dict, bool]:
    """保存一个窗口记录版本；同内容哈希直接返回既有版本（重传不新增）。"""
    checksum, canonical = batch_checksum(service_date, records)
    query = (
        insert(window_batches)
        .values(id=uuid4().hex, service_date=service_date, name=name.strip() or f"{service_date} 晨场窗口",
                checksum=checksum, record_count=len(canonical), payload=canonical,
                note=note, created_by=actor)
        .on_conflict_do_nothing(index_elements=[window_batches.c.checksum])
        .returning(*(window_batches.c[key] for key in BATCH_SUMMARY))
    )
    inserted = conn.execute(query).mappings().one_or_none()
    if inserted is not None:
        record(conn, actor, "handoff_batch_imported", inserted["id"])
        return dict(inserted), True
    existing = conn.execute(
        select(*(window_batches.c[key] for key in BATCH_SUMMARY))
        .where(window_batches.c.checksum == checksum)
    ).mappings().one()
    return dict(existing), False


def list_batches(conn, service_date: str | None = None, limit: int = 30, offset: int = 0):
    query = select(*(window_batches.c[key] for key in BATCH_SUMMARY))
    if service_date:
        query = query.where(window_batches.c.service_date == service_date)
    query = query.order_by(window_batches.c.created_at.desc(), window_batches.c.id).limit(limit).offset(offset)
    return [dict(row) for row in conn.execute(query).mappings()]


def read_batch(conn, batch_id: str):
    row = conn.execute(select(window_batches).where(window_batches.c.id == batch_id)).mappings().one_or_none()
    if row is None:
        return None
    result = dict(row)
    payload = result.pop("payload")
    result["records"] = payload if isinstance(payload, list) else json.loads(payload)
    return result


# ---------------------------------------------------------------------------
# 处置单
# ---------------------------------------------------------------------------

def _order_row_to_dict(row) -> dict:
    result = dict(row)
    return result


def list_orders(conn, *, service_date: str | None = None, entrance: str | None = None,
               status: str | None = None, active_only: bool = False) -> list[dict]:
    query = select(disposal_orders)
    if service_date:
        query = query.where(disposal_orders.c.service_date == service_date)
    if entrance:
        query = query.where(disposal_orders.c.entrance == entrance)
    if status:
        query = query.where(disposal_orders.c.status == status)
    if active_only:
        query = query.where(disposal_orders.c.status.in_(ACTIVE_ORDER_STATUSES))
    query = query.order_by(disposal_orders.c.service_date, disposal_orders.c.entrance,
                           disposal_orders.c.start_minute, disposal_orders.c.id)
    return [dict(row) for row in conn.execute(query).mappings()]


def get_order(conn, order_id: str) -> dict | None:
    row = conn.execute(select(disposal_orders).where(disposal_orders.c.id == order_id)).mappings().one_or_none()
    return dict(row) if row is not None else None


def update_order_status(conn, order_id: str, status: str, actor: str,
                        assignee: str | None = None, note: str | None = None) -> dict | None:
    order = get_order(conn, order_id)
    if order is None:
        return None
    values = {"status": status, "updated_at": func.now()}
    if assignee is not None:
        values["assignee"] = assignee.strip() or None
    if note is not None:
        values["arrival_note"] = note.strip() or None
    if status == ORDER_REVOKED:
        values["revoked_at"] = datetime.now(timezone.utc)
    conn.execute(disposal_orders.update().where(disposal_orders.c.id == order_id).values(**values))
    record(conn, actor, f"handoff_order_{status}", order_id)
    return get_order(conn, order_id)


def _load_order_dicts(conn, service_date: str) -> list[dict]:
    return list_orders(conn, service_date=service_date)


def reconcile_batch(conn, batch_id: str, actor: str) -> dict:
    """对一个窗口版本执行并段 + 处置单幂等对账。

    重跑同一版本时：order_key 唯一约束 + 纯函数对账计划保证不新增重复单，
    既有单状态（如「处理中」）原样保留。
    """
    batch = read_batch(conn, batch_id)
    if batch is None:
        raise KeyError(batch_id)
    service_date = batch["service_date"]
    segments = build_segments(batch["records"], service_date=service_date)
    existing = _load_order_dicts(conn, service_date)
    plan = reconcile_orders(existing, segments, service_date)

    for order in plan["upsert"]:
        values = {
            "order_key": order["order_key"],
            "order_no": order["order_no"],
            "service_date": order["service_date"],
            "entrance": order["entrance"],
            "entrance_name": order.get("entrance_name"),
            "segment_key": order["segment_key"],
            "anchor_record_id": order["anchor_record_id"],
            "start_minute": order["start_minute"],
            "end_minute": order["end_minute"],
            "start_time": order["start_time"],
            "end_time": order["end_time"],
            "basis_window_ids": list(order["basis_window_ids"]),
            "status": order["status"],
            "assignee": order.get("assignee"),
            "arrival_note": order.get("arrival_note"),
            "source_batch_id": batch_id,
        }
        if order.get("id"):
            conn.execute(
                disposal_orders.update().where(disposal_orders.c.id == order["id"]).values(
                    **{k: v for k, v in values.items() if k != "order_key"})
            )
        else:
            new_id = uuid4().hex
            values["id"] = new_id
            conn.execute(disposal_orders.insert().values(**values))

    for item in plan["revoke"]:
        if not item.get("id"):
            continue
        conn.execute(
            disposal_orders.update().where(disposal_orders.c.id == item["id"]).values(
                status=ORDER_REVOKED, revoke_reason=item["reason"],
                revoked_at=datetime.now(timezone.utc), updated_at=func.now(),
            )
        )
        record(conn, actor, "handoff_order_revoked", item["order_key"][:100])

    if plan["created"] or plan["revoked"] or plan["updated"]:
        record(conn, actor, "handoff_reconciled", batch_id)

    orders = _load_order_dicts(conn, service_date)
    # JSON 列在 psycopg/SQLAlchemy 下可能已反序列化为 list；统一规整。
    for order in orders:
        if isinstance(order.get("basis_window_ids"), str):
            order["basis_window_ids"] = json.loads(order["basis_window_ids"])
    return {
        "batch_id": batch_id,
        "service_date": service_date,
        "segments": segments,
        "orders": orders,
        "plan": {
            "created": plan["created"], "updated": plan["updated"],
            "unchanged": plan["unchanged"], "revoked": plan["revoked"],
            "inherited": plan.get("inherited", []),
        },
    }


# ---------------------------------------------------------------------------
# 交接单版本（签发快照，只追加）
# ---------------------------------------------------------------------------

def latest_version(conn, service_date: str) -> dict | None:
    row = conn.execute(
        select(*(handoff_versions.c[key] for key in VERSION_SUMMARY))
        .where(handoff_versions.c.service_date == service_date)
        .order_by(handoff_versions.c.version_no.desc()).limit(1)
    ).mappings().one_or_none()
    return dict(row) if row is not None else None


def read_version(conn, version_no: int | None = None, version_id: str | None = None,
                 service_date: str | None = None) -> dict | None:
    query = select(handoff_versions)
    if version_id:
        query = query.where(handoff_versions.c.id == version_id)
    elif version_no is not None:
        query = query.where(handoff_versions.c.version_no == version_no)
        if service_date:
            query = query.where(handoff_versions.c.service_date == service_date)
        else:
            # 未指定日期时取最近签发的同号版本，避免跨日期多版本歧义。
            query = query.order_by(handoff_versions.c.created_at.desc()).limit(1)
            row = conn.execute(query).mappings().one_or_none()
            if row is None:
                return None
            result = dict(row)
            result["snapshot"] = result["snapshot"] if isinstance(result["snapshot"], dict) \
                else json.loads(result["snapshot"])
            return result
    else:
        return None
    row = conn.execute(query).mappings().one_or_none()
    if row is None:
        return None
    result = dict(row)
    result["snapshot"] = result["snapshot"] if isinstance(result["snapshot"], dict) \
        else json.loads(result["snapshot"])
    return result


def list_versions(conn, service_date: str | None = None, limit: int = 30, offset: int = 0):
    query = select(*(handoff_versions.c[key] for key in VERSION_SUMMARY))
    if service_date:
        query = query.where(handoff_versions.c.service_date == service_date)
    query = query.order_by(handoff_versions.c.service_date.desc(),
                           handoff_versions.c.version_no.desc()).limit(limit).offset(offset)
    return [dict(row) for row in conn.execute(query).mappings()]


def issue_version(conn, *, batch_id: str, actor: str, note: str | None = None,
                  issued_at: str | None = None) -> dict:
    """先幂等对账该版本的处置单，再基于最新签发版生成不可变新版快照。"""
    reconciliation = reconcile_batch(conn, batch_id, actor)
    service_date = reconciliation["service_date"]
    segments = reconciliation["segments"]
    orders = reconciliation["orders"]

    previous = latest_version(conn, service_date)
    previous_snapshot = None
    previous_no = 0
    if previous is not None:
        previous_row = read_version(conn, version_id=previous["id"])
        previous_snapshot = previous_row["snapshot"]
        previous_no = previous["version_no"]

    version_no = previous_no + 1
    snapshot = build_handoff_snapshot(
        service_date=service_date, version_no=version_no, batch_id=batch_id,
        actor=actor, segments=segments, orders=orders, issued_at=issued_at,
        note=note, previous_snapshot=previous_snapshot,
    )
    checksum = snapshot_checksum(snapshot)
    version_id = uuid4().hex
    conn.execute(handoff_versions.insert().values(
        id=version_id, service_date=service_date, version_no=version_no,
        batch_id=batch_id, actor=actor, note=note,
        snapshot=snapshot, checksum=checksum,
    ))
    record(conn, actor, "handoff_issued", f"{service_date}-v{version_no}")
    return read_version(conn, version_id=version_id)
