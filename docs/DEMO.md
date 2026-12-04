# 演示指南：正常导出 + 真实备库 WAL 回放冲突

本项目提供两种演示方式。**方式 A（推荐，一键）** 用编排脚本自动制造并命中真实
回放冲突；**方式 B（手动）** 给出每一步可复制的 API 请求与 SQL，便于核对机制。

所有命令默认在 `/workspace`（项目根目录）执行。

---

## 方式 A：Docker Compose 一键演示（交付的标准运行方式）

### 1. 启动主库 + 流复制备库 + API

```bash
docker compose up -d --build
docker compose ps
# 等待三个服务全部 healthy（首次会 initdb、建复制账号、pg_basebackup 备库）
docker compose logs -f pg-replica   # 看到 "base backup ... complete" 即备库就绪
```

端口约定（可在 `.env` 覆盖）：

| 服务 | 宿主机端口 | 容器内端口 |
| --- | --- | --- |
| FastAPI | 8000 | 8000 |
| PostgreSQL 主库 | 15432 | 5432 |
| PostgreSQL 流复制备库 | 15433 | 5432 |

### 2. 正常导出（直接可运行的 API 请求）

```bash
curl -i 'http://localhost:8000/api/v1/inspections/export?device_id=DEV-1001&date=2026-12-03' \
  -o normal_export.csv
```

或用便捷脚本：

```bash
./scripts/demo_normal.sh DEV-1001 2026-12-03
```

预期：`HTTP/1.1 200 OK`，响应头包含
`X-Export-Source: replica`、`X-Export-Source-Database: pg-replica`、
`X-Export-Attempts: 1`、`X-Export-Retry-Count: 0`；CSV 共 4 行明细 + 表头，
末两列为 `source_database,retry_count`，值为 `pg-replica,0`。

其他可试请求：

```bash
curl -i 'http://localhost:8000/api/v1/inspections/export?device_id=DEV-1002&date=2026-12-03'
curl -i 'http://localhost:8000/api/v1/inspections/export?device_id=DEV-1001&date=2026-12-02'
curl -i 'http://localhost:8000/healthz'
curl -i 'http://localhost:8000/api/v1/inspections/export?device_id=DEV-1001&date=bad-date'  # 400 JSON
```

### 3. 真实备库回放冲突 + 自动重试（一键编排）

```bash
docker compose exec -T app python scripts/demo_conflict.py
```

脚本会：

1. 调正常导出接口验证首次成功（retries=0）；
2. 在主库播种 30 万行专用设备 `DEV-CONFLICT-DEMO / 2026-12-03` 的明细，
   使导出查询在备库上有足够执行窗口；
3. 发起导出请求，轮询备库 `pg_stat_activity`，确认 API 的导出查询
   （`application_name=ie-export-api`）正在运行；
4. 在**主库**对诱饵表 `conflict_bait_demo` 执行 `DELETE` + `VACUUM`，
   产生带 `latestRemovedXid` 的清理 WAL；
5. 备库回放该清理记录时与导出事务快照冲突，PostgreSQL 取消第一次查询：
   `canceling statement due to conflict with recovery`（SQLSTATE `40001`），
   可在 `docker compose logs app` 中看到分类与重试日志；
6. API 在 30s 总时限内重跑第二次并成功，返回完整 30 万行 CSV，
   响应头 `X-Export-Attempts: 2`、`X-Export-Retry-Count: 1`，
   CSV 末两列每行标记 `pg-replica,1`；
7. 脚本读取备库 `pg_stat_database.conflicts` 增量作为数据库级冲突证据，
   最后打印 `DEMO_RESULT=SUCCESS` 并以退出码 0 结束。

若机器较慢/较快导致第一轮没命中，脚本最多自动重跑 5 轮；也可调大结果集：

```bash
docker compose exec -T -e DEMO_CONFLICT_ROWS=800000 app python scripts/demo_conflict.py --rows 800000
```

查看应用日志中的真实冲突与重试记录：

```bash
docker compose logs app --since=10m | grep -E 'recovery conflict|attempt [0-9]+ failed|retrying export|succeeded'
```

