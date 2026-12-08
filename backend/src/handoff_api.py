"""晨场故障时段交接 API：窗口版本导入、并段预览、处置单对账/状态、
交接单版本签发与不可变导出。

主前缀 ``/api/handoffs``（与 datasets/runs/plans 等复数资源一致），
同时挂载单数别名 ``/api/handoff``。
"""

import csv
import io

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError

from src.business.handoff import (ORDER_STATUS_LABELS, parse_window_csv,
                                   sheet_csv, sheet_markdown)
from src.contracts import HandoffBatchInput, IssueHandoffInput, OrderStatusInput
from src import handoffs
from src.security import identity, require_roles
from src.storage import engine

router = APIRouter(prefix="/api/handoffs", tags=["morning-handoff"])

WRITER_ROLES = ("analyst", "reviewer")


def _service_date(payload_date: str | None) -> str:
    from datetime import date

    return payload_date or date.today().isoformat()


# ---------------------------------------------------------------------------
# 窗口记录版本
# ---------------------------------------------------------------------------

@router.post("/batches", status_code=201)
def create_batch(payload: HandoffBatchInput, actor=Depends(require_roles("analyst"))):
    service_date = _service_date(payload.service_date)
    try:
        with engine.begin() as conn:
            batch, created = handoffs.save_batch(
                conn, service_date=service_date,
                name=payload.name or f"{service_date} 晨场窗口记录",
                records=payload.records, actor=actor["email"], note=payload.note,
            )
    except (ValueError, TypeError) as error:
        raise HTTPException(422, f"窗口记录校验失败: {error}") from error
    except IntegrityError as error:  # 并发下同哈希竞争
        raise HTTPException(409, "窗口版本正在保存或已存在") from error
    return {"batch": batch, "created": created}


@router.post("/batches/import", status_code=201)
async def import_batch_csv(
    request: Request,
    name: str = Header(alias="X-Batch-Name", min_length=1, max_length=150),
    service_date: str | None = Header(default=None, alias="X-Service-Date"),
    actor=Depends(require_roles("analyst")),
):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    if content_type != "text/csv":
        raise HTTPException(415, "Upload a UTF-8 text/csv request body")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 2 * 1024 * 1024:
            raise HTTPException(413, "CSV exceeds 2 MiB")
    try:
        records = parse_window_csv(bytes(raw), service_date=_service_date(service_date))
    except (ValueError, csv.Error) as error:
        raise HTTPException(422, str(error)) from error
    try:
        with engine.begin() as conn:
            batch, created = handoffs.save_batch(
                conn, service_date=_service_date(service_date), name=name,
                records=records, actor=actor["email"],
            )
    except IntegrityError as error:
        raise HTTPException(409, "窗口版本正在保存或已存在") from error
    return {"batch": batch, "created": created, "record_count": len(records)}


@router.get("/batches")
def list_batches(
    service_date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0),
    actor=Depends(identity),
):
    with engine.connect() as conn:
        return handoffs.list_batches(conn, service_date, limit, offset)


@router.get("/batches/{batch_id}")
def get_batch(batch_id: str, actor=Depends(identity)):
    with engine.connect() as conn:
        batch = handoffs.read_batch(conn, batch_id)
    if batch is None:
        raise HTTPException(404, "Window batch not found")
    return batch


@router.get("/batches/{batch_id}/segments")
def batch_segments(batch_id: str, actor=Depends(identity)):
    with engine.connect() as conn:
        batch = handoffs.read_batch(conn, batch_id)
        if batch is None:
            raise HTTPException(404, "Window batch not found")
        from src.business.handoff import build_segments

        segments = build_segments(batch["records"], service_date=batch["service_date"])
    return {"batch_id": batch_id, "service_date": batch["service_date"], "segments": segments}


# ---------------------------------------------------------------------------
# 处置单
# ---------------------------------------------------------------------------

@router.post("/batches/{batch_id}/reconcile")
def reconcile(batch_id: str, actor=Depends(require_roles(*WRITER_ROLES))):
    try:
        with engine.begin() as conn:
            result = handoffs.reconcile_batch(conn, batch_id, actor["email"])
    except KeyError as error:
        raise HTTPException(404, "Window batch not found") from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return result


@router.get("/orders")
def list_orders(
    service_date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    entrance: str | None = Query(default=None, max_length=60),
    status: str | None = Query(default=None),
    active_only: bool = Query(default=False),
    actor=Depends(identity),
):
    if status is not None and status not in ORDER_STATUS_LABELS:
        raise HTTPException(422, f"未知处理状态: {status}")
    with engine.connect() as conn:
        return handoffs.list_orders(
            conn, service_date=service_date, entrance=entrance,
            status=status, active_only=active_only,
        )


