"""FastMCP middleware that times, classifies and records every tool call."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext

from mcp_atlassian.eggs import tools as eggs_tools
from mcp_atlassian.eggs.config import EggsConfig, load_config
from mcp_atlassian.eggs.metrics.classify import (
    UNKNOWN_CLIENT,
    client_from_headers,
    error_text_for,
    extract_dry_run,
    extract_issue_key,
    outcome_from_exception,
    outcome_from_result,
)
from mcp_atlassian.eggs.metrics.store import (
    CallRow,
    MetricsRecorder,
    get_recorder,
    utcnow,
)

logger = logging.getLogger(__name__)

RESOLVE_TIMEOUT = 5.0
_ROLE_PRIORITY = ("lead", "ba", "qc", "dev")
_CONFIG_TTL = 300.0
MAX_PENDING = 50
NEGATIVE_TTL = 60.0


class UsernameCache:
    """Jira username per PAT, keyed by sha256(token) so no token is kept."""

    def __init__(
        self,
        ttl_seconds: float = 600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._entries: dict[str, tuple[str, float]] = {}
        self._failed: dict[str, float] = {}

    @staticmethod
    def key(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    _key = key

    def set_failed(self, token: str, ttl_seconds: float = NEGATIVE_TTL) -> None:
        """Remember a failed resolution so it is not retried for a while."""
        self._failed[self.key(token)] = self._clock() + ttl_seconds

    def is_failed(self, token: str) -> bool:
        key = self.key(token)
        until = self._failed.get(key)
        if until is None:
            return False
        if self._clock() < until:
            return True
        self._failed.pop(key, None)
        return False

    def get(self, token: str) -> str | None:
        key = self._key(token)
        entry = self._entries.get(key)
        if entry is None:
            return None
        username, ts = entry
        if self._clock() - ts < self.ttl_seconds:
            return username
        self._entries.pop(key, None)
        return None

    def set(self, token: str, username: str) -> None:
        self._entries[self._key(token)] = (username, self._clock())


_config_cache: tuple[EggsConfig | None, float] | None = None


def _cached_config() -> EggsConfig | None:
    global _config_cache
    now = time.monotonic()
    if _config_cache is not None and now - _config_cache[1] < _CONFIG_TTL:
        return _config_cache[0]
    cfg: EggsConfig | None
    if not os.environ.get("EGGS_CONFIG"):
        cfg = None
    else:
        try:
            cfg = load_config()
        except Exception:  # noqa: BLE001
            cfg = None
    _config_cache = (cfg, now)
    return cfg


def reset_config_cache() -> None:
    global _config_cache
    _config_cache = None


def role_for(username: str) -> str | None:
    """Logical role of ``username`` from already-cached project roles.

    Never calls Jira. Priority lead > ba > qc > dev. ``lead`` means the user is
    in the config ``lead_user``/``lead_users``; the config role ``lead_ba``
    (Jira roles such as Business Analysts) maps to ``ba``.
    """
    cfg = _cached_config()
    if cfg is None or not username:
        return None
    norm = username.strip().lower()
    found: set[str] = set()
    if norm == cfg.lead_user.strip().lower() or norm in {
        u.strip().lower() for u in cfg.lead_users
    }:
        found.add("lead")
    role_names: dict[str, str] = {}
    for logical, jira_names in cfg.roles.items():
        if logical.startswith("lead"):
            mapped = "ba"
        elif logical in ("qc", "dev", "ba"):
            mapped = logical
        else:
            continue
        for name in jira_names:
            role_names[name.strip().lower()] = mapped
    for members in eggs_tools._identity_cache.cached_project_role_members():
        for jira_role, users in members.items():
            hit = role_names.get(jira_role.strip().lower())
            if hit and any(norm == str(u).strip().lower() for u in users):
                found.add(hit)
    for role in _ROLE_PRIORITY:
        if role in found:
            return role
    return None


def _result_text(result: Any) -> str:
    parts = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _unwrap(exc: Exception) -> BaseException:
    """FastMCP wraps crashes as ``ToolError("Error calling tool ...")``."""
    cause = exc.__cause__
    if (
        type(exc) is ToolError
        and cause is not None
        and str(exc).startswith("Error calling tool")
    ):
        return cause
    return exc


def _default_token(request: Any) -> str | None:
    state = getattr(request, "state", None)
    token = getattr(state, "user_atlassian_token", None) if state is not None else None
    return token if isinstance(token, str) and token else None


class _NoContext(Exception):  # noqa: N818
    """No request context to resolve with; not the token's fault."""


