"""巡检明细导出核心逻辑。

关键约定（对应需求）：
1. 默认且只从流复制备库取数；``require_replica`` 打开时会校验
   ``pg_is_in_recovery()``，连到主库直接拒绝，不做主库故障转移。
2. 每次尝试都在一个 ``REPEATABLE READ READ ONLY`` 事务里完成，
   开头取 ``pg_current_snapshot()``，整份 CSV 的所有行来自同一个数据库快照。
3. 只有当查询被备库 WAL 回放取消
   （PostgreSQL: ``canceling statement due to conflict with recovery``，
   SQLSTATE ``40001``）时才重跑；重跑共享本次请求的总时限。
4. 语句超时（``57014``）、连接错误、其它查询错误一律直接报错，不重试。
5. CSV 在内存中完整生成后才作为 HTTP 响应返回；任何中途失败都只返回 JSON
   错误，绝不会交付半份文件。CSV 末尾两列 ``source_database`` /
   ``retry_count`` 标明取数库与重试次数，响应头同样携带这些元数据。
"""
from __future__ import annotations

import csv
import io
import logging
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

import psycopg

from .config import Settings
from .errors import ExportError

logger = logging.getLogger("ie.export")

#: 业务明细列（顺序即 CSV 列顺序）。
BUSINESS_COLUMNS: list[str] = [
    "device_id",
    "inspect_date",
    "item_code",
    "item_name",
    "result",
    "value",
    "inspector",
    "remark",
    "created_at",
]
#: 自描述元数据列：取数库标识 + 本次成功前的重试次数。
METADATA_COLUMNS: list[str] = ["source_database", "retry_count"]
CSV_COLUMNS: list[str] = BUSINESS_COLUMNS + METADATA_COLUMNS

#: 备库 WAL 回放冲突取消的权威报错文本（PostgreSQL 源码 ereport）。
RECOVERY_CONFLICT_MARKER = "conflict with recovery"

#: 巡检明细查询。inspect_date 以 date 参数绑定，杜绝 SQL 拼接。
SELECT_SQL = """
SELECT device_id,
       inspect_date::text AS inspect_date,
       item_code,
       item_name,
       result,
       value::text AS value,
       inspector,
       remark,
       created_at::text AS created_at
FROM inspection_records
WHERE device_id = %s
  AND inspect_date = %s
ORDER BY item_code
"""

Connector = Callable[..., Any]
Sleep = Callable[[float], None]
Monotonic = Callable[[], float]


@dataclass(frozen=True)
class ExportResult:
    csv_bytes: bytes
    filename: str
    source_role: str
    source_label: str
    attempts: int
    retries: int
    snapshot: str
    row_count: int
    columns: list[str]


def classify_db_error(exc: BaseException) -> str:
    """把数据库异常归类为 ``recovery_conflict`` / ``timeout`` / ``other``。

    判定以报错文本中的 recovery-conflict 标记为准（最精确），SQLSTATE 作为
    辅助证据。SQLSTATE 40001（序列化失败）若不带回放冲突文本，不算可重试的
    备库回放冲突——严格满足“只有被 WAL 回放取消才重跑”。
    """
    sqlstate = getattr(exc, "sqlstate", None)
    message = str(exc).lower()

    if RECOVERY_CONFLICT_MARKER in message:
        return "recovery_conflict"
    if sqlstate == "57014" or "statement timeout" in message:
        return "timeout"
    if sqlstate in {"08000", "08003", "08006", "57P01", "57P02", "57P03"}:
        # 连接/备库重启类错误：按需求属于“其他查询错误”，不做静默重试。
        return "connection"
    return "other"


def _build_filename(device_id: str, inspect_date: date) -> str:
    return f"inspection_detail_{device_id}_{inspect_date.isoformat()}.csv"


