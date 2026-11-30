"""Pure helpers that classify one tool call for the usage metrics."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from fastmcp.exceptions import NotFoundError, ToolError
from pydantic import ValidationError

from mcp_atlassian.eggs.tools import _safe_exception_text
from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")
_JQL_RE = re.compile(r"jql.*", re.IGNORECASE | re.DOTALL)
_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{24,}")
_AUTH_RE = re.compile(r"\bpat\b|token|quyền|401|403", re.IGNORECASE)
_MAX_ERROR = 200

_CLIENTS = ("claude-code", "cursor", "opencode", "antigravity", "hermes")
_UA_RULES = (
    ("claude", "claude-code"),
    ("cursor", "cursor"),
    ("opencode", "opencode"),
    ("antigravity", "antigravity"),
    ("gemini", "antigravity"),
    ("hermes", "hermes"),
)
UNKNOWN_CLIENT = "khác"


def extract_issue_key(args: Mapping[str, Any]) -> str | None:
    for name in ("key", "issue_key"):
        value = args.get(name)
        if isinstance(value, str) and value.strip():
            key = value.strip().upper()
            return key if _KEY_RE.match(key) else None
    return None


def extract_dry_run(args: Mapping[str, Any]) -> bool | None:
    value = args.get("dry_run")
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "false"):
            return text == "true"
    return None


def _parse_object(text: str | None) -> dict[str, Any] | None:
    if not text or not text.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def outcome_from_result(result_text: str) -> str:
    data = _parse_object(result_text)
    if data is not None and data.get("ok") is False:
        return "tool_error"
    return "ok"


def _http_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def outcome_from_exception(exc: BaseException) -> str:
    if isinstance(exc, ValidationError | NotFoundError):
        return "invalid_args"
    if isinstance(exc, MCPAtlassianAuthenticationError):
        return "auth_error"
    if isinstance(exc, ToolError):
        return "auth_error" if _AUTH_RE.search(str(exc)) else "tool_error"
    if _http_status(exc) in (401, 403):
        return "auth_error"
    return "exception"


def redact_error(text: str) -> str:
    text = _JQL_RE.sub("", text)
    text = _TOKEN_RE.sub("***", text)
    return text[:_MAX_ERROR]


def error_text_for(
    outcome: str, exc: BaseException | None, result_text: str | None
) -> str | None:
    if outcome == "ok":
        return None
    if outcome == "exception":
        return type(exc).__name__ if exc is not None else None
    if exc is not None:
        return redact_error(_safe_exception_text(exc))
    data = _parse_object(result_text)
    if data is not None:
        for name in ("message", "error"):
            value = data.get(name)
            if isinstance(value, str) and value.strip():
                return redact_error(value)
        errors = data.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, Mapping):
                first = first.get("message")
            if isinstance(first, str) and first.strip():
                extra = len(errors) - 1
                suffix = f" (+{extra} lỗi khác)" if extra else ""
                return redact_error(first + suffix)
    return None


def client_from_headers(headers: Mapping[str, str]) -> str:
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    declared = lowered.get("x-eggs-client", "").strip().lower()
    if declared in _CLIENTS:
        return declared
    agent = lowered.get("user-agent", "").lower()
    for needle, client in _UA_RULES:
        if needle in agent:
            return client
    return UNKNOWN_CLIENT
