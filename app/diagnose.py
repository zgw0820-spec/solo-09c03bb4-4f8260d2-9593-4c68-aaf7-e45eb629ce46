"""WAL 复制延迟诊断 API 的核心逻辑（只读、无写入、无状态）。

值班场景：新巡检明细已在主库提交，但备库导出迟迟看不到。本模块把延迟拆成
两个阶段分别确认：

1. **落盘阶段**：主库在诊断开始时刻“已落盘”的 WAL 位置
   （``pg_current_wal_flush_lsn()``）固定为本次诊断的**目标 LSN**。之后主库
   继续写入不会抬高目标——每次诊断只在开始时取一次目标。备库上
   ``pg_last_wal_receive_lsn()``（WAL 已接收并 fsync 到备库磁盘的位置）
   首次 ``>= 目标`` 的时刻，即“WAL 到达备库磁盘”的首次确认耗时。
2. **回放阶段**：备库 ``pg_last_wal_replay_lsn()``（已回放位置）首次
   ``>= 目标`` 的时刻，即“WAL 已回放”的首次确认耗时。

判定规则（每次诊断各自持有目标与单调时钟 deadline，并发互不影响；备库连接
断线重连只新建连接，**绝不重置 deadline**）：

- 回放首次确认到达目标 -> ``replayed``，立即返回（落盘必然也已确认）。
- 到总时限仍未回放确认，按**末次取样**分类：
  - 末次取样成功且落盘 LSN 已 >= 目标、回放 LSN < 目标 ->
    ``received_not_replayed``（WAL 到了磁盘但没回放，典型：回放被暂停/冲突/瓶颈）；
  - 末次取样成功但落盘 LSN < 目标 -> ``not_received``（WAL 还没到备库磁盘，
    典型：walreceiver/复制链路断开）；
  - 末次取样失败（连接错误/查询错误）-> ``undetermined``（无法判定），
    但此前已经确认的阶段（如落盘已到达）原样保留在响应中。

所有 SQL 均为只读状态函数；诊断不开启写事务、不写任何业务数据，原导出链路
（:mod:`app.export`）完全不受影响。
"""
from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import psycopg

from .config import Settings

logger = logging.getLogger("ie.diagnose")

#: 诊断结论状态码（同时作为响应 ``status`` 与 ``X-Diagnosis-Status`` 头）。
STATUS_REPLAYED = "replayed"
STATUS_RECEIVED_NOT_REPLAYED = "received_not_replayed"
STATUS_NOT_RECEIVED = "not_received"
STATUS_UNDETERMINED = "undetermined"

#: 主库目标位置：诊断开始时已 flush（落盘）的 WAL 末尾，附带 insert 位置供参考。
PRIMARY_TARGET_SQL = """
SELECT pg_current_wal_flush_lsn()::text AS flush_lsn,
       pg_current_wal_lsn()::text       AS insert_lsn
"""

#: 备库单次取样：是否恢复模式 + 落盘位置 + 回放位置（PG16 权威函数）。
REPLICA_SAMPLE_SQL = """
SELECT pg_is_in_recovery()               AS in_recovery,
       pg_last_wal_receive_lsn()::text   AS receive_lsn,
       pg_last_wal_replay_lsn()::text    AS replay_lsn
"""

Connector = Callable[..., Any]
Sleep = Callable[[float], None]
Monotonic = Callable[[], float]

#: 允许通过查询参数传入的时限/间隔的硬边界（核心层再夹一次，防止脚本直调越界）。
MIN_TIMEOUT_SECONDS = 0.1
MIN_INTERVAL_SECONDS = 0.02
MAX_INTERVAL_SECONDS = 10.0


