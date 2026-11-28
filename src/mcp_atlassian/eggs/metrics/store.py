"""SQLite storage for eggs usage metrics.

The tool call path only ever enqueues (``record`` is non-blocking); a daemon
writer thread owns all writes. Every failure is logged and swallowed.
"""

from __future__ import annotations

import logging
import os
import queue
import sqlite3
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger("mcp-atlassian.eggs.metrics")

RETENTION_DAYS = 180
BATCH_SIZE = 500
FLUSH_INTERVAL = 1.0
PRUNE_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
PRUNE_HOUR = 3
DEFAULT_DB = "/data/metrics.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    ts TEXT NOT NULL,
    username TEXT,
    role TEXT,
    client TEXT NOT NULL,
    tool TEXT NOT NULL,
    issue_key TEXT,
    dry_run INTEGER,
    outcome TEXT NOT NULL,
    error_text TEXT,
    duration_ms INTEGER NOT NULL,
    result_chars INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calls_ts ON calls (ts);
CREATE INDEX IF NOT EXISTS idx_calls_user_ts ON calls (username, ts);
CREATE INDEX IF NOT EXISTS idx_calls_tool_ts ON calls (tool, ts);
CREATE TABLE IF NOT EXISTS views (
    ts TEXT NOT NULL, viewer TEXT NOT NULL, path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog (tool TEXT PRIMARY KEY, last_seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class CallRow:
    ts: datetime
    username: str | None
    role: str | None
    client: str
    tool: str
    issue_key: str | None
    dry_run: bool | None
    outcome: str
    error_text: str | None
    duration_ms: int
    result_chars: int


def metrics_enabled() -> bool:
    return os.environ.get("EGGS_METRICS", "on").strip().lower() not in {
        "off",
        "0",
        "false",
    }


class MetricsRecorder:
    def __init__(
        self,
        db_path: str,
        *,
        max_queue: int = 10_000,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._path = db_path
        self._clock = clock
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=max_queue)
        self._dropped = 0
        self._stopped = False
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._drain_lock = threading.Lock()
        self._last_prune_day: Any = None
        conn = sqlite3.connect(self._path, timeout=5)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('started_at', ?)",
                (_iso(self._clock()),),
            )
            conn.commit()
        finally:
            conn.close()

    @property
    def dropped(self) -> int:
        return self._dropped

    # -- enqueue (call path; never raises, never does I/O) --------------

    def _put(self, kind: str, payload: Any) -> None:
        if self._stopped:
            return
        try:
            self._queue.put_nowait((kind, payload))
        except queue.Full:
            self._dropped += 1
        except Exception:  # pragma: no cover - defensive
            logger.exception("metrics enqueue failed")

    def record(self, row: CallRow) -> None:
        self._put("call", row)

    def record_view(self, viewer: str, path: str) -> None:
        self._put("view", (self._clock(), viewer, path))

    def set_catalog(self, tool_names: Iterable[str]) -> None:
        self._put("catalog", (self._clock(), list(tool_names)))

    # -- lifecycle ------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None or self._stopped:
            return
        self._thread = threading.Thread(
            target=self._run, name="eggs-metrics-writer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        if self._stopped:
            return
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        self.flush()
        self._stopped = True

    def flush(self) -> None:
        """Drain the queue synchronously (used by stop and tests)."""
        try:
            with self._drain_lock:
                while True:
                    batch = self._take_batch()
                    if not batch:
                        return
                    self._write_batch(batch)
        except Exception:
            logger.exception("metrics flush failed")

    # -- reading / maintenance -----------------------------------------

    def connect_readonly(self) -> sqlite3.Connection:
        uri = f"file:{self._path}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=5)

    def prune(self, now: datetime) -> int:
        cutoff = _iso(now - timedelta(days=RETENTION_DAYS))
        conn = sqlite3.connect(self._path, timeout=5)
        try:
            cur = conn.execute("DELETE FROM calls WHERE ts < ?", (cutoff,))
            removed = cur.rowcount
            conn.execute("DELETE FROM views WHERE ts < ?", (cutoff,))
            conn.commit()
            return removed
        finally:
            conn.close()

    # -- writer ---------------------------------------------------------

    def _take_batch(self) -> list[tuple[str, Any]]:
        batch: list[tuple[str, Any]] = []
        while len(batch) < BATCH_SIZE:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return batch

    def _write_batch(self, batch: list[tuple[str, Any]]) -> None:
        conn = sqlite3.connect(self._path, timeout=5)
        try:
            for kind, payload in batch:
                if kind == "call":
                    r: CallRow = payload
                    conn.execute(
                        "INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            _iso(r.ts),
                            r.username,
                            r.role,
                            r.client,
                            r.tool,
                            r.issue_key,
                            None if r.dry_run is None else int(r.dry_run),
                            r.outcome,
                            r.error_text,
                            r.duration_ms,
                            r.result_chars,
                        ),
                    )
                elif kind == "view":
                    ts, viewer, path = payload
                    conn.execute(
                        "INSERT INTO views (ts, viewer, path) VALUES (?,?,?)",
                        (_iso(ts), viewer, path),
                    )
                elif kind == "catalog":
                    ts, names = payload
                    conn.executemany(
                        "INSERT INTO catalog (tool, last_seen) VALUES (?, ?) "
                        "ON CONFLICT(tool) DO UPDATE SET last_seen=excluded.last_seen",
                        [(n, _iso(ts)) for n in names],
                    )
            conn.commit()
        finally:
            conn.close()

    def _maybe_prune(self) -> None:
        local = self._clock().astimezone(PRUNE_TZ)
        if local.hour < PRUNE_HOUR or self._last_prune_day == local.date():
            return
        self._last_prune_day = local.date()
        self.prune(self._clock())

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self._stop_event.wait(FLUSH_INTERVAL)
            try:
                self.flush()
                self._maybe_prune()
            except Exception:
                logger.exception("metrics writer iteration failed")


_lock = threading.Lock()
_recorder: MetricsRecorder | None = None
_failed = False


def get_recorder() -> MetricsRecorder | None:
    global _recorder, _failed
    if not metrics_enabled():
        return None
    with _lock:
        if _recorder is not None:
            return _recorder
        if _failed:
            return None
        path = os.environ.get("EGGS_METRICS_DB", DEFAULT_DB)
        try:
            rec = MetricsRecorder(path)
            rec.start()
        except (sqlite3.Error, OSError) as exc:
            _failed = True
            logger.warning("eggs metrics disabled: cannot open %s (%s)", path, exc)
            return None
        _recorder = rec
        return rec


def reset_recorder() -> None:
    """Stop and clear the singleton (tests)."""
    global _recorder, _failed
    with _lock:
        rec, _recorder, _failed = _recorder, None, False
    if rec is not None:
        rec.stop()
