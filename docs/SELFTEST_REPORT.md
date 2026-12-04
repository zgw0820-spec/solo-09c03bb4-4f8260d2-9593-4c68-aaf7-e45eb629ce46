# 交付前自测报告

日期：2026-12-04
仓库：`/workspace`（分支 `main`，基线提交 `ef8efee`，本次改动均为新增未提交文件）

## 1. 自测环境与方法

本沙箱**没有 Docker 二进制/守护进程，当前用户无 root/sudo**，且 Docker Hub
registry 不可达（`registry-1.docker.io` 超时）；但 PyPI 与 PGDG apt 源可达。
因此采取两层验证：

1. **交付物静态校验**：`docker-compose.yml` 用 PyYAML 解析并核对服务/端口/环境
   合并；所有 Python 文件 `py_compile`；所有 shell 脚本 `bash -n`；pytest 单测。
2. **运行时等价真实验证**：从 PGDG 下载 `postgresql-16_16.16-1.pgdg12+1`、
   `postgresql-client-16`、`libpq5` 的 deb，用 `dpkg-deb -x` 解压到
   `/tmp/ie-pg16`（免 root），用其中的 **PostgreSQL 16.16** 二进制按与
   `docker-compose.yml` 完全同构的拓扑搭建原生主备：
   - 主库 `127.0.0.1:15432`（`wal_level=replica`、`max_wal_senders=10`、
     `max_replication_slots=10`、scram 认证）；
   - 备库 `127.0.0.1:15433`，由 `pg_basebackup -R -C -S ie_replica_slot`
     建立流复制，`hot_standby=on`、`max_standby_streaming_delay=0`、
     `hot_standby_feedback=off`（与 compose 默认参数一致）；
   - 复制槽 `ie_replica_slot` 状态 `active=t`，备库
     `pg_is_in_recovery()=t`，`receive_lsn = replay_lsn`（已同步）；
   - 导入 `sql/01_schema.sql`、`sql/02_seed.sql`（20 行种子）。
   - FastAPI 用系统 Python 3.11 + `pip --target` 安装 fastapi 0.165.1 /
     uvicorn / psycopg 3.3.9（binary）/ httpx 0.29 / pytest 9，以
     `EXPORT_DB_DSN` 指向**备库 15433** 启动 `app.main:app`。

> 结论边界：`docker compose up` 本身未能在本沙箱执行（无 Docker）。Compose/
> Dockerfile 的正确性通过 YAML/语法校验与“同版本 PG16 + 同参数主备 + 同一份
> 应用代码”的真实端到端运行来佐证；在具备 Docker 与镜像仓库访问的环境中按
> README 第 1 节即可直接运行。

## 2. 自动化测试结果

| 命令 | 结果 |
| --- | --- |
| `python3 -m pytest tests/test_export_logic.py -q` | **13 passed**（错误分类、首次成功 CSV、冲突重试、非冲突不重试、超时不重试、重试耗尽、总时限、误连主库拒绝、HTTP 成功头、HTTP 500 JSON、400 校验、/docs） |
| `IE_REPLICA_DSN=…15433… python3 -m pytest tests/test_real_stack.py -v` | **1 passed**（真实备库上 DEV-1001/2026-12-03 返回 4 行、retries=0、快照非空） |
| `pytest tests/ -q`（带真实备库环境变量） | **14 passed** |
| `py_compile app/*.py scripts/demo_conflict.py tests/*.py` | OK |
| `bash -n scripts/*.sh docker/postgres/replica-entrypoint.sh` | OK |
| `yaml.safe_load(docker-compose.yml)` | OK，三个服务与锚点环境合并正确 |

## 3. 正常导出实测（真实备库）

`GET /api/v1/inspections/export?device_id=DEV-1001&date=2026-12-03`：

```
HTTP/1.1 200 OK | 644 bytes | 0.0166s
content-type: text/csv; charset=utf-8
content-disposition: attachment; filename="inspection_detail_DEV-1001_2026-12-03.csv"
x-export-source: replica
x-export-source-database: local-replica-15433
x-export-attempts: 1
x-export-retry-count: 0
x-export-snapshot: 748:748:
x-export-row-count: 4
```

CSV 内容（UTF-8 中文正常，末两列元数据）：

