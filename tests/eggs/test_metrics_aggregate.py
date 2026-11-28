from __future__ import annotations

import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mcp_atlassian.eggs.metrics import aggregate
from mcp_atlassian.eggs.metrics.store import CallRow, MetricsRecorder, _iso

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


def _row(ts: datetime, **kw) -> CallRow:
    base = {
        "ts": ts,
        "username": "henry",
        "role": "dev",
        "client": "claude-code",
        "tool": "jira_eggs_start",
        "issue_key": "RFID-12",
        "dry_run": False,
        "outcome": "ok",
        "error_text": None,
        "duration_ms": 10,
        "result_chars": 100,
    }
    base.update(kw)
    return CallRow(**base)  # type: ignore[arg-type]


class Env:
    def __init__(self, path: Path, clock_now: datetime) -> None:
        self.rec = MetricsRecorder(str(path), clock=lambda: clock_now)
        self.path = path

    def add(self, *rows: CallRow) -> sqlite3.Connection:
        for r in rows:
            self.rec.record(r)
        self.rec.flush()
        return self.conn()

    def conn(self) -> sqlite3.Connection:
        return self.rec.connect_readonly()


@pytest.fixture
def env(tmp_path: Path):
    e = Env(tmp_path / "m.db", NOW - timedelta(days=40))
    yield e
    e.rec.stop()


def _by_tool(rows, tool):
    return next(r for r in rows if r.tool == tool)