查看备库日志中的回放冲突取消（PostgreSQL 自身记录）：

```bash
docker compose logs pg-replica | grep -i 'conflict with recovery'
```

---

## 方式 B：手动复现“备库 WAL 回放冲突”机制（不经过 API）

这组 SQL 直接证明 PostgreSQL 16 流复制下冲突取消的真实行为与错误码。
开两个终端。

**终端 1 —— 在备库上开一个持有旧快照的长查询事务：**

```bash
docker compose exec -it pg-replica psql -U inspection -d inspection
```

```sql
BEGIN ISOLATION LEVEL REPEATABLE READ;
-- 造一张大表并跑一个慢查询，保持事务/快照不结束
CREATE TABLE IF NOT EXISTS conflict_manual AS SELECT g AS id, repeat('x', 64) AS payload
  FROM generate_series(1, 2000000) g;
SELECT count(*) FROM conflict_manual;   -- 先让表在备库可见
-- 然后在另一个会话制造删除前，先执行下面这个慢查询并让它持续运行：
SELECT count(*) FROM conflict_manual WHERE payload LIKE '%x%';
```

更贴近 API 的做法：在备库会话里直接执行一个会跑数秒的查询并保持：

```sql
BEGIN;
SELECT pg_sleep(8);  -- 占位：真正的导出查询窗口由大表扫描提供
```

**终端 2 —— 在主库删除并 VACUUM：**

```bash
docker compose exec -T pg-primary psql -U inspection -d inspection <<'SQL'
DELETE FROM conflict_manual;
VACUUM conflict_manual;
SQL
```

备库终端 1 的查询会收到：

```
ERROR:  canceling statement due to conflict with recovery
DETAIL:  User query might have needed to see row versions that must be removed.
SQLSTATE: 40001
```

> 本项目的 API 演示脚本把“终端 1 的慢查询”换成了真实的导出 SELECT
> （30 万行专用设备），并用 `pg_stat_activity` 精确对齐触发时机，
> 因此演示的是**接口第一次尝试被真实回放取消 → 自动重试 → 完整 CSV 交付**
> 的完整链路，而不是 mock。

手动演示 API 冲突时序也可以：先按方式 A 第 2 步确认正常导出，然后运行
`scripts/demo_conflict.py`（它内部就是上面的协调时序）。

---

## 无 Docker 环境的本机自测

本仓库在没有 Docker 的 Linux 沙箱中，用 PGDG 官方 PostgreSQL 16.16 二进制
搭建了同构原生主备（端口 15432/15433）并完成全部验证。复现：

```bash
# 1) 准备 PG16 二进制（下载 deb 并 dpkg-deb -x 到 /tmp/ie-pg16）
#    （fetch 脚本见自测报告；或自行安装 postgresql-16）
# 2) 初始化原生主备 + 导入 sql/
bash scripts/local_stack.sh init
bash scripts/local_stack.sh status

# 3) 安装 Python 依赖（任意可用的 pip 环境）
python3 -m pip install -r requirements.txt   # 或 --target 目录 + PYTHONPATH

# 4) 启动 API（指向备库 15433）
EXPORT_DB_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \
EXPORT_SOURCE_LABEL='local-replica-15433' \
EXPORT_TOTAL_TIMEOUT_SECONDS=30 \
PYTHONPATH=. uvicorn app.main:app --host 127.0.0.1 --port 8000

# 5) 另一个终端：单元测试 + 真实栈集成测试 + 冲突演示
PYTHONPATH=.:/tmp/ie-pylibs python3 -m pytest tests/ -q
IE_REPLICA_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \
IE_SOURCE_LABEL='local-replica-15433' \
  PYTHONPATH=.:/tmp/ie-pylibs python3 -m pytest tests/test_real_stack.py -v

PYTHONPATH=/tmp/ie-pylibs python3 scripts/demo_conflict.py \
  --api-base-url http://127.0.0.1:8000 \
  --primary-dsn  'postgresql://inspection:inspection_pw@127.0.0.1:15432/inspection' \
  --replica-dsn 'postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection'
```
