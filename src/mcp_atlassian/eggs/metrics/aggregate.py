"""Read-side aggregation for the eggs metrics dashboard.

Pure SQL + Python over the SQLite DB written by ``store``. All functions take
a ``sqlite3.Connection`` and an explicit ``now`` so they are deterministic.
"""

from __future__ import annotations

import bisect
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .store import CallRow, _iso

UNKNOWN_ROLE = "chưa rõ"
UNKNOWN_USER = "không rõ"
FUNNEL_WINDOW = timedelta(minutes=30)
REPEAT_WINDOW = timedelta(minutes=5)
REPEAT_MIN_CALLS = 3
MIN_SAMPLES = 20
ROW_CAP = 50_000
DEAD_DAYS = 14


@dataclass(frozen=True)
class Overview:
    active_users: int
    by_role: dict[str, int]
    by_client: dict[str, int]
    total_calls: int
    unknown_user_calls: int
    dropped: int
    started_at: datetime | None


@dataclass(frozen=True)
class FunnelRow:
    tool: str
    dry_runs: int
    confirmed: int
    abandoned: int
    abandon_rate: float | None


@dataclass(frozen=True)
class ErrorRow:
    tool: str
    calls: int
    errors_by_outcome: dict[str, int]
    top_messages: list[tuple[str, int]] = field(default_factory=list)


@dataclass(frozen=True)
class LatencyRow:
    tool: str
    n: int
    p50_ms: int | None
    p95_ms: int | None
    avg_chars: float


@dataclass(frozen=True)
class DeadTools:
    enough_data: bool
    started_at: datetime | None
    tools: list[str]


@dataclass(frozen=True)
class PersonRow:
    username: str
    role: str | None
    calls: int
    active_days: int
    clients: list[str]
    dry_runs: int
    abandoned: int
    abandon_rate: float | None
    errors: int
    repeats: int


@dataclass(frozen=True)
class ToolRow:
    tool: str
    calls: int
    users: int
    error_rate: float
    p95_ms: int | None
    abandon_rate: float | None


# -- helpers ------------------------------------------------------------


