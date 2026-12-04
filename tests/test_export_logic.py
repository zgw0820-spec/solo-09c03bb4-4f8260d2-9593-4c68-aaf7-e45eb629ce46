"""导出重试状态机的单元测试：用假连接精确覆盖分类/重试/总时限/CSV 完整性。

运行：PYTHONPATH=/workspace:/tmp/ie-pylibs python3 -m pytest tests/test_export_logic.py -v
"""
from __future__ import annotations

import csv
import io
from datetime import date

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.config import Settings
from app.errors import ExportError
from app.export import CSV_COLUMNS, classify_db_error, export_inspection_csv


def make_settings(**over) -> Settings:
    base = dict(
        dsn="postgresql://inspection:p@replica:5432/inspection",
        source_role="replica",
        source_label="test-replica",
        total_timeout_seconds=30.0,
        attempt_timeout_seconds=15.0,
        max_retries=2,
        retry_backoff_base_seconds=0.2,
        require_replica=True,
        app_name="ie-export-api",
    )
    base.update(over)
    return Settings(**base)


class FakeDBError(Exception):
    def __init__(self, message: str, sqlstate: str | None = None):
        super().__init__(message)
        self.sqlstate = sqlstate


CONFLICT_MSG = (
    "ERROR: canceling statement due to conflict with recovery\n"
    "DETAIL: User query might have needed to see row versions that must be removed."
)
TIMEOUT_MSG = "ERROR: canceling statement due to statement timeout"

COL_DESCRIPTION = [
    ("device_id",), ("inspect_date",), ("item_code",), ("item_name",),
    ("result",), ("value",), ("inspector",), ("remark",), ("created_at",),
]
DATA_ROW = (
    "DEV-1", "2026-12-03", "I1", "温度", "pass", "23.600",
    "张值班", "正常", "2026-12-03 08:00:00+08",
)


class FakeCursor:
    def __init__(self, rows, description=None):
        self._rows = list(rows)
        self.description = description

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchmany(self, size=5000):
        batch = self._rows[:size]
        del self._rows[:size]
        return batch


class FakeConn:
    """模拟 psycopg 连接；select_behavior 按 SELECT 调用序号注入异常。"""

    def __init__(self, select_behavior=None, *, in_recovery=True, snapshot="742:742:1"):
        self.select_behavior = select_behavior or {}
        self.in_recovery = in_recovery
        self.snapshot = snapshot
        self.select_calls = 0
        self.commit_count = 0
        self.rollback_count = 0
        self.closed = False

    def execute(self, sql, params=None):
        head = sql.strip().lower()
        if head.startswith("begin"):
            return FakeCursor([])
        if head.startswith("select set_config"):
            return FakeCursor([None])
        if head.startswith("select pg_current_snapshot"):
            return FakeCursor([(self.snapshot, self.in_recovery)])
        if head.startswith("commit"):
            self.commit_count += 1
            return FakeCursor([])
        if head.startswith("rollback"):
            return FakeCursor([])
        if "from inspection_records" in head:
            idx = self.select_calls
            self.select_calls += 1
            behavior = self.select_behavior.get(idx)
            if isinstance(behavior, Exception):
                raise behavior
            return FakeCursor([DATA_ROW], COL_DESCRIPTION)
        return FakeCursor([])

    def rollback(self):
        self.rollback_count += 1

    def close(self):
        self.closed = True


def run_export(conn, settings=None, **kw):
    return export_inspection_csv(
        settings=settings or make_settings(),
        device_id="DEV-1",
        inspect_date=date(2026, 12, 3),
        connector=lambda *args, **kwargs: conn,
        sleep=kw.pop("sleep", lambda _s: None),
        **kw,
    )


def test_classify_error_kinds():
    assert classify_db_error(FakeDBError(CONFLICT_MSG, "40001")) == "recovery_conflict"
    # 同样是 40001 但不是回放冲突 -> 不得重试
    assert classify_db_error(
        FakeDBError("ERROR: could not serialize access due to concurrent update", "40001")
    ) == "other"
    assert classify_db_error(FakeDBError(TIMEOUT_MSG, "57014")) == "timeout"
    assert classify_db_error(FakeDBError("connection server closed", "57P01")) == "connection"
    assert classify_db_error(RuntimeError("boom")) == "other"


def test_success_first_attempt_delivers_full_snapshot_csv():
    conn = FakeConn()
    result = run_export(conn)

    assert result.retries == 0
    assert result.attempts == 1
    assert result.row_count == 1
    assert result.snapshot == "742:742:1"
    assert conn.commit_count == 1
    assert conn.closed is True

    text = result.csv_bytes.decode("utf-8")
    reader = csv.DictReader(io.StringIO(text))
    assert reader.fieldnames == CSV_COLUMNS
    row = next(reader)
    assert row["device_id"] == "DEV-1"
    assert row["item_name"] == "温度"
    assert row["source_database"] == "test-replica"
    assert row["retry_count"] == "0"
    assert list(reader) == []  # 完整读取，无残留


def test_recovery_conflict_triggers_one_retry_and_metadata_marks_it():
    conflict = FakeDBError(CONFLICT_MSG, "40001")
    conn = FakeConn(select_behavior={0: conflict})
    slept: list[float] = []

    result = run_export(conn, sleep=lambda s: slept.append(s))

    assert result.attempts == 2
    assert result.retries == 1
    assert conn.select_calls == 2
    assert slept == [pytest.approx(0.2)]  # 退避基数 * 已重试次数
    assert conn.commit_count == 1        # 只有成功的第二次事务提交

    reader = csv.DictReader(io.StringIO(result.csv_bytes.decode("utf-8")))
    rows = list(reader)
    assert len(rows) == 1
    assert rows[0]["retry_count"] == "1"
    assert rows[0]["source_database"] == "test-replica"


