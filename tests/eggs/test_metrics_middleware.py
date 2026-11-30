from __future__ import annotations

import asyncio

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from mcp_atlassian.eggs import tools as eggs_tools
from mcp_atlassian.eggs.metrics import middleware as mw
from mcp_atlassian.eggs.metrics.middleware import (
    MetricsMiddleware,
    UsernameCache,
    role_for,
)

PAT_MSG = "Thao tác ghi yêu cầu token cá nhân (PAT) của người dùng"


class FakeRecorder:
    def __init__(self, *, fail: bool = False) -> None:
        self.rows: list = []
        self.catalog: list[str] = []
        self.fail = fail

    def record(self, row) -> None:
        if self.fail:
            raise RuntimeError("disk full")
        self.rows.append(row)

    def set_catalog(self, names) -> None:
        self.catalog = list(names)


def build(rec, *, token="pat-1", resolver=None, role=lambda u: None, **kw):
    async def default_resolver(ctx):
        return "henry"

    app = FastMCP("t")

    @app.tool
    def ok_tool(key: str = "", text: str = "") -> str:
        return "hello"

    @app.tool
    def failing_tool() -> str:
        return '{"ok": false, "message": "no"}'

    @app.tool
    def pat_tool() -> str:
        raise ToolError(PAT_MSG + " trong Authorization header")

    @app.tool
    def boom_tool() -> str:
        raise RuntimeError("secret detail")

    m = MetricsMiddleware(
        resolve_username=resolver or default_resolver,
        recorder_getter=lambda: rec,
        token_getter=lambda ctx: token,
        role_getter=role,
        **kw,
    )
    app.add_middleware(m)
    return app, m


async def drain(m):
    while m._tasks:
        await asyncio.gather(*list(m._tasks))


@pytest.mark.asyncio
async def test_ok_call_recorded_with_duration_and_chars():
    rec = FakeRecorder()
    app, m = build(rec)
    async with Client(app) as c:
        await c.call_tool("ok_tool", {"key": "abc-12"})
    await drain(m)
    (row,) = rec.rows
    assert row.tool == "ok_tool" and row.outcome == "ok"
    assert row.result_chars == 5 and row.duration_ms >= 0
    assert row.issue_key == "ABC-12" and row.username == "henry"


@pytest.mark.asyncio
async def test_ok_false_is_tool_error_and_result_unchanged():
    rec = FakeRecorder()
    app, m = build(rec)
    async with Client(app) as c:
        res = await c.call_tool("failing_tool", {})
    await drain(m)
    assert res.content[0].text == '{"ok": false, "message": "no"}'
    assert rec.rows[0].outcome == "tool_error"


@pytest.mark.asyncio
async def test_toolerror_pat_is_auth_error_and_reraised():
    rec = FakeRecorder()
    app, m = build(rec)
    async with Client(app) as c:
        with pytest.raises(ToolError) as ei:
            await c.call_tool("pat_tool", {})
    assert PAT_MSG in str(ei.value)
    await drain(m)
    assert rec.rows[0].outcome == "auth_error"
    assert rec.rows[0].username is None


@pytest.mark.asyncio
async def test_runtime_error_is_exception_with_class_name_only():
    rec = FakeRecorder()
    app, m = build(rec)
    async with Client(app) as c:
        with pytest.raises(ToolError):
            await c.call_tool("boom_tool", {})
    await drain(m)
    row = rec.rows[0]
    assert row.outcome == "exception"
    assert row.error_text == "RuntimeError"
    assert "secret detail" not in repr(row)


@pytest.mark.asyncio
async def test_text_args_not_stored():
    rec = FakeRecorder()
    app, m = build(rec)
    async with Client(app) as c:
        await c.call_tool("ok_tool", {"text": "bí mật"})
    await drain(m)
    assert "bí mật" not in repr(rec.rows)


@pytest.mark.asyncio
async def test_list_tools_updates_catalog():
    rec = FakeRecorder()
    app, _ = build(rec)
    async with Client(app) as c:
        await c.list_tools()
    assert {"ok_tool", "pat_tool"} <= set(rec.catalog)


@pytest.mark.asyncio
async def test_recorder_raising_does_not_break_call():
    rec = FakeRecorder(fail=True)
    app, m = build(rec)
    async with Client(app) as c:
        res = await c.call_tool("ok_tool", {})
    await drain(m)
    assert res.content[0].text == "hello"


@pytest.mark.asyncio
async def test_unknown_tool_is_invalid_args():
    rec = FakeRecorder()
    app, m = build(rec)
    async with Client(app) as c:
        with pytest.raises(ToolError):
            await c.call_tool("nope", {})
    await drain(m)
    assert rec.rows[0].outcome == "invalid_args"
    assert rec.rows[0].tool == "nope"


