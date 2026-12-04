# 巡检明细导出服务（FastAPI + PostgreSQL 16 主/流复制备）

值班员按**设备号 + 日期**导出巡检明细。导出接口**正常只走流复制备库**，不占用
主库；只有当查询被备库的 **WAL 回放冲突**取消时，才在**本次请求的总时限内**
重跑。一次成功只交付**同一个数据库快照**下的**完整 CSV**，并在响应头与 CSV
末尾两列标明**取数库**和**重试次数**；超时或任何其他查询错误都返回 JSON 错误，
**绝不交付半份文件**。

- API 框架：FastAPI + Uvicorn + psycopg 3
- 数据库：PostgreSQL **16** 主库 + 流式物理复制备库（Docker Compose 一键起）
- 自带可直接运行的正常导出 curl 与**真实回放冲突**端到端演示脚本
- 新增**只读 WAL 复制延迟诊断 API**：一次请求分清“WAL 没到备库磁盘”还是
  “到了没回放”，固定起始目标 LSN、每次诊断独立总时限、重连不重新计时；
  附暂停回放/断开复制的可试跑 curl 手册（[`docs/DIAGNOSE.md`](docs/DIAGNOSE.md)）
- 29 个离线单元/HTTP 测试（导出重试状态机 13 + 诊断状态机 16，假连接/假时钟）
  + 真实 PG 备库集成测试 3 个（导出 1 + 诊断 2）

---

## 1. 快速开始（Docker Compose）

```bash
# 要求：Docker Engine + Docker Compose v2
docker compose up -d --build

# 等待健康（首次会：主库 initdb -> 建复制账号 -> 导 schema/种子 -> 备库 pg_basebackup）
docker compose ps
docker compose logs -f pg-replica     # 出现 "base backup ... complete" 后 Ctrl-C
```

| 组件 | 说明 | 宿主机端口 |
| --- | --- | --- |
| `pg-primary` | PostgreSQL 16 主库（仅写入/复制，API 不连它取数） | `15432` |
| `pg-replica` | PostgreSQL 16 流复制备库（API 默认取数库） | `15433` |
| `app` | FastAPI 导出服务 | `8000` |

端口/密码/超时均可通过 `.env`（复制 `.env.example`）或环境变量覆盖；不配置也能
用默认值直接跑。

### 正常导出请求（可直接复制运行）

```bash
curl -i 'http://localhost:8000/api/v1/inspections/export?device_id=DEV-1001&date=2026-12-03' \
  -o DEV-1001_2026-12-03.csv
```

返回 `200` 与完整 CSV，响应头示例：

```
HTTP/1.1 200 OK
content-type: text/csv; charset=utf-8
content-disposition: attachment; filename="inspection_detail_DEV-1001_2026-12-03.csv"; filename*=UTF-8''...
x-export-source: replica
x-export-source-database: pg-replica
x-export-attempts: 1
x-export-retry-count: 0
x-export-snapshot: 12345:12345:1
x-export-row-count: 4
```

CSV 形如（业务列 + 自描述元数据列）：

```csv
device_id,inspect_date,item_code,item_name,result,value,inspector,remark,created_at,source_database,retry_count
DEV-1001,2026-12-03,TH-01,温度读数,pass,23.600,张值班,机房环境正常,2026-12-03 08:00:00+00,pg-replica,0
...
```

健康检查：

```bash
curl -s http://localhost:8000/healthz | python3 -m json.tool
# {"status":"ok","in_recovery":true,"source_role":"replica","source_label":"pg-replica", ...}
```

交互式 API 文档：<http://localhost:8000/docs>。

### 真实备库回放冲突演示

```bash
docker compose exec -T app python scripts/demo_conflict.py
```

脚本自动完成“正常导出 → 播种大结果集 → 对齐备库活动查询 → 主库
DELETE+VACUUM 制造 WAL 清理冲突 → 首次查询被回放取消（SQLSTATE 40001）→
总时限内重试成功 → 校验完整 CSV 与 `pg_stat_database.conflicts` 增量”，
成功时打印 `DEMO_RESULT=SUCCESS`。详细原理与手动复现步骤见
[`docs/DEMO.md`](docs/DEMO.md)。

### WAL 复制延迟诊断 API（新）

值班员发现“主库已提交、备库导出迟迟看不到”时，调用只读诊断接口：

```bash
# 健康时约几十毫秒返回 status=replayed，给出目标 LSN 与落盘/回放首次确认耗时
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=10&interval=0.25' \
  | python3 -m json.tool
```