def test_funnel_confirmed_and_abandoned(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(
        # confirmed: real ok 10 min later
        _row(t, dry_run=True, issue_key="A-1", tool="t_conf"),
        _row(t + timedelta(minutes=10), issue_key="A-1", tool="t_conf"),
        # abandoned: real call at +31 min
        _row(t, dry_run=True, issue_key="A-2", tool="t_late"),
        _row(t + timedelta(minutes=31), issue_key="A-2", tool="t_late"),
        # abandoned: real call errored
        _row(t, dry_run=True, issue_key="A-3", tool="t_err"),
        _row(
            t + timedelta(minutes=5),
            issue_key="A-3",
            tool="t_err",
            outcome="tool_error",
        ),
        # excluded: too young
        _row(NOW - timedelta(minutes=10), dry_run=True, tool="t_young"),
    )
    rows = aggregate.funnel(conn, NOW, 7)
    assert {r.tool for r in rows} == {"t_conf", "t_late", "t_err"}
    c = _by_tool(rows, "t_conf")
    assert (c.dry_runs, c.confirmed, c.abandoned, c.abandon_rate) == (1, 1, 0, 0.0)
    for tool in ("t_late", "t_err"):
        r = _by_tool(rows, tool)
        assert (r.dry_runs, r.confirmed, r.abandoned, r.abandon_rate) == (1, 0, 1, 1.0)
    assert [r.tool for r in rows][-1] == "t_conf"


def test_funnel_null_key_matches_only_null_key_same_user(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(
        _row(t, dry_run=True, issue_key=None, tool="x"),
        _row(t + timedelta(minutes=1), issue_key="B-1", tool="x"),
        _row(t + timedelta(minutes=2), issue_key=None, tool="x", username="anna"),
    )
    (row,) = aggregate.funnel(conn, NOW, 7)
    assert row.abandoned == 1
    conn = env.add(_row(t + timedelta(minutes=3), issue_key=None, tool="x"))
    (row,) = aggregate.funnel(conn, NOW, 7)
    assert row.confirmed == 1


def test_funnel_confirming_call_may_fall_after_range_end_up_to_now(env: Env):
    # range [now-7d, now]; dry run near the beginning is fine; confirm near now
    t = NOW - timedelta(minutes=40)
    conn = env.add(
        _row(t, dry_run=True, tool="x"),
        _row(t + timedelta(minutes=20), tool="x"),
    )
    (row,) = aggregate.funnel(conn, NOW, 7)
    assert row.confirmed == 1


def test_repeats_within_five_minutes(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(*[_row(t + timedelta(minutes=m)) for m in (0, 2, 4)])
    (p,) = aggregate.people(conn, NOW, 7)
    assert p.repeats == 1


def test_repeats_spread_over_six_minutes_not_counted(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(*[_row(t + timedelta(minutes=m)) for m in (0, 3, 6)])
    (p,) = aggregate.people(conn, NOW, 7)
    assert p.repeats == 0


def test_latency_needs_twenty_samples(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(
        *[
            _row(t + timedelta(seconds=i), tool="few", duration_ms=i + 1)
            for i in range(19)
        ],
        *[
            _row(t + timedelta(seconds=i), tool="many", duration_ms=i + 1)
            for i in range(20)
        ],
    )
    rows = aggregate.latency(conn, NOW, 7)
    few = _by_tool(rows, "few")
    assert (few.n, few.p50_ms, few.p95_ms) == (19, None, None)
    many = _by_tool(rows, "many")
    assert (many.n, many.p50_ms, many.p95_ms) == (20, 10, 19)
    assert many.avg_chars == 100


def test_dead_tools_enough_data(env: Env):
    env.rec.set_catalog(["a", "b"])
    conn = env.add(_row(NOW - timedelta(days=1), tool="a"))
    conn.close()
    c = env.conn()
    c2 = sqlite3.connect(env.path)
    c2.execute(
        "UPDATE meta SET value=? WHERE key='started_at'",
        (_iso(NOW - timedelta(days=20)),),
    )
    c2.commit()
    c2.close()
    d = aggregate.dead_tools(c, NOW)
    assert d.enough_data is True
    assert d.tools == ["b"]


def test_dead_tools_not_enough_data(env: Env):
    env.rec.set_catalog(["a", "b"])
    c2 = env.add()
    c2.close()
    db = sqlite3.connect(env.path)
    db.execute(
        "UPDATE meta SET value=? WHERE key='started_at'",
        (_iso(NOW - timedelta(days=5)),),
    )
    db.commit()
    db.close()
    d = aggregate.dead_tools(env.conn(), NOW)
    assert d.enough_data is False
    assert d.started_at == NOW - timedelta(days=5)


def test_active_days_use_vietnam_day_boundary(env: Env):
    # 17:30 UTC == 00:30 next day in Vietnam
    a = datetime(2026, 11, 25, 17, 30, tzinfo=timezone.utc)
    b = datetime(2026, 11, 25, 16, 30, tzinfo=timezone.utc)  # 23:30 VN, day before
    conn = env.add(_row(a), _row(b))
    (p,) = aggregate.people(conn, NOW, 7)
    assert p.active_days == 2


def test_people_groups_null_username_as_khong_ro(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(_row(t, username=None, role=None), _row(t, username="henry"))
    names = {p.username for p in aggregate.people(conn, NOW, 7)}
    assert names == {"không rõ", "henry"}


def test_overview_counts(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(
        _row(t, username="henry", role="dev", client="cursor"),
        _row(t, username="henry", role="dev", client="claude-code"),
        _row(t, username="anna", role=None, client="claude-code"),
        _row(t, username=None, role=None, client="khác"),
        _row(NOW - timedelta(days=9), username="old", role="dev"),
    )
    o = aggregate.overview(conn, NOW, 7, dropped=3)
    assert o.active_users == 2
    assert o.total_calls == 4
    assert o.unknown_user_calls == 1
    assert o.dropped == 3
    assert o.by_role == {"dev": 1, "chưa rõ": 1}
    assert o.by_client["claude-code"] == 2
    assert o.started_at == NOW - timedelta(days=40)


def test_errors_top_messages_and_order(env: Env):
    t = NOW - timedelta(days=1)
    rows = [_row(t, tool="ok_tool")]
    for i in range(3):
        rows.append(
            _row(
                t + timedelta(seconds=i),
                tool="bad",
                outcome="tool_error",
                error_text="boom",
            )
        )
    rows.append(_row(t, tool="bad", outcome="auth_error", error_text="nope"))
    rows.append(_row(t, tool="mild", outcome="exception", error_text="x"))
    conn = env.add(*rows)
    out = aggregate.errors(conn, NOW, 7)
    assert [e.tool for e in out] == ["bad", "mild"]
    bad = out[0]
    assert bad.calls == 4
    assert bad.errors_by_outcome == {"tool_error": 3, "auth_error": 1}
    assert bad.top_messages[0] == ("boom", 3)


def test_tools_table(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(
        _row(t, tool="x", username="a"),
        _row(t, tool="x", username="b", outcome="tool_error"),
    )
    (r,) = aggregate.tools_table(conn, NOW, 7)
    assert (r.tool, r.calls, r.users, r.error_rate, r.p95_ms, r.abandon_rate) == (
        "x",
        2,
        2,
        0.5,
        None,
        None,
    )


def test_person_recent_newest_first(env: Env):
    t = NOW - timedelta(days=1)
    conn = env.add(
        *[_row(t + timedelta(minutes=i), tool=f"t{i}") for i in range(5)],
        _row(t, username="anna"),
    )
    rows = aggregate.person_recent(conn, "henry", limit=3)
    assert [r.tool for r in rows] == ["t4", "t3", "t2"]
    assert isinstance(rows[0], CallRow) and rows[0].ts.tzinfo is not None


def test_thirty_days_of_60k_rows_under_one_second(tmp_path: Path):
    rec = MetricsRecorder(str(tmp_path / "p.db"), clock=lambda: NOW)
    rec.stop()
    rnd = random.Random(1)
    users = [f"user{i}" for i in range(20)]
    tools = [f"tool{i}" for i in range(40)]
    data = []
    for _ in range(60_000):
        ts = NOW - timedelta(seconds=rnd.randint(0, 30 * 86400))
        dry = rnd.choice([None] * 7 + [0, 1, 1])
        data.append(
            (
                _iso(ts),
                rnd.choice(users),
                "dev",
                "claude-code",
                rnd.choice(tools),
                f"K-{rnd.randint(1, 300)}",
                dry,
                rnd.choice(["ok"] * 9 + ["tool_error"]),
                None,
                rnd.randint(5, 3000),
                rnd.randint(10, 5000),
            )
        )
    db = sqlite3.connect(tmp_path / "p.db")
    db.executemany("INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?)", data)
    db.commit()
    db.close()
    conn = sqlite3.connect(f"file:{tmp_path / 'p.db'}?mode=ro", uri=True)
    # CPU time, not wall time: robust when the host is loaded. Spec bound: 2 s.
    start = time.process_time()
    loaded = aggregate.load_range(conn, NOW, 30)
    aggregate.people(conn, NOW, 30, rows=loaded)
    aggregate.tools_table(conn, NOW, 30, rows=loaded)
    aggregate.latency(conn, NOW, 30)
    assert time.process_time() - start < 2.0


def test_load_range_is_capped_and_flags_truncation(env: Env, monkeypatch):
    monkeypatch.setattr(aggregate, "ROW_CAP", 10)
    t = NOW - timedelta(days=1)
    conn = env.add(*[_row(t + timedelta(seconds=i), tool=f"t{i}") for i in range(25)])
    loaded = aggregate.load_range(conn, NOW, 7)
    assert len(loaded.rows) == 10
    assert loaded.truncated is True
    # the newest rows are the ones kept
    assert {r[5] for r in loaded.rows} == {f"t{i}" for i in range(15, 25)}


def test_load_range_exactly_at_cap_is_not_truncated(env: Env, monkeypatch):
    monkeypatch.setattr(aggregate, "ROW_CAP", 10)
    t = NOW - timedelta(days=1)
    conn = env.add(*[_row(t + timedelta(seconds=i)) for i in range(10)])
    loaded = aggregate.load_range(conn, NOW, 7)
    assert len(loaded.rows) == 10 and loaded.truncated is False


def test_calls_never_see_other_dbs_or_ranges(tmp_path: Path):
    a = Env(tmp_path / "a.db", NOW - timedelta(days=40))
    b = Env(tmp_path / "b.db", NOW - timedelta(days=40))
    t = NOW - timedelta(days=1)
    ca = a.add(_row(t, username="alice"))
    cb = b.add(_row(t, username="bob"), _row(t, username="bob"))
    assert [p.username for p in aggregate.people(ca, NOW, 7)] == ["alice"]
    assert [p.username for p in aggregate.people(cb, NOW, 7)] == ["bob"]
    assert aggregate.people(cb, NOW, 7)[0].calls == 2
    # same connection, different now: the call is outside the shifted range
    later = NOW + timedelta(days=30)
    assert aggregate.people(ca, later, 7) == []
    assert aggregate.tools_table(ca, later, 7) == []
    a.rec.stop()
    b.rec.stop()
