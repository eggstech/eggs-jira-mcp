from __future__ import annotations

import pytest
from fastmcp.exceptions import NotFoundError, ToolError
from pydantic import BaseModel, ValidationError
from requests.exceptions import HTTPError

from mcp_atlassian.eggs.gateway import JiraError
from mcp_atlassian.eggs.metrics.classify import (
    client_from_headers,
    error_text_for,
    extract_dry_run,
    extract_issue_key,
    outcome_from_exception,
    outcome_from_result,
    redact_error,
)
from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"key": "eggsbox-12"}, "EGGSBOX-12"),
        ({"issue_key": "rfid-3"}, "RFID-3"),
        ({"key": "", "issue_key": "ab_1-9"}, "AB_1-9"),
        ({"key": "not a key"}, None),
        ({"key": 12}, None),
        ({}, None),
    ],
)
def test_extract_issue_key(args, expected):
    assert extract_issue_key(args) == expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"dry_run": True}, True),
        ({"dry_run": False}, False),
        ({}, None),
        ({"dry_run": "false"}, False),
        ({"dry_run": "FALSE"}, False),
        ({"dry_run": "True"}, True),
        ({"dry_run": "true"}, True),
        ({"dry_run": "maybe"}, None),
        ({"dry_run": 1}, None),
        ({"dry_run": None}, None),
    ],
)
def test_extract_dry_run(args, expected):
    assert extract_dry_run(args) is expected


def test_outcome_from_result():
    assert outcome_from_result('{"ok": false, "message": "x"}') == "tool_error"
    assert outcome_from_result('{"ok": true}') == "ok"
    assert outcome_from_result("done") == "ok"
    assert outcome_from_result("[1]") == "ok"


def _validation_error() -> ValidationError:
    class M(BaseModel):
        a: int

    try:
        M(a="x")  # type: ignore[arg-type]
    except ValidationError as exc:
        return exc
    raise AssertionError


def _http(status: int) -> HTTPError:
    class R:
        status_code = status

    return HTTPError("boom", response=R())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_validation_error(), "invalid_args"),
        (NotFoundError("Unknown tool: x"), "invalid_args"),
        (ToolError("PAT không hợp lệ"), "auth_error"),
        (ToolError("Bạn thiếu quyền"), "auth_error"),
        (ToolError("HTTP 403"), "auth_error"),
        (ToolError("Invalid token"), "auth_error"),
        (ToolError("something else"), "tool_error"),
        (_http(401), "auth_error"),
        (_http(403), "auth_error"),
        (_http(500), "exception"),
        (JiraError("x", status_code=403), "auth_error"),
        (MCPAtlassianAuthenticationError("x"), "auth_error"),
        (RuntimeError("x"), "exception"),
    ],
)
def test_outcome_from_exception(exc, expected):
    assert outcome_from_exception(exc) == expected


def test_redact_error():
    assert "SECRET" not in redact_error("bad JQL: project = SECRET")
    assert "SECRET" not in redact_error("bad jql: project = SECRET")
    out = redact_error("token " + "a" * 40)
    assert "***" in out
    assert "a" * 24 not in out
    assert len(redact_error("x " * 500)) <= 200


def test_error_text_for():
    assert error_text_for("ok", None, "done") is None
    assert error_text_for("exception", RuntimeError("secret detail"), None) == (
        "RuntimeError"
    )
    assert (
        error_text_for("tool_error", None, '{"ok": false, "message": "Không được"}')
        == "Không được"
    )
    assert error_text_for("tool_error", None, '{"ok": false, "error": "e1"}') == "e1"
    out = error_text_for("auth_error", ToolError("token " + "b" * 40), None)
    assert out is not None and "b" * 24 not in out
    out = error_text_for("tool_error", ToolError("see https://x.y/z?t=1"), None)
    assert out is not None and "https" not in out


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"X-Eggs-Client": "cursor", "User-Agent": "claude-code/1.0"}, "cursor"),
        ({"x-eggs-client": "Hermes"}, "hermes"),
        ({"x-eggs-client": "weird", "user-agent": "Cursor/0.4"}, "cursor"),
        ({"User-Agent": "claude-cli/2"}, "claude-code"),
        ({"User-Agent": "opencode/1"}, "opencode"),
        ({"User-Agent": "Gemini-Antigravity"}, "antigravity"),
        ({"User-Agent": "python-httpx"}, "khác"),
        ({}, "khác"),
    ],
)
def test_client_from_headers(headers, expected):
    assert client_from_headers(headers) == expected