接口在开始时把主库 `pg_current_wal_flush_lsn()`（已落盘位置）固定为**目标**
（后续写入不抬高），轮询现有备库的 `pg_last_wal_receive_lsn()`（落盘）与
`pg_last_wal_replay_lsn()`（回放），分别返回首次确认到达目标的耗时；回放确认
即返回；到期按末次取样给出四种结论：

| `status` | 判定 |
| --- | --- |
| `replayed` | 目标 WAL 已落盘且已回放（立即返回） |
| `received_not_replayed` | WAL 已到备库磁盘、但回放未追上（典型：回放被暂停/冲突/瓶颈） |
| `not_received` | WAL 尚未到备库磁盘（典型：walreceiver/复制链路断开） |
| `undetermined` | 末次取样失败，无法判定；已确认的阶段（如落盘时间）保留 |

两种故障下可直接试跑的请求（完整步骤、恢复命令、Docker/原生两套写法见
[`docs/DIAGNOSE.md`](docs/DIAGNOSE.md)）：

```bash
# 故障一：暂停备库回放 -> 诊断应返回 received_not_replayed（落盘秒级确认，回放不动）
docker compose exec -T -u postgres pg-replica \
  psql -U inspection -d inspection -c "SELECT pg_wal_replay_pause();"
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=4' | python3 -m json.tool
docker compose exec -T -u postgres pg-replica \
  psql -U inspection -d inspection -c "SELECT pg_wal_replay_resume();"

# 故障二：冻结备库 walreceiver 模拟复制断开 -> 诊断应返回 not_received
WPID=$(docker compose exec -T -u postgres pg-replica \
  psql -U inspection -tAc "SELECT pid FROM pg_stat_wal_receiver;")
docker compose exec -T -u postgres pg-replica bash -c "kill -STOP $WPID"
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=4' | python3 -m json.tool
docker compose exec -T -u postgres pg-replica bash -c "kill -CONT $WPID"
```

诊断全程只查只读状态函数、**不写库**，原导出接口与重试策略完全不变；并发诊断
各用各的目标与总时限，断线重连不重新计时。

---

## 2. 接口契约

### `GET /api/v1/inspections/export`

| 参数 | 位置 | 必填 | 说明 |
| --- | --- | --- | --- |
| `device_id` | query | 是 | 设备号，`1..64` 字符，如 `DEV-1001` |
| `date` | query | 是 | 巡检日期，严格 `YYYY-MM-DD` |

- 成功：`200`，`Content-Type: text/csv; charset=utf-8`，附件文件名
  `inspection_detail_<device_id>_<date>.csv`。
- CSV 列：`device_id, inspect_date, item_code, item_name, result, value,
  inspector, remark, created_at, source_database, retry_count`。
  前 9 列为巡检明细；后 2 列是需求要求的取数库/重试次数标记（每行一致）。
- 响应头元数据：

  | 头 | 含义 |
  | --- | --- |
  | `X-Export-Source` | 取数角色，固定 `replica` |
  | `X-Export-Source-Database` | 取数库标识（默认 `pg-replica`，可用 `EXPORT_SOURCE_LABEL` 改） |
  | `X-Export-Attempts` | 本次请求实际尝试次数（= 重试次数 + 1） |
  | `X-Export-Retry-Count` | 因回放冲突发生的重跑次数 |
  | `X-Export-Snapshot` | 成功事务的 `pg_current_snapshot()` 文本 |
  | `X-Export-Row-Count` | CSV 数据行数 |

- 失败：统一 JSON（**不是 CSV**），例如

  ```json
  {"error": {"code": "query_timeout", "message": "...", "attempts": 1, "retries": 0}}
  ```

  | HTTP | `code` | 触发条件 |
  | --- | --- | --- |
  | 400 | `invalid_request` | 缺参/日期格式错 |
  | 503 | `not_on_replica` | DSN 指向的库 `pg_is_in_recovery()=false`（保护主库） |
  | 504 | `query_timeout` | 单语句超时（SQLSTATE 57014） |
  | 504 | `deadline_exceeded` | 总时限耗尽且无法再尝试 |
  | 503 | `recovery_conflict_retries_exhausted` | 冲突重试达到上限仍被取消 |
  | 500 | `database_error` | 连接错误、SQL 错误等其他一切查询错误 |

### `GET /api/v1/diagnostics/replication`（WAL 复制延迟诊断，只读）