class DiagnosticError(Exception):
    """诊断无法建立/配置错误。由 FastAPI 处理器转成统一 JSON 错误响应。

    注意：轮询过程中单次取样失败不属于本异常——那是“末次取样失败 ->
    undetermined”诊断结论的一部分；只有连目标都取不到、或观察对象不是备库
    这类无法开始诊断的问题才抛本异常。
    """

    def __init__(self, code: str, message: str, *, status_code: int = 503) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def parse_lsn(value: str | int | None) -> int | None:
    """把 PostgreSQL ``pg_lsn`` 文本（形如 ``0/16B3C80``）解析为可比较的 64 位整数。

    同时容忍已经是 int 的值与纯整数文本；NULL/空串返回 ``None``。
    """
    if value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    if "/" not in text:
        return int(text, 0)
    high_s, low_s = text.split("/", 1)
    return (int(high_s, 16) << 32) | int(low_s, 16)


def format_lsn(value: int) -> str:
    """把内部整数 LSN 还原为 PG 常见的 ``%X/%08X`` 文本（测试/展示用）。"""
    return f"{value >> 32:X}/{value & 0xFFFFFFFF:08X}"


def _clamp_timeout(settings: Settings, timeout_seconds: float | None) -> float:
    if timeout_seconds is None:
        value = settings.diag_timeout_seconds
    else:
        value = float(timeout_seconds)
    if not math.isfinite(value) or value <= 0:
        raise DiagnosticError(
            "invalid_diagnostic_timeout",
            f"诊断总时限必须是正数秒，收到：{timeout_seconds!r}",
            status_code=400,
        )
    return min(value, settings.diag_max_timeout_seconds)


def _clamp_interval(interval_seconds: float | None) -> float | None:
    if interval_seconds is None:
        return None  # 调用方回退到 settings 默认值
    value = float(interval_seconds)
    if not math.isfinite(value) or value <= 0:
        raise DiagnosticError(
            "invalid_diagnostic_interval",
            f"取样间隔必须是正数秒，收到：{interval_seconds!r}",
            status_code=400,
        )
    return min(max(value, MIN_INTERVAL_SECONDS), MAX_INTERVAL_SECONDS)


@dataclass
class StageState:
    """一个确认阶段（落盘 / 回放）的观测状态。"""

    target_int: int
    confirmed: bool = False
    #: 首次确认 ``lsn >= target`` 时，相对诊断开始的秒数（单调时钟）。
    confirmed_at_seconds: float | None = None
    confirmed_lsn: str | None = None
    #: 末次成功取样看到的 LSN 文本/整数。
    last_lsn: str | None = None
    last_lsn_int: int | None = None

    def lag_bytes_at_last(self) -> int | None:
        """末次取样时距目标还差多少字节（已到达则为 0；无样本为 None）。"""
        if self.last_lsn_int is None:
            return None
        return max(0, self.target_int - self.last_lsn_int)

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmed": self.confirmed,
            "confirmed_at_seconds": (
                round(self.confirmed_at_seconds, 3)
                if self.confirmed_at_seconds is not None
                else None
            ),
            "confirmed_lsn": self.confirmed_lsn,
            "last_lsn": self.last_lsn,
            "lag_bytes_at_last": self.lag_bytes_at_last(),
        }


@dataclass
class DiagnosisResult:
    """一次诊断的完整结论（:meth:`to_dict` 即 HTTP 响应体）。"""

    diagnosis_id: str
    status: str
    conclusion: str
    target_lsn: str
    target_lsn_int: int
    timeout_seconds: float
    poll_interval_seconds: float
    started_at_iso: str
    elapsed_seconds: float
    target_capture_seconds: float
    sample_count: int
    successful_sample_count: int
    failed_sample_count: int
    receive: StageState
    replay: StageState
    last_sample: dict[str, Any]
    sample_trace: list[dict[str, Any]] = field(default_factory=list)
    primary_info: dict[str, Any] = field(default_factory=dict)
    replica_info: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "diagnosis_id": self.diagnosis_id,
            "status": self.status,
            "conclusion": self.conclusion,
            "target": {
                "lsn": self.target_lsn,
                "lsn_int": self.target_lsn_int,
                "captured_at_seconds": round(self.target_capture_seconds, 3),
            },
            "primary": self.primary_info,
            "replica": self.replica_info,
            "timing": {
                "started_at": self.started_at_iso,
                "timeout_seconds": self.timeout_seconds,
                "poll_interval_seconds": self.poll_interval_seconds,
                "elapsed_seconds": round(self.elapsed_seconds, 3),
                "sample_count": self.sample_count,
                "successful_sample_count": self.successful_sample_count,
                "failed_sample_count": self.failed_sample_count,
            },
            "stages": {
                "received_to_disk": self.receive.to_dict(),
                "replayed": self.replay.to_dict(),
            },
            "last_sample": self.last_sample,
            "sample_trace": self.sample_trace,
        }


