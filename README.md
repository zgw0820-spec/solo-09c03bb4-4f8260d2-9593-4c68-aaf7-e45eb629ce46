# 巡检明细导出服务（FastAPI + PostgreSQL 16 主/流复制备）

值班员按**设备号 + 日期**导出巡检明细。导出接口**正常只走流复制备库**，不占用
主库；只有当查询被备库的 **WAL 回放冲突**取消时，才在**本次请求的总时限内**
重跑。一次成功只交付**同一个数据库快照**下的**完整 CSV**，并在响应头与 CSV
末尾两列标明**取数库**和**重试次数**；超时或任何其他查询错误都返回 JSON 错误，
**绝不交付半份文件**。

- API 框架：FastAPI + Uvicorn + psycopg 3
- 数据库：PostgreSQL **16** 主库 + 流式物理复制备库（Docker Compose 一键起）
- 自带可直接运行的正常导出 curl 与**真实回放冲突**端到端演示脚本
- 13 个离线单元测试（重试状态机/错误分类/HTTP 层）+ 真实 PG 备库集成测试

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

---

## 4. 项目结构

```
.
├── docker-compose.yml              # PG16 主 + 流复制备 + FastAPI（含健康检查/卷/网络）
├── Dockerfile                      # FastAPI 镜像
├── requirements.txt
├── .env.example
├── app/
│   ├── main.py                     # FastAPI 路由、异常处理、响应头、/healthz
│   ├── config.py                   # 环境变量配置
│   └── export.py                   # 快照事务 + 错误分类 + 总时限重试状态机 + CSV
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
│   └── local_stack.sh              # 无 Docker 时原生 PG16 主备自测栈
├── tests/
│   ├── test_export_logic.py        # 13 个离线单元/HTTP 测试（假连接）
│   └── test_real_stack.py          # 真实备库集成测试（需 IE_REPLICA_DSN）
└── docs/DEMO.md                    # 演示原理与手动复现步骤
```

---

## 5. 测试与自测

```bash
# 离线单元测试（不需要数据库）
PYTHONPATH=. python3 -m pytest tests/test_export_logic.py -v

# 真实备库集成测试（先按第 6 节或 compose 起好备库）
IE_REPLICA_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \
IE_SOURCE_LABEL='local-replica-15433' \
PYTHONPATH=. python3 -m pytest tests/test_real_stack.py -v
```

本次交付前的**实测结果**（环境无 Docker，使用 PGDG PostgreSQL 16.16 原生二进制
搭建同构主备完成真实验证：14 个测试全部通过、真实回放冲突两轮复现成功）见
[`docs/SELFTEST_REPORT.md`](docs/SELFTEST_REPORT.md)，含完整命令、日志证据与
需求逐条对照。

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
- [x] 可直接运行的正常 curl 请求与一键真实冲突演示脚本（含数据库级冲突计数证据与断言）
- [x] 13 个单元测试 + 真实备库集成测试
- [x] 无 Docker 的原生主备自测脚本与完整演示文档

## 8. 未完成项 / 已知限制

- 本沙箱**没有 Docker 守护进程且无 root**，因此 `docker compose up` 未能在本机
  实际执行；Compose/Dockerfile 已通过 YAML/语法校验，运行时行为用**同版本
  PostgreSQL 16.16 原生主备 + 同一套应用代码**做了等价真实验证（详见自测报告）。
  在有 Docker 的环境中按第 1 节执行即可；如基础镜像拉取受限，需配置镜像加速。
- 演示用 `pg_hba.conf` 对全网段开放 scram 且密码硬编码在 `.env.example`/SQL 中，
  **仅限本机/演示**；生产需收紧网段、使用密钥/secret 管理、TLS 与审计。
- CSV 全量在内存缓冲（为保证“不交付半份文件”），超大结果集（百万行以上）需评估
  内存；当前演示默认 30 万行无压力。后续可改为“先落临时文件/对象存储，成功后
  再发”的假流式方案。
- 未加鉴权/限流/审计日志（需求未要求）；上线前应加值班员身份认证与导出审计。
- 冲突演示的命中窗口依赖结果集大小与机器性能，脚本内置多轮重试与 `--rows` 调参；
  在极端快的机器上可增大行数。
