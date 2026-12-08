# 纸舟童剧场·晨场验票节拍异常分流

纸舟童剧场三班入口值守队按 5 分钟汇总验票端日志，只记录读码时延、重扫和回执时延。原先人工看平均耗时会漏掉局部异常，换入口误触发并常把操作引导问题派给网络维护。本服务交付分入口类别的指引复核、链路复查及联合复演工单。

## 业务流程

1. 08:30 汇总 5 分钟窗口记录，导出 paperboat-matinee-windows.csv。
2. 08:40 确认固定扶栏和移动引导两套布置类型与历史场次。
3. 08:50 用排演历史拟合 LOF，分场次校准当前候核窗口参考值。
4. 09:05 查看 PM-02 的读码与重扫证据，准备回看入口提示牌。
5. 09:08 对 PM-03 复查链路回执并为 PM-05 保留补参考任务。
6. 09:15 按当班工单签发结果，低样本窗口安排补采。

以设备布置类别分层，基于独立演出场次切分拟合与校准样本。中位数和分位距缩放后用 LOF novelty 模式评估新窗口，校准评分尾部分位设门线，再用偏离程度区分读码环节和回执环节。输入为非个人的区间汇总，结果只给值守人员复核。

## 启动

```sh
cp .env.example .env
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:19548/healthz
```

示例配置启用模拟数据，适用于 localhost。API 文档位于
`http://127.0.0.1:19548/docs`。Python 必须为 **3.11.2**。
五个服务使用同一套 Compose，FastAPI 和计算 worker 共用 Python 镜像，
NGINX 提供本机 HTTP 入口，PostgreSQL 保存数据版本、计算和签审，Redis 提供 worker 唤醒与登录限流。

| 角色 | 演示账号 | 操作 |
|---|---|---|
| analyst | analyst@demo.local | 上传 CSV，提交异步计算 |
| reviewer | reviewer@demo.local | 查看审计，复核签发或退回 |
| viewer | viewer@demo.local | 查看数据、结果及签发清单 |

密码均为 `Yangfan-demo-2026`。通过 `POST /api/auth/login` 取得 JWT，
其余业务请求设置 `Authorization: Bearer <token>`。
`docker compose exec -T backend python -m scripts.seed_demo` 可重复初始化演示账号和快照。
独立部署时更新 `JWT_SECRET`、`DB_PASSWORD`，并将 `SEED_DEMO` 设为 `false`。

## 接口

| 流程 | 请求 |
|---|---|
| 读取字段与业务说明 | `GET /api/profile` |
| 读取样本版本和记录 | `GET /api/datasets`、`GET /api/datasets/{dataset_id}/rows` |
| 导入版本 | `POST /api/datasets`，请求体 UTF-8 CSV，头 `Content-Type: text/csv` 与 `X-Dataset-Name` |
| 提交计算 | `POST /api/runs`，JSON 为 `{"dataset_id":"…","options":{}}` |
| 轮询实算和查阅交接清单 | `GET /api/runs/{run_id}`、`GET /api/plans/{run_id}` |
| 记录复核 | `POST /api/plans/{run_id}/review`，JSON 为 `{"decision":"approved","note":"已核对明细"}`，退回用 `returned` |
| 导出已签发的工作清单 | `GET /api/plans/{run_id}/export` |
| 晨场窗口版本导入与并段预览 | `POST /api/handoffs/batches`（JSON）、`POST /api/handoffs/batches/import`（text/csv）、`GET /api/handoffs/batches/{id}/segments` |
| 处置单对账与状态 | `POST /api/handoffs/batches/{id}/reconcile`、`GET /api/handoffs/orders`、`POST /api/handoffs/orders/{id}/status` |
| 交接单版本签发与导出 | `POST /api/handoffs/versions`、`GET /api/handoffs/versions`、`GET /api/handoffs/versions/{no}`、`GET /api/handoffs/versions/{no}/export?format=csv\|md\|json` |

`/api/handoff/...` 是 `/api/handoffs/...` 的单数别名，行为完全一致。交接单读接口对所有登录角色开放；导入与对账需 analyst，状态流转与签发需 analyst 或 reviewer。

数据导入按内容哈希去重。CSV 须包含下列字段和唯一的 `case_id`。
`cohort` 接受 `history`（参考或训练）和 `candidate`（待计算）。