def _dsn_host(dsn: str) -> str:
    """从 DSN 中提取 ``host:port/db`` 用于回显（不含用户名/密码）。"""
    try:
        from urllib.parse import urlparse

        parsed = urlparse(dsn)
        if not parsed.hostname:
            return "<unparseable-dsn>"
        port = f":{parsed.port}" if parsed.port else ""
        db = parsed.path.lstrip("/")
        return f"{parsed.hostname}{port}/{db}" if db else f"{parsed.hostname}{port}"
    except Exception:  # noqa: BLE001 - 仅用于展示
        return "<unparseable-dsn>"


def _capture_primary_target(
    *,
    settings: Settings,
    connector: Connector,
    monotonic: Monotonic,
) -> tuple[str, int, str | None, float]:
    """在诊断开始时向主库取一次“已落盘 WAL 位置”作为固定目标。

    返回 ``(flush_lsn_text, flush_lsn_int, insert_lsn_text, 耗时秒)``。
    主库不可达或查询失败 -> :class:`DiagnosticError`（无法固定目标，诊断不开始）。
    """
    cap_started = monotonic()
    conn: Any = None
    try:
        try:
            conn = connector(
                settings.diag_primary_dsn,
                application_name="ie-diag-primary",
                autocommit=True,
                connect_timeout=max(1, int(settings.diag_connect_timeout_seconds)),
            )
            row = conn.execute(PRIMARY_TARGET_SQL).fetchone()
        except Exception as exc:  # noqa: BLE001 - 统一为诊断建立失败
            raise DiagnosticError(
                "diagnostic_target_unavailable",
                "无法连接主库获取诊断开始时已落盘的 WAL 位置"
                f"（{settings.diag_primary_label} / {_dsn_host(settings.diag_primary_dsn)}）："
                f"{str(exc).strip().splitlines()[0][:300]}。"
                "诊断需要主库起始 LSN 作为固定目标，本次未开始轮询；请检查 DIAG_PRIMARY_DSN。",
                status_code=503,
            ) from exc

        flush_text = str(row[0])
        insert_text = str(row[1]) if row[1] is not None else None
        target_int = parse_lsn(flush_text)
        if target_int is None:
            raise DiagnosticError(
                "diagnostic_target_unavailable",
                f"主库返回的 WAL flush 位置无法解析：{flush_text!r}",
                status_code=502,
            )
        return flush_text, target_int, insert_text, monotonic() - cap_started
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                logger.warning("closing primary diagnostic connection failed", exc_info=True)


_CONCLUSIONS = {
    STATUS_REPLAYED: (
        "目标 WAL 已在备库落盘并首次确认回放到达目标，诊断结束；"
        "诊断开始前已提交的巡检明细所需 WAL 均已回放，备库导出应当可以查到。"
    ),
    STATUS_RECEIVED_NOT_REPLAYED: (
        "到期前目标 WAL 已首次确认落盘到备库磁盘（receive_lsn >= 目标），"
        "但回放位置始终未追上目标（replay_lsn < 目标）。"
        "判定：WAL 已到备库磁盘（落盘阶段通过）但尚未回放——优先排查备库回放是否"
        "被暂停（是否执行过 pg_wal_replay_pause()）、是否有长查询/回放冲突、"
        "或备库 CPU/IO 回放瓶颈。"
    ),
    STATUS_NOT_RECEIVED: (
        "到期前末次成功取样显示备库落盘位置仍低于目标（receive_lsn < 目标）。"
        "判定：WAL 尚未到达备库磁盘（落盘阶段未通过）——排查备库 walreceiver 是否"
        "在运行、流复制连接/复制槽是否 active、网络与主库 walsender（复制很可能已断开）。"
    ),
    STATUS_UNDETERMINED: (
        "无法判定：末次取样失败，不能按末次取样判断当前处于“未落盘”还是"
        "“已落盘未回放”；此前已确认的阶段已在 stages 中保留。"
        "请检查备库连接后重新发起诊断。"
    ),
}