```csv
device_id,inspect_date,item_code,item_name,result,value,inspector,remark,created_at,source_database,retry_count
DEV-1001,2026-12-03,TH-01,温度读数,pass,23.600,张值班,机房环境正常,2026-12-03 23:52:21.042465+00,local-replica-15433,0
DEV-1001,2026-12-03,TH-02,湿度读数,warning,68.400,张值班,湿度接近上限，建议关注,...,local-replica-15433,0
DEV-1001,2026-12-03,TH-03,传感器校准,pass,0.200,李工,年度校准有效期内,...,local-replica-15433,0
DEV-1001,2026-12-03,TH-04,电池电压,pass,3.710,张值班,,...,local-replica-15433,0
```

- `/healthz` → `{"status":"ok","database_reachable":true,"in_recovery":true,
  "source_role":"replica","server_version":"PostgreSQL 16.16 ..."}`。
- `scripts/demo_normal.sh DEV-1002 2026-12-03` → 200，5 行明细
  （PD-01..PD-05，含 `fail` 柜内温度记录），`x-export-row-count: 5`。
- 非法日期 `date=2026-13-99` → **HTTP 400** 统一 JSON `error.code=invalid_request`。
- 不存在设备 `NO-SUCH-DEVICE` → **HTTP 200**，仅表头的完整 CSV
  （`x-export-row-count: 0`、`retries: 0`）。

## 4. 真实备库 WAL 回放冲突 → 重试成功（核心验收）

运行：

```bash
PYTHONPATH=/tmp/ie-pylibs python3 scripts/demo_conflict.py \
  --api-base-url http://127.0.0.1:8000 \
  --primary-dsn  'postgresql://inspection:inspection_pw@127.0.0.1:15432/inspection' \
  --replica-dsn 'postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \
  --rows 300000 --bait-rows 20000 --rounds 5
```

脚本在专用设备 `DEV-CONFLICT-DEMO/2026-12-03` 播种 **300,000 行**；第 1 轮即命中，
连续两次运行（修复脚本两处 psycopg3/参数名问题后）均 `DEMO_RESULT=SUCCESS`、
退出码 0。第一次成功运行的关键输出：

```
[23:59:57]   t+ 0.033s 观测到备库导出查询 pid=920 state=active sql='\nSELECT device_id,...'
[23:59:57]   t+ 0.327s 主库 DELETE+VACUUM conflict_bait_demo 完成（触发耗时 0.294s）
[00:00:00]   请求总耗时 3.26s -> HTTP 200；备库 conflicts 计数 0 -> 1（增量 +1）
[00:00:02]   响应元数据：source=replica source_db=local-replica-15433 attempts=2 retries=1
             snapshot=757:757: rows=300000
...
[00:00:02] 演示成功 ✔ ... 尝试次数=2 重试次数=1 CSV 行数=300000 冲突计数增量=1 耗时=3.26s
[00:00:02] DEMO_RESULT=SUCCESS
```

第二次（最终代码重启后）复跑：`conflicts 1 -> 2（+1）`、
`attempts=2 retries=1 snapshot=763:763: rows=300000`、`DEMO_RESULT=SUCCESS`。

**三方证据链互相吻合：**

1. 应用日志（`/tmp/ie-data/app-conflict-evidence.log`）：

   ```
   WARNING ie.export: export attempt 1 failed: kind=recovery_conflict sqlstate=40001
       error=canceling statement due to conflict with recovery
   INFO    ie.export: recovery conflict detected on replica; retrying within total deadline:
       retry=1/2 next_attempt=2 backoff=0.200s
   INFO    ie.export: export attempt succeeded: device=DEV-CONFLICT-DEMO date=2026-12-03
       rows=300000 retries=1 snapshot=757:757: bytes=57347837
   ```

2. 备库 PostgreSQL 自身日志（`/tmp/ie-data/replica-conflict-evidence.log`），
   出错后端 PID **920** 与演示脚本在 `pg_stat_activity` 观测到的 pid=920 一致：

   ```
   2026-12-03 23:59:57.392 UTC [920] ERROR:  canceling statement due to conflict with recovery
   2026-12-03 23:59:57.392 UTC [920] DETAIL:  User query might have needed to see row versions that must be removed.
   ```

3. 数据库统计 `pg_stat_database.conflicts` 每次演示精确 +1（0→1、1→2）。

