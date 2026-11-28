"""Starlette handlers for /metrics and /metrics/user/{username}."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response

from . import aggregate
from .auth import get_basic_auth
from .page import DashboardData, render_dashboard, render_person
from .store import MetricsRecorder, get_recorder, metrics_enabled, utcnow

logger = logging.getLogger("mcp-atlassian.eggs.metrics")

# Password hashing is CPU heavy and reachable without credentials, so it runs on
# its own tiny pool (never the default executor the tools use) and is refused
# immediately when both workers are busy.
_VERIFY_WORKERS = 2
_VERIFY_POOL = ThreadPoolExecutor(
    max_workers=_VERIFY_WORKERS, thread_name_prefix="metrics-auth"
)
_VERIFY_SLOTS = threading.BoundedSemaphore(_VERIFY_WORKERS)

_HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}


def _parse_days(request: Request) -> int:
    return 30 if request.query_params.get("days") == "30" else 7


def _build(rec: MetricsRecorder, days: int) -> DashboardData:
    conn = rec.connect_readonly()
    try:
        now = utcnow()
        # SQL-side aggregates first, so their buffers are gone before the
        # (bounded) row set is loaded.
        overview = aggregate.overview(conn, now, days, dropped=rec.dropped)
        errors = aggregate.errors(conn, now, days)
        latency = aggregate.latency(conn, now, days)
        dead = aggregate.dead_tools(conn, now)
        rows = aggregate.load_range(conn, now, days)
        return DashboardData(
            overview=overview,
            funnel=aggregate.funnel(conn, now, days, rows=rows),
            errors=errors,
            latency=latency,
            dead=dead,
            people=aggregate.people(conn, now, days, rows=rows),
            tools=aggregate.tools_table(conn, now, days, rows=rows),
            truncated=rows.truncated,
        )
    finally:
        conn.close()


def _person(rec: MetricsRecorder, username: str) -> list[Any]:
    conn = rec.connect_readonly()
    try:
        return aggregate.person_recent(conn, username, limit=50)
    finally:
        conn.close()


async def _guard(request: Request) -> tuple[str | None, Response | None]:
    """Return (viewer, None) when allowed, else (None, error response)."""
    if not metrics_enabled():
        return None, PlainTextResponse("Not Found", status_code=404)
    auth = get_basic_auth()
    header = request.headers.get("authorization")
    if auth.is_locked(header):
        return None, PlainTextResponse(
            "Quá nhiều lần sai. Thử lại sau 15 phút.",
            status_code=429,
            headers={**_HEADERS, "Retry-After": "900"},
        )
    if not _VERIFY_SLOTS.acquire(blocking=False):
        return None, PlainTextResponse(
            "Máy chủ đang bận. Thử lại sau vài giây.",
            status_code=429,
            headers={**_HEADERS, "Retry-After": "5"},
        )
    loop = asyncio.get_running_loop()
    try:
        fut = loop.run_in_executor(_VERIFY_POOL, auth.check, header)
    except BaseException:
        _VERIFY_SLOTS.release()
        raise
    fut.add_done_callback(lambda _f: _VERIFY_SLOTS.release())
    viewer = await asyncio.shield(fut)
    if viewer is None:
        return None, PlainTextResponse(
            "Cần đăng nhập.",
            status_code=401,
            headers={**_HEADERS, "WWW-Authenticate": 'Basic realm="eggs-metrics"'},
        )
    return viewer, None


def _unavailable() -> Response:
    return PlainTextResponse(
        "Metrics chưa sẵn sàng.", status_code=503, headers=_HEADERS
    )


async def metrics_page(request: Request) -> Response:
    viewer, err = await _guard(request)
    if err is not None or viewer is None:
        return err or _unavailable()
    rec = get_recorder()
    if rec is None:
        return _unavailable()
    days = _parse_days(request)
    try:
        data = await asyncio.to_thread(_build, rec, days)
    except sqlite3.Error:
        logger.exception("metrics page query failed")
        return _unavailable()
    rec.record_view(viewer, request.url.path)
    return HTMLResponse(render_dashboard(data, days), headers=_HEADERS)


async def metrics_user_page(request: Request) -> Response:
    viewer, err = await _guard(request)
    if err is not None or viewer is None:
        return err or _unavailable()
    rec = get_recorder()
    if rec is None:
        return _unavailable()
    username = request.path_params["username"]
    lookup = aggregate.UNKNOWN_USER if username == "-" else username
    try:
        rows = await asyncio.to_thread(_person, rec, lookup)
    except sqlite3.Error:
        logger.exception("metrics person query failed")
        return _unavailable()
    rec.record_view(viewer, request.url.path)
    return HTMLResponse(render_person(lookup, rows), headers=_HEADERS)
