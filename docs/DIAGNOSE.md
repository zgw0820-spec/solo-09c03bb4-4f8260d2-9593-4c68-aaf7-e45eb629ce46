# WAL 复制延迟诊断 API 运行手册

接口：`GET /api/v1/diagnostics/replication`（只读，不写库，不影响原导出接口）。

用途：值班员遇到“新巡检明细已在主库提交，备库导出却看不到”时，一次请求把延迟
拆成两个阶段，明确回答——

1. **WAL 到没到备库磁盘**：备库 `pg_last_wal_receive_lsn()`（WAL 已接收并
   fsync）首次 `>= 目标 LSN` 的耗时，记为 `stages.received_to_disk`；
2. **到了有没有回放**：备库 `pg_last_wal_replay_lsn()` 首次 `>= 目标 LSN`
   的耗时，记为 `stages.replayed`。

**目标固定规则**：每次诊断在开始时向主库读取一次
`pg_current_wal_flush_lsn()`（主库当时**已落盘**的 WAL 位置）作为本次目标
`target.lsn`，整个轮询期间不再更新；诊断进行中主库的后续写入不会抬高目标。
每次请求各自持有独立目标与总时限（单调时钟 deadline），备库断线重连只新建
连接、**不重新计时**；并发请求互不影响（FastAPI 同步路由在线程池中执行，
核心逻辑无共享可变状态）。

---

## 1. 接口参数与返回

| 参数 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `timeout` | 否 | `DIAG_TIMEOUT_SECONDS=10` | 本次诊断总时限（秒），范围 `0.1..DIAG_MAX_TIMEOUT_SECONDS`（默认上限 60）。到期仍未回放确认即出分类结论。 |
| `interval` | 否 | `DIAG_POLL_INTERVAL_SECONDS=0.25` | 备库取样间隔（秒），范围 `0.02..10`。 |

HTTP 状态恒为 `200`（诊断完成并给出结论；响应头 `X-Diagnosis-Status` 与
 body 的 `status` 一致）。仅当**无法取得主库目标**（主库不可达/查询失败，
 `diagnostic_target_unavailable`，503）或**观察的库不是备库**
 （`observed_not_standby`，503，通常是 `EXPORT_DB_DSN` 指错）时返回 JSON
 错误。参数越界返回 400 `invalid_request`。

`status` 四种结论：

| `status` | 含义 | 末次取样依据 | 值班动作 |
| --- | --- | --- | --- |
| `replayed` | 回放已首次确认到达目标，**立即返回** | 两阶段均确认 | 复制正常；新提交数据应已可导出，若仍看不到请查导出快照/设备参数 |
| `received_not_replayed` | WAL **已落盘**但到期未回放 | 末次取样成功，`receive_lsn >= target` 且 `replay_lsn < target` | 查备库回放是否被 `pg_wal_replay_pause()` 暂停、长查询/回放冲突、CPU/IO 瓶颈 |
| `not_received` | WAL **还没到备库磁盘** | 末次取样成功，`receive_lsn < target` | 查 walreceiver/流复制连接/复制槽/网络/主库 walsender（复制可能已断开） |
| `undetermined` | **无法判定** | 末次取样失败（连接错误等） | 看 `last_sample.error` 与已保留的 `stages`（如落盘已确认的时间），检查备库连接后重试 |

关键返回字段：

```json
{
  "diagnosis_id": "f2d0fb6b...",
  "status": "replayed",
  "conclusion": "中文结论（可直接读给值班员）",
  "target": {"lsn": "0/303F1F8", "lsn_int": 50590200, "captured_at_seconds": 0.01},
  "primary": {"label": "pg-primary", "dsn_host": "pg-primary:5432/inspection", "insert_lsn": "0/303F1F8"},
  "replica": {"label": "pg-replica", "dsn_host": "pg-replica:5432/inspection", "in_recovery": true},
  "timing": {"timeout_seconds": 10.0, "poll_interval_seconds": 0.25,
             "elapsed_seconds": 0.021, "sample_count": 1,
             "successful_sample_count": 1, "failed_sample_count": 0},
  "stages": {
    "received_to_disk": {"confirmed": true, "confirmed_at_seconds": 0.021,
                         "confirmed_lsn": "0/303F1F8", "last_lsn": "0/303F1F8",
                         "lag_bytes_at_last": 0},
    "replayed":         {"confirmed": true, "confirmed_at_seconds": 0.021,
                         "confirmed_lsn": "0/303F1F8", "last_lsn": "0/303F1F8",
                         "lag_bytes_at_last": 0}
  },
  "last_sample": {"ok": true, "at_seconds": 0.021, "receive_lsn": "...", "replay_lsn": "...", "error": null},
  "sample_trace": [ {"seq": 1, "elapsed_seconds": 0.021, "ok": true, "receive_lsn": "...", "replay_lsn": "..."} ]
}
```