交付的 CSV 为 57,347,837 字节、300,000 数据行，每行末两列均为
`local-replica-15433,1`（成功的第二次尝试快照 `757:757:`），证明重试后交付的是
完整文件且标记了取数库与重试次数；第一次被取消的尝试没有产生任何响应体。

## 5. 错误分支实测（不交付半份文件）

| 场景 | 做法 | 实测响应 |
| --- | --- | --- |
| 备库密码错误/连不上 | 临时实例 8001，`EXPORT_DB_DSN` 密码错误 | `HTTP 500` `{"error":{"code":"database_error",...,"attempts":0,"retries":0}}`，无 CSV |
| 语句超时 | 临时实例 8002，`EXPORT_ATTEMPT_TIMEOUT_SECONDS=0.2`，导出 30 万行设备 | `HTTP 504` `{"error":{"code":"query_timeout",...,"attempts":1,"retries":0}}`，0.236s 返回；应用日志 `kind=timeout sqlstate=57014`，**未重试** |
| 参数非法 | `date=2026-13-99` / 缺 `device_id` | `HTTP 400` `error.code=invalid_request` |
| 误连主库保护 | 单元测试 `FakeConn(in_recovery=False)` | `ExportError code=not_on_replica, HTTP 503`，不发起业务查询 |
| 冲突重试耗尽 | 单元测试 `max_retries=1` 且持续冲突 | `HTTP 503 recovery_conflict_retries_exhausted`，attempts=2/retries=1 |
| 总时限耗尽 | 单元测试注入跳变时钟 | `HTTP 504 deadline_exceeded`，冲突后不再重试 |

## 6. 需求对照

| 需求 | 实现 | 实测 |
| --- | --- | --- |
| FastAPI 导出接口，按设备号+日期 | `app/main.py` 路由 + 参数校验 | ✔ curl/脚本/测试 |
| PG16 主库 + 流复制备库进 Compose | `docker-compose.yml`（`postgres:16-bookworm` ×2、basebackup、复制槽、健康检查） | 配置校验通过；同构原生 PG16.16 主备实测复制正常 |
| 正常从备库取数、不占主库 | DSN 默认 `pg-replica`；`pg_is_in_recovery()` 强校验，无主库转移 | ✔ healthz `in_recovery=true`；误连主库被拒（单测） |
| 仅 WAL 回放取消才在总时限内重跑 | 文本标记 + SQLSTATE 40001 精确分类；deadline 共享；超时/其他错误不重试 | ✔ 真实冲突日志 + 504 超时不重试实测 + 13 单测 |
| 一次成功交付同一快照下完整 CSV | `REPEATABLE READ READ ONLY` 事务 + `pg_current_snapshot` + 内存完整缓冲后响应 | ✔ 30 万行/57MB 完整；快照头 `757:757:` |
| 标明取数库和重试次数 | 响应头 6 个 `X-Export-*` + CSV 末两列 | ✔ 响应头与每行元数据断言通过 |
| 超时/其他错误报错，不交付半份文件 | 异常处理器统一 JSON；CSV 仅在完整生成后返回 | ✔ 500/504/400 实测；失败尝试无响应体 |
| 可直接运行的 API 请求演示正常导出与真实冲突 | README curl + `scripts/demo_normal.sh` + `scripts/demo_conflict.py` + `docs/DEMO.md` | ✔ 两种演示均在真实栈跑通 |
| 交付前核对改动并自测、写清功能/结果/未完成项 | 本报告 + README 第 7/8 节 | ✔ |

## 7. 未完成项 / 限制（如实记录）

1. **未在本沙箱实际执行 `docker compose up`**：环境无 Docker、无 root、Docker Hub
   不可达。Compose 与 Dockerfile 仅做了语法/结构校验，运行时由同版本原生主备
   等价验证。在有 Docker 的环境首次 `docker compose up -d --build` 时需能拉取
   `postgres:16-bookworm` 与 `python:3.12-slim`（必要时配置镜像加速）。
2. 演示用 `pg_hba.conf` 与默认密码为**演示用途**，对全网段 scram 开放；生产
   需收紧网段、用 secret/密钥、TLS、鉴权与审计（当前接口无认证/限流）。