def _parse(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _range(now: datetime, days: int) -> tuple[str, str]:
    return _iso(now - timedelta(days=days)), _iso(now)


def _rate(num: int, den: int) -> float | None:
    return num / den if den else None


def _percentile(sorted_vals: list[int], pct: int) -> int:
    """Nearest-rank percentile on an ascending list."""
    n = len(sorted_vals)
    rank = max(1, -(-pct * n // 100))
    return sorted_vals[rank - 1]


def _started_at(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()
    return _parse(row[0]) if row else None


def _durations(
    conn: sqlite3.Connection, now: datetime, days: int
) -> dict[str, tuple[list[int], int]]:
    """tool -> (sorted durations, sum of result_chars) over the latest 50k rows."""
    start, end = _range(now, days)
    out: dict[str, tuple[list[int], int]] = {}
    cur = conn.execute(
        "SELECT tool, duration_ms, result_chars FROM calls "
        "WHERE ts >= ? AND ts <= ? ORDER BY ts DESC LIMIT ?",
        (start, end, ROW_CAP),
    )
    tmp: dict[str, list[int]] = defaultdict(list)
    chars: dict[str, int] = defaultdict(int)
    for tool, dur, rc in cur:
        tmp[tool].append(dur)
        chars[tool] += rc
    for tool, vals in tmp.items():
        vals.sort()
        out[tool] = (vals, chars[tool])
    return out


_EPOCH = "(julianday(ts) - 2440587.5) * 86400.0"


# Row layout of load_range(): ts, epoch seconds, username, role, client, tool,
# issue_key, dry_run, outcome.
_Row = tuple[
    str,
    float,
    "str | None",
    "str | None",
    str,
    str,
    "str | None",
    "int | None",
    str,
]


@dataclass(frozen=True)
class RangeRows:
    """Rows of one range, loaded once and shared by funnel/people/tools_table."""

    rows: tuple[_Row, ...]
    truncated: bool = False


def load_range(conn: sqlite3.Connection, now: datetime, days: int) -> RangeRows:
    """One scan of the latest ROW_CAP rows of [now - days, now].

    Bounded memory regardless of table size; ``truncated`` is set when older
    rows in the range were left out.
    """
    start, end = _range(now, days)
    cur = conn.execute(
        f"SELECT ts, {_EPOCH}, username, role, client, tool, issue_key, "  # noqa: S608
        "dry_run, outcome FROM calls WHERE ts >= ? AND ts <= ? "
        "ORDER BY ts DESC LIMIT ?",
        (start, end, ROW_CAP + 1),
    )
    rows = cur.fetchmany(ROW_CAP)
    truncated = cur.fetchone() is not None
    cur.close()
    return RangeRows(tuple(rows), truncated)


def _funnel_outcomes(
    rows: Iterable[_Row], now: datetime
) -> list[tuple[str | None, str, bool]]:
    """One (username, tool, confirmed) per eligible dry run."""
    cutoff = _iso(now - FUNNEL_WINDOW)
    window = FUNNEL_WINDOW.total_seconds() + 1e-3  # julianday rounding slack
    reals: dict[tuple[str | None, str, str | None], list[float]] = defaultdict(list)
    dry: list[_Row] = []
    for r in rows:
        if r[7] == 1:
            if r[0] <= cutoff:
                dry.append(r)
        elif r[7] == 0 and r[8] == "ok":
            reals[(r[2], r[5], r[6])].append(r[1])
    for lst in reals.values():
        lst.sort()
    out: list[tuple[str | None, str, bool]] = []
    for r in dry:
        lst = reals.get((r[2], r[5], r[6]), [])
        i = bisect.bisect_right(lst, r[1] + 1e-3)
        out.append((r[2], r[5], i < len(lst) and lst[i] - r[1] <= window))
    return out


def _count_bursts(times: list[float]) -> int:
    """Distinct runs of >=3 calls spanning at most 5 minutes first-to-last."""
    times.sort()
    window = REPEAT_WINDOW.total_seconds() + 1e-3  # julianday rounding slack
    bursts = 0
    i, n = 0, len(times)
    while i < n:
        j = bisect.bisect_right(times, times[i] + window) - 1
        if j - i + 1 >= REPEAT_MIN_CALLS:
            bursts += 1
            i = j + 1
        else:
            i += 1
    return bursts


# -- public API ---------------------------------------------------------


def overview(
    conn: sqlite3.Connection, now: datetime, days: int, *, dropped: int = 0
) -> Overview:
    start, end = _range(now, days)
    total, unknown = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(username IS NULL), 0) FROM calls "
        "WHERE ts >= ? AND ts <= ?",
        (start, end),
    ).fetchone()
    (active,) = conn.execute(
        "SELECT COUNT(DISTINCT username) FROM calls WHERE ts >= ? AND ts <= ?",
        (start, end),
    ).fetchone()
    by_role: dict[str, int] = {}
    for role, n in conn.execute(
        "SELECT role, COUNT(DISTINCT username) FROM calls "
        "WHERE ts >= ? AND ts <= ? AND username IS NOT NULL GROUP BY role",
        (start, end),
    ):
        key = role or UNKNOWN_ROLE
        by_role[key] = by_role.get(key, 0) + n
    by_client = dict(
        conn.execute(
            "SELECT client, COUNT(DISTINCT username) FROM calls "
            "WHERE ts >= ? AND ts <= ? AND username IS NOT NULL GROUP BY client",
            (start, end),
        ).fetchall()
    )
    return Overview(
        active_users=active,
        by_role=by_role,
        by_client=by_client,
        total_calls=total,
        unknown_user_calls=unknown,
        dropped=dropped,
        started_at=_started_at(conn),
    )


def funnel(
    conn: sqlite3.Connection,
    now: datetime,
    days: int,
    *,
    rows: RangeRows | None = None,
) -> list[FunnelRow]:
    loaded = rows if rows is not None else load_range(conn, now, days)
    per_tool: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for _user, tool, confirmed in _funnel_outcomes(loaded.rows, now):
        per_tool[tool][0] += 1
        per_tool[tool][1] += int(confirmed)
    result = [
        FunnelRow(t, d, c, d - c, _rate(d - c, d)) for t, (d, c) in per_tool.items()
    ]
    result.sort(
        key=lambda r: (
            -(r.abandon_rate if r.abandon_rate is not None else -1.0),
            -r.dry_runs,
            r.tool,
        )
    )
    return result


def errors(conn: sqlite3.Connection, now: datetime, days: int) -> list[ErrorRow]:
    start, end = _range(now, days)
    calls = dict(
        conn.execute(
            "SELECT tool, COUNT(*) FROM calls WHERE ts >= ? AND ts <= ? GROUP BY tool",
            (start, end),
        ).fetchall()
    )
    by_outcome: dict[str, dict[str, int]] = defaultdict(dict)
    for tool, outcome, n in conn.execute(
        "SELECT tool, outcome, COUNT(*) FROM calls "
        "WHERE ts >= ? AND ts <= ? AND outcome != 'ok' GROUP BY tool, outcome",
        (start, end),
    ):
        by_outcome[tool][outcome] = n
    ranked = sorted(by_outcome, key=lambda t: (-sum(by_outcome[t].values()), t))[:10]
    out: list[ErrorRow] = []
    for tool in ranked:
        msgs = conn.execute(
            "SELECT error_text, COUNT(*) AS c FROM calls "
            "WHERE ts >= ? AND ts <= ? AND tool = ? AND outcome != 'ok' "
            "AND error_text IS NOT NULL GROUP BY error_text "
            "ORDER BY c DESC, error_text LIMIT 3",
            (start, end, tool),
        ).fetchall()
        out.append(
            ErrorRow(
                tool,
                calls.get(tool, 0),
                dict(sorted(by_outcome[tool].items(), key=lambda kv: -kv[1])),
                [(m, c) for m, c in msgs],
            )
        )
    return out


def latency(conn: sqlite3.Connection, now: datetime, days: int) -> list[LatencyRow]:
    rows: list[LatencyRow] = []
    for tool, (vals, chars) in _durations(conn, now, days).items():
        n = len(vals)
        enough = n >= MIN_SAMPLES
        rows.append(
            LatencyRow(
                tool,
                n,
                _percentile(vals, 50) if enough else None,
                _percentile(vals, 95) if enough else None,
                chars / n,
            )
        )
    rows.sort(key=lambda r: (-(r.p95_ms if r.p95_ms is not None else -1), r.tool))
    return rows


def dead_tools(conn: sqlite3.Connection, now: datetime) -> DeadTools:
    started = _started_at(conn)
    enough = started is not None and now - started >= timedelta(days=DEAD_DAYS)
    if not enough:
        return DeadTools(enough_data=False, started_at=started, tools=[])
    since = _iso(now - timedelta(days=DEAD_DAYS))
    rows = conn.execute(
        "SELECT tool FROM catalog WHERE tool NOT IN "
        "(SELECT DISTINCT tool FROM calls WHERE ts >= ? AND ts <= ?) ORDER BY tool",
        (since, _iso(now)),
    ).fetchall()
    return DeadTools(enough_data=True, started_at=started, tools=[r[0] for r in rows])


def people(
    conn: sqlite3.Connection,
    now: datetime,
    days: int,
    *,
    rows: RangeRows | None = None,
) -> list[PersonRow]:
    data = (rows if rows is not None else load_range(conn, now, days)).rows
    calls: Counter[str | None] = Counter()
    errs: Counter[str | None] = Counter()
    roles: dict[str | None, str | None] = {}
    clients: dict[str | None, set[str]] = defaultdict(set)
    # Vietnam day = UTC date, +1 day when the UTC hour is >= 17 (UTC+7, no DST).
    vn_days: dict[str | None, set[tuple[str, bool]]] = defaultdict(set)
    groups: dict[tuple[str | None, str, str | None], list[float]] = defaultdict(list)
    for ts, secs, user, role, client, tool, key, _dry, outcome in data:
        calls[user] += 1
        if outcome != "ok":
            errs[user] += 1
        if role is not None and (roles.get(user) or "") < role:
            roles[user] = role
        clients[user].add(client)
        vn_days[user].add((ts[:10], ts[11:13] >= "17"))
        groups[(user, tool, key)].append(secs)

    dry: Counter[str | None] = Counter()
    aband: Counter[str | None] = Counter()
    for user, _tool, confirmed in _funnel_outcomes(data, now):
        dry[user] += 1
        aband[user] += int(not confirmed)

    repeats: Counter[str | None] = Counter()
    for (user, _tool, _key), times in groups.items():
        if len(times) >= REPEAT_MIN_CALLS:
            repeats[user] += _count_bursts(times)

    out: list[PersonRow] = []
    for user, n in calls.items():
        d, a = dry[user], aband[user]
        days_active = {
            date.fromisoformat(day) + timedelta(days=int(late))
            for day, late in vn_days[user]
        }
        out.append(
            PersonRow(
                username=user if user is not None else UNKNOWN_USER,
                role=roles.get(user),
                calls=n,
                active_days=len(days_active),
                clients=sorted(clients[user]),
                dry_runs=d,
                abandoned=a,
                abandon_rate=_rate(a, d),
                errors=errs[user],
                repeats=repeats[user],
            )
        )
    out.sort(key=lambda p: (-p.calls, p.username))
    return out


def tools_table(
    conn: sqlite3.Connection,
    now: datetime,
    days: int,
    *,
    rows: RangeRows | None = None,
) -> list[ToolRow]:
    data = (rows if rows is not None else load_range(conn, now, days)).rows
    calls: Counter[str] = Counter()
    errs: Counter[str] = Counter()
    users: dict[str, set[str | None]] = defaultdict(set)
    for _ts, _secs, user, _role, _client, tool, _key, _dry, outcome in data:
        calls[tool] += 1
        if outcome != "ok":
            errs[tool] += 1
        users[tool].add(user)
    durations = _durations(conn, now, days)
    dry: Counter[str] = Counter()
    aband: Counter[str] = Counter()
    for _user, tool, confirmed in _funnel_outcomes(data, now):
        dry[tool] += 1
        aband[tool] += int(not confirmed)
    out: list[ToolRow] = []
    for tool, n in calls.items():
        vals = durations.get(tool, ([], 0))[0]
        p95 = _percentile(vals, 95) if len(vals) >= MIN_SAMPLES else None
        out.append(
            ToolRow(
                tool,
                n,
                len(users[tool] - {None}),
                errs[tool] / n,
                p95,
                _rate(aband[tool], dry[tool]),
            )
        )
    out.sort(key=lambda r: (-r.calls, r.tool))
    return out


def person_recent(
    conn: sqlite3.Connection, username: str, limit: int = 50
) -> list[CallRow]:
    select = (
        "SELECT ts, username, role, client, tool, issue_key, dry_run, outcome, "
        "error_text, duration_ms, result_chars FROM calls WHERE "
    )
    if username == UNKNOWN_USER:
        sql = select + "username IS NULL ORDER BY ts DESC LIMIT ?"
        params: tuple[object, ...] = (limit,)
    else:
        sql = select + "username = ? ORDER BY ts DESC LIMIT ?"
        params = (username, limit)
    return [
        CallRow(
            ts=_parse(r[0]),
            username=r[1],
            role=r[2],
            client=r[3],
            tool=r[4],
            issue_key=r[5],
            dry_run=None if r[6] is None else bool(r[6]),
            outcome=r[7],
            error_text=r[8],
            duration_ms=r[9],
            result_chars=r[10],
        )
        for r in conn.execute(sql, params)
    ]