> `confirmed_at_seconds` 是相对**本次诊断开始**的单调耗时（首次在取样中确认
> 到达目标的时刻；真实到达发生在上一次与本次取样之间，接口报告的是“首次确认”
> 耗时）。`lag_bytes_at_last` 是末次取样时距目标还差的字节数。

快捷查看（有 `jq` 时）：

```bash
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=5' \
  | jq '{status, target: .target.lsn,
        recv: {confirmed: .stages.received_to_disk.confirmed,
               at: .stages.received_to_disk.confirmed_at_seconds,
               last: .stages.received_to_disk.last_lsn},
        replay: {confirmed: .stages.replayed.confirmed,
                 at: .stages.replayed.confirmed_at_seconds,
                 last: .stages.replayed.last_lsn},
        last_sample: .last_sample}'
```

---

## 2. 正常同步时（基线）

```bash
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=5' | python3 -m json.tool
```

栈健康、复制追平时，第一次取样就同时确认两阶段，约几十毫秒返回
`status=replayed`、两个 `confirmed_at_seconds` 相近且很小。

---

## 3. 试跑场景一：暂停备库回放（WAL 到了磁盘但没回放）

> 对应结论 `received_not_replayed`。这是“备库导出看不到新数据”最常见的人为
> 原因之一：有人在备库执行过 `pg_wal_replay_pause()`（或维护脚本暂停了回放）。

### Docker Compose（标准交付方式）

```bash
# 1) 在备库暂停回放
docker compose exec -T -u postgres pg-replica \
  psql -U inspection -d inspection -v ON_ERROR_STOP=1 \
  -c "SELECT pg_wal_replay_pause();"

# 2) 在主库提交一条新的巡检明细（模拟事故写入；也可以直接用你已有的未同步业务数据）
docker compose exec -T -u postgres pg-primary \
  psql -U inspection -d inspection -v ON_ERROR_STOP=1 \
  -c "INSERT INTO inspection_records
        (device_id, inspect_date, item_code, item_name, result, value, inspector, remark)
     VALUES ('DEV-DIAG-PAUSE', '2026-12-04', 'DIAG-1', '诊断暂停回放验证',
             'pass', 1.230, '值班员', 'diagnose pause demo')
     ON CONFLICT (device_id, inspect_date, item_code) DO NOTHING;"

# 3) 发起诊断：总时限 4s，每 0.2s 取样
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=4&interval=0.2' \
  | python3 -m json.tool
```

实测形态（本机同构 PG16.16 原生栈，Compose 同参数）：请求恰在约 4.0s 后返回
HTTP 200，`status="received_not_replayed"`；`received_to_disk.confirmed=true`、
`confirmed_at_seconds≈0.03`（目标 LSN 已在备库落盘），而
`replayed.confirmed=false`、`replayed.confirmed_at_seconds=null`、
`lag_bytes_at_last` 为正（约几百字节，即刚写入的那条 WAL）。

此时原导出确实看不到新行（事故复现）：

```bash
curl -s -D - -o /tmp/pause_export.csv \
  'http://localhost:8000/api/v1/inspections/export?device_id=DEV-DIAG-PAUSE&date=2026-12-04' \
  | grep -iE 'HTTP/|x-export-row-count'
# x-export-row-count: 0
grep -c DEV-DIAG-PAUSE /tmp/pause_export.csv   # 0
```

### 恢复

```bash
# 恢复回放；随后诊断应立即 replayed，导出也能查到该行
docker compose exec -T -u postgres pg-replica \
  psql -U inspection -d inspection -c "SELECT pg_wal_replay_resume();"
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=10' \
  | python3 -c 'import json,sys; b=json.load(sys.stdin); print(b["status"], b["stages"]["replayed"]["confirmed_at_seconds"])'
curl -s -D - -o /dev/null \
  'http://localhost:8000/api/v1/inspections/export?device_id=DEV-DIAG-PAUSE&date=2026-12-04' \
  | grep -i x-export-row-count   # 1
```

