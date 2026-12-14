from __future__ import annotations

import hashlib
from types import SimpleNamespace

from mcp_atlassian.eggs.repeat_guard import RepeatGuard, caller_key


def test_third_identical_failure_hits():
    g = RepeatGuard()
    assert [g.hit("u", "t", "m", n) for n in (0, 10, 20)] == [False, False, True]


def test_window_expiry():
    g = RepeatGuard()
    g.hit("u", "t", "m", 0)
    g.hit("u", "t", "m", 10)
    assert g.hit("u", "t", "m", 400) is False


def test_different_caller_tool_or_message_do_not_count_together():
    g = RepeatGuard()
    g.hit("u", "t", "m", 0)
    g.hit("u", "t", "m", 1)
    assert g.hit("u2", "t", "m", 2) is False
    assert g.hit("u", "t2", "m", 3) is False
    assert g.hit("u", "t", "m2", 4) is False


def test_entries_bounded():
    g = RepeatGuard(max_entries=1000)
    for i in range(5000):
        g.hit(f"u{i}", "t", "m", i)
    assert len(g._entries) <= 1000


def _ctx(token):
    state = SimpleNamespace(user_atlassian_token=token)
    req = SimpleNamespace(state=state)
    return SimpleNamespace(request_context=SimpleNamespace(request=req))


def test_caller_key_hashes_token_and_never_stores_it():
    key = caller_key(_ctx("secret-pat"))
    assert key == hashlib.sha256(b"secret-pat").hexdigest()[:16]
    assert "secret" not in key


def test_caller_key_anon_without_token_or_request():
    assert caller_key(_ctx(None)) == "anon"
    assert caller_key(SimpleNamespace(request_context=None)) == "anon"