| 参数 | 位置 | 必填 | 说明 |
| --- | --- | --- | --- |
| `timeout` | query | 否 | 本次诊断总时限秒，默认 `DIAG_TIMEOUT_SECONDS=10`，上限 `DIAG_MAX_TIMEOUT_SECONDS=60` |
| `interval` | query | 否 | 备库取样间隔秒，默认 `DIAG_POLL_INTERVAL_SECONDS=0.25`，范围 `0.02..10` |

- 每次诊断开始时取主库 `pg_current_wal_flush_lsn()` 为**固定目标**（只取一次，
  后续写入不抬高）；轮询备库 `pg_last_wal_receive_lsn()` /
  `pg_last_wal_replay_lsn()`，记录落盘、回放各自**首次确认到达目标**的耗时
  `stages.received_to_disk.confirmed_at_seconds` /
  `stages.replayed.confirmed_at_seconds`（相对诊断开始）。
- 回放确认即返回 `status=replayed`；到期未确认按末次取样分类
  `received_not_replayed` / `not_received`；末次取样失败返回
  `undetermined` 并保留已确认阶段。完整字段与故障演练见
  [`docs/DIAGNOSE.md`](docs/DIAGNOSE.md)。
- 诊断完成的四种结论均为 **HTTP 200**（响应头 `X-Diagnosis-Status` 同 status）；
  仅无法取得主库目标（`diagnostic_target_unavailable`，503）、观察对象不是备库
  （`observed_not_standby`，503）或参数非法（400 `invalid_request`）才返回错误。
- 不写库、不开写事务；与导出共用备库 DSN（`EXPORT_DB_DSN`），主库仅经
  `DIAG_PRIMARY_DSN` 读一条 flush LSN。并发请求各自独立目标/ deadline，
  重连不重置计时。

---

## 3. 重试与一致性策略（实现要点）

核心代码：[`app/export.py`](app/export.py)。

1. **只连备库、不做故障转移**：DSN 默认指向 `pg-replica`；每次尝试前/事务中
   校验 `pg_is_in_recovery()`，连到主库直接 `503 not_on_replica`。备库不可达
   或查询报错直接失败，不会偷偷改连主库。
2. **唯一重试条件**：异常文本包含 `conflict with recovery`（PostgreSQL 回放冲突
   的权威报错，SQLSTATE `40001`）。仅 `40001` 但不是回放冲突（如普通序列化
   失败）也**不**重试，严格贴合需求。超时（`57014`）、连接类、语法/权限等
   错误一律立即报错。
3. **总时限预算**：`EXPORT_TOTAL_TIMEOUT_SECONDS`（默认 30s）覆盖整次请求；
   每次尝试的 `statement_timeout` 取 `min(剩余总时限, EXPORT_ATTEMPT_TIMEOUT_SECONDS)`
   （默认 15s）；重试退避 `0.2s × 已重试次数`（封顶 1s）且不越过 deadline；
   到点不再发起新尝试。最大重试 `EXPORT_MAX_RETRIES`（默认 2，即最多 3 次尝试）。
4. **同一快照的完整 CSV**：每次尝试在 `BEGIN ISOLATION LEVEL REPEATABLE READ
   READ ONLY` 事务内先取 `pg_current_snapshot()`，再用参数化查询
   （`device_id = %s AND inspect_date = %s`）分批 `fetchmany` 写入内存
   `csv.Writer`；成功才 `COMMIT` 并把完整字节作为响应返回。中途任何异常都
   丢弃缓冲、回滚事务并走错误分支——客户端永远拿不到半份 CSV。
5. **可观测**：每次尝试记录 attempt/kind/sqlstate/错误；冲突时记录 retry 序号、
   退避；成功记录行数、快照、字节数。容器内 `docker compose logs app` 可见。

### 相关环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `EXPORT_DB_DSN` | `postgresql://inspection:***@pg-replica:5432/inspection` | 备库连接串 |
| `EXPORT_SOURCE_LABEL` | `pg-replica` | 写入 CSV/响应头的取数库标识 |
| `EXPORT_REQUIRE_REPLICA` | `1` | 连到主库时拒绝导出 |
| `EXPORT_TOTAL_TIMEOUT_SECONDS` | `30` | 请求总时限（所有重试共享） |
| `EXPORT_ATTEMPT_TIMEOUT_SECONDS` | `15` | 单次语句超时上限 |
| `EXPORT_MAX_RETRIES` | `2` | 最多重跑次数 |
| `EXPORT_RETRY_BACKOFF_BASE_SECONDS` | `0.2` | 退避基数 |
| `DIAG_PRIMARY_DSN` | `postgresql://inspection:***@pg-primary:5432/inspection` | 诊断取起始目标 LSN 的主库连接串（只读一条状态查询） |
| `DIAG_PRIMARY_LABEL` | `pg-primary` | 响应中回显的主库标识 |
| `DIAG_TIMEOUT_SECONDS` | `10` | 单次诊断默认总时限（每请求独立 deadline） |
| `DIAG_MAX_TIMEOUT_SECONDS` | `60` | `?timeout=` 允许的上限 |
| `DIAG_POLL_INTERVAL_SECONDS` | `0.25` | 备库取样间隔 |
| `DIAG_CONNECT_TIMEOUT_SECONDS` | `3` | 诊断取样连接超时（秒） |
| `DIAG_SAMPLE_STATEMENT_TIMEOUT_MS` | `2000` | 单次取样语句超时上限（实际取剩余预算） |

