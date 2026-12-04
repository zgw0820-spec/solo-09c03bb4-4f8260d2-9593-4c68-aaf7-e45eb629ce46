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