---

## 4. 试跑场景二：断开流复制（WAL 没到备库磁盘）

> 对应结论 `not_received`：备库 SQL 仍可查询（所以末次取样成功），但
> walreceiver 停止接收，落盘 LSN 停住。用“冻结 walreceiver 进程”可以在
> **不停备库、不断容器**的前提下确定性模拟复制链路中断（比停容器更贴近
> “复制断了但备库还活着”）。

### Docker Compose

`pg_stat_wal_receiver.pid` 就是备库内 walreceiver 进程的 PID（容器 PID
命名空间内），用 SQL 取 PID 后发 `SIGSTOP` 冻结：

```bash
# 1) 取 walreceiver PID 并冻结（复制链路静默中断，备库 SQL 照常服务）
WPID=$(docker compose exec -T -u postgres pg-replica \
  psql -U inspection -tAc "SELECT pid FROM pg_stat_wal_receiver;")
echo "walreceiver pid=$WPID"
docker compose exec -T -u postgres pg-replica bash -c "kill -STOP $WPID"

# 2) 主库再写一条
docker compose exec -T -u postgres pg-primary \
  psql -U inspection -d inspection -v ON_ERROR_STOP=1 \
  -c "INSERT INTO inspection_records
        (device_id, inspect_date, item_code, item_name, result, value, inspector, remark)
     VALUES ('DEV-DIAG-DISC', '2026-12-04', 'DIAG-2', '诊断断连验证',
             'fail', 9.900, '值班员', 'diagnose disconnect demo')
     ON CONFLICT (device_id, inspect_date, item_code) DO NOTHING;"

# 3) 诊断
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=4&interval=0.2' \
  | python3 -m json.tool
```

实测形态：约 4.0s 返回 `status="not_received"`；`last_sample.ok=true`
（取样查询本身成功），`received_to_disk.confirmed=false`、
`last_lsn` 停在冻结前位置，`lag_bytes_at_last` 约等于新写入 WAL 大小；
导出 `DEV-DIAG-DISC` 当日 `x-export-row-count: 0`。

### 恢复

```bash
# 解冻 walreceiver，它会立即重连/继续接收并快速追平
docker compose exec -T -u postgres pg-replica bash -c "kill -CONT $WPID"
sleep 1
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=15' \
  | python3 -c 'import json,sys; b=json.load(sys.stdin); print(b["status"])'  # replayed
curl -s -D - -o /dev/null \
  'http://localhost:8000/api/v1/inspections/export?device_id=DEV-DIAG-DISC&date=2026-12-04' \
  | grep -i x-export-row-count   # 1
```

**更粗的断法（备库整体不可达）**：`docker compose stop pg-replica`。此时诊断的
备库取样全部连接失败，到期返回 `status="undetermined"`（末次取样失败）；
若诊断开始后落盘阶段曾确认，`stages.received_to_disk` 的确认时间会保留。
恢复用 `docker compose start pg-replica`。

> 也可以在主库侧 `SELECT pg_terminate_backend(pid) FROM pg_stat_replication;`
> 杀掉 walsender，但备库 walreceiver 会按 `wal_retrieve_retry_interval`
> （默认 5s）自动重连，适合做短时抖动演示；要稳定复现 `not_received` 请用
> 上面的 `SIGSTOP` 冻结法，或临时把备库 `wal_retrieve_retry_interval` 调大。

---

## 5. 试跑场景三：末次取样失败 → 无法判定（保留已确认阶段）

思路：先暂停回放让落盘阶段能被确认，再在诊断进行中让备库不可达。

```bash
docker compose exec -T -u postgres pg-replica \
  psql -U inspection -d inspection -c "SELECT pg_wal_replay_pause();"

# 发起一个 8s 诊断（后台），1.5s 后停掉备库
curl -s 'http://localhost:8000/api/v1/diagnostics/replication?timeout=8&interval=0.2' \
  -o /tmp/diag-undetermined.json &
DIAG_CURL=$!
sleep 1.5
docker compose stop pg-replica
wait $DIAG_CURL
python3 -m json.tool /tmp/diag-undetermined.json
```