3. CSV 全量内存缓冲以保证原子完整；百万行级导出需改为临时文件/对象存储中转。
4. 冲突演示命中窗口依赖结果集规模与磁盘/CPU 性能；脚本内置 5 轮编排重试与
   `--rows` 调参，本环境 30 万行两轮均首轮命中（沙箱磁盘 fsync 较慢反而拉大
   了查询窗口）。
5. 未做压测/并发与长稳测试；未提供 CI 工作流文件（测试可直接 `pytest` 运行）。

---

# 第二轮交付：WAL 复制延迟诊断 API（2026-12-04）

需求：新巡检明细已在主库提交、备库导出却看不到；新增诊断 API 让值班员区分
“WAL 没到备库磁盘”与“到了没回放”；目标固定为诊断开始时主库已落盘 WAL
位置，后续写入不抬高；并发诊断各用各的目标与总时限，断线重连不重新计时；
观察现有备库并返回目标位置与落盘/回放首次确认耗时；回放确认即返回；到期按
末次取样分类；末次取样失败报无法判定并保留已确认阶段；诊断不写库、原导出
照常；保留可启动的 Docker Compose 并附暂停回放/断开复制的可试跑请求；收尾
自测并如实说明。

## 8. 本轮自测环境与方法

沙箱 `/tmp` 上一轮产物已清空、仍无 Docker/root，PyPI 与 PGDG 可达，因此
复用同一验证路径并重新准备环境：

- `pip` 引导到 `/tmp/ie-pylibs`，`pip install --target` 安装
  fastapi / uvicorn / `psycopg[binary]` / httpx / pytest 9.2 / pyyaml；
- 从 PGDG 下载 `postgresql-16_16.16-1.pgdg12+1`、
  `postgresql-client-16_16.16-1.pgdg12+1`（均在
  `pool/main/p/postgresql-16/`）与 `libpq5_19.0-2.pgdg12+1`
  （PGDG 现把 libpq5 放在新主版本目录，19 的 libpq 向后兼容 PG16 工具），
  `dpkg-deb -x` 解压到 `/tmp/ie-pg16`；`postgres/psql/pg_basebackup
  --version` 均为 **PostgreSQL 16.16**，`ldd psql` 指向解压的 libpq；
- 直接运行仓库自带 `bash scripts/local_stack.sh init`（默认
  `PG_BIN=/tmp/ie-pg16/usr/lib/postgresql/16/bin`、`PG_LIB=...`）：
  主库 `127.0.0.1:15432`（`wal_level=replica`、槽 `ie_replica_slot`）、
  备库 `127.0.0.1:15433`（`pg_basebackup -R -C -S`，
  `max_standby_streaming_delay=0`、`hot_standby=on`）；初始化后
  `pg_is_in_recovery()=t`、`receive_lsn = replay_lsn = 0/3000000`、
  复制槽 `active=t`，schema + 20 行种子导入成功；
- 以 `EXPORT_DB_DSN=...@127.0.0.1:15433/inspection`、
  `DIAG_PRIMARY_DSN=...@127.0.0.1:15432/inspection`、
  `DIAG_PRIMARY_LABEL=local-primary-15432`、`DIAG_TIMEOUT_SECONDS=8`
  启动 `python3 -m uvicorn app.main:app --port 8000`，`/healthz` 返回
  `status=ok,in_recovery=true`。

新增/修改代码：`app/diagnose.py`（诊断核心与状态机）、`app/main.py`
（`GET /api/v1/diagnostics/replication` 路由 + `DiagnosticError` 处理 +
根端点/OpenAPI）、`app/config.py`（7 个 `DIAG_*` 配置，带默认值保持旧
`Settings(...)` 构造兼容）、`docker-compose.yml`（app 服务注入 `DIAG_*`）、
`.env.example`、`README.md`、新增 `docs/DIAGNOSE.md`、
`tests/test_diagnose_logic.py`（16 个离线测试）、
`tests/test_diagnose_real_stack.py`（2 个真实主备测试）。

## 9. 自动化测试结果（本轮）

| 命令 | 结果 |
| --- | --- |
| `python3 -m py_compile app/*.py scripts/demo_conflict.py tests/*.py` | OK |
| `bash -n scripts/*.sh docker/postgres/replica-entrypoint.sh` | OK |
| `yaml.safe_load(docker-compose.yml)` | OK：三服务齐全，app 环境含 5 个 `DIAG_*` 键 |
| `pytest tests/test_export_logic.py tests/test_diagnose_logic.py -q` | **29 passed**（原 13 + 诊断 16） |
| `IE_REPLICA_DSN=…15433… IE_PRIMARY_DSN=…15432… pytest tests/ -q` | **32 passed in 10.6s**（29 离线 + `test_real_stack` 1 + `test_diagnose_real_stack` 2） |

