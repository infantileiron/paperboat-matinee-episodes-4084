"""HTTP + PostgreSQL 端到端测试：驱动 /api/handoffs 全流程。

默认跳过（纯逻辑测试见 test_handoff.py）。本地验证方式：

    HANDOFF_E2E=1 \\
    DATABASE_URL=postgresql+psycopg://node:node@127.0.0.1:5432/workbench \\
    REDIS_URL=redis://127.0.0.1:6379/0 \\
    JWT_SECRET=local-test-secret-0123456789abcdef \\
    JWT_ISSUER=handoff-test \\
    python3 -m pytest tests/test_handoff_api.py -v
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

# 仅在显式开启时导入会读取环境变量的应用栈。
pytestmark = pytest.mark.skipif(
    os.environ.get("HANDOFF_E2E") != "1",
    reason="设置 HANDOFF_E2E=1 并提供 PostgreSQL/Redis 后运行 API 端到端测试",
)

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://node:node@127.0.0.1:5432/workbench",
)
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
os.environ.setdefault("JWT_SECRET", "handoff-e2e-test-secret-at-least-32-bytes")
os.environ.setdefault("JWT_ISSUER", "handoff-e2e")
os.environ.setdefault("SEED_DEMO", "false")

TEST_DATE = "2025-01-15"
PASSWORD = "Handoff-test-2026!"


def _records_v1():
    return [
        {"record_id": "W1", "entrance": "FG-01", "entrance_name": "固定扶栏入口",
         "start_at": "08:30", "anomaly": False},
        {"record_id": "PM-02", "entrance": "FG-01", "entrance_name": "固定扶栏入口",
         "start_at": "08:40", "anomaly": True, "reason": "读码异常"},
        {"record_id": "PM-03", "entrance": "FG-01", "entrance_name": "固定扶栏入口",
         "start_at": "08:50", "anomaly": True, "reason": "回执异常"},
        {"record_id": "PM-05", "entrance": "MG-01", "entrance_name": "移动引导入口",
         "start_at": "08:55", "anomaly": True},
    ]


def _records_v2():
    return _records_v1() + [
        {"record_id": "PM-09", "entrance": "FG-01", "entrance_name": "固定扶栏入口",
         "start_at": "08:45", "anomaly": True, "reason": "补录"},
        {"record_id": "PM-08", "entrance": "MG-01", "entrance_name": "移动引导入口",
         "start_at": "09:00", "anomaly": True},
        {"record_id": "PM-10", "entrance": "FG-02", "entrance_name": "二号固定扶栏入口",
         "start_at": "09:05", "anomaly": True},
    ]


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient

    from src.accounts import ensure_account
    from src.handoffs import handoff_versions, window_batches, disposal_orders
    from src.main import app
    from src.security import hash_password
    from src.storage import engine, initialize

    initialize()
    with engine.begin() as conn:
        conn.execute(handoff_versions.delete().where(
            handoff_versions.c.service_date == TEST_DATE))
        conn.execute(disposal_orders.delete().where(
            disposal_orders.c.service_date == TEST_DATE))
        conn.execute(window_batches.delete().where(
            window_batches.c.service_date == TEST_DATE))
        for role in ("analyst", "reviewer", "viewer"):
            ensure_account(conn, f"handoff-{role}@test.local", role, hash_password(PASSWORD))

    with TestClient(app) as test_client:
        yield test_client


def _login(client, role):
    response = client.post("/api/auth/login", json={
        "email": f"handoff-{role}@test.local", "password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_full_handoff_flow_over_http(client):
    analyst = _login(client, "analyst")
    reviewer = _login(client, "reviewer")
    viewer = _login(client, "viewer")

    # 未认证拒绝。
    assert client.get("/api/handoffs/batches").status_code == 401
    # viewer 只读，不能导入。
    denied = client.post("/api/handoffs/batches", headers=viewer,
                         json={"service_date": TEST_DATE, "records": _records_v1()})
    assert denied.status_code == 403

    # 第一版批次导入 + 内容哈希去重。
    r1 = client.post("/api/handoffs/batches", headers=analyst, json={
        "service_date": TEST_DATE, "name": "e2e-batch-1", "records": _records_v1()})
    assert r1.status_code == 201, r1.text
    batch1 = r1.json()["batch"]
    assert r1.json()["created"] is True
    r1_again = client.post("/api/handoffs/batches", headers=analyst, json={
        "service_date": TEST_DATE, "name": "e2e-batch-1", "records": _records_v1()})
    assert r1_again.status_code == 201 or r1_again.status_code == 200
    assert r1_again.json()["batch"]["id"] == batch1["id"]
    assert r1_again.json()["created"] is False

    # 并段预览：FG-01 两段。
    seg = client.get(f"/api/handoffs/batches/{batch1['id']}/segments", headers=analyst)
    assert seg.status_code == 200, seg.text
    fg = [s for s in seg.json()["segments"] if s["entrance"] == "FG-01"]
    assert [(s["start_time"], s["end_time"]) for s in fg] == [("08:40", "08:45"), ("08:50", "08:55")]

    # 对账建单；找到 PM-02 原单并置为处理中（已到场）。
    rec = client.post(f"/api/handoffs/batches/{batch1['id']}/reconcile", headers=analyst)
    assert rec.status_code == 200, rec.text
    orders = client.get(f"/api/handoffs/orders?service_date={TEST_DATE}", headers=analyst).json()
    pm02 = next(o for o in orders if o["anchor_record_id"] == "PM-02" and o["entrance"] == "FG-01")
    status = client.post(f"/api/handoffs/orders/{pm02['id']}/status", headers=analyst, json={
        "status": "in_progress", "assignee": "值守员·林澈", "note": "已到场检查提示牌"})
    assert status.status_code == 200, status.text
    assert status.json()["status"] == "in_progress"

    # 签发 V1。
    v1 = client.post("/api/handoffs/versions", headers=reviewer,
                     json={"batch_id": batch1["id"], "note": "e2e 首版"})
    assert v1.status_code == 201, v1.text
    v1_body = v1.json()
    assert v1_body["version_no"] == 1
    assert len(v1_body["snapshot"]["rows"]) == 3

    # V1 导出冻结：不含 PM-09，PM-02 区间为 08:40–08:45。
    export_v1 = client.get(
        f"/api/handoffs/versions/1/export?service_date={TEST_DATE}", headers=viewer)
    assert export_v1.status_code == 200
    csv_v1 = export_v1.content.decode("utf-8-sig")
    assert "PM-09" not in csv_v1 and "08:40,08:45" in csv_v1
    assert "处理中" in csv_v1  # 签发前 PM-02 已置处理中并进入快照

    # 第二版批次（补录 PM-09 等）。
    r2 = client.post("/api/handoffs/batches", headers=analyst, json={
        "service_date": TEST_DATE, "name": "e2e-batch-2", "records": _records_v2()})
    assert r2.status_code == 201, r2.text
    batch2 = r2.json()["batch"]

    # 对第二版重复对账两次：第一次有合并/撤销，第二次幂等。
    rec2a = client.post(f"/api/handoffs/batches/{batch2['id']}/reconcile", headers=analyst).json()
    assert "PM-10" in rec2a["plan"]["created"][0] or any("PM-10" in k for k in rec2a["plan"]["created"])
    assert any("PM-03" in k for k in rec2a["plan"]["revoked"])
    rec2b = client.post(f"/api/handoffs/batches/{batch2['id']}/reconcile", headers=analyst).json()
    assert not rec2b["plan"]["created"] and not rec2b["plan"]["revoked"] and not rec2b["plan"]["updated"]

    # 签发 V2（内部再对账一次，状态保留）。
    v2 = client.post("/api/handoffs/versions", headers=reviewer,
                     json={"batch_id": batch2["id"], "note": "e2e 补录并段新版"})
    assert v2.status_code == 201, v2.text
    snap2 = v2.json()["snapshot"]
    assert v2.json()["version_no"] == 2
    assert snap2["diff"]["added_count"] == 1
    assert snap2["diff"]["changed_count"] == 2
    assert snap2["diff"]["revoked_count"] == 1
    pm02_row = next(r for r in snap2["rows"] if r["row_key"] == f"FG-01::PM-02")
    assert pm02_row["change"] == "changed_time"
    assert pm02_row["start_time"] == "08:40" and pm02_row["end_time"] == "08:55"
    assert pm02_row["basis_window_ids"] == ["PM-02", "PM-09", "PM-03"]
    assert pm02_row["order_status"] == "in_progress"
    assert pm02_row["assignee"] == "值守员·林澈"

    # V2 导出（复数主路径）与单数别名路径都可用，且带三类标记。
    export_v2 = client.get(
        f"/api/handoffs/versions/2/export?service_date={TEST_DATE}", headers=viewer)
    assert export_v2.status_code == 200
    csv_v2 = export_v2.content.decode("utf-8-sig")
    for marker in ("新增", "改时", "撤销"):
        assert marker in csv_v2
    assert "PM-02、PM-09、PM-03" in csv_v2 and "处理中" in csv_v2 and "已撤销" in csv_v2

    alias_export = client.get(
        f"/api/handoff/versions/2/export?service_date={TEST_DATE}", headers=viewer)
    assert alias_export.status_code == 200
    assert alias_export.content == export_v2.content

    md = client.get(
        f"/api/handoffs/versions/2/export?service_date={TEST_DATE}&format=md",
        headers=viewer)
    assert md.status_code == 200 and "交接单" in md.text

    # V1 导出在 V2 签发后逐字节保持旧内容（不可变）。
    export_v1_after = client.get(
        f"/api/handoffs/versions/1/export?service_date={TEST_DATE}", headers=viewer)
    assert export_v1_after.content == export_v1.content

    # board 按入口汇总。
    board = client.get(f"/api/handoffs/board?service_date={TEST_DATE}", headers=viewer)
    assert board.status_code == 200
    assert board.json()["latest_version"]["version_no"] == 2

    # CSV 导入端点（中文表头）。
    csv_body = "记录编号,入口编号,入口名称,开始时刻,是否异常\nPM-20,FG-09,新扶栏,09:10,是\n"
    imp = client.post(
        "/api/handoffs/batches/import", headers={**analyst,
                                                 "Content-Type": "text/csv",
                                                 "X-Batch-Name": "csv-import-e2e",
                                                 "X-Service-Date": TEST_DATE},
        content=csv_body.encode("utf-8"))
    assert imp.status_code == 201, imp.text
    assert imp.json()["record_count"] == 1

    # 非法状态流转被契约拒绝。
    bad = client.post(f"/api/handoffs/orders/{pm02['id']}/status", headers=analyst,
                      json={"status": "revoked"})
    assert bad.status_code == 422