| 字段 | 类型 |
|---|---|
| `setup` | category |
| `performance` | category |
| `scan_count` | number |
| `camera_p90_ms` | number |
| `ack_p90_ms` | number |
| `retry_count` | number |

## 模型参数

- `tail_fraction` 独立校准尾部分位 0.03 至 0.25，默认 0.08
- `min_scans` 每候核窗口最少 8 至 40 笔，默认 12

计算状态为 `queued`、`running`、`succeeded`、`failed`。
计算失败通过 run 的 `error` 返回，修正输入后可提交新 run。
种子由 `backend/src/business/demo.py` 生成，模型拟合与业务分流位于 `backend/src/business/`。
底层 API、存储和签审在 `backend/src/`，镜像启动与演示数据初始化位于 `backend/`。
本地开发可在 `backend/` 下安装 `requirements.txt`，设置 Compose 中的四个连接及认证变量并运行
`uvicorn src.main:app` 和 `python -m src.worker`。

## 晨场故障时段交接（补录并段 · 处置单 · 交接单版本）

除 LOF 异常分流外，服务内置一套独立的晨场窗口交接子系统
（领域逻辑在 `backend/src/business/handoff.py`，持久化与 API 在
`backend/src/handoffs.py`、`backend/src/handoff_api.py`），覆盖题目口径：

- 五分钟窗口记录按开始时刻到齐，九点后可补录迟到记录；输入字段兼容
  `record_id/case_id`、`entrance/gate`、`start_at/start_time`（`HH:MM` 或 ISO）、
  `anomaly`（`true/1/异常/是`）等别名，CSV 也接受中文表头
  （记录编号、入口编号、入口名称、开始时刻、是否异常、说明）。
- **相邻并段**：同一入口的异常窗口按五分钟槽位归并，开始时刻首尾相接才算相邻；
  中间空出一个槽位时保持两段。固定扶栏入口 FG-01 上 PM-02@08:40、PM-03@08:50
  原各一段、中间隔 08:45 一个五分钟窗口；九点后补进 PM-09@08:45（正落两段之间），
  三段按相邻规则并为 `08:40–08:55` 一段，依据窗口按时间为 `PM-02、PM-09、PM-03`。
- **处置单唯一与状态保留**：`order_key = 日期::入口::最早窗口锚点` 唯一，
  同一入口同一段只有一张有效处置单。合并时延续最早锚点原单
  （PM-02 原单已有人到场，状态保持 `处理中` 与到场信息），被并掉的 PM-03 原单
  置 `已撤销`。对账为幂等 upsert：重跑同一窗口版本不新增、不改状态、不重复建单。
- **交接单版本**：每次签发写入只追加的 `handoff_versions` 不可变快照；
  新版与上一签发版按 `segment_key`（入口::锚点）+ 时间重叠比对，
  逐行标注 `新增 / 改时 / 撤销`，导出 CSV（含 `变更标记` 列与撤销行）、
  Markdown 交接单和 JSON 快照。已签发 V1 不随补录改写，重新导出逐字节一致。
- 窗口批次按内容哈希去重（同版重传返回既有批次）；版本号按场次日期递增且唯一。

一键复现题面场景并生成交接单产物（纯标准库，无需起服务；默认输出到
`/workspace/output/`）：

```sh
python backend/scripts/morning_handoff.py
# 产物：morning-windows-batch-1/2.csv、paperboat-handoff-2026-12-08-V1/V2.csv|.md|.json、
#       idempotency-check.json（含并段、状态保留、幂等与 V1 不可变断言证据）
```

加 `--db` 且设置 `DATABASE_URL/REDIS_URL/JWT_SECRET/JWT_ISSUER` 时，
同一脚本还会经持久化层写入批次、处置单并签发 V1/V2。容器内可执行
`docker compose exec -T backend python scripts/morning_handoff.py --out-dir /tmp/handoff`。

测试：`cd backend && python -m pytest`（11 个纯领域用例默认运行）；
API+PostgreSQL 端到端用例默认跳过，设置 `HANDOFF_E2E=1` 及连接变量后运行
`python -m pytest tests/test_handoff_api.py`。

停止栈用 `docker compose down`。项目采用 [MIT](LICENSE)。