@router.post("/orders/{order_id}/status")
def set_order_status(order_id: str, payload: OrderStatusInput,
                     actor=Depends(require_roles(*WRITER_ROLES))):
    with engine.begin() as conn:
        order = handoffs.update_order_status(
            conn, order_id, payload.status, actor["email"],
            assignee=payload.assignee, note=payload.note,
        )
    if order is None:
        raise HTTPException(404, "Disposal order not found")
    order["status_label"] = ORDER_STATUS_LABELS.get(order["status"], order["status"])
    return order


# ---------------------------------------------------------------------------
# 交接单版本（签发 / 查阅 / 导出）
# ---------------------------------------------------------------------------

@router.post("/versions", status_code=201)
def issue_version(payload: IssueHandoffInput, actor=Depends(require_roles(*WRITER_ROLES))):
    try:
        with engine.begin() as conn:
            version = handoffs.issue_version(
                conn, batch_id=payload.batch_id, actor=actor["email"], note=payload.note,
            )
    except KeyError as error:
        raise HTTPException(404, "Window batch not found") from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return version


@router.get("/versions")
def list_versions(
    service_date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0),
    actor=Depends(identity),
):
    with engine.connect() as conn:
        return handoffs.list_versions(conn, service_date, limit, offset)


@router.get("/versions/{version_no}")
def get_version(version_no: int, service_date: str | None = Query(default=None),
                actor=Depends(identity)):
    with engine.connect() as conn:
        version = handoffs.read_version(conn, version_no=version_no, service_date=service_date)
    if version is None:
        raise HTTPException(404, "Handoff version not found")
    return version


@router.get("/versions/{version_no}/export")
def export_version(version_no: int, service_date: str | None = Query(default=None),
                   format: str = Query(default="csv", pattern=r"^(csv|md|markdown|json)$"),
                   actor=Depends(identity)):
    with engine.connect() as conn:
        version = handoffs.read_version(conn, version_no=version_no, service_date=service_date)
    if version is None:
        raise HTTPException(404, "Handoff version not found")
    snapshot = version["snapshot"]
    date = snapshot.get("service_date", service_date or "handoff")
    label = snapshot.get("version_label", f"v{version_no}")
    if format in ("md", "markdown"):
        body = sheet_markdown(snapshot).encode("utf-8")
        return Response(body, media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition":
                                 f'attachment; filename="paperboat-handoff-{date}-{label}.md"'})
    if format == "json":
        import json

        body = json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(body, media_type="application/json; charset=utf-8",
                        headers={"Content-Disposition":
                                 f'attachment; filename="paperboat-handoff-{date}-{label}.json"'})
    body = sheet_csv(snapshot)
    return Response(body.encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="paperboat-handoff-{date}-{label}.csv"'})


@router.get("/board")
def morning_board(service_date: str | None = Query(default=None), actor=Depends(identity)):
    """按入口汇总本晨最新交接状态：最新签发版快照 + 当前有效处置单。"""
    from datetime import date as _date

    day = service_date or _date.today().isoformat()
    with engine.connect() as conn:
        version_row = handoffs.latest_version(conn, day)
        version = handoffs.read_version(conn, version_id=version_row["id"]) if version_row else None
        orders = handoffs.list_orders(conn, service_date=day, active_only=True)
    return {
        "service_date": day,
        "latest_version": {k: version[k] for k in ("id", "version_no", "actor", "note", "created_at")}
        if version else None,
        "snapshot": version["snapshot"] if version else None,
        "active_orders": orders,
    }


# 单数前缀别名：/api/handoff/... 与主路由行为完全一致。
# 这里注册的是已经含完整路径的路由，故 alias_router 不再加 prefix，
# 否则 APIRouter.add_api_route 会把 prefix 再拼一次。
alias_router = APIRouter(tags=["morning-handoff-alias"])
for _route in list(router.routes):
    if hasattr(_route, "path") and _route.path.startswith("/api/handoffs"):
        alias_router.add_api_route(
            _route.path.replace("/api/handoffs", "/api/handoff", 1),
            _route.endpoint,
            methods=list(_route.methods - {"HEAD"}),
            response_model=_route.response_model,
            name=_route.name + "_singular_alias",
            include_in_schema=False,
        )