def test_other_query_error_fails_fast_without_retry():
    conn = FakeConn(select_behavior={0: FakeDBError(
        "ERROR: relation 'inspection_records' does not exist", "42P01")})
    with pytest.raises(ExportError) as ei:
        run_export(conn, sleep=lambda _s: pytest.fail("非冲突错误不得 sleep 重试"))
    assert ei.value.code == "database_error"
    assert ei.value.status_code == 500
    assert ei.value.attempts == 1
    assert ei.value.retries == 0
    assert conn.select_calls == 1


def test_statement_timeout_fails_with_504_and_no_retry():
    conn = FakeConn(select_behavior={0: FakeDBError(TIMEOUT_MSG, "57014")})
    with pytest.raises(ExportError) as ei:
        run_export(conn)
    assert ei.value.code == "query_timeout"
    assert ei.value.status_code == 504
    assert conn.select_calls == 1


def test_conflict_retries_exhausted_returns_503():
    conflict = FakeDBError(CONFLICT_MSG, "40001")
    conn = FakeConn(select_behavior={i: conflict for i in range(5)})
    with pytest.raises(ExportError) as ei:
        run_export(conn, settings=make_settings(max_retries=1))
    assert ei.value.code == "recovery_conflict_retries_exhausted"
    assert ei.value.status_code == 503
    assert ei.value.attempts == 2
    assert ei.value.retries == 1
    assert conn.select_calls == 2


def test_max_retries_zero_retries_nothing():
    conflict = FakeDBError(CONFLICT_MSG, "40001")
    conn = FakeConn(select_behavior={0: conflict})
    with pytest.raises(ExportError) as ei:
        run_export(conn, settings=make_settings(max_retries=0))
    assert ei.value.code == "recovery_conflict_retries_exhausted"
    assert ei.value.attempts == 1
    assert conn.select_calls == 1


def test_deadline_expired_after_conflict_no_retry():
    conflict = FakeDBError(CONFLICT_MSG, "40001")
    conn = FakeConn(select_behavior={0: conflict})
    clock = iter([0.0, 1.0, 100.0])  # 起始 / 循环检查 / 冲突后总时限检查
    with pytest.raises(ExportError) as ei:
        run_export(
            conn,
            settings=make_settings(total_timeout_seconds=5.0),
            monotonic=lambda: next(clock),
            sleep=lambda _s: pytest.fail("总时限耗尽不得再 sleep"),
        )
    assert ei.value.code == "deadline_exceeded"
    assert ei.value.status_code == 504
    assert conn.select_calls == 1


def test_primary_connection_is_rejected():
    conn = FakeConn(in_recovery=False)
    with pytest.raises(ExportError) as ei:
        run_export(conn)
    assert ei.value.code == "not_on_replica"
    assert ei.value.status_code == 503
    assert conn.select_calls == 0  # 在校验快照阶段即拒绝，未发起业务查询


# ---------- HTTP 层 ----------

@pytest.fixture
def client():
    return TestClient(main.app)


def test_http_success_returns_csv_with_metadata_headers(client, monkeypatch):
    from app.export import ExportResult

    result = ExportResult(
        csv_bytes="device_id,inspect_date\nDEV-1,2026-12-03\n".encode(),
        filename="inspection_detail_DEV-1_2026-12-03.csv",
        source_role="replica",
        source_label="pg-replica",
        attempts=2,
        retries=1,
        snapshot="742:742:1",
        row_count=1,
        columns=CSV_COLUMNS,
    )
    monkeypatch.setattr(main, "export_inspection_csv", lambda **kwargs: result)

    resp = client.get(
        "/api/v1/inspections/export",
        params={"device_id": "DEV-1", "date": "2026-12-03"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    assert resp.headers["x-export-source"] == "replica"
    assert resp.headers["x-export-source-database"] == "pg-replica"
    assert resp.headers["x-export-attempts"] == "2"
    assert resp.headers["x-export-retry-count"] == "1"
    assert resp.headers["x-export-snapshot"] == "742:742:1"
    assert resp.text.startswith("device_id,")


def test_http_error_returns_json_not_csv(client, monkeypatch):
    def boom(**kwargs):
        raise ExportError(
            "query_timeout", "超时", status_code=504, attempts=1, retries=0
        )

    monkeypatch.setattr(main, "export_inspection_csv", boom)
    resp = client.get(
        "/api/v1/inspections/export",
        params={"device_id": "DEV-1", "date": "2026-12-03"},
    )
    assert resp.status_code == 504
    assert "application/json" in resp.headers["content-type"]
    body = resp.json()
    assert body["error"]["code"] == "query_timeout"
    assert body["error"]["retries"] == 0


def test_http_validation_errors_are_400_json(client):
    bad_date = client.get(
        "/api/v1/inspections/export",
        params={"device_id": "DEV-1", "date": "2026/12/03"},
    )
    assert bad_date.status_code == 400
    assert bad_date.json()["error"]["code"] == "invalid_request"

    missing_device = client.get(
        "/api/v1/inspections/export", params={"date": "2026-12-03"}
    )
    assert missing_device.status_code == 400
    assert missing_device.json()["error"]["code"] == "invalid_request"


def test_root_and_docs(client):
    assert client.get("/").status_code == 200
    assert client.get("/docs").status_code == 200