16 个诊断离线测试用假主/假备连接与可推进假时钟，精确覆盖：LSN 解析/比较；
健康首样即双确认并立即返回（主库只连 1 次、备库只取样 1 次）；暂停式
`received_not_replayed` 到期分类与确认耗时；`not_received`；末次取样失败
→ `undetermined` 且保留落盘确认、失败后重连且总耗时不越过 timeout；
“先取样失败→重连→成功确认”时总尝试计数与 trace 序号口径；主库
目标不可用 → 503 且不轮询备库；误连主库 → `observed_not_standby` 503；
非法 timeout/interval → 400；timeout 上限夹取；两个并发诊断各自目标/id；
HTTP 200 契约与响应头、400 校验、`DiagnosticError`→503 JSON、OpenAPI/根
端点登记。

真实主备集成测试（`tests/test_diagnose_real_stack.py`，已随全量套件通过）：
主库插入唯一设备巡检行后 `diagnose_replication` 返回 `replayed`、两阶段
耗时非空，随后 `export_inspection_csv` 读到该行（`row_count==1`）；暂停
回放后返回 `received_not_replayed`（落盘确认、回放不确认），两个并发诊断
各等满自己的 2.5s 时限且 diagnosis_id 不同，恢复回放后 `replayed` 且导出
可见；`finally` 中保证 `pg_wal_replay_resume()`。

## 10. 真机四路径编排验证（25 项断言全过）

自测工具 `/tmp/ie-verify/verify_diag.py`（不入库；用 psycopg+httpx 编排，
设备号带运行时间戳避免唯一约束跳过写入）对运行中的 8000 端口与原生主备
做端到端断言，最终一轮 **TOTAL=25 PASS=25 FAIL=0**。关键观测（第二轮
运行原值）：

| 场景 | 注入动作 | 接口实测 | 导出对照 |
| --- | --- | --- | --- |
| A 健康 | 主库提交 `DEV-DIAG-OK-<run>` | `status=replayed`，`target=0/3040FE0`，总耗时 0.033s，落盘/回放确认均 t=0.033s | 导出 `x-export-row-count=1` 且 CSV 含设备号 |
| B 暂停回放 | 备库 `pg_wal_replay_pause()` 后主库写 `DEV-DIAG-PAUSE-<run>`；诊断飞行 0.7s 时再写 `DEV-DIAG-LATE-<run>` | `status=received_not_replayed`；`target=0/30411E0` 与诊断前主库 flush 读数**完全相同**；飞行后写入使主库 flush 到 `0/30413E0 > target`（目标未被抬高）；落盘 t=0.024s 确认到目标；回放末次 `0/3040FE0` 未追上；`timeout=4` 到期返回 | 暂停期间导出 PAUSE 设备 `row-count=0`（事故复现）；3 个并发诊断返回 3 个不同 id 且均 `received_not_replayed`；`pg_wal_replay_resume()` 后诊断 0.031s `replayed`，导出 `row-count=1` |
| C 断开复制 | 取 `pg_stat_wal_receiver.pid`（=831）`kill -STOP` 冻结 walreceiver，主库写 `DEV-DIAG-DISC-<run>` | `status=not_received`；`target=0/30415E0`，末次成功取样 receive/replay 均停在 `0/30413E0`（`lag_bytes≈504`），`last_sample.ok=true`；4.0s 到期、20 次取样 | 断连期间导出 DISC `row-count=0`；`kill -CONT` 后诊断 0.026s `replayed`，导出 `row-count=1` |
| D 末次取样失败 | 暂停回放后发起 8s 诊断，1.5s 时 `pg_ctl stop -m fast` 停掉备库 | `status=undetermined`；`stages.received_to_disk.confirmed=true` 且 `confirmed_at_seconds=0.026` 保留；`last_sample.ok=false`，error=`OperationalError: connection ... 127.0.0.1:15433 failed: Connection refused` | 备库重启后诊断 `replayed`，D 设备导出 `row-count=1` |

