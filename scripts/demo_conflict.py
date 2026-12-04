#!/usr/bin/env python3
"""真实“备库 WAL 回放冲突 → API 重试 → 完整 CSV”端到端演示。

做三件事：
  1. 调用正常导出接口（DEV-1001 / 2026-12-03，种子数据），验证首次即成功、
     来源 replica、retries=0、CSV 带元数据列；
  2. 播种一个大结果集设备（DEV-CONFLICT-DEMO / 2026-12-03），让导出查询在
     备库上持续足够久；
  3. 发起导出请求后，轮询备库 pg_stat_activity 确认 API 的导出查询正在运行，
     随即在【主库】对诱饵表 DELETE + VACUUM，产生需要清理旧行版本的 WAL；
     备库回放该清理记录时与导出快照冲突，PostgreSQL 取消第一次查询
     （"canceling statement due to conflict with recovery", SQLSTATE 40001），
     FastAPI 按策略在总时限内重跑一次并交付完整 CSV。

脚本同时读取备库 pg_stat_database.conflicts 的增量，作为“真实回放冲突”的
数据库级证据。多轮重试直到命中；任何断言失败以非零码退出。

Docker Compose 内运行（推荐，环境变量已在 compose 中注入）：
    docker compose up -d --build
    docker compose exec -T app python scripts/demo_conflict.py

宿主机对原生/已映射端口运行：
    PYTHONPATH=/tmp/ie-pylibs python3 scripts/demo_conflict.py \\
        --api-base-url http://127.0.0.1:8000 \\
        --primary-dsn  'postgresql://inspection:inspection_pw@127.0.0.1:15432/inspection' \\
        --replica-dsn 'postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection'
"""
from __future__ import annotations

import argparse
import csv
import io
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpx
import psycopg

APP_NAME = "ie-export-api"
CONFLICT_DEVICE = "DEV-CONFLICT-DEMO"
CONFLICT_DATE = "2026-12-03"
NORMAL_DEVICE = "DEV-1001"
NORMAL_DATE = "2026-12-03"
BAIT_TABLE = "conflict_bait_demo"

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS inspection_records (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    device_id     text        NOT NULL,
    inspect_date  date        NOT NULL,
    item_code     text        NOT NULL,
    item_name     text        NOT NULL,
    result        text        NOT NULL CHECK (result IN ('pass','warning','fail')),
    value         numeric(12, 3),
    inspector     text,
    remark        text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_inspection_device_date_item UNIQUE (device_id, inspect_date, item_code)
)
"""
INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_inspection_device_date "
    "ON inspection_records (device_id, inspect_date)"
)

# 与 sql/02_seed.sql 中 DEV-1001 @ 2026-12-03 的 4 行保持一致（幂等）。
NORMAL_ROWS = [
    ("DEV-1001", "2026-12-03", "TH-01", "温度读数",   "pass",    23.600, "张值班", "机房环境正常"),
    ("DEV-1001", "2026-12-03", "TH-02", "湿度读数",   "warning", 68.400, "张值班", "湿度接近上限，建议关注"),
    ("DEV-1001", "2026-12-03", "TH-03", "传感器校准", "pass",     0.200, "李工",   "年度校准有效期内"),
    ("DEV-1001", "2026-12-03", "TH-04", "电池电压",   "pass",     3.710, "张值班", None),
]

NORMAL_INSERT = """
INSERT INTO inspection_records
    (device_id, inspect_date, item_code, item_name, result, value, inspector, remark)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (device_id, inspect_date, item_code) DO NOTHING
"""

CONFLICT_INSERT = """
INSERT INTO inspection_records
    (device_id, inspect_date, item_code, item_name, result, value, inspector, remark)
SELECT %s, %s,
       'CF-' || lpad(g::text, 9, '0'),
       '回放冲突压测巡检项 ' || g,
       (ARRAY['pass', 'warning', 'fail'])[1 + MOD(g - 1, 3)],
       round((random() * 100)::numeric, 3),
       'demo-operator',
       'WAL replay conflict demo row ' || g
