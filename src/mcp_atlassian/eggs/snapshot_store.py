"""Shared in-memory snapshot of the eggs issue window.

One ``SnapshotStore`` per process holds every ``Issue`` and ``Worklog`` of the
snapshot window (loaded with the bot gateway), keeps them fresh with a
background loop, and exposes the derived ``Snapshot`` to readers lock-free.

Concurrency model:
    * All mutable state lives in one immutable ``_State`` object that is
      replaced by a single reference assignment; readers never take a lock.
    * Writers (``refresh_incremental``, ``refresh_keys`` and the swap step of
      ``full_load``) serialise on ``_lock``. Incremental and keyed refreshes
      fetch while holding it so a stale fetch can never overwrite a newer
      merge. A full load fetches *outside* the lock (it can take ~30 s) and
      keeps an overlay of what writers merged meanwhile, replayed at the swap.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .calendar import WorkCalendar
from .config import EggsConfig
from .escalation import escalate
from .forecast import epic_metrics
from .gateway import JiraGateway
from .health import people_not_updated
from .mapping import issue_from_json, parse_jira_dt
from .model import Issue, Worklog
from .report import (
    Snapshot,
    derive_snapshot,
    snapshot_fields,
    snapshot_jql,
)

logger = logging.getLogger(__name__)

FULL_RELOAD_SECONDS = 1800
INCREMENTAL_SECONDS = 90
STALE_SECONDS = 600
COLD_START_WAIT_SECONDS = 60
MAX_SEARCH_WORKERS = 6
UPDATED_OVERLAP = timedelta(minutes=2)

_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*-\d+$")
_KEY_CHUNK = 100
_MAX_ONE_BY_ONE = 20  # keys retried individually per refresh_keys call
_WORKLOG_WORKING_DAYS = 10
_DONE_KEEP_DAYS = 7


def _canon(value: Any) -> Any:
    """Return an order-independent, repr-stable form of a config value."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _canon(dataclasses.asdict(value))
    if isinstance(value, dict):
        return sorted(((repr(k), _canon(v)) for k, v in value.items()))
    if isinstance(value, (set, frozenset)):
        return sorted(repr(_canon(v)) for v in value)
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    return value


def config_fingerprint(cfg: EggsConfig) -> str:
    """Return a stable hash of the config that snapshot data depends on.

    Covers everything except secrets (``lead_chat_webhook``), so a change to
    holidays, projects, statuses, fields or thresholds yields a new value.

    Args:
        cfg: Eggs configuration.

    Returns:
        Hex digest, deterministic across processes.
    """
    items = [
        (f.name, _canon(getattr(cfg, f.name)))
        for f in dataclasses.fields(cfg)
        if f.name != "lead_chat_webhook"
    ]
    return hashlib.sha256(repr(items).encode("utf-8")).hexdigest()


def _fill_epics(issues: dict[str, Issue]) -> tuple[dict[str, Issue], set[str]]:
    """Fill sub-task ``epic_key`` from the parent, as ``issues_from_search`` does.

    Returns:
        The issues (mutated in place and returned) and the keys that were filled.
    """
    filled: set[str] = set()
    for key, iss in list(issues.items()):
        if iss.epic_key is None and iss.parent_key and iss.parent_key in issues:
            parent = issues[iss.parent_key]
            if parent.epic_key:
                issues[key] = replace(iss, epic_key=parent.epic_key)
                filled.add(key)
    return issues, filled


def _worklog_project(wl: Worklog) -> str:
    return wl.issue_key.rsplit("-", 1)[0]


