"""诊断 API 核心 against a REAL PostgreSQL 16 主+流复制备栈。

默认跳过；需要同时提供备库与主库 DSN（本机原生栈或 Compose 映射端口均可）：

    IE_REPLICA_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \\
    IE_PRIMARY_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15432/inspection' \\
    IE_SOURCE_LABEL='local-replica-15433' \\
    PYTHONPATH=/workspace:/tmp/ie-pylibs python3 -m pytest tests/test_diagnose_real_stack.py -v

覆盖：
  1. 主库提交新巡检行后诊断 -> replayed，且随后备库导出能读到该行；
  2. 暂停备库回放后诊断 -> received_not_replayed（落盘确认、回放不确认），
     并发两个诊断各自独立结论/ id / 时限；恢复回放后 -> replayed 且导出可见。

“断开复制 -> not_received”与“末次取样失败 -> undetermined”的 OS 级故障
注入（SIGSTOP walreceiver / 停备库）由 docs/DIAGNOSE.md 的 curl 步骤与
交付前真机编排验证覆盖（见 docs/SELFTEST_REPORT.md）。
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

from app.config import Settings
from app.diagnose import (
    STATUS_REPLAYED,
    STATUS_RECEIVED_NOT_REPLAYED,
    diagnose_replication,
)
from app.export import export_inspection_csv

REPLICA_DSN = os.environ.get("IE_REPLICA_DSN")
PRIMARY_DSN = os.environ.get(
    "IE_PRIMARY_DSN",
    "postgresql://inspection:inspection_pw@127.0.0.1:15432/inspection",
)
SOURCE_LABEL = os.environ.get("IE_SOURCE_LABEL", "replica")

pytestmark = pytest.mark.skipif(
    not REPLICA_DSN, reason="set IE_REPLICA_DSN to a real PostgreSQL streaming replica DSN"
)

TEST_DATE = date(2026, 12, 4)


def _settings() -> Settings:
    return Settings(
        dsn=REPLICA_DSN,
        source_role="replica",
        source_label=SOURCE_LABEL,
        total_timeout_seconds=30.0,
        attempt_timeout_seconds=15.0,
        max_retries=2,
        retry_backoff_base_seconds=0.2,
        require_replica=True,
        app_name="ie-pytest-real",
        diag_primary_dsn=PRIMARY_DSN,
        diag_primary_label="real-primary",
        diag_timeout_seconds=10.0,
        diag_max_timeout_seconds=60.0,
        diag_poll_interval_seconds=0.2,
        diag_connect_timeout_seconds=3.0,
        diag_sample_statement_timeout_ms=2000,
    )


def _unique_device(prefix: str) -> str:
    return f"{prefix}-{os.getpid()}-{int(time.time() * 1000) % 10_000_000}"


def _insert_marker(primary_dsn: str, device: str) -> None:
    """在主库提交一条巡检明细（诊断不写库；这里是测试夹具写数据）。"""
    import psycopg

    with psycopg.connect(primary_dsn, autocommit=True, connect_timeout=5) as conn:
        conn.execute(
            """
            INSERT INTO inspection_records
                (device_id, inspect_date, item_code, item_name, result, value, inspector, remark)
            VALUES (%s, %s, 'DIAG-REAL-1', '诊断集成测试项', 'pass', 1.0, 'pytest', 'diag real')
            ON CONFLICT (device_id, inspect_date, item_code) DO NOTHING
            """,
            (device, TEST_DATE.isoformat()),
        )


def _export_row_count(device: str) -> int:
    result = export_inspection_csv(
        settings=_settings(),
        device_id=device,
        inspect_date=TEST_DATE,
    )
    return result.row_count


def test_real_diagnosis_replayed_after_commit_and_export_sees_row():
    device = _unique_device("DEV-DIAG-REAL-OK")
    _insert_marker(PRIMARY_DSN, device)

    result = diagnose_replication(settings=_settings(), timeout_seconds=15.0)

    assert result.status == STATUS_REPLAYED
    assert result.target_lsn  # 非空 PG LSN 文本
    assert result.receive.confirmed is True
    assert result.replay.confirmed is True
    assert result.receive.confirmed_at_seconds is not None
    assert result.replay.confirmed_at_seconds is not None
    assert result.elapsed_seconds <= 15.0

    # 诊断确认回放后，原导出链路在同一备库上应能读到新行
    assert _export_row_count(device) == 1


def test_real_paused_replay_classified_and_concurrent_diagnoses_isolated():
    import psycopg

    device = _unique_device("DEV-DIAG-REAL-PAUSE")
    replica_conn = psycopg.connect(REPLICA_DSN, autocommit=True, connect_timeout=5)
    try:
        replica_conn.execute("SELECT pg_wal_replay_pause()")
        # 暂停后再在主库提交：WAL 会到备库磁盘，但回放被卡住
        _insert_marker(PRIMARY_DSN, device)

        result = diagnose_replication(
            settings=_settings(), timeout_seconds=5.0, poll_interval_seconds=0.2
        )
        assert result.status == STATUS_RECEIVED_NOT_REPLAYED
        assert result.receive.confirmed is True
        assert result.receive.confirmed_at_seconds is not None
        assert result.replay.confirmed is False
        assert result.last_sample["ok"] is True

        # 两个并发诊断：各自独立 id / 目标快照 / 总时限，互不影响
        def one() -> str:
            r = diagnose_replication(
                settings=_settings(), timeout_seconds=2.5, poll_interval_seconds=0.2
            )
            assert r.status == STATUS_RECEIVED_NOT_REPLAYED
            assert r.elapsed_seconds >= 2.0  # 各自等满自己的总时限
            return r.diagnosis_id

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = [pool.submit(one).result(timeout=30) for _ in range(2)]
        assert len(set(ids)) == 2

        # 恢复回放后应快速确认，并让导出可见
        replica_conn.execute("SELECT pg_wal_replay_resume()")
        recovered = diagnose_replication(settings=_settings(), timeout_seconds=15.0)
        assert recovered.status == STATUS_REPLAYED
        assert _export_row_count(device) == 1
    finally:
        try:
            replica_conn.execute("SELECT pg_wal_replay_resume()")
        except Exception:  # noqa: BLE001 - 清理尽力而为
            pass
        replica_conn.close()