FROM generate_series(1, %s) AS g
ON CONFLICT (device_id, inspect_date, item_code) DO NOTHING
"""

BAIT_DDL = f"""
CREATE TABLE IF NOT EXISTS {BAIT_TABLE} (
    id      integer PRIMARY KEY,
    payload text
)
"""
BAIT_INSERT = (
    f"INSERT INTO {BAIT_TABLE} (id, payload) "
    "SELECT g, repeat('y', 32) FROM generate_series(1, %s) AS g"
)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def dsn_host(dsn: str) -> str:
    try:
        u = urlparse(dsn)
        return f"{u.hostname}:{u.port or 5432}/{u.path.lstrip('/')}"
    except Exception:  # noqa: BLE001
        return "<unparseable dsn>"


def connect(dsn: str, label: str, *, retries: int = 60) -> psycopg.Connection:
    last: Exception | None = None
    for i in range(1, retries + 1):
        try:
            conn = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
            log(f"已连接{label} {dsn_host(dsn)}")
            return conn
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i == 1 or i % 5 == 0:
                log(f"等待{label}可用（第 {i} 次）：{type(exc).__name__}")
            time.sleep(2)
    raise RuntimeError(f"无法连接{label}：{last}")


def ensure_schema(primary: psycopg.Connection) -> None:
    primary.execute(TABLE_DDL)
    primary.execute(INDEX_DDL)
    primary.execute(BAIT_DDL)


def seed_normal(primary: psycopg.Connection) -> None:
    with primary.cursor() as cur:
        cur.executemany(NORMAL_INSERT, NORMAL_ROWS)
    log(f"正常演示种子数据就绪（DEV-1001/{NORMAL_DATE} 共 {len(NORMAL_ROWS)} 项）")


def seed_conflict_rows(primary: psycopg.Connection, rows: int) -> None:
    primary.execute(CONFLICT_INSERT, (CONFLICT_DEVICE, CONFLICT_DATE, rows))
    count = primary.execute(
        "SELECT count(*) FROM inspection_records WHERE device_id=%s AND inspect_date=%s",
        (CONFLICT_DEVICE, CONFLICT_DATE),
    ).fetchone()[0]
    log(f"冲突演示数据集就绪：{CONFLICT_DEVICE}/{CONFLICT_DATE} 共 {count} 行（请求参数 rows={rows}）")


def reset_bait(primary: psycopg.Connection, bait_rows: int) -> None:
    primary.execute(f"TRUNCATE {BAIT_TABLE}")
    primary.execute(BAIT_INSERT, (bait_rows,))


def replica_conflicts(replica: psycopg.Connection) -> int:
    try:
        row = replica.execute(
            "SELECT COALESCE(conflicts, 0) FROM pg_stat_database "
            "WHERE datname = current_database()"
        ).fetchone()
        return int(row[0])
    except Exception as exc:  # noqa: BLE001 - 轮询期间自身可能被冲突取消
        log(f"读取 pg_stat_database.conflicts 失败（可忽略）：{type(exc).__name__}")
        return -1


def find_active_export_pid(replica: psycopg.Connection):
    """返回正在备库上执行的 API 导出查询 (pid, state, query)；没有则 None。"""
    try:
        return replica.execute(
            """
            SELECT pid, state, left(query, 120)
            FROM pg_stat_activity
            WHERE application_name = %s
              AND query ILIKE '%%inspection_records%%'
              AND state = 'active'
            ORDER BY query_start
            LIMIT 1
            """,
            (APP_NAME,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None


def demo_normal(api: httpx.Client, args: argparse.Namespace) -> None:
    url = f"{args.api_base_url.rstrip('/')}/api/v1/inspections/export"
    curl_cmd = (
        f"curl -i '{url}?device_id={NORMAL_DEVICE}&date={NORMAL_DATE}' "
        f"-o normal_export.csv"
    )
    log("=" * 78)
    log("【演示 1/2】正常导出（应直接从备库成功，retries=0）")
    log("可直接运行的 API 请求：")
    log("  " + curl_cmd)
    resp = api.get(
        url, params={"device_id": NORMAL_DEVICE, "date": NORMAL_DATE}, timeout=60
    )
    log(f"HTTP {resp.status_code}，{len(resp.content)} 字节")
    for header in (
        "x-export-source",
        "x-export-source-database",
        "x-export-attempts",
        "x-export-retry-count",
        "x-export-snapshot",
        "x-export-row-count",
        "content-type",
        "content-disposition",
    ):
        log(f"  {header}: {resp.headers.get(header)}")
    if resp.status_code != 200:
        raise AssertionError(f"正常导出失败：HTTP {resp.status_code} {resp.text[:500]}")

    reader = csv.DictReader(io.StringIO(resp.text))
    rows = list(reader)
    log(f"CSV 列：{reader.fieldnames}")
    log(f"CSV 数据行数：{len(rows)}")
    log("CSV 前 4 行：")
    for line in resp.text.splitlines()[:5]:
        log("  CSV| " + line[:240])

    assert resp.headers.get("x-export-source") == "replica", "取数库标记必须是 replica"
    assert resp.headers.get("x-export-retry-count") == "0", "正常导出不应重试"
    assert reader.fieldnames is not None and reader.fieldnames[-2:] == [
        "source_database",
        "retry_count",
    ], "CSV 末尾必须带 source_database,retry_count 元数据列"
    assert len(rows) == len(NORMAL_ROWS), f"DEV-1001 当日应为 {len(NORMAL_ROWS)} 行"
    assert all(r["retry_count"] == "0" and r["source_database"] for r in rows)
    log("正常导出验证通过 ✔（完整 CSV + 备库标记 + retries=0）")


def one_conflict_round(
    args: argparse.Namespace,
    primary: psycopg.Connection,
    replica: psycopg.Connection,
    api: httpx.Client,
    round_no: int,
) -> dict:
    log("-" * 78)
    log(f"【演示 2/2】真实备库回放冲突（第 {round_no}/{args.rounds} 轮）")
    reset_bait(primary, args.bait_rows)
    c0 = replica_conflicts(replica)
    t0 = time.monotonic()
    observed_pid = None

    url = f"{args.api_base_url.rstrip('/')}/api/v1/inspections/export"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            api.get,
            url,
            params={"device_id": CONFLICT_DEVICE, "date": CONFLICT_DATE},
        )

        # 等 API 的导出查询在备库上进入 active（说明快照已建立、查询在跑）。
        observe_deadline = time.monotonic() + args.observe_timeout
        while time.monotonic() < observe_deadline:
            hit = find_active_export_pid(replica)
            if hit:
                observed_pid = hit[0]
                log(
                    f"  t+{time.monotonic() - t0:6.3f}s 观测到备库导出查询 "
                    f"pid={hit[0]} state={hit[1]} sql={hit[2]!r}"
                )
                break
            time.sleep(0.01)

        if not observed_pid:
            log("  未在 pg_stat_activity 观测到导出查询（结果集可能太小/太快）；"
                "仍触发一次冲突，本轮可能 miss 后自动重试整轮")

        # 关键动作：主库删除诱饵表旧行并 VACUUM，清理 WAL 携带 latestRemovedXid，
        # 备库回放清理记录时与正在运行的导出快照冲突。
        t_fire = time.monotonic()
        primary.execute(f"DELETE FROM {BAIT_TABLE}")
        primary.execute(f"VACUUM {BAIT_TABLE}")
        log(
            f"  t+{time.monotonic() - t0:6.3f}s 主库 DELETE+VACUUM {BAIT_TABLE} 完成"
            f"（触发耗时 {time.monotonic() - t_fire:.3f}s）"
        )

        try:
            resp = future.result(timeout=args.request_timeout)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"API 请求异常：{type(exc).__name__}: {exc}"}

    elapsed = time.monotonic() - t0
    c1 = replica_conflicts(replica)
    delta = (c1 - c0) if c0 >= 0 and c1 >= 0 else -1
    log(
        f"  请求总耗时 {elapsed:.2f}s -> HTTP {resp.status_code}；"
        f"备库 conflicts 计数 {c0} -> {c1}（增量 {delta:+d}）"
    )

    if resp.status_code != 200:
        log("  错误响应体：" + resp.text[:800])
        return {"ok": False, "reason": f"HTTP {resp.status_code}: {resp.text[:200]}"}

    headers = resp.headers
    attempts = int(headers.get("x-export-attempts", "0") or 0)
    retries = int(headers.get("x-export-retry-count", "0") or 0)
    source = headers.get("x-export-source", "")
    source_db = headers.get("x-export-source-database", "")
    snapshot = headers.get("x-export-snapshot", "")

    reader = csv.DictReader(io.StringIO(resp.text))
    rows = list(reader)
    log(
        f"  响应元数据：source={source} source_db={source_db} "
        f"attempts={attempts} retries={retries} snapshot={snapshot} rows={len(rows)}"
    )
    log(f"  CSV 表头：{reader.fieldnames}")
    for line in resp.text.splitlines()[:3]:
        log("  CSV| " + line[:240])

    if retries < 1:
        return {"ok": False, "reason": "响应 X-Export-Retry-Count=0，冲突未命中首次尝试"}
    if attempts != retries + 1:
        return {"ok": False, "reason": f"attempts={attempts} 与 retries={retries} 不满足 attempts=retries+1"}
    if source != "replica":
        return {"ok": False, "reason": f"X-Export-Source={source!r} 不是 replica"}
    if len(rows) != args.rows:
        return {
            "ok": False,
            "reason": f"CSV 行数 {len(rows)} != 播种行数 {args.rows}（重试后快照数据应完整）",
        }
    bad = [r for r in rows if r.get("retry_count") != str(retries) or not r.get("source_database")]
    if bad:
        return {"ok": False, "reason": "CSV 内 source_database/retry_count 标记与响应头不一致"}
    if delta == 0:
        log("  注意：pg_stat_database.conflicts 增量为 0，请以应用日志中的 "
            "'conflict with recovery' 记录为最终证据")

    return {
        "ok": True,
        "attempts": attempts,
        "retries": retries,
        "rows": len(rows),
        "conflict_delta": delta,
        "snapshot": snapshot,
        "elapsed": elapsed,
        "source_db": source_db,
    }


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api-base-url", default=os.environ.get("API_BASE_URL", "http://localhost:8000"))
    p.add_argument(
        "--primary-dsn",
        default=os.environ.get(
            "PRIMARY_DSN",
            "postgresql://inspection:inspection_pw@localhost:15432/inspection",
        ),
    )
    p.add_argument(
        "--replica-dsn",
        default=os.environ.get(
            "REPLICA_DSN",
            "postgresql://inspection:inspection_pw@localhost:15433/inspection",
        ),
    )
    p.add_argument("--rows", type=int, default=int(os.environ.get("DEMO_CONFLICT_ROWS", "300000")),
                   help="冲突设备播种行数（越大查询窗口越宽，越容易命中冲突）")
    p.add_argument("--bait-rows", type=int, default=20000)
    p.add_argument("--rounds", type=int, default=5, help="冲突命中失败时的最大整轮重试次数")
    p.add_argument("--observe-timeout", type=float, default=15.0)
    p.add_argument("--request-timeout", type=float, default=90.0)
    return p.parse_args()


def main() -> int:
    args = parse_args()
    log("=" * 78)
    log("巡检导出 API —— 正常导出 + 真实备库 WAL 回放冲突重试演示")
    log(f"API: {args.api_base_url}")
    log(f"冲突设备: {CONFLICT_DEVICE} @ {CONFLICT_DATE}，播种 {args.rows} 行")

    primary = connect(args.primary_dsn, "主库 pg-primary")
    replica = connect(args.replica_dsn, "备库 pg-replica")
    api = httpx.Client(timeout=args.request_timeout)

    try:
        ensure_schema(primary)
        seed_normal(primary)
        seed_conflict_rows(primary, args.rows)

        demo_normal(api, args)

        for round_no in range(1, args.rounds + 1):
            result = one_conflict_round(args, primary, replica, api, round_no)
            if result["ok"]:
                log("=" * 78)
                log("演示成功 ✔ 真实回放冲突已触发，API 在总时限内重跑并交付完整 CSV：")
                log(
                    f"  取数库={result['source_db']} 尝试次数={result['attempts']} "
                    f"重试次数={result['retries']} CSV 行数={result['rows']} "
                    f"冲突计数增量={result['conflict_delta']} 耗时={result['elapsed']:.2f}s"
                )
                log(f"  成功快照={result['snapshot']}")
                log("DEMO_RESULT=SUCCESS")
                return 0
            log(f"本轮未达成：{result['reason']}")
            time.sleep(1.0)

        log("=" * 78)
        log("DEMO_RESULT=FAILED：多轮编排后仍未观测到“冲突→重试→成功”。")
        log("可尝试：增大 --rows（如 800000）、确认备库 max_standby_streaming_delay=0，"
            "并查看 app 容器日志中是否有 'conflict with recovery'。")
        return 1
    finally:
        api.close()
        primary.close()
        replica.close()


if __name__ == "__main__":
    sys.exit(main())