def filter_snapshot(
    snap: Snapshot,
    projects: frozenset[str],
    cfg: EggsConfig,
    cal: WorkCalendar,
) -> Snapshot:
    """Return a copy of ``snap`` limited to ``projects``.

    The input is shared across users and threads and is never mutated. Nothing
    keyed by an issue of another project survives; ``not_updated`` is
    recomputed from the kept issues and worklogs so no person is revealed
    through a project the caller cannot browse.

    Args:
        snap: Shared snapshot built with the bot token.
        projects: Project keys the user may browse.
        cfg: Eggs configuration (``bot_user`` is excluded from ``not_updated``).
        cal: Working calendar.

    Returns:
        A new ``Snapshot`` containing only data of ``projects``.
    """
    issues = {k: i for k, i in snap.issues.items() if i.project in projects}
    worklogs = [w for w in snap.worklogs if _worklog_project(w) in projects]
    not_updated = [
        u
        for u in people_not_updated(
            list(issues.values()), worklogs=worklogs, today=snap.today, cal=cal
        )
        if u != cfg.bot_user
    ]
    flows = {k: v for k, v in snap.flows.items() if k in issues}
    escalations = {k: v for k, v in snap.escalations.items() if k in issues}
    # An owner may have been taken from a hidden epic/parent's assignee:
    # recompute those escalations without the hidden issues.
    for key in list(escalations):
        iss = issues[key]
        if (iss.parent_key and iss.parent_key not in issues) or (
            iss.epic_key and iss.epic_key not in issues
        ):
            esc = escalate(
                iss,
                snap.flags.get(key, frozenset()),
                story=issues.get(iss.parent_key) if iss.parent_key else None,
                epic=issues.get(iss.epic_key) if iss.epic_key else None,
                today=snap.today,
                cal=cal,
                cfg=cfg,
            )
            if esc is None:
                del escalations[key]
            else:
                escalations[key] = esc
    epics = {k: v for k, v in snap.epics.items() if k in issues}
    # A kept epic may aggregate children of a dropped project: recompute those
    # from kept children only (same call as ``derive_snapshot``).
    dropped_epics = {
        i.epic_key
        for k, i in snap.issues.items()
        if k not in issues and i.epic_key in epics
    }
    for epic_key in dropped_epics:
        children = [i for i in issues.values() if i.epic_key == epic_key]
        epics[epic_key] = epic_metrics(
            epic=issues[epic_key],
            stories=[i for i in children if i.type == "story"],
            flow=flows,
            other_items=[i for i in children if i.type in {"adhoc", "bug"}],
            escalations=escalations,
            cal=cal,
            children=children,
        )
    return Snapshot(
        issues=issues,
        flags={k: v for k, v in snap.flags.items() if k in issues},
        escalations=escalations,
        flows=flows,
        epics=epics,
        not_updated=not_updated,
        today=snap.today,
        worklogs=worklogs,
    )


@dataclass(frozen=True)
class _State:
    """Immutable store contents; replaced wholesale, never mutated."""

    issues: dict[str, Issue]
    filled: frozenset[str]  # keys whose epic_key was inherited from the parent
    worklogs: tuple[Worklog, ...]
    worklog_since: date
    derived: Snapshot
    derived_for: tuple[date, str]
    loaded_for: tuple[date, str]  # (today, fingerprint) of the last full load
    full_loaded_at: float  # clock() of the last successful full load
    last_success: float  # clock() of the last successful full/incremental
    server_mark: datetime  # Jira server time at start of last good cycle
    as_of: datetime


def _is_bad_key_error(err: BaseException) -> bool:
    """True for a client error meaning a key in the search is unusable."""
    status = getattr(err, "status_code", None)
    if status is None:
        response = getattr(err, "response", None)
        status = getattr(response, "status_code", None)
    if status in (400, 404):
        return True
    if status is None:
        return "does not exist" in str(err).lower()
    return False