应用日志 `/tmp/ie-data/app-diag.log` 中无 Traceback、无 500；取样失败仅以
`WARNING ie.diagnose: diagnosis ... sample failed ... (deadline preserved)`
记录，与设计一致。

## 11. 文档中原样 curl 命令的实测证据

按 [`docs/DIAGNOSE.md`](DIAGNOSE.md) 给出的命令在同一栈上逐条手工执行
（证据文件 `/tmp/ie-data/curl-pause.json`、`/tmp/ie-data/curl-disc.json`）：

- 暂停回放 curl：`curl -s 'http://127.0.0.1:8000/api/v1/diagnostics/replication?timeout=4&interval=0.2'`
  → **HTTP 200，耗时 4.002s**，`status=received_not_replayed`，
  `target=0/30434B8`，落盘 `confirmed_at_seconds=0.034` 且
  `confirmed_lsn=0/30434B8`，回放 `confirmed=false`、`last_lsn=0/30432C8`、
  `lag_bytes_at_last=496`，`sample_count=20`；同设备导出响应头
  `x-export-row-count: 0`、CSV 不含新设备；`pg_wal_replay_resume()` 恢复。
- 断开复制 curl：`WPID=$(psql -tAc "SELECT pid FROM pg_stat_wal_receiver;")`
  （实测 903）→ `kill -STOP` → 主库插入 → 同一 curl → **HTTP 200，
  4.002s**，`status=not_received`，`target=0/30436E8`，末次
  receive/replay=`0/30434F0`、`lag_bytes_at_last=504`，`last_sample.ok=true`，
  20 次取样；导出 `x-export-row-count: 0`；`kill -CONT 903` 后诊断
  `replayed`（recv/replay t=0.035），导出 `x-export-row-count: 1`。
- 最终代码收尾冒烟（重启当前代码的 app）：`/healthz` ok；
  `/openapi.json` 含 `/api/v1/diagnostics/replication` 且参数为
  `timeout/interval`；健康诊断 `replayed`（target `0/3046090`，t=0.026）；
  `?timeout=999` → **HTTP 400** `error.code=invalid_request`；原导出
  `DEV-1001/2026-12-03` 仍 **HTTP 200**、`x-export-source: replica`、
  `x-export-retry-count: 0`、`x-export-row-count: 4`，CSV 列与中文正常。

## 12. 新需求逐条对照

| 需求 | 实现 | 实测 |
| --- | --- | --- |
| 新明细主库已提交、备库导出看不到时加诊断 API 区分未落盘/未回放 | `app/diagnose.py` 两阶段 LSN 确认 + `GET /api/v1/diagnostics/replication` | ✔ 场景 B/C 与 curl 证据 |
| 固定主库开始时已落盘 WAL 位置，后续写入不抬高目标 | 开始时一次 `pg_current_wal_flush_lsn()` 存入局部 `target_int`，循环不再读主库；单测断言主库只连 1 次 | ✔ B4/B5：目标等于飞行前读数，飞行中写入把主库 flush 推过目标而响应目标不变 |
| 并发诊断各用自己的目标和总时限 | 每次调用独立 `started/deadline/target/状态`，无共享可变状态；同步路由走线程池 | ✔ 3 并发 HTTP 诊断 3 个 id 同判 `received_not_replayed`；2 个 pytest 并发诊断各等满 2.5s；离线并发单测 |
| 断线重连不重新计时 | deadline 在函数入口计算一次；取样异常关闭坏连接，下一轮用同一 deadline 重连，节流等待不越过 deadline | ✔ D 路径备库停后持续连接失败直到 8s 到期；离线失败重连测试断言 `replica_connects>=2` 且总耗时有界 |
| 观察现有备库，返回目标位置与落盘/回放首次确认耗时 | 复用 `EXPORT_DB_DSN`；返回 `target.lsn` 与两阶段 `confirmed_at_seconds/confirmed_lsn/last_lsn/lag` | ✔ 所有响应 JSON 字段核对 |
| 确认已回放就返回 | 同一样本中 replay 达目标即 `return`，`finally` 关连接 | ✔ A/恢复路径均 1 次取样、~0.02–0.03s 返回；单测断言 `sample_calls==1` |
| 到期未确认按末次取样判断未落盘/未回放 | 末次成功且 receive≥target→`received_not_replayed`；receive<target→`not_received` | ✔ B、C 真机 |
| 末次取样失败报无法判定，保留已确认阶段 | `last_sample.ok=false`→`undetermined`；`StageState` 已确认时间/LSN 不被清除 | ✔ D：落盘 t=0.026 保留；离线单测 |
| 诊断不写库，原导出照常 | 仅 4 个只读状态函数 + `set_config(statement_timeout,…)`；无写事务；导出代码零改动 | ✔ 全流程中导出 200/行数符合预期；最终冒烟 DEV-1001 仍 4 行 retries=0；31 测试全过 |
| 保留可启动 Docker Compose，附暂停回放/断开复制可试跑请求 | compose 三服务与原拓扑不变，仅给 app 增加 `DIAG_*` 环境；`docs/DIAGNOSE.md` 含 Compose 与原生两套 curl/psql/kill 步骤 | ✔ YAML 校验通过；命令在同构原生栈用等价机制（`pg_stat_wal_receiver.pid`+kill）逐条实测 |
| 收尾核对改动并自测、说明做成/测到/未做 | 本报告第 8–13 节 + README 更新 | ✔ |

