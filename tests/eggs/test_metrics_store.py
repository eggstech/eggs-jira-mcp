from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mcp_atlassian.eggs.metrics import store
from mcp_atlassian.eggs.metrics.store import CallRow, MetricsRecorder

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


def _row(ts: datetime = NOW, **kw) -> CallRow:
    base = {
        "ts": ts,
        "username": "henry",
        "role": "dev",
        "client": "claude-code",
        "tool": "jira_eggs_start",
        "issue_key": "RFID-12",
        "dry_run": True,
        "outcome": "ok",
        "error_text": None,
        "duration_ms": 42,
        "result_chars": 123,
    }
    base.update(kw)
    return CallRow(**base)  # type: ignore[arg-type]


@pytest.fixture
def rec(tmp_path: Path):
    r = MetricsRecorder(str(tmp_path / "m.db"), clock=lambda: NOW)
    yield r
    r.stop()


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("EGGS_METRICS", raising=False)
    store.reset_recorder()
    yield
    store.reset_recorder()


def _query(r: MetricsRecorder, sql: str):
    conn = r.connect_readonly()
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_record_then_flush_persists_row(rec: MetricsRecorder):
    rec.record(_row())
    rec.flush()
    rows = _query(
        rec,
        "SELECT ts, username, role, client, tool, issue_key, dry_run, outcome,"
        " error_text, duration_ms, result_chars FROM calls",
    )
    assert rows == [
        (
            NOW.isoformat(),
            "henry",
            "dev",
            "claude-code",
            "jira_eggs_start",
            "RFID-12",
            1,
            "ok",
            None,
            42,
            123,
        )
    ]


def test_null_fields_round_trip(rec: MetricsRecorder):
    rec.record(_row(username=None, role=None, issue_key=None, dry_run=None))
    rec.flush()
    rows = _query(rec, "SELECT username, role, issue_key, dry_run FROM calls")
    assert rows == [(None, None, None, None)]


def test_queue_overflow_counts_drops(tmp_path: Path):
    r = MetricsRecorder(str(tmp_path / "m.db"), max_queue=2)
    for _ in range(5):
        r.record(_row())
    assert r.dropped == 3


def test_prune_removes_rows_older_than_180_days(rec: MetricsRecorder):
    rec.record(_row(ts=NOW - timedelta(days=181)))
    rec.record(_row(ts=NOW - timedelta(days=179)))
    rec.flush()
    assert rec.prune(NOW) == 1
    assert _query(rec, "SELECT count(*) FROM calls") == [(1,)]


def test_unwritable_path_returns_none_and_never_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EGGS_METRICS_DB", "/nonexistent/dir/x.db")
    assert store.get_recorder() is None
    assert store.get_recorder() is None


def test_record_after_stop_is_noop(tmp_path: Path):
    r = MetricsRecorder(str(tmp_path / "m.db"))
    r.start()
    r.stop()
    r.record(_row())
    r.record_view("henry", "/metrics")
    r.set_catalog(["a"])
    assert r.dropped == 0


def test_disabled_switch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("EGGS_METRICS_DB", str(tmp_path / "m.db"))
    for v in ("Off", "0", "FALSE"):
        monkeypatch.setenv("EGGS_METRICS", v)
        assert store.metrics_enabled() is False
        assert store.get_recorder() is None
    monkeypatch.setenv("EGGS_METRICS", "on")
    assert store.metrics_enabled() is True


def test_get_recorder_singleton(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("EGGS_METRICS_DB", str(tmp_path / "m.db"))
    a = store.get_recorder()
    assert a is not None
    assert store.get_recorder() is a


def test_started_at_set_once(tmp_path: Path):
    path = str(tmp_path / "m.db")
    first = MetricsRecorder(path, clock=lambda: NOW)
    second = MetricsRecorder(path, clock=lambda: NOW + timedelta(days=3))
    rows = _query(second, "SELECT value FROM meta WHERE key='started_at'")
    assert rows == [(NOW.isoformat(),)]
    first.stop()
    second.stop()


def test_set_catalog_upserts(rec: MetricsRecorder):
    rec.set_catalog(["a", "b"])
    rec.flush()
    rec.set_catalog(["b", "c"])
    rec.flush()
    assert _query(rec, "SELECT tool FROM catalog ORDER BY tool") == [
        ("a",),
        ("b",),
        ("c",),
    ]


def test_record_view_persists(rec: MetricsRecorder):
    rec.record_view("henry", "/metrics")
    rec.flush()
    assert _query(rec, "SELECT viewer, path FROM views") == [("henry", "/metrics")]
    assert _query(rec, "SELECT count(*) FROM calls") == [(0,)]


def test_writer_thread_drains(tmp_path: Path):
    r = MetricsRecorder(str(tmp_path / "m.db"))
    r.start()
    r.record(_row())
    r.stop()
    conn = sqlite3.connect(str(tmp_path / "m.db"))
    assert conn.execute("SELECT count(*) FROM calls").fetchone() == (1,)
    conn.close()