class SnapshotStore:
    """Process-wide cache of the derived eggs snapshot.

    Args:
        gateway: Gateway authenticated as the bot (sees every project).
        cfg: Eggs configuration.
        cal: Working calendar.
        clock: Monotonic clock in seconds (injectable for tests).
        today_fn: Returns today's date; defaults to today in ``cfg.timezone``.
    """

    def __init__(
        self,
        gateway: JiraGateway,
        cfg: EggsConfig,
        cal: WorkCalendar,
        *,
        clock: Callable[[], float] = time.monotonic,
        today_fn: Callable[[], date] | None = None,
    ) -> None:
        self._gateway = gateway
        self._cfg = cfg
        self._cal = cal
        self._clock = clock
        self._tz = ZoneInfo(cfg.timezone)
        self._today_fn = today_fn or (lambda: datetime.now(self._tz).date())
        self._state: _State | None = None
        self._lock = threading.Lock()  # writers only
        self._swap = threading.Lock()  # guards only the check-and-assign of _state
        self._derive_lock = threading.Lock()  # serialises reader re-derivations
        self._full_lock = threading.Lock()  # one full load at a time
        self._overlay: dict[str, Issue | None] | None = None  # set during full load
        self._ready = threading.Event()  # first full load succeeded
        self._attempted = threading.Event()  # first full load finished (ok or not)
        self._wake = threading.Event()  # nudges the background loop
        self._fingerprint = config_fingerprint(cfg)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ reads

    def snapshot(self) -> Snapshot | None:
        """Return the derived snapshot, or ``None`` when it must not be served.

        ``None`` means not loaded, older than ``STALE_SECONDS`` since the last
        successful refresh, or derived for another day/config and re-deriving
        failed. Never takes the writer lock for the common case.
        """
        state = self._state
        if state is None:
            return None
        if self._clock() - state.last_success > STALE_SECONDS:
            return None
        if state.loaded_for[1] != self._fingerprint:
            return None  # fetched under another config; wait for the reload
        key = self._derive_key()
        if state.derived_for == key:
            return state.derived
        return self._rederive(key)

    def as_of(self) -> datetime | None:
        """Return the wall-clock time of the last successful refresh."""
        state = self._state
        return state.as_of if state is not None else None

    def worklog_window_start(self) -> date:
        """Return the first date covered by the held worklogs."""
        state = self._state
        if state is not None:
            return state.worklog_since
        return self._cal.add_working_days(self._today_fn(), -_WORKLOG_WORKING_DAYS)

    def wait_ready(self, timeout: float) -> bool:
        """Block until the first full load finishes or ``timeout`` passes.

        Wakes as soon as the first attempt ends, whether it succeeded or not.

        Returns:
            ``True`` only when data is loaded.
        """
        self._attempted.wait(timeout)
        return self._ready.is_set()

    def ensure_config(self, cfg: EggsConfig, cal: WorkCalendar) -> bool:
        """Adopt a freshly loaded config; a changed one triggers a full reload.

        Data fetched under the previous config is not served (``snapshot()``
        returns ``None``) until the background loop has reloaded, so callers
        use their fallback path meanwhile.

        Args:
            cfg: Config just read from disk.
            cal: Working calendar built from ``cfg``.

        Returns:
            ``True`` when the config changed.
        """
        fingerprint = config_fingerprint(cfg)
        if fingerprint == self._fingerprint:
            return False
        with self._swap:  # cheap lock: never wait behind a fetching writer
            self._cfg = cfg
            self._cal = cal
            self._tz = ZoneInfo(cfg.timezone)
            self._fingerprint = fingerprint
        self._wake.set()
        return True

    # ----------------------------------------------------------------- writes

    def full_load(self) -> bool:
        """Reload the whole window and swap it in; keep old data on any error.

        Returns:
            ``False`` only when the load failed; ``True`` on success or when
            another full load is already running.
        """
        if not self._full_lock.acquire(blocking=False):
            return True
        try:
            self._full_load_locked()
            return True
        except Exception:  # noqa: BLE001
            logger.warning(
                "Snapshot full load failed; keeping previous data", exc_info=True
            )
            return False
        finally:
            with self._lock:
                self._overlay = None
            self._attempted.set()
            self._full_lock.release()

    def refresh_incremental(self) -> None:
        """Merge issues updated since the last good cycle and reload worklogs."""
        try:
            with self._lock:
                state = self._state
                if state is not None:
                    self._incremental_locked(state)
                    return
            self.full_load()  # nothing held yet: do the initial load instead
        except Exception:  # noqa: BLE001
            logger.warning("Snapshot incremental refresh failed", exc_info=True)

    def refresh_keys(self, keys: Iterable[str]) -> None:
        """Synchronously re-fetch ``keys`` (with changelog) and merge them.

        Worklogs are not reloaded and the staleness clock is not advanced.
        Invalid keys are ignored; keys the search does not return are kept.

        Raises:
            Exception: Whatever the gateway raised; store data is unchanged.
        """
        wanted = sorted({k.upper() for k in keys if _KEY_RE.match(k or "")})
        if not wanted:
            return
        with self._lock:
            state = self._state
            if state is None:
                return
            raw: list[dict] = []
            retry_budget = _MAX_ONE_BY_ONE
            for i in range(0, len(wanted), _KEY_CHUNK):
                chunk = wanted[i : i + _KEY_CHUNK]
                try:
                    raw += self._search_keys(chunk)
                except Exception as err:
                    if not _is_bad_key_error(err) or len(chunk) > retry_budget:
                        raise
                    retry_budget -= len(chunk)
                    raw += self._search_keys_one_by_one(chunk)
            self._commit_merge(
                state,
                raw,
                state.worklogs,
                state.worklog_since,
                refreshed=False,
                server_mark=state.server_mark,
            )

    def _search_keys(self, keys: list[str]) -> list[dict]:
        return self._gateway.search(
            "key in (" + ", ".join(keys) + ")",
            fields=snapshot_fields(self._cfg),
            expand_changelog=True,
        )

    def _search_keys_one_by_one(self, keys: list[str]) -> list[dict]:
        """Retry a failed chunk key by key, skipping keys Jira says are bad.

        Any other error (auth, 5xx, network) still raises.
        """
        raw: list[dict] = []
        for key in keys:
            try:
                raw += self._search_keys([key])
            except Exception as err:
                if not _is_bad_key_error(err):
                    raise
                logger.warning("Skipping bad issue key in refresh: %s", key)
        return raw

    def start(self) -> None:
        """Start the background refresh thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="eggs-snapshot-store", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Ask the background thread to exit after its current step."""
        self._stop.set()
        self._wake.set()

    # --------------------------------------------------------------- internal

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                logger.warning("Snapshot store tick failed", exc_info=True)
            self._wake.wait(INCREMENTAL_SECONDS)
            self._wake.clear()
            if self._stop.is_set():
                break

    def _tick(self) -> None:
        """One loop step: full load when due or needed, else incremental."""
        state = self._state
        if (
            state is None
            or self._clock() - state.full_loaded_at >= FULL_RELOAD_SECONDS
            or state.loaded_for != self._derive_key()
        ):
            if self.full_load() or state is None:
                return
            # Full load failed but data is held: keep it fresh incrementally.
        self.refresh_incremental()

    def _derive_key(self) -> tuple[date, str]:
        return (self._today_fn(), self._fingerprint)

    def _since(self, today: date) -> datetime:
        return datetime(today.year, today.month, today.day, 0, 0, tzinfo=self._tz)

    def _active_projects(self) -> set[str]:
        return {k for k, p in self._cfg.projects.items() if not p.frozen}

    def _load_worklogs(self, today: date) -> tuple[tuple[Worklog, ...], date]:
        start = self._cal.add_working_days(today, -_WORKLOG_WORKING_DAYS)
        since = datetime(start.year, start.month, start.day, 0, 0, tzinfo=self._tz)
        return tuple(self._gateway.worklogs_since(since)), start

    def _derive(
        self, issues: dict[str, Issue], worklogs: tuple[Worklog, ...], today: date
    ) -> Snapshot:
        return derive_snapshot(
            issues, list(worklogs), self._cfg, today, self._cal, self._since(today)
        )

    def _full_load_locked(self) -> None:
        with self._lock:
            self._overlay = {}
        today = self._today_fn()
        key = (today, self._fingerprint)
        mark = self._gateway.server_time()
        raw = self._gateway.search(
            snapshot_jql(self._cfg),
            fields=snapshot_fields(self._cfg),
            expand_changelog=True,
            max_workers=MAX_SEARCH_WORKERS,
        )
        issues = {}
        for item in raw:
            iss = issue_from_json(item, self._cfg)
            issues[iss.key] = iss
        del raw
        worklogs, wl_start = self._load_worklogs(today)
        with self._lock:
            for k, v in (self._overlay or {}).items():
                if v is None:
                    issues.pop(k, None)
                else:
                    issues[k] = v
            issues, filled = _fill_epics(issues)
            derived = self._derive(issues, worklogs, today)
            now = self._clock()
            self._publish(
                _State(
                    issues=issues,
                    filled=frozenset(filled),
                    worklogs=worklogs,
                    worklog_since=wl_start,
                    derived=derived,
                    derived_for=key,
                    loaded_for=key,
                    full_loaded_at=now,
                    last_success=now,
                    server_mark=mark,
                    as_of=datetime.now(self._tz),
                )
            )
            self._overlay = None
        self._ready.set()

    def _incremental_locked(self, state: _State) -> None:
        mark = self._gateway.server_time()
        cutoff = state.server_mark - UPDATED_OVERLAP
        active = sorted(self._active_projects())
        # Relative JQL: an absolute "yyyy/MM/dd HH:mm" is read in the bot user's
        # profile timezone and could land in the future (silently empty result).
        minutes = max(1, math.ceil((mark - cutoff).total_seconds() / 60))
        jql = f"updated >= -{minutes}m"
        if active:
            jql = f"project in ({', '.join(active)}) AND {jql}"
        raw = self._gateway.search(
            jql, fields=snapshot_fields(self._cfg), expand_changelog=True
        )
        today = self._today_fn()
        worklogs, wl_start = self._load_worklogs(today)
        self._commit_merge(
            state, raw, worklogs, wl_start, refreshed=True, server_mark=mark
        )

    def _is_expired(self, raw: dict, today: date) -> bool:
        fields = raw.get("fields") or {}
        category = (fields.get("status") or {}).get("statusCategory") or {}
        if str(category.get("key", "")).lower() != "done":
            return False
        resolved = parse_jira_dt(fields.get("resolutiondate"), self._cfg)
        if resolved is None:
            return False
        return resolved.astimezone(self._tz).date() < today - timedelta(
            days=_DONE_KEEP_DAYS
        )

    def _commit_merge(
        self,
        state: _State,
        raw: list[dict],
        worklogs: tuple[Worklog, ...],
        wl_start: date,
        *,
        refreshed: bool,
        server_mark: datetime,
    ) -> None:
        """Merge raw issues into ``state`` and publish a new state (lock held)."""
        today = self._today_fn()
        active = self._active_projects()
        parsed: dict[str, Issue] = {}
        evict: set[str] = set()
        for item in raw:
            key = item.get("key")
            if not key:
                continue
            project = ((item.get("fields") or {}).get("project") or {}).get("key") or (
                key.split("-")[0]
            )
            if (active and project not in active) or self._is_expired(item, today):
                evict.add(key)
                continue
            parsed[key] = issue_from_json(item, self._cfg)

        issues = dict(state.issues)
        for key in state.filled:  # re-inherit from (possibly changed) parents
            if key in issues:
                issues[key] = replace(issues[key], epic_key=None)
        for key in evict:
            issues.pop(key, None)
        issues.update(parsed)
        issues, filled = _fill_epics(issues)

        if self._overlay is not None:
            for key in evict:
                self._overlay[key] = None
            for key in parsed:
                self._overlay[key] = issues[key]

        derived = self._derive(issues, worklogs, today)
        now = self._clock()
        self._publish(
            replace(
                state,
                issues=issues,
                filled=frozenset(filled),
                worklogs=worklogs,
                worklog_since=wl_start,
                derived=derived,
                derived_for=(today, self._fingerprint),
                last_success=now if refreshed else state.last_success,
                as_of=datetime.now(self._tz) if refreshed else state.as_of,
                server_mark=server_mark,
            )
        )

    def _publish(self, new: _State, expected: _State | None = None) -> bool:
        """Assign ``_state``; with ``expected``, only if it is still current."""
        with self._swap:
            if expected is not None and self._state is not expected:
                return False
            self._state = new
            return True

    def _rederive(self, key: tuple[date, str]) -> Snapshot | None:
        """Re-derive from held data for a new day/config; ``None`` on failure.

        Needs no network, so it never waits for a writer: it derives from the
        state it observed and publishes only if no writer replaced it meanwhile
        (a writer's own commit already derives for the current day).
        """
        try:
            with self._derive_lock:
                state = self._state
                if state is None:
                    return None
                if state.derived_for == key:
                    return state.derived
                derived = self._derive(state.issues, state.worklogs, key[0])
                self._publish(
                    replace(state, derived=derived, derived_for=key), expected=state
                )
                return derived
        except Exception:  # noqa: BLE001
            logger.warning("Snapshot re-derive failed", exc_info=True)
            return None