## 13. 本轮未完成项 / 限制（如实记录）

1. **仍未在本沙箱实际执行 `docker compose up`**（环境无 Docker 二进制/守护
   进程、无 root）。Compose 仅做 YAML 解析与环境键核对；`docs/DIAGNOSE.md`
   里的 `docker compose exec ... kill -STOP <pid>` 故障注入在原生同构栈上用
   完全相同的机制（SQL 取 `pg_stat_wal_receiver.pid` → `kill -STOP/CONT`）
   实测通过，但容器内 `docker compose exec` 路径本身未在 Docker 中跑过；
   有 Docker 的环境按手册执行即可。
2. 验证编排脚本 `/tmp/ie-verify/verify_diag.py` 与 curl 证据 JSON 在 `/tmp`
   （沙箱临时目录），未入库；可复用的自动化沉淀为
   `tests/test_diagnose_logic.py`（16 个离线）与
   `tests/test_diagnose_real_stack.py`（2 个真实场景），演练步骤沉淀在
   `docs/DIAGNOSE.md`。
3. 并发只做了 3 个 HTTP 并发与 2 个 pytest 线程的小规模验证；未做高并发/
   长稳压测（FastAPI 同步路由默认线程池 40，超长 `timeout` 上限 60s 已在
   配置层约束）。
4. 诊断与导出接口同样**无鉴权/限流/审计**（需求未要求）；`DIAG_PRIMARY_DSN`
   使 app 能只读访问主库状态函数，上线前需加认证、网络隔离与审计。
5. 诊断依据 LSN 阶段而非直接核对业务行；“已回放”后业务可见性仍受导出事务
   快照时机影响，手册已给出诊断后用导出 curl 做最终确认的对照步骤。
6. 原生自测栈与本轮启动的 app 进程在验证结束后已停止 app（端口 8000 释放）；
   PG 主备数据目录保留在 `/tmp/ie-data`（临时环境，重启即失）。

## 14. 收尾前计数口径统一后的复验（最终代码）

通读代码时把 `timing.sample_count` 统一为“总取样尝试数（成功 + 失败）”，
trace `seq` 改为同一单调序号，并新增
`test_transient_failure_then_reconnect_success_counts_all_attempts`
（先连接失败、重连后成功确认；断言 `sample_count=2 / ok=1 / fail=1`、
`replica_connects=2`、trace 序号 `[1,2]`）。改动后重跑：

- `pytest tests/ -q`（带真实主备环境变量）：**32 passed**；离线部分
  `tests/test_export_logic.py + tests/test_diagnose_logic.py`：**29 passed**；
  `py_compile` 通过。
- 用最终代码重新 detached 启动 app（PID 文件方式，验证后按 PID 停止），
  复跑文档场景一的原样 curl（`timeout=3&interval=0.2` + 暂停回放 + 主库
  写入 `DEV-FINAL-*`）：**HTTP 200 / 3.003s**，
  `status=received_not_replayed`，`sample_count=15 / successful=15 /
  failed=0`（3s ÷ 0.2s 节奏），trace 序号 1..15 连续，落盘
  `confirmed_at_seconds=0.019`、回放未确认；`pg_wal_replay_resume()` 后
  诊断返回 `replayed`。确认交付代码与本文记录的行为一致。