def diagnose_replication(
    *,
    settings: Settings,
    timeout_seconds: float | None = None,
    poll_interval_seconds: float | None = None,
    connector: Connector = psycopg.connect,
    sleep: Sleep = time.sleep,
    monotonic: Monotonic = time.monotonic,
    diagnosis_id: str | None = None,
) -> DiagnosisResult:
    """执行一次 WAL 复制两阶段诊断，返回 :class:`DiagnosisResult`。

    每次调用都有独立的 ``target`` 与 ``deadline``（= 本次开始时刻 + 总时限）；
    轮询中备库连接断开会在下一轮重连，但 deadline 不延长、不重置。
    """
    timeout = _clamp_timeout(settings, timeout_seconds)
    interval = _clamp_interval(poll_interval_seconds)
    if interval is None:
        interval = settings.diag_poll_interval_seconds
    interval = min(interval, timeout)  # 间隔不必大于总时限

    diag_id = diagnosis_id or uuid.uuid4().hex
    started = monotonic()
    started_iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    deadline = started + timeout

    logger.info(
        "diagnosis %s start: timeout=%.3fs interval=%.3fs replica=%s primary=%s",
        diag_id,
        timeout,
        interval,
        settings.source_label,
        settings.diag_primary_label,
    )

    # 1) 固定本次诊断的目标：主库开始时已落盘的 WAL 位置（只取这一次）。
    target_lsn, target_int, primary_insert_lsn, target_capture_seconds = (
        _capture_primary_target(
            settings=settings, connector=connector, monotonic=monotonic
        )
    )

    receive = StageState(target_int=target_int)
    replay = StageState(target_int=target_int)

    trace: list[dict[str, Any]] = []
    ok_count = 0
    fail_count = 0
    last_sample: dict[str, Any] = {
        "ok": False,
        "at_seconds": None,
        "in_recovery": None,
        "receive_lsn": None,
        "replay_lsn": None,
        "error": "尚未取样",
    }

    conn: Any = None

    def close_replica_conn() -> None:
        nonlocal conn
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                logger.warning("closing diagnostic replica connection failed", exc_info=True)
            conn = None

    try:
        while True:
            now = monotonic()
            if now >= deadline:
                break

            sample_elapsed: float | None = None
            try:
                if conn is None or getattr(conn, "closed", False):
                    remaining = max(0.0, deadline - monotonic())
                    connect_timeout = max(
                        1,
                        min(
                            int(settings.diag_connect_timeout_seconds),
                            int(math.ceil(remaining)),
                        ),
                    )
                    conn = connector(
                        settings.dsn,
                        application_name="ie-diag-replica",
                        autocommit=True,
                        connect_timeout=connect_timeout,
                    )

                # 语句超时取“剩余总预算”与单次上限的较小值，保证取样不会拖过 deadline。
                remaining_ms = max(1, int((deadline - monotonic()) * 1000))
                stmt_ms = min(
                    settings.diag_sample_statement_timeout_ms, remaining_ms
                )
                conn.execute(
                    "SELECT set_config('statement_timeout', %s, false)",
                    (str(stmt_ms),),
                )
                row = conn.execute(REPLICA_SAMPLE_SQL).fetchone()
                sample_at = monotonic()
                sample_elapsed = sample_at - started

                in_recovery = bool(row[0])
                receive_text = str(row[1]) if row[1] is not None else None
                replay_text = str(row[2]) if row[2] is not None else None
                receive_int = parse_lsn(receive_text)
                replay_int = parse_lsn(replay_text)

                if not in_recovery:
                    # 观察对象不是备库（DSN 指错/故障转移到主库）：这不是延迟结论，
                    # 而是配置错误，直接交给 API 层返回 503。
                    raise DiagnosticError(
                        "observed_not_standby",
                        "诊断观察的数据库 pg_is_in_recovery()=false（是主库而非流复制"
                        f"备库，{settings.source_label} / {_dsn_host(settings.dsn)}）；"
                        "请把 EXPORT_DB_DSN 指向备库后重试。",
                        status_code=503,
                    )

                ok_count += 1
                attempt_seq = ok_count + fail_count
                last_sample = {
                    "ok": True,
                    "at_seconds": round(sample_elapsed, 3),
                    "in_recovery": True,
                    "receive_lsn": receive_text,
                    "replay_lsn": replay_text,
                    "receive_lsn_int": receive_int,
                    "replay_lsn_int": replay_int,
                    "lag_bytes_receive": (
                        max(0, target_int - receive_int)
                        if receive_int is not None
                        else None
                    ),
                    "lag_bytes_replay": (
                        max(0, target_int - replay_int)
                        if replay_int is not None
                        else None
                    ),
                    "error": None,
                }
                trace.append(
                    {
                        "seq": attempt_seq,
                        "elapsed_seconds": round(sample_elapsed, 3),
                        "ok": True,
                        "receive_lsn": receive_text,
                        "replay_lsn": replay_text,
                    }
                )

                # 更新“首次确认到达目标”的时间戳（只记第一次）。
                if (
                    not receive.confirmed
                    and receive_int is not None
                    and receive_int >= target_int
                ):
                    receive.confirmed = True
                    receive.confirmed_at_seconds = sample_elapsed
                    receive.confirmed_lsn = receive_text
                    logger.info(
                        "diagnosis %s: WAL received to replica disk at t=%.3fs "
                        "lsn=%s target=%s",
                        diag_id,
                        sample_elapsed,
                        receive_text,
                        target_lsn,
                    )
                if (
                    not replay.confirmed
                    and replay_int is not None
                    and replay_int >= target_int
                ):
                    replay.confirmed = True
                    replay.confirmed_at_seconds = sample_elapsed
                    replay.confirmed_lsn = replay_text
                    logger.info(
                        "diagnosis %s: WAL replayed on replica at t=%.3fs "
                        "lsn=%s target=%s",
                        diag_id,
                        sample_elapsed,
                        replay_text,
                        target_lsn,
                    )

                # 末次位置始终刷新（LSN 单调，供到期分类与 lag 展示）。
                receive.last_lsn = receive_text
                receive.last_lsn_int = receive_int
                replay.last_lsn = replay_text
                replay.last_lsn_int = replay_int

                # 回放已确认 -> 需求要求立即返回，不再继续取样/等待。
                if replay.confirmed:
                    return _build_result(
                        diag_id=diag_id,
                        status=STATUS_REPLAYED,
                        conclusion=_CONCLUSIONS[STATUS_REPLAYED],
                        started_iso=started_iso,
                        started=started,
                        monotonic=monotonic,
                        timeout=timeout,
                        interval=interval,
                        target_lsn=target_lsn,
                        target_int=target_int,
                        target_capture_seconds=target_capture_seconds,
                        sample_count=ok_count + fail_count,
                        ok_count=ok_count,
                        fail_count=fail_count,
                        receive=receive,
                        replay=replay,
                        last_sample=last_sample,
                        trace=trace,
                        primary_insert_lsn=primary_insert_lsn,
                        settings=settings,
                    )

            except DiagnosticError:
                # 配置性错误（观察到主库）不参与“末次取样失败”分类，直接上抛。
                close_replica_conn()
                raise
            except Exception as exc:  # noqa: BLE001 - 单次取样失败要记录并在后续轮重连
                fail_count += 1
                err_text = str(exc).strip().splitlines()[0][:300]
                at = sample_elapsed if sample_elapsed is not None else (
                    monotonic() - started
                )
                last_sample = {
                    "ok": False,
                    "at_seconds": round(at, 3),
                    "in_recovery": None,
                    "receive_lsn": None,
                    "replay_lsn": None,
                    "error": f"{type(exc).__name__}: {err_text}",
                }
                trace.append(
                    {
                        "seq": ok_count + fail_count,
                        "elapsed_seconds": round(at, 3),
                        "ok": False,
                        "error": last_sample["error"],
                    }
                )
                logger.warning(
                    "diagnosis %s sample failed at t=%.3fs (deadline preserved): %s",
                    diag_id,
                    at,
                    last_sample["error"],
                )
                # 连接可能已坏：关闭，下一轮用同一 deadline 重新连接（不重新计时）。
                close_replica_conn()

            # 按间隔节流；等待不得越过本次诊断的 deadline。
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(min(interval, remaining))
    finally:
        close_replica_conn()

    # 2) 到期仍未确认回放：按末次取样分类。
    if not last_sample.get("ok"):
        status = STATUS_UNDETERMINED
    elif (
        receive.last_lsn_int is not None
        and receive.last_lsn_int >= target_int
    ):
        status = STATUS_RECEIVED_NOT_REPLAYED
    else:
        status = STATUS_NOT_RECEIVED

    result = _build_result(
        diag_id=diag_id,
        status=status,
        conclusion=_CONCLUSIONS[status],
        started_iso=started_iso,
        started=started,
        monotonic=monotonic,
        timeout=timeout,
        interval=interval,
        target_lsn=target_lsn,
        target_int=target_int,
        target_capture_seconds=target_capture_seconds,
        sample_count=ok_count + fail_count,
        ok_count=ok_count,
        fail_count=fail_count,
        receive=receive,
        replay=replay,
        last_sample=last_sample,
        trace=trace,
        primary_insert_lsn=primary_insert_lsn,
        settings=settings,
    )
    logger.info(
        "diagnosis %s finished: status=%s elapsed=%.3fs samples=%d ok=%d fail=%d "
        "receive_confirmed=%s replay_confirmed=%s",
        diag_id,
        status,
        result.elapsed_seconds,
        result.sample_count,
        ok_count,
        fail_count,
        receive.confirmed_at_seconds,
        replay.confirmed_at_seconds,
    )
    return result