@pytest.mark.asyncio
async def test_cache_miss_enqueues_after_resolution_and_hit_is_immediate():
    rec = FakeRecorder()
    calls = []

    gate = asyncio.Event()

    async def resolver(ctx):
        calls.append(1)
        await gate.wait()
        return "henry"

    app, m = build(rec, resolver=resolver, role=lambda u: "lead")
    async with Client(app) as c:
        await c.call_tool("ok_tool", {})
        assert rec.rows == []  # miss: row not yet enqueued, no None row
        gate.set()
        await drain(m)
        assert rec.rows[0].username == "henry" and rec.rows[0].role == "lead"
        await c.call_tool("ok_tool", {})
        assert len(rec.rows) == 2  # hit: immediate
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_resolution_timeout_enqueues_with_none_username():
    rec = FakeRecorder()

    async def slow(ctx):
        await asyncio.sleep(5)

    app, m = build(rec, resolver=slow, resolve_timeout=0.05)
    async with Client(app) as c:
        await c.call_tool("ok_tool", {})
    await drain(m)
    assert rec.rows[0].username is None


@pytest.mark.asyncio
async def test_mounted_server_calls_seen_with_client_visible_name():
    rec = FakeRecorder()
    child = FastMCP("child")

    @child.tool
    def eggs_next() -> str:
        return "x"

    parent, m = build(rec)
    parent.mount(child, namespace="jira")
    async with Client(parent) as c:
        names = {t.name for t in await c.list_tools()}
        assert "jira_eggs_next" in names
        await c.call_tool("jira_eggs_next", {})
    await drain(m)
    assert [r.tool for r in rec.rows] == ["jira_eggs_next"]
    assert "jira_eggs_next" in rec.catalog


def test_username_cache_ttl():
    now = [0.0]
    cache = UsernameCache(ttl_seconds=10, clock=lambda: now[0])
    cache.set("tok", "henry")
    assert cache.get("tok") == "henry"
    assert "tok" not in str(cache._entries)
    now[0] = 11
    assert cache.get("tok") is None


def test_role_for_prefers_lead(monkeypatch, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "jira_url: https://j.example\nlead_user: boss\nlead_users: [deputy]\n"
        "link_types: {interrupts: Interrupts, causes: Causes, relates: Relates,"
        " duplicates: Duplicate}\n"
        "roles:\n  lead_ba: [Business Analysts]\n  qc: [Testers]\n  dev: [Developers]\n"
    )
    monkeypatch.setenv("EGGS_CONFIG", str(cfg))
    mw.reset_config_cache()
    eggs_tools.clear_identity_cache()
    eggs_tools._identity_cache.set_project_role_members(
        "P1",
        {
            "Developers": ["amy", "boss"],
            "Testers": ["amy"],
            "Business Analysts": ["bo"],
        },
    )
    try:
        assert role_for("boss") == "lead"
        assert role_for("deputy") == "lead"
        assert role_for("bo") == "ba"
        assert role_for("amy") == "qc"
        assert role_for("zed") is None
    finally:
        eggs_tools.clear_identity_cache()
        mw.reset_config_cache()


@pytest.mark.asyncio
async def test_ts_is_call_start_time_not_finish():
    from datetime import timedelta

    rec = FakeRecorder()
    app, m = build(rec)

    @app.tool
    async def slow_tool() -> str:
        await asyncio.sleep(0.4)
        return "hello"

    before = mw.utcnow()
    async with Client(app) as c:
        await c.call_tool("slow_tool", {})
    after = mw.utcnow()
    await drain(m)
    (row,) = rec.rows
    assert row.ts >= before
    assert row.ts <= after - timedelta(seconds=0.3)


@pytest.mark.asyncio
async def test_auth_error_uses_cached_username_and_adds_token_suffix():
    rec = FakeRecorder()
    cache = UsernameCache()
    cache.set("pat-1", "henry")
    calls = []

    async def resolver(ctx):
        calls.append(ctx)
        return "other"

    app, m = build(rec, resolver=resolver, username_cache=cache)
    async with Client(app) as c:
        with pytest.raises(ToolError):
            await c.call_tool("pat_tool", {})
    await drain(m)
    (row,) = rec.rows
    assert row.outcome == "auth_error"
    assert row.username == "henry"
    prefix = UsernameCache.key("pat-1")[:8]
    assert row.error_text.endswith(f" [token #{prefix}]")
    assert "pat-1" not in repr(row)
    assert calls == []


@pytest.mark.asyncio
async def test_auth_error_without_cache_entry_has_no_username_and_never_resolves():
    rec = FakeRecorder()
    calls = []

    async def resolver(ctx):
        calls.append(ctx)
        return "henry"

    app, m = build(rec, resolver=resolver)
    async with Client(app) as c:
        with pytest.raises(ToolError):
            await c.call_tool("pat_tool", {})
    await drain(m)
    (row,) = rec.rows
    assert row.username is None
    assert row.error_text.endswith(f" [token #{UsernameCache.key('pat-1')[:8]}]")
    assert calls == []


@pytest.mark.asyncio
async def test_auth_error_without_token_says_so():
    rec = FakeRecorder()
    app, m = build(rec, token=None)
    async with Client(app) as c:
        with pytest.raises(ToolError):
            await c.call_tool("pat_tool", {})
    await drain(m)
    (row,) = rec.rows
    assert row.username is None
    assert row.error_text.endswith(" [không có token]")


@pytest.mark.asyncio
async def test_non_auth_errors_get_no_token_suffix():
    rec = FakeRecorder()
    app, m = build(rec)
    async with Client(app) as c:
        with pytest.raises(ToolError):
            await c.call_tool("boom_tool", {})
    await drain(m)
    assert rec.rows[0].error_text == "RuntimeError"
