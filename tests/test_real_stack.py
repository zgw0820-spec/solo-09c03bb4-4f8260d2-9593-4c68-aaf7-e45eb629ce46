""" against a REAL PostgreSQL 16 streaming replica.

默认跳过；本地原生主备栈或 Docker Compose 起来后：
    IE_REPLICA_DSN='postgresql://inspection:inspection_pw@127.0.0.1:15433/inspection' \
    IE_SOURCE_LABEL=local-replica-15433 \
    PYTHONPATH=/workspace:/tmp/ie-pylibs python3 -m pytest tests/test_real_stack.py -v
"""
from __future__ import annotations

import os
from datetime import date

import pytest

from app.config import Settings
from app.export import export_inspection_csv

REPLICA_DSN = os.environ.get("IE_REPLICA_DSN")
pytestmark = pytest.mark.skipif(
    not REPLICA_DSN, reason="set IE_REPLICA_DSN to a real PostgreSQL streaming replica DSN"
)


def _settings() -> Settings:
    return Settings(
        dsn=REPLICA_DSN,
        source_role="replica",
        source_label=os.environ.get("IE_SOURCE_LABEL", "replica"),
        total_timeout_seconds=float(os.environ.get("IE_TOTAL_TIMEOUT", "30")),
        attempt_timeout_seconds=float(os.environ.get("IE_ATTEMPT_TIMEOUT", "15")),
        max_retries=int(os.environ.get("IE_MAX_RETRIES", "2")),
        retry_backoff_base_seconds=0.2,
        require_replica=True,
        app_name="ie-pytest-real",
    )


def test_real_replica_normal_export_is_consistent():
    result = export_inspection_csv(
        settings=_settings(),
        device_id="DEV-1001",
        inspect_date=date(2026, 12, 3),
    )
    assert result.retries == 0
    assert result.attempts == 1
    assert result.row_count == 4  # sql/02_seed.sql 中 DEV-1001 当日 4 个巡检项
    assert result.snapshot
    assert result.source_role == "replica"
    assert b"DEV-1001" in result.csv_bytes
    assert b"source_database,retry_count" in result.csv_bytes