def _build_result(
    *,
    diag_id: str,
    status: str,
    conclusion: str,
    started_iso: str,
    started: float,
    monotonic: Monotonic,
    timeout: float,
    interval: float,
    target_lsn: str,
    target_int: int,
    target_capture_seconds: float,
    sample_count: int,
    ok_count: int,
    fail_count: int,
    receive: StageState,
    replay: StageState,
    last_sample: dict[str, Any],
    trace: list[dict[str, Any]],
    primary_insert_lsn: str | None,
    settings: Settings,
) -> DiagnosisResult:
    return DiagnosisResult(
        diagnosis_id=diag_id,
        status=status,
        conclusion=conclusion,
        target_lsn=target_lsn,
        target_lsn_int=target_int,
        timeout_seconds=timeout,
        poll_interval_seconds=interval,
        started_at_iso=started_iso,
        elapsed_seconds=max(0.0, monotonic() - started),
        target_capture_seconds=target_capture_seconds,
        sample_count=sample_count,
        successful_sample_count=ok_count,
        failed_sample_count=fail_count,
        receive=receive,
        replay=replay,
        last_sample=last_sample,
        sample_trace=trace,
        primary_info={
            "label": settings.diag_primary_label,
            "dsn_host": _dsn_host(settings.diag_primary_dsn),
            "insert_lsn": primary_insert_lsn,
        },
        replica_info={
            "label": settings.source_label,
            "dsn_host": _dsn_host(settings.dsn),
            "in_recovery": last_sample.get("in_recovery"),
        },
    )
