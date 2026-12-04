"""运行配置：全部来自环境变量，容器与本地自测共用同一套代码。"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


@dataclass(frozen=True)
class Settings:
    #: 备库连接串。默认指向 Compose 网络里的 pg-replica。
    dsn: str
    #: 对外标明的取数角色（固定 replica，不允许故障转移到主库）。
    source_role: str
    #: CSV / 响应头中标明的取数库标识（容器服务名或 host:port）。
    source_label: str
    #: 本次 HTTP 请求的总时限（秒），所有重试共享。
    total_timeout_seconds: float
    #: 单次尝试的 statement_timeout 上限（秒）；实际取 min(剩余总时限, 此值)。
    attempt_timeout_seconds: float
    #: 最多重跑次数（仅回放冲突触发）；总尝试数 = max_retries + 1。
    max_retries: int
    #: 重试退避基数（秒），按已重试次数线性增长，封顶 1s，且不越过总时限。
    retry_backoff_base_seconds: float
    #: 为 True 时，若连接的数据库 pg_is_in_recovery()=false 则拒绝导出，
    #: 从机制上保证平时不占用主库。
    require_replica: bool
    #: 数据库连接 application_name，便于在 pg_stat_activity 中识别/配合演示。
    app_name: str
    #: 诊断 API 获取“主库起始已落盘 WAL 位置”所用的主库连接串（只读一条状态查询）。
    diag_primary_dsn: str = "postgresql://inspection:inspection_pw@pg-primary:5432/inspection"
    #: 诊断目标位置所在主库的展示标识（响应里回显，便于值班员核对）。
    diag_primary_label: str = "pg-primary"
    #: 单次诊断的默认总时限（秒）；每次诊断独立计算 deadline，重连不重置。
    diag_timeout_seconds: float = 10.0
    #: 诊断允许通过 ?timeout= 传入的总时限上限（秒），防止长轮询占用线程。
    diag_max_timeout_seconds: float = 60.0
    #: 备库取样轮询间隔（秒）。
    diag_poll_interval_seconds: float = 0.25
    #: 诊断取样连接的 connect_timeout（秒，libpq 取整秒）。
    diag_connect_timeout_seconds: float = 3.0
    #: 单次取样语句的 statement_timeout 上限（毫秒）；实际取剩余总预算。
    diag_sample_statement_timeout_ms: int = 2000


def load_settings() -> Settings:
    return Settings(
        dsn=os.environ.get(
            "EXPORT_DB_DSN",
            "postgresql://inspection:inspection_pw@pg-replica:5432/inspection",
        ),
        source_role=os.environ.get("EXPORT_SOURCE_ROLE", "replica"),
        source_label=os.environ.get("EXPORT_SOURCE_LABEL", "pg-replica"),
        total_timeout_seconds=_env_float("EXPORT_TOTAL_TIMEOUT_SECONDS", 30.0),
        attempt_timeout_seconds=_env_float("EXPORT_ATTEMPT_TIMEOUT_SECONDS", 15.0),
        max_retries=_env_int("EXPORT_MAX_RETRIES", 2),
        retry_backoff_base_seconds=_env_float("EXPORT_RETRY_BACKOFF_BASE_SECONDS", 0.2),
        require_replica=_env_bool("EXPORT_REQUIRE_REPLICA", True),
        app_name=os.environ.get("EXPORT_APP_NAME", "ie-export-api"),
        diag_primary_dsn=os.environ.get(
            "DIAG_PRIMARY_DSN",
            "postgresql://inspection:inspection_pw@pg-primary:5432/inspection",
        ),
        diag_primary_label=os.environ.get("DIAG_PRIMARY_LABEL", "pg-primary"),
        diag_timeout_seconds=_env_float("DIAG_TIMEOUT_SECONDS", 10.0),
        diag_max_timeout_seconds=_env_float("DIAG_MAX_TIMEOUT_SECONDS", 60.0),
        diag_poll_interval_seconds=_env_float("DIAG_POLL_INTERVAL_SECONDS", 0.25),
        diag_connect_timeout_seconds=_env_float("DIAG_CONNECT_TIMEOUT_SECONDS", 3.0),
        diag_sample_statement_timeout_ms=_env_int(
            "DIAG_SAMPLE_STATEMENT_TIMEOUT_MS", 2000
        ),
    )