def _run_attempt(
    conn: Any,
    *,
    settings: Settings,
    device_id: str,
    inspect_date: date,
    retries: int,
    statement_timeout_ms: int,
) -> ExportResult:
    """在单个 REPEATABLE READ 只读事务中完成一次完整导出。

    成功则返回完整 CSV 字节；任何异常向上抛（由调用方统一回滚/分类）。
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)

    # autocommit=True 的连接上显式开启只读可重复读事务 => 整次读取同一快照。
    conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    snapshot: str | None = None
    try:
        # set_config(..., is_local=>true)：超时只在本事务内生效。
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (str(statement_timeout_ms),),
        )
        snap_row = conn.execute(
            "SELECT pg_current_snapshot()::text, pg_is_in_recovery()"
        ).fetchone()
        snapshot = str(snap_row[0])
        in_recovery = bool(snap_row[1])

        if settings.require_replica and not in_recovery:
            raise ExportError(
                "not_on_replica",
                "当前连接的数据库 pg_is_in_recovery()=false（是主库而非流复制备库）；"
                "为避免导出占用主库，本次请求被拒绝。请检查 EXPORT_DB_DSN 是否指向备库。",
                status_code=503,
            )

        cur = conn.execute(SELECT_SQL, (device_id, inspect_date))
        row_count = 0
        while True:
            batch = cur.fetchmany(5000)
            if not batch:
                break
            for row in batch:
                # 业务列 + 取数库 + 本次成功前的重试次数。
                writer.writerow([*row, settings.source_label, retries])
                row_count += 1
        conn.execute("COMMIT")
    except Exception:
        # 尽力结束失败事务；真正的分类/重试决策在调用方。
        try:
            conn.execute("ROLLBACK")
        except Exception:  # noqa: BLE001 - 回滚失败不应掩盖原始错误
            logger.warning("ROLLBACK failed after export attempt error", exc_info=True)
        raise

    csv_bytes = buffer.getvalue().encode("utf-8")
    logger.info(
        "export attempt succeeded: device=%s date=%s rows=%d retries=%d snapshot=%s bytes=%d",
        device_id,
        inspect_date.isoformat(),
        row_count,
        retries,
        snapshot,
        len(csv_bytes),
    )
    return ExportResult(
        csv_bytes=csv_bytes,
        filename=_build_filename(device_id, inspect_date),
        source_role=settings.source_role,
        source_label=settings.source_label,
        attempts=retries + 1,
        retries=retries,
        snapshot=snapshot or "",
        row_count=row_count,
        columns=list(CSV_COLUMNS),
    )


def export_inspection_csv(
    *,
    settings: Settings,
    device_id: str,
    inspect_date: date,
    connector: Connector = psycopg.connect,
    sleep: Sleep = time.sleep,
    monotonic: Monotonic = time.monotonic,
) -> ExportResult:
    """执行带总时限与“仅回放冲突重试”策略的导出，成功返回完整结果。

    失败时抛 :class:`ExportError`；调用方（路由）负责转成错误响应。
    """
    deadline = monotonic() + settings.total_timeout_seconds
    attempts_started = 0
    retries_used = 0
    conn: Any = None

    try:
        try:
            conn = connector(
                settings.dsn,
                application_name=settings.app_name,
                autocommit=True,
                connect_timeout=min(10, max(1, int(settings.total_timeout_seconds))),
            )
        except Exception as exc:  # noqa: BLE001 - 连接失败统一为结构化导出错误
            raise ExportError(
                "database_error",
                f"无法连接取数备库（{settings.source_label}）：{exc}",
                status_code=500,
            ) from exc

        while True:
            attempts_started += 1
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ExportError(
                    "deadline_exceeded",
                    f"本次导出总时限 {settings.total_timeout_seconds:g}s 已耗尽，"
                    f"共发起 {attempts_started - 1} 次重试。",
                    status_code=504,
                    attempts=attempts_started - 1,
                    retries=retries_used,
                )

            # 单次语句超时 = 剩余总预算与单尝试上限的较小值，保证不会超总时限。
            statement_timeout_ms = max(
                1, int(min(remaining, settings.attempt_timeout_seconds) * 1000)
            )

            try:
                return _run_attempt(
                    conn,
                    settings=settings,
                    device_id=device_id,
                    inspect_date=inspect_date,
                    retries=retries_used,
                    statement_timeout_ms=statement_timeout_ms,
                )
            except ExportError as exc:
                # 配置性/保护性错误（如连到主库）不重试。
                exc.attempts = attempts_started
                exc.retries = retries_used
                raise
            except Exception as exc:  # noqa: BLE001 - 统一分类后决定重试或报错
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    logger.warning("connection rollback failed", exc_info=True)

                kind = classify_db_error(exc)
                sqlstate = getattr(exc, "sqlstate", None)
                logger.warning(
                    "export attempt %d failed: kind=%s sqlstate=%s error=%s",
                    attempts_started,
                    kind,
                    sqlstate,
                    str(exc).strip().splitlines()[0][:300],
                )

                if kind != "recovery_conflict":
                    if kind == "timeout":
                        raise ExportError(
                            "query_timeout",
                            f"导出查询超时（本次语句时限 {statement_timeout_ms / 1000:g}s，"
                            f"总时限 {settings.total_timeout_seconds:g}s）：{exc}",
                            status_code=504,
                            attempts=attempts_started,
                            retries=retries_used,
                        ) from exc
                    raise ExportError(
                        "database_error",
                        f"导出查询失败（{kind}，SQLSTATE={sqlstate or '?'}）：{exc}",
                        status_code=500,
                        attempts=attempts_started,
                        retries=retries_used,
                    ) from exc

                # —— 唯一允许重试的情形：备库 WAL 回放取消 ——
                if retries_used >= settings.max_retries:
                    raise ExportError(
                        "recovery_conflict_retries_exhausted",
                        f"备库 WAL 回放冲突连续取消查询，已重跑 {retries_used} 次"
                        f"（上限 {settings.max_retries}）仍未成功：{exc}",
                        status_code=503,
                        attempts=attempts_started,
                        retries=retries_used,
                    ) from exc

                if monotonic() >= deadline:
                    raise ExportError(
                        "deadline_exceeded",
                        "回放冲突后已无剩余总时限用于重跑。",
                        status_code=504,
                        attempts=attempts_started,
                        retries=retries_used,
                    ) from exc

                retries_used += 1
                backoff = min(
                    settings.retry_backoff_base_seconds * retries_used, 1.0
                )
                backoff = min(backoff, max(0.0, deadline - monotonic()))
                logger.info(
                    "recovery conflict detected on replica; retrying within total "
                    "deadline: retry=%d/%d next_attempt=%d backoff=%.3fs",
                    retries_used,
                    settings.max_retries,
                    attempts_started + 1,
                    backoff,
                )
                sleep(backoff)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                logger.warning("closing export connection failed", exc_info=True)