---

## 4. 项目结构

```
.
├── docker-compose.yml              # PG16 主 + 流复制备 + FastAPI（含健康检查/卷/网络）
├── Dockerfile                      # FastAPI 镜像
├── requirements.txt
├── .env.example
├── app/
│   ├── main.py                     # FastAPI 路由、异常处理、响应头、/healthz、诊断路由
│   ├── config.py                   # 环境变量配置（导出 + 诊断）
│   ├── export.py                   # 快照事务 + 错误分类 + 总时限重试状态机 + CSV
│   ├── diagnose.py                 # WAL 两阶段诊断：固定目标 LSN/独立 deadline/分类
│   └── errors.py                   # 导出业务异常
├── sql/
│   ├── 00_init_replication.sql     # replicator 复制账号
│   ├── 01_schema.sql               # inspection_records 表 + 索引 + 唯一约束
│   └── 02_seed.sql                 # 正常演示种子数据（幂等，20 行）
├── docker/postgres/
│   ├── pg_hba.conf                 # 演示用认证规则（生产需收紧）
│   └── replica-entrypoint.sh       # 备库 pg_basebackup + 复制槽 + standby 配置
├── scripts/
│   ├── demo_conflict.py            # 真实回放冲突端到端编排/断言
│   ├── demo_normal.sh              # 正常导出 curl 便捷脚本
│   └── local_stack.sh               # 无 Docker 时原生 PG16 主备自测栈
├── tests/
│   ├── test_export_logic.py        # 13 个离线单元/HTTP 测试（假连接）
│   ├── test_diagnose_logic.py      # 16 个诊断离线测试（假主备/假时钟/HTTP 契约）
│   ├── test_diagnose_real_stack.py # 诊断真实主备集成测试（需 IE_REPLICA_DSN/IE_PRIMARY_DSN）
│   └── test_real_stack.py          # 真实备库导出集成测试（需 IE_REPLICA_DSN）
└── docs/
    ├── DEMO.md                     # 冲突演示原理与手动复现步骤
    ├── DIAGNOSE.md                 # 诊断 API 手册 + 暂停回放/断开复制 curl 演练
    └── SELFTEST_REPORT.md          # 交付前实测报告（含诊断增补验证）
```

---

## 5. 测试与自测

```bash
# 离线单元测试（不需要数据库）：导出 13 个 + 诊断 16 个，共 29 个
PYTHONPATH=. python3 -m pytest tests/test_export_logic.py tests/test_diagnose_logic.py -v

# 真实备库集成测试（先按第 1 节或 compose 起好备库）
IE_REPLICA_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \
IE_SOURCE_LABEL='local-replica-15433' \
PYTHONPATH=. python3 -m pytest tests/test_real_stack.py -v

# 诊断 API 真实主备集成测试（需同时给出主库 DSN；覆盖健康追平 + 暂停回放分类/并发）
IE_REPLICA_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \
IE_PRIMARY_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15432/inspection' \
IE_SOURCE_LABEL='local-replica-15433' \
PYTHONPATH=. python3 -m pytest tests/test_diagnose_real_stack.py -v
```

本次交付前的**实测结果**（环境无 Docker，使用 PGDG PostgreSQL 16.16 原生二进制
搭建同构主备完成真实验证：导出链路 14 个测试通过、真实回放冲突两轮复现成功；
诊断 API 29 个离线测试 + 2 个真实主备测试通过，全量 `pytest tests/` 共
**32 passed**，并用 25 项真机编排断言与原样 curl 验证了健康/暂停回放/断开
复制/末次取样失败四条路径）见
[`docs/SELFTEST_REPORT.md`](docs/SELFTEST_REPORT.md)，含完整命令、日志证据与
需求逐条对照；故障演练步骤见 [`docs/DIAGNOSE.md`](docs/DIAGNOSE.md)。