预期：`status="undetermined"`、`last_sample.ok=false` 且
`last_sample.error` 含连接被拒；但
`stages.received_to_disk.confirmed=true` 与 `confirmed_at_seconds`
（约 0.0x 秒）保留——值班员仍知道“WAL 至少已到过磁盘”。
恢复：`docker compose start pg-replica`，待健康后
`SELECT pg_wal_replay_resume()`（重启后暂停态本就不保留，显式执行一次更稳妥），
再调诊断应回到 `replayed`。

---

## 6. 无 Docker 的本机原生栈（仓库自测路径）

按 README 第 6 节用 `scripts/local_stack.sh init` 起好主 `127.0.0.1:15432` /
备 `127.0.0.1:15433`，并以诊断环境变量启动 app：

```bash
export PYTHONPATH=/workspace:/tmp/ie-pylibs   # 依赖安装目标，按实际路径调整
export EXPORT_DB_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection?connect_timeout=5'
export EXPORT_SOURCE_LABEL='local-replica-15433'
export DIAG_PRIMARY_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15432/inspection'
export DIAG_PRIMARY_LABEL='local-primary-15432'
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

故障注入等价命令（PG 二进制在 `/tmp/ie-pg16/usr/lib/postgresql/16/bin`，
若用系统 psql 可直接替换）：

```bash
export LD_LIBRARY_PATH=/tmp/ie-pg16/usr/lib/x86_64-linux-gnu PGPASSWORD=inspection_pw
PSQL_R="/tmp/ie-pg16/usr/lib/postgresql/16/bin/psql -h 127.0.0.1 -p 15433 -U inspection -d inspection"
PSQL_P="/tmp/ie-pg16/usr/lib/postgresql/16/bin/psql -h 127.0.0.1 -p 15432 -U inspection -d inspection"

# 场景一：暂停/恢复回放
$PSQL_R -c "SELECT pg_wal_replay_pause();"
$PSQL_P -c "INSERT INTO inspection_records ... ;"
curl -s 'http://127.0.0.1:8000/api/v1/diagnostics/replication?timeout=4' | jq .status
$PSQL_R -c "SELECT pg_wal_replay_resume();"

# 场景二：冻结/解冻 walreceiver（PID 取自备库 pg_stat_wal_receiver）
WPID=$($PSQL_R -tAc "SELECT pid FROM pg_stat_wal_receiver;")
kill -STOP "$WPID"
$PSQL_P -c "INSERT INTO inspection_records ... ;"
curl -s 'http://127.0.0.1:8000/api/v1/diagnostics/replication?timeout=4' | jq .status  # not_received
kill -CONT "$WPID"
```

本仓库交付前已用这套原生 PG 16.16 同构主备完成 25 项编排断言与上述原样
curl 证据，详见 [`SELFTEST_REPORT.md`](SELFTEST_REPORT.md) 第 8 节。

---

## 7. 配置项

| 环境变量 | 默认 | 作用 |
| --- | --- | --- |
| `EXPORT_DB_DSN` | `postgresql://inspection:***@pg-replica:5432/inspection` | 诊断**观察的现有备库**（与导出同一 DSN）。 |
| `DIAG_PRIMARY_DSN` | `postgresql://inspection:***@pg-primary:5432/inspection` | 仅用于诊断开始时取一次主库 flush LSN；只读一条状态查询。 |
| `DIAG_PRIMARY_LABEL` | `pg-primary` | 响应中回显的主库标识。 |
| `DIAG_TIMEOUT_SECONDS` | `10` | 诊断默认总时限。 |
| `DIAG_MAX_TIMEOUT_SECONDS` | `60` | `?timeout=` 允许的上限。 |
| `DIAG_POLL_INTERVAL_SECONDS` | `0.25` | 默认取样间隔。 |
| `DIAG_CONNECT_TIMEOUT_SECONDS` | `3` | 取样连接 `connect_timeout`（秒）。 |
| `DIAG_SAMPLE_STATEMENT_TIMEOUT_MS` | `2000` | 单次取样语句超时上限（实际取剩余总预算）。 |

安全说明：诊断接口与导出接口一样**暂无鉴权/限流**（需求未要求），且会经
`DIAG_PRIMARY_DSN` 读取主库状态；上线前应加值班员认证、网络隔离与审计。
诊断 SQL 全部是 `pg_current_wal_flush_lsn()` / `pg_is_in_recovery()` /
`pg_last_wal_receive_lsn()` / `pg_last_wal_replay_lsn()` 等只读状态函数，
不开启写事务、不写任何表。