async def _default_resolve_username(ctx: Any) -> str | None:
    if ctx is None:
        raise _NoContext
    gateway = await eggs_tools.get_user_gateway(ctx)
    me = await asyncio.to_thread(gateway.myself)
    name = me.get("name") or me.get("key")
    return str(name) if name else None


class MetricsMiddleware(Middleware):
    def __init__(
        self,
        *,
        resolve_username: Callable[[Any], Awaitable[str | None]] | None = None,
        recorder_getter: Callable[[], MetricsRecorder | None] = get_recorder,
        token_getter: Callable[[Any], str | None] | None = None,
        username_cache: UsernameCache | None = None,
        role_getter: Callable[[str], str | None] = role_for,
        resolve_timeout: float = RESOLVE_TIMEOUT,
        max_pending: int = MAX_PENDING,
        catalog_in_list_tools: bool = True,
    ) -> None:
        self._resolve = resolve_username or _default_resolve_username
        self._recorder_getter = recorder_getter
        self._token_getter = token_getter
        self._cache = username_cache or UsernameCache()
        self._role_getter = role_getter
        self._timeout = resolve_timeout
        self._tasks: set[asyncio.Task[None]] = set()
        self._inflight: dict[str, asyncio.Task[str | None]] = {}
        self._max_pending = max_pending
        self._catalog_in_list_tools = catalog_in_list_tools

    # -- request helpers -------------------------------------------------
    @staticmethod
    def _request() -> Any | None:
        try:
            from fastmcp.server.dependencies import get_http_request

            return get_http_request()
        except Exception:  # noqa: BLE001
            return None

    def _token_and_client(self, context: Any) -> tuple[str | None, str]:
        request = self._request()
        client = UNKNOWN_CLIENT
        if request is not None:
            try:
                client = client_from_headers(request.headers)
            except Exception:  # noqa: BLE001
                client = UNKNOWN_CLIENT
        try:
            if self._token_getter is not None:
                token = self._token_getter(context)
            else:
                token = _default_token(request) if request is not None else None
        except Exception:  # noqa: BLE001
            token = None
        return token, client

    # -- recording -------------------------------------------------------
    def _enqueue(self, row: CallRow) -> None:
        try:
            recorder = self._recorder_getter()
            if recorder is not None:
                recorder.record(row)
        except Exception:  # noqa: BLE001
            logger.warning("metrics record failed", exc_info=True)

    def _with_user(self, base: dict[str, Any], username: str | None) -> CallRow:
        role = None
        if username:
            try:
                role = self._role_getter(username)
            except Exception:  # noqa: BLE001
                role = None
        return CallRow(username=username, role=role, **base)

    async def _shared_resolution(self, token: str, ctx: Any) -> str | None:
        """Resolve the username once per token; concurrent callers share it."""
        key = UsernameCache.key(token)
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._do_resolve(token, ctx))
            self._inflight[key] = task
            task.add_done_callback(partial(self._forget_inflight, key))
        return await asyncio.shield(task)

    def _forget_inflight(self, key: str, _task: object) -> None:
        self._inflight.pop(key, None)

    async def _do_resolve(self, token: str, ctx: Any) -> str | None:
        try:
            username = await asyncio.wait_for(self._resolve(ctx), self._timeout)
        except _NoContext:
            return None
        except Exception:  # noqa: BLE001
            username = None
        if username:
            self._cache.set(token, username)
            return username
        self._cache.set_failed(token)
        return None

    async def _resolve_and_enqueue(
        self, base: dict[str, Any], token: str, ctx: Any
    ) -> None:
        try:
            username = await self._shared_resolution(token, ctx)
        except Exception:  # noqa: BLE001
            username = None
        self._enqueue(self._with_user(base, username or None))

    def _finish(self, base: dict[str, Any], token: str | None, ctx: Any) -> None:
        try:
            if base["outcome"] == "auth_error":
                # Never call Jira here: use only what is already cached.
                if token is None:
                    suffix = " [không có token]"
                    cached_name = None
                else:
                    suffix = f" [token #{UsernameCache.key(token)[:8]}]"
                    cached_name = self._cache.get(token)
                text = (base.get("error_text") or "") + suffix
                base = {**base, "error_text": text.lstrip()}
                self._enqueue(self._with_user(base, cached_name))
                return
            if token is None:
                self._enqueue(self._with_user(base, None))
                return
            cached = self._cache.get(token)
            if cached is not None:
                self._enqueue(self._with_user(base, cached))
                return
            if self._cache.is_failed(token) or len(self._tasks) >= self._max_pending:
                self._enqueue(self._with_user(base, None))
                return
            task = asyncio.create_task(self._resolve_and_enqueue(base, token, ctx))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        except Exception:  # noqa: BLE001
            logger.warning("metrics finish failed", exc_info=True)

    @staticmethod
    def _base(
        name: str,
        args: Any,
        client: str,
        outcome: str,
        error_text: str | None,
        started: float,
        chars: int,
        ts: Any = None,
    ) -> dict[str, Any]:
        args = args or {}
        return {
            "ts": ts if ts is not None else utcnow(),
            "client": client,
            "tool": name,
            "issue_key": extract_issue_key(args),
            "dry_run": extract_dry_run(args),
            "outcome": outcome,
            "error_text": error_text,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "result_chars": chars,
        }

    def set_catalog(self, names: Sequence[str]) -> None:
        try:
            recorder = self._recorder_getter()
            if recorder is not None:
                recorder.set_catalog(names)
        except Exception:  # noqa: BLE001
            logger.warning("metrics catalog failed", exc_info=True)

    def record_rejected_call(
        self, name: str, arguments: Any, exc: Exception, ctx: Any = None
    ) -> None:
        """Record a call the server rejected before the middleware chain ran."""
        try:
            token, client = self._token_and_client(None)
            cause = _unwrap(exc)
            outcome = outcome_from_exception(cause)
            base = self._base(
                name,
                arguments,
                client,
                outcome,
                error_text_for(outcome, cause, None),
                time.perf_counter(),
                0,
            )
            self._finish(base, token, ctx)
        except Exception:  # noqa: BLE001
            logger.warning("metrics classify failed", exc_info=True)

    # -- hooks -----------------------------------------------------------
    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        started = time.perf_counter()
        started_ts = utcnow()
        name = context.message.name
        args = getattr(context.message, "arguments", None)
        try:
            result = await call_next(context)
        except Exception as exc:
            try:
                token, client = self._token_and_client(context)
                cause = _unwrap(exc)
                outcome = outcome_from_exception(cause)
                base = self._base(
                    name,
                    args,
                    client,
                    outcome,
                    error_text_for(outcome, cause, None),
                    started,
                    0,
                    started_ts,
                )
                self._finish(base, token, context.fastmcp_context)
            except Exception:  # noqa: BLE001
                logger.warning("metrics classify failed", exc_info=True)
            raise
        try:
            token, client = self._token_and_client(context)
            text = _result_text(result)
            outcome = outcome_from_result(text)
            base = self._base(
                name,
                args,
                client,
                outcome,
                error_text_for(outcome, None, text),
                started,
                len(text),
                started_ts,
            )
            self._finish(base, token, context.fastmcp_context)
        except Exception:  # noqa: BLE001
            logger.warning("metrics classify failed", exc_info=True)
        return result

    async def on_list_tools(self, context: MiddlewareContext, call_next: Any) -> Any:
        tools: Sequence[Any] = await call_next(context)
        if self._catalog_in_list_tools:
            self.set_catalog([t.name for t in tools])
        return tools
