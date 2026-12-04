"""WAL 复制诊断核心的离线单元测试：假主库/假备库 + 假时钟，精确覆盖

- 目标 LSN 只在开始时取一次、后续不抬高；
- 落盘/回放首次确认耗时与“回放确认即返回”；
- 到期分类 received_not_replayed / not_received / undetermined；
- 末次取样失败保留已确认阶段、断线重连不重置 deadline；
- 每次诊断独立目标/时限（含并发）；
- HTTP 层 200 契约、参数 400、DiagnosticError -> 503 JSON。

运行：PYTHONPATH=/workspace:/tmp/ie-pylibs python3 -m pytest tests/test_diagnose_logic.py -v
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.config import Settings
from app.diagnose import (
    STATUS_NOT_RECEIVED,
    STATUS_RECEIVED_NOT_REPLAYED,
    STATUS_REPLAYED,
    STATUS_UNDETERMINED,
    DiagnosticError,
    diagnose_replication,
    format_lsn,
    parse_lsn,
)


def make_settings(**over) -> Settings:
    base = dict(
        dsn="postgresql://inspection:p@replica:15433/inspection",
        source_role="replica",
        source_label="test-replica",
        total_timeout_seconds=30.0,
        attempt_timeout_seconds=15.0,
        max_retries=2,
        retry_backoff_base_seconds=0.2,
        require_replica=True,
        app_name="ie-export-api",
        diag_primary_dsn="postgresql://inspection:p@primary:15432/inspection",
        diag_primary_label="test-primary",
        diag_timeout_seconds=10.0,
        diag_max_timeout_seconds=60.0,
        diag_poll_interval_seconds=0.25,
        diag_connect_timeout_seconds=3.0,
        diag_sample_statement_timeout_ms=2000,
    )
    base.update(over)
    return Settings(**base)


def L(value: int) -> str:
    """整数 LSN -> PG 文本形式（高 32 位为 0，低 32 位 8 位十六进制）。"""
    return format_lsn(value)


class FakeClock:
    """可被 sleep/取样推进的单调时钟；从 0 开始，保证时限行为可精确推演。"""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeSampleError(Exception):
    """模拟 psycopg 取样异常（连接断开等）。"""


class FakeDiagCursor:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class FakeDiagConn:
    """按 SQL 内容路由的假 psycopg 连接。

    备库取样结果由共享的 ``script`` 队列驱动：每项是
    ``(in_recovery, receive_lsn, replay_lsn)`` 或一个 Exception 实例；
    队列耗尽后重复最后一项。``sample_delay`` 模拟一次取样消耗的单调时间。
    """

    def __init__(
        self,
        *,
        kind: str,
        clock: FakeClock,
        primary_flush: str = L(0x1000),
        primary_insert: str = L(0x1000),
        replica_script: list | None = None,
        sample_delay: float = 0.1,
        connect_raises: Exception | None = None,
    ):
        self.kind = kind
        self.clock = clock
        self.primary_flush = primary_flush
        self.primary_insert = primary_insert
        # 共享同一个脚本队列（由 FakeConnector 传入）：重连后的新连接看到的是
        # 同一条“服务端观测时间线”，而不是从头重播。
        self.script = replica_script if replica_script is not None else []
        self._last_outcome: object = (True, L(0x1000), L(0x1000))
        self.sample_delay = sample_delay
        self.connect_raises = connect_raises
        self.closed = False
        self.execute_count = 0
        self.sample_calls = 0

    def execute(self, sql: str, params=None):
        self.execute_count += 1
        head = sql.strip().lower()

        if self.kind == "primary":
            if "pg_current_wal_flush_lsn" in head:
                self.clock.advance(0.0)  # 主库目标查询耗时在测试中忽略
                return FakeDiagCursor((self.primary_flush, self.primary_insert))
            return FakeDiagCursor([None])

        # replica
        if head.startswith("select set_config"):
            return FakeDiagCursor([None])

        if "pg_last_wal_receive_lsn" in head:
            self.sample_calls += 1
            self.clock.advance(self.sample_delay)
            if self.script:
                outcome = self.script.pop(0)
                self._last_outcome = outcome
            else:
                outcome = self._last_outcome  # 队列耗尽：重复末次观测
            if isinstance(outcome, Exception):
                raise outcome
            return FakeDiagCursor(outcome)

        return FakeDiagCursor([None])

    def close(self):
        self.closed = True


class FakeConnector:
    """按 DSN 区分主/备，每次连接返回新的 FakeDiagConn（模拟重连）。"""

    def __init__(self, settings: Settings, clock: FakeClock, **conn_kw):
        self.settings = settings
        self.clock = clock
        self.conn_kw = conn_kw
        self.primary_connects = 0
        self.replica_connects = 0
        self.primary_conns: list[FakeDiagConn] = []
        self.replica_conns: list[FakeDiagConn] = []

    def __call__(self, dsn: str, **kwargs):
        if dsn == self.settings.diag_primary_dsn:
            self.primary_connects += 1
            conn = FakeDiagConn(
                kind="primary", clock=self.clock, **self.conn_kw
            )
            self.primary_conns.append(conn)
            return conn
        self.replica_connects += 1
        conn = FakeDiagConn(kind="replica", clock=self.clock, **self.conn_kw)
        self.replica_conns.append(conn)
        return conn


def run_diagnosis(connector, clock=None, settings=None, **kw):
    clock = clock or FakeClock()
    settings = settings or make_settings()
    return diagnose_replication(
        settings=settings,
        connector=connector,
        sleep=clock.advance,
        monotonic=clock.now,
        diagnosis_id=kw.pop("diagnosis_id", "diag-test"),
        **kw,
    )


# ---------- LSN 解析 ----------

def test_parse_and_format_lsn_roundtrip_and_ordering():
    assert parse_lsn("0/10") == 0x10
    assert parse_lsn("0/00001000") == 0x1000
    assert parse_lsn("1/0") == (1 << 32)
    assert parse_lsn("0/FFFFFFFF") == 0xFFFFFFFF
    assert parse_lsn(None) is None
    assert parse_lsn("") is None
    assert format_lsn(0x1000) == "0/00001000"
    # 字符串形态（PG 实际可能不带前导零）与规范形态比较一致
    assert parse_lsn("0/1000") == parse_lsn(format_lsn(0x1000))
    assert parse_lsn("0/1000") >= parse_lsn("0/FFF")


# ---------- 核心状态机 ----------

def test_healthy_replay_confirmed_returns_immediately_with_both_timings():
    clock = FakeClock()
    connector = FakeConnector(
        make_settings(),
        clock,
        replica_script=[(True, L(0x1000), L(0x1000))],
        sample_delay=0.1,
    )
    result = run_diagnosis(
        connector, clock, timeout_seconds=5.0, poll_interval_seconds=0.25
    )

    assert result.status == STATUS_REPLAYED
    assert result.target_lsn == L(0x1000)
    assert result.target_lsn_int == 0x1000
    assert result.sample_count == 1
    assert result.successful_sample_count == 1
    assert result.failed_sample_count == 0
    # 首次取样（消耗 0.1s 假时钟）即同时确认两阶段
    assert result.receive.confirmed is True
    assert result.replay.confirmed is True
    assert result.receive.confirmed_at_seconds == pytest.approx(0.1, abs=1e-9)
    assert result.replay.confirmed_at_seconds == pytest.approx(0.1, abs=1e-9)
    assert result.receive.confirmed_lsn == L(0x1000)
    assert result.replay.confirmed_lsn == L(0x1000)
    assert result.receive.lag_bytes_at_last() == 0
    assert result.replay.lag_bytes_at_last() == 0
    assert result.elapsed_seconds == pytest.approx(0.1, abs=1e-9)
    # 目标只从主库取一次；回放确认后不再取样/重连
    assert connector.primary_connects == 1
    assert connector.replica_connects == 1
    assert connector.replica_conns[0].sample_calls == 1
    assert result.last_sample["ok"] is True

    body = result.to_dict()
    assert body["status"] == "replayed"
    assert body["target"]["lsn"] == L(0x1000)
    assert body["stages"]["received_to_disk"]["confirmed_at_seconds"] == 0.1
    assert body["stages"]["replayed"]["confirmed_at_seconds"] == 0.1
    assert body["timing"]["sample_count"] == 1
    assert body["replica"]["label"] == "test-replica"
    assert body["primary"]["label"] == "test-primary"
    assert "均已回放" in body["conclusion"]


def test_received_to_disk_but_not_replayed_classified_at_deadline():
    clock = FakeClock()
    target = L(0x1000)
    # 落盘一开始就追上目标；回放始终停在 0x800（模拟回放暂停/卡住）
    script = [
        (True, target, L(0x800)),
        (True, target, L(0x800)),
        (True, target, L(0x800)),
        (True, target, L(0x800)),
    ]
    connector = FakeConnector(
        make_settings(), clock, replica_script=script, sample_delay=0.1
    )
    result = run_diagnosis(
        connector, clock, timeout_seconds=1.0, poll_interval_seconds=0.25
    )

    assert result.status == STATUS_RECEIVED_NOT_REPLAYED
    assert result.receive.confirmed is True
    assert result.receive.confirmed_at_seconds == pytest.approx(0.1, abs=1e-9)
    assert result.replay.confirmed is False
    assert result.replay.confirmed_at_seconds is None
    assert result.replay.last_lsn == L(0x800)
    assert result.replay.lag_bytes_at_last() == 0x1000 - 0x800
    assert result.last_sample["ok"] is True
    assert result.last_sample["receive_lsn"] == target
    assert result.last_sample["replay_lsn"] == L(0x800)
    # 总时限是硬边界：假时钟下总耗时在一个取样步长内越过 deadline，
    # 但绝不会因为任何等待/重连而把 deadline 拉长到 timeout 之外很多。
    assert 1.0 - 0.05 <= result.elapsed_seconds <= 1.0 + 0.25
    assert result.failed_sample_count == 0
    body = result.to_dict()
    assert body["status"] == "received_not_replayed"
    assert "回放" in body["conclusion"] and "落盘" in body["conclusion"]


def test_wal_never_reaches_disk_classified_not_received():
    clock = FakeClock()
    connector = FakeConnector(
        make_settings(),
        clock,
        primary_flush=L(0x2000),
        primary_insert=L(0x2000),
        replica_script=[(True, L(0x1000), L(0x1000))],  # 队列耗尽后重复此项
        sample_delay=0.05,
    )
    result = run_diagnosis(
        connector, clock, timeout_seconds=0.6, poll_interval_seconds=0.2
    )

    assert result.status == STATUS_NOT_RECEIVED
    assert result.target_lsn == L(0x2000)
    assert result.receive.confirmed is False
    assert result.replay.confirmed is False
    assert result.receive.last_lsn == L(0x1000)
    assert result.receive.lag_bytes_at_last() == 0x1000
    assert result.last_sample["ok"] is True
    assert "尚未到达备库磁盘" in result.conclusion


def test_last_sample_failure_is_undetermined_but_keeps_confirmed_receive():
    clock = FakeClock()
    target = L(0x1000)
    script = [
        (True, target, L(0x800)),                 # 第 1 次：落盘确认
        (True, target, L(0x800)),                 # 第 2 次：仍未回放
        FakeSampleError("connection server closed the connection"),
        FakeSampleError("connection server closed the connection"),
        FakeSampleError("could not connect to server"),
    ]
    connector = FakeConnector(
        make_settings(), clock, replica_script=script, sample_delay=0.05
    )
    result = run_diagnosis(
        connector, clock, timeout_seconds=0.8, poll_interval_seconds=0.15
    )

    assert result.status == STATUS_UNDETERMINED
    # 已确认的落盘阶段必须保留
    assert result.receive.confirmed is True
    assert result.receive.confirmed_at_seconds is not None
    assert result.receive.confirmed_lsn == target
    assert result.replay.confirmed is False
    assert result.last_sample["ok"] is False
    assert "FakeSampleError" in (result.last_sample["error"] or "")
    assert result.failed_sample_count >= 1
    assert result.sample_trace[-1]["ok"] is False
    # 失败后发生了重连（每次 connector 调用返回新连接），且 deadline 未重置：
    assert connector.replica_connects >= 2
    assert result.elapsed_seconds <= 0.8 + 0.3
    body = result.to_dict()
    assert body["status"] == "undetermined"
    assert body["stages"]["received_to_disk"]["confirmed"] is True
    assert body["stages"]["replayed"]["confirmed"] is False
    assert body["last_sample"]["ok"] is False
    assert "无法判定" in body["conclusion"]


def test_transient_failure_then_reconnect_success_counts_all_attempts():
    """首轮取样连接失败 -> 关闭坏连接 -> 用同一 deadline 重连 -> 成功确认回放。"""
    clock = FakeClock()
    target = L(0x1000)
    connector = FakeConnector(
        make_settings(),
        clock,
        replica_script=[
            FakeSampleError("connection server closed the connection"),
            (True, target, target),
        ],
        sample_delay=0.05,
    )
    result = run_diagnosis(connector, clock, timeout_seconds=5.0)

    assert result.status == STATUS_REPLAYED
    assert result.sample_count == 2          # 总尝试次数（1 失败 + 1 成功）
    assert result.successful_sample_count == 1
    assert result.failed_sample_count == 1
    assert connector.replica_connects == 2    # 失败后重连
    assert result.receive.confirmed is True
    assert result.replay.confirmed is True
    assert [t["seq"] for t in result.sample_trace] == [1, 2]
    assert result.sample_trace[0]["ok"] is False
    assert result.sample_trace[1]["ok"] is True
    body = result.to_dict()
    assert body["timing"]["sample_count"] == 2
    assert body["timing"]["failed_sample_count"] == 1


def test_primary_target_unavailable_raises_and_never_polls_replica():
    class BoomConnector(FakeConnector):
        def __call__(self, dsn, **kwargs):
            if dsn == self.settings.diag_primary_dsn:
                raise RuntimeError("could not connect to primary")
            return super().__call__(dsn, **kwargs)

    clock = FakeClock()
    connector = BoomConnector(make_settings(), clock)
    with pytest.raises(DiagnosticError) as ei:
        run_diagnosis(connector, clock)
    assert ei.value.code == "diagnostic_target_unavailable"
    assert ei.value.status_code == 503
    assert connector.replica_connects == 0


def test_observed_server_is_primary_raises_not_standby():
    clock = FakeClock()
    connector = FakeConnector(
        make_settings(),
        clock,
        replica_script=[(False, None, None)],  # DSN 误指主库
        sample_delay=0.01,
    )
    with pytest.raises(DiagnosticError) as ei:
        run_diagnosis(connector, clock, timeout_seconds=1.0)
    assert ei.value.code == "observed_not_standby"
    assert ei.value.status_code == 503


def test_invalid_timeout_and_interval_raise_400():
    connector = FakeConnector(make_settings(), FakeClock())
    with pytest.raises(DiagnosticError) as ei:
        run_diagnosis(connector, FakeClock(), timeout_seconds=0)
    assert ei.value.code == "invalid_diagnostic_timeout"
    assert ei.value.status_code == 400
    with pytest.raises(DiagnosticError) as ei2:
        run_diagnosis(connector, FakeClock(), poll_interval_seconds=-1)
    assert ei2.value.code == "invalid_diagnostic_interval"


def test_timeout_parameter_is_clamped_to_max():
    clock = FakeClock()
    settings = make_settings(diag_max_timeout_seconds=0.3)
    connector = FakeConnector(
        settings,
        clock,
        primary_flush=L(0x1),
        primary_insert=L(0x1),
        replica_script=[(True, L(0x1), L(0x1))],  # 立即回放成功 -> 不受 clamp 影响
        sample_delay=0.01,
    )
    result = run_diagnosis(
        connector, clock, settings=settings, timeout_seconds=999.0
    )
    assert result.timeout_seconds == 0.3
    assert result.status == STATUS_REPLAYED


def test_concurrent_diagnoses_have_independent_targets_and_deadlines():
    """两个并发诊断各用各的主库目标；假时钟各自独立，互不抬高目标。"""
    settings_a = make_settings(
        diag_primary_dsn="postgresql://inspection:p@primary-a:15432/inspection",
        diag_primary_label="primary-a",
    )
    settings_b = make_settings(
        diag_primary_dsn="postgresql://inspection:p@primary-b:15432/inspection",
        diag_primary_label="primary-b",
    )

    def one(settings, target_value, diag_id):
        clock = FakeClock()
        connector = FakeConnector(
            settings,
            clock,
            primary_flush=L(target_value),
            primary_insert=L(target_value),
            replica_script=[(True, L(target_value), L(target_value))],
            sample_delay=0.05,
        )
        return run_diagnosis(
            connector,
            clock,
            settings=settings,
            timeout_seconds=5.0,
            diagnosis_id=diag_id,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(one, settings_a, 0xAAAA, "diag-a")
        fut_b = pool.submit(one, settings_b, 0xBBBB, "diag-b")
        ra = fut_a.result(timeout=10)
        rb = fut_b.result(timeout=10)

    assert ra.diagnosis_id == "diag-a"
    assert rb.diagnosis_id == "diag-b"
    assert ra.target_lsn == L(0xAAAA)
    assert rb.target_lsn == L(0xBBBB)
    assert ra.status == rb.status == STATUS_REPLAYED
    assert ra.primary_info["label"] == "primary-a"
    assert rb.primary_info["label"] == "primary-b"


# ---------- HTTP 层 ----------

@pytest.fixture
def client():
    return TestClient(main.app)


def test_http_diagnose_success_contract(client, monkeypatch):
    def fake_diagnose(**kwargs):
        clock = FakeClock()
        connector = FakeConnector(
            kwargs["settings"],
            clock,
            replica_script=[(True, L(0x1000), L(0x1000))],
            sample_delay=0.01,
        )
        return diagnose_replication(
            settings=kwargs["settings"],
            timeout_seconds=kwargs.get("timeout_seconds"),
            poll_interval_seconds=kwargs.get("poll_interval_seconds"),
            connector=connector,
            sleep=clock.advance,
            monotonic=clock.now,
            diagnosis_id="http-diag-1",
        )

    monkeypatch.setattr(main, "diagnose_replication", fake_diagnose)
    resp = client.get(
        "/api/v1/diagnostics/replication",
        params={"timeout": "5", "interval": "0.1"},
    )
    assert resp.status_code == 200
    assert resp.headers["x-diagnosis-status"] == "replayed"
    assert "no-store" in resp.headers["cache-control"]
    body = resp.json()
    assert body["diagnosis_id"] == "http-diag-1"
    assert body["status"] == "replayed"
    assert body["target"]["lsn"] == L(0x1000)
    assert body["timing"]["timeout_seconds"] == 5.0
    assert body["timing"]["poll_interval_seconds"] == 0.1
    assert body["stages"]["received_to_disk"]["confirmed"] is True
    assert body["stages"]["replayed"]["confirmed"] is True


def test_http_diagnose_timeout_classification_serialized(client, monkeypatch):
    clock = FakeClock()
    connector = FakeConnector(
        main.settings,
        clock,
        replica_script=[(True, L(0x1000), L(0x800))],
        sample_delay=0.05,
    )

    def fake_diagnose(**kwargs):
        return diagnose_replication(
            settings=kwargs["settings"],
            timeout_seconds=0.4,
            poll_interval_seconds=0.1,
            connector=connector,
            sleep=clock.advance,
            monotonic=clock.now,
            diagnosis_id="http-diag-lag",
        )

    monkeypatch.setattr(main, "diagnose_replication", fake_diagnose)
    resp = client.get("/api/v1/diagnostics/replication")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "received_not_replayed"
    assert resp.headers["x-diagnosis-status"] == "received_not_replayed"
    assert body["stages"]["received_to_disk"]["confirmed"] is True
    assert body["stages"]["replayed"]["confirmed"] is False


def test_http_diagnose_invalid_params_return_400_json(client):
    bad = client.get("/api/v1/diagnostics/replication", params={"timeout": "abc"})
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_request"

    too_big = client.get("/api/v1/diagnostics/replication", params={"timeout": "999"})
    assert too_big.status_code == 400
    assert too_big.json()["error"]["code"] == "invalid_request"

    bad_interval = client.get(
        "/api/v1/diagnostics/replication", params={"interval": "0"}
    )
    assert bad_interval.status_code == 400
    assert bad_interval.json()["error"]["code"] == "invalid_request"


def test_http_diagnose_start_failure_returns_503_json(client, monkeypatch):
    def boom(**kwargs):
        raise DiagnosticError(
            "diagnostic_target_unavailable", "主库不可达", status_code=503
        )

    monkeypatch.setattr(main, "diagnose_replication", boom)
    resp = client.get("/api/v1/diagnostics/replication")
    assert resp.status_code == 503
    assert "application/json" in resp.headers["content-type"]
    assert resp.json()["error"]["code"] == "diagnostic_target_unavailable"


def test_openapi_and_root_list_diagnostic_endpoint(client):
    schema = client.get("/openapi.json").json()
    path = "/api/v1/diagnostics/replication"
    assert path in schema["paths"]
    params = {p["name"] for p in schema["paths"][path]["get"]["parameters"]}
    assert {"timeout", "interval"} <= params
    root = client.get("/").json()
    assert "diagnose_replication" in root["endpoints"]
