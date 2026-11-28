"""Fix round 1: dedup/negative cache/cap, defaults, AtlassianMCP wiring."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest
from fastmcp import Client
from starlette.requests import Request

from mcp_atlassian.eggs import tools as eggs_tools
from mcp_atlassian.eggs.metrics import middleware as mw
from mcp_atlassian.eggs.metrics.middleware import MetricsMiddleware, UsernameCache
from tests.eggs.test_metrics_middleware import FakeRecorder, build, drain


@pytest.mark.asyncio
async def test_concurrent_calls_same_token_resolve_once():
    rec = FakeRecorder()
    calls = []
    gate = asyncio.Event()

    async def resolver(ctx):
        calls.append(1)
        await gate.wait()
        return "henry"

    app, m = build(rec, resolver=resolver)
    async with Client(app) as c:
        await asyncio.gather(*[c.call_tool("ok_tool", {}) for _ in range(5)])
        gate.set()
        await drain(m)
    assert len(calls) == 1
    assert [r.username for r in rec.rows] == ["henry"] * 5


@pytest.mark.asyncio
async def test_failed_resolution_is_negative_cached():
    rec = FakeRecorder()
    calls = []

    async def resolver(ctx):
        calls.append(1)
        raise RuntimeError("401")

    app, m = build(rec, resolver=resolver)
    async with Client(app) as c:
        await c.call_tool("ok_tool", {})
        await drain(m)
        await c.call_tool("ok_tool", {})  # negative cache: immediate, no Jira
        assert len(rec.rows) == 2
        await drain(m)
    assert len(calls) == 1
    assert all(r.username is None for r in rec.rows)


def test_negative_cache_expires():
    now = [0.0]
    cache = UsernameCache(clock=lambda: now[0])
    cache.set_failed("t")
    assert cache.is_failed("t")
    now[0] = 61
    assert not cache.is_failed("t")


@pytest.mark.asyncio
async def test_pending_cap_enqueues_none_immediately():
    rec = FakeRecorder()
    gate = asyncio.Event()

    async def resolver(ctx):
        await gate.wait()
        return "henry"

    app, m = build(rec, resolver=resolver, max_pending=2)
    async with Client(app) as c:
        await asyncio.gather(*[c.call_tool("ok_tool", {}) for _ in range(5)])
        assert len(m._tasks) <= 2
        assert len(rec.rows) == 3 and all(r.username is None for r in rec.rows)
        gate.set()
        await drain(m)
    assert len(rec.rows) == 5


def _request(token=None, ua="claude-cli/1"):
    state = {"user_atlassian_token": token} if token else {}
    return Request(
        {
            "type": "http",
            "headers": [(b"user-agent", ua.encode())],
            "state": state,
        }
    )


def test_default_token_getter_reads_request_state(monkeypatch):
    monkeypatch.setattr(
        MetricsMiddleware, "_request", staticmethod(lambda: _request("pat-x"))
    )
    token, client = MetricsMiddleware(recorder_getter=lambda: None)._token_and_client(
        None
    )
    assert token == "pat-x" and client == "claude-code"
    monkeypatch.setattr(MetricsMiddleware, "_request", staticmethod(lambda: _request()))
    token, _ = MetricsMiddleware(recorder_getter=lambda: None)._token_and_client(None)
    assert token is None
    monkeypatch.setattr(MetricsMiddleware, "_request", staticmethod(lambda: None))
    token, client = MetricsMiddleware(recorder_getter=lambda: None)._token_and_client(
        None
    )
    assert token is None and client == "khác"


@pytest.mark.asyncio
async def test_default_resolver_uses_user_gateway_myself(monkeypatch):
    class FakeGateway:
        def myself(self):
            return {"name": "henry", "key": "JIRAUSER1"}

    seen = []

    async def fake_get_user_gateway(ctx, *, write=False):
        seen.append(ctx)
        return FakeGateway()

    monkeypatch.setattr(eggs_tools, "get_user_gateway", fake_get_user_gateway)
    assert await mw._default_resolve_username(object()) == "henry"
    assert len(seen) == 1
    with pytest.raises(mw._NoContext):
        await mw._default_resolve_username(None)


# --- real AtlassianMCP path ------------------------------------------------
def _configure(monkeypatch, tmp_path: Path, env: dict[str, str | None]):
    monkeypatch.setenv("JIRA_URL", "https://jira.example.test")
    monkeypatch.setenv("JIRA_PERSONAL_TOKEN", "placeholder")
    monkeypatch.setenv("ATLASSIAN_OAUTH_PROXY_ENABLE", "false")
    monkeypatch.setenv("FASTMCP_HOME", str(tmp_path / "fm"))
    monkeypatch.setenv("EGGS_METRICS", "off")
    for k, v in env.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


@pytest.fixture
def atlassian(monkeypatch, tmp_path):
    def make(env):
        _configure(monkeypatch, tmp_path, env)
        main_module = importlib.import_module("mcp_atlassian.servers.main")
        rec = FakeRecorder()

        async def resolver(ctx):
            return "henry"

        m = MetricsMiddleware(
            resolve_username=resolver,
            recorder_getter=lambda: rec,
            token_getter=lambda ctx: "pat-1",
            catalog_in_list_tools=False,
        )
        main_module.main_mcp.add_middleware(m)
        return main_module.main_mcp, m, rec

    added = []
    yield lambda env: (lambda r: (added.append((r[0], r[1])), r)[1])(make(env))
    for server, m in added:
        server.middleware.remove(m)


@pytest.mark.asyncio
async def test_unknown_and_filtered_tool_calls_recorded_as_invalid_args(atlassian):
    server, m, rec = atlassian(
        {"READ_ONLY_MODE": "true", "ENABLED_TOOLS": None, "TOOLSETS": "all"}
    )
    async with Client(server) as c:
        r1 = await c.call_tool_mcp(
            "jira_create_issue",
            {"project_key": "A", "summary": "s", "issue_type": "Bug"},
        )
        r2 = await c.call_tool_mcp("jira_no_such_tool", {"key": "abc-1"})
    await drain(m)
    assert r1.isError and r2.isError
    assert [r.tool for r in rec.rows] == ["jira_create_issue", "jira_no_such_tool"]
    assert {r.outcome for r in rec.rows} == {"invalid_args"}
    assert all(r.username == "henry" for r in rec.rows)
    assert rec.rows[1].issue_key == "ABC-1"


@pytest.mark.asyncio
async def test_catalog_is_filtered_list_clients_receive(atlassian):
    server, m, rec = atlassian(
        {"READ_ONLY_MODE": "true", "ENABLED_TOOLS": None, "TOOLSETS": "all"}
    )
    async with Client(server) as c:
        visible = {t.name for t in await c.list_tools()}
    assert "jira_create_issue" not in visible
    assert set(rec.catalog) == visible