---

## 6. 无 Docker 环境的本机验证（本仓库自测所用路径）

```bash
bash scripts/local_stack.sh init     # 原生 PG16：主 15432 / 备 15433，流复制槽 ie_replica_slot
bash scripts/local_stack.sh status

EXPORT_DB_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \
EXPORT_SOURCE_LABEL='local-replica-15433' \
PYTHONPATH=. uvicorn app.main:app --host 127.0.0.1 --port 8000
```

然后在另一终端运行 `scripts/demo_conflict.py`（参数见 `docs/DEMO.md`）。

---

## 7. 已实现功能清单

- [x] FastAPI 导出接口 `GET /api/v1/inspections/export?device_id=&date=`，参数校验、统一 JSON 错误
- [x] Docker Compose：PostgreSQL 16 主库 + 流复制备库（`pg_basebackup` + 复制槽 + `standby.signal`）+ API，健康检查与依赖顺序
- [x] 正常路径只连备库；`pg_is_in_recovery()` 保护，误连主库即拒绝，无主库故障转移
- [x] 仅对“WAL 回放冲突取消”（文本标记 + SQLSTATE 40001）重试；超时/其他错误立即报错
- [x] 单请求总时限预算、单尝试语句超时、退避、最大重试次数，全部可配置
- [x] 单次成功 = 单个 REPEATABLE READ 只读快照下的完整 CSV；内存完整生成后才响应，失败无半份文件
- [x] CSV 末两列 + 响应头双重标明取数库与重试次数/尝试次数/快照/行数
- [x] `/healthz` 报告备库可达性与 `in_recovery`
- [x] **WAL 复制延迟诊断 API** `GET /api/v1/diagnostics/replication`：主库起始已落盘 LSN 固定为目标；备库落盘/回放首次确认耗时；`replayed` 即返回；到期按末次取样分类 `received_not_replayed`/`not_received`/`undetermined`（保留已确认阶段）；每请求独立目标与总时限、重连不重置；全程只读
- [x] 诊断故障演练手册 [`docs/DIAGNOSE.md`](docs/DIAGNOSE.md)：暂停回放、断开 walreceiver、备库不可达三种注入的 Docker Compose 与原生栈可试跑 curl/psql 命令及恢复步骤
- [x] 可直接运行的正常 curl 请求与一键真实冲突演示脚本（含数据库级冲突计数证据与断言）
- [x] 29 个离线单元测试（含 16 个诊断状态机/HTTP 测试）+ 导出与诊断真实备库集成测试（全量 32 passed）
- [x] 无 Docker 的原生主备自测脚本与完整演示/诊断文档

## 8. 未完成项 / 已知限制

- 本沙箱**没有 Docker 守护进程且无 root**，因此 `docker compose up` 未能在本机
  实际执行；Compose/Dockerfile 已通过 YAML/语法校验（本轮新增的 `DIAG_*`
  环境变量已并入 app 服务），运行时行为用**同版本 PostgreSQL 16.16 原生主备 +
  同一套应用代码**做了等价真实验证：导出链路与冲突重试见自测报告第 1–7 节，
  诊断 API 的四条结论路径（含暂停回放、SIGSTOP 断 walreceiver、停备库致末次
  取样失败、并发诊断）见第 8 节。在有 Docker 的环境中按第 1 节执行即可；
  如基础镜像拉取受限，需配置镜像加速。
- 诊断接口判断的是 **WAL LSN 阶段**（落盘/回放是否到达起始目标），不直接查询
  业务行可见性；“目标已回放”意味着目标 LSN 覆盖的所有已提交事务（含诊断前
  提交的巡检明细）均已回放，业务侧是否可见还取决于导出事务快照时机——可用
  诊断后的导出 curl 做最终确认（手册第 3 节给出了对照命令）。
- 演示用 `pg_hba.conf` 对全网段开放 scram 且密码硬编码在 `.env.example`/SQL 中，
  **仅限本机/演示**；生产需收紧网段、使用密钥/secret 管理、TLS 与审计。
- CSV 全量在内存缓冲（为保证“不交付半份文件”），超大结果集（百万行以上）需评估
  内存；当前演示默认 30 万行无压力。后续可改为“先落临时文件/对象存储，成功后
  再发”的假流式方案。
- 未加鉴权/限流/审计日志（需求未要求）；上线前应加值班员身份认证与导出审计。
- 冲突演示的命中窗口依赖结果集大小与机器性能，脚本内置多轮重试与 `--rows` 调参；
  在极端快的机器上可增大行数。
