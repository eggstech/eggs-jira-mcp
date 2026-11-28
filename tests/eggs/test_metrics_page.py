from __future__ import annotations

import base64
import importlib.util
import sqlite3
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from mcp_atlassian.eggs.metrics import auth as auth_mod
from mcp_atlassian.eggs.metrics import store
from mcp_atlassian.eggs.metrics.auth import BasicAuth, hash_password, verify_password
from mcp_atlassian.eggs.metrics.store import CallRow, utcnow

PW = "correct horse"


def _basic(user: str, pw: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _row(**kw) -> CallRow:
    base = {
        "ts": utcnow() - timedelta(hours=1),
        "username": "henry",
        "role": "dev",
        "client": "claude-code",
        "tool": "jira_eggs_start",
        "issue_key": "RFID-12",
        "dry_run": False,
        "outcome": "ok",
        "error_text": None,
        "duration_ms": 10,
        "result_chars": 100,
    }
    base.update(kw)
    return CallRow(**base)  # type: ignore[arg-type]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    users = tmp_path / "users"
    users.write_text(f"pm:{hash_password(PW, iterations=1000)}\n")
    monkeypatch.setenv("EGGS_METRICS", "on")
    monkeypatch.setenv("EGGS_METRICS_DB", str(tmp_path / "m.db"))
    monkeypatch.setenv("EGGS_METRICS_USERS", str(users))
    store.reset_recorder()
    clock = Clock()
    auth_mod.set_basic_auth(BasicAuth(str(users), clock=clock))
    from mcp_atlassian.servers.main import main_mcp

    client = TestClient(main_mcp.http_app(), raise_server_exceptions=False)
    rec = store.get_recorder()
    assert rec is not None

    class E:
        pass

    e = E()
    e.client, e.rec, e.clock, e.db = client, rec, clock, tmp_path / "m.db"  # type: ignore[attr-defined]
    yield e
    store.reset_recorder()
    auth_mod.set_basic_auth(None)


def _get(env, path="/metrics", **kw):
    return env.client.get(path, headers=_basic("pm", PW), **kw)


def test_no_auth_401_with_challenge(env):
    r = env.client.get("/metrics")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == 'Basic realm="eggs-metrics"'


def test_wrong_password_401(env):
    r = env.client.get("/metrics", headers=_basic("pm", "nope"))
    assert r.status_code == 401
    r = env.client.get("/metrics", headers=_basic("ghost", PW))
    assert r.status_code == 401


def test_five_failures_lock_15_min(env):
    for _ in range(5):
        assert env.client.get("/metrics", headers=_basic("pm", "x")).status_code == 401
    assert _get(env).status_code == 429
    env.clock.t += 901
    assert _get(env).status_code == 200


def test_missing_accounts_file_is_401_not_500(env, tmp_path):
    auth_mod.set_basic_auth(BasicAuth(str(tmp_path / "absent")))
    assert _get(env).status_code == 401


def test_ok_renders_sections_and_headers(env):
    env.rec.record(_row())
    env.rec.flush()
    r = _get(env)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-robots-tag"] == "noindex"
    for h in (
        "Người dùng",
        "Phễu chạy thử",
        "Lỗi theo tool",
        "Tốc độ",
        "Tool không ai gọi",
        "Theo từng người",
        "Theo từng tool",
    ):
        assert h in r.text, h
    assert 'name="viewport"' in r.text
    assert _get(env, params={"days": "30"}).status_code == 200
    assert _get(env, params={"days": "abc"}).status_code == 200


def test_no_absolute_links(env):
    env.rec.record(_row(username="a/b"))
    env.rec.flush()
    html = _get(env).text
    assert 'href="/' not in html
    assert "src=" not in html
    assert 'href="metrics/user/a%2Fb"' in html
    assert 'href="metrics?days=30"' in html


def test_username_with_html_is_escaped(env):
    env.rec.record(_row(username="<script>x</script>"))
    env.rec.flush()
    html = _get(env).text
    assert "<script>x</script>" not in html
    assert "&lt;script&gt;" in html


def test_person_page_lists_recent_calls(env):
    env.rec.record(_row(username="a/b", tool="jira_eggs_finish", issue_key="K-9"))
    env.rec.flush()
    r = _get(env, "/metrics/user/" + quote("a/b", safe=""))
    assert r.status_code == 200
    assert "jira_eggs_finish" in r.text and "K-9" in r.text
    assert 'href="../../metrics"' in r.text
    assert 'href="/' not in r.text


def test_person_page_unknown_bucket(env):
    env.rec.record(_row(username=None, tool="jira_eggs_next"))
    env.rec.flush()
    r = _get(env, "/metrics/user/-")
    assert r.status_code == 200 and "jira_eggs_next" in r.text
    assert 'href="metrics/user/-"' in _get(env).text


def test_person_page_unknown_user_empty_not_500(env):
    r = _get(env, "/metrics/user/nobody")
    assert r.status_code == 200
    r = _get(env, "/metrics/user/%3Cscript%3E")
    assert r.status_code == 200 and "<script>" not in r.text


def test_view_recorded_in_views_not_calls(env):
    _get(env)
    env.rec.flush()
    conn = sqlite3.connect(env.db)
    try:
        assert conn.execute("SELECT viewer, path FROM views").fetchall() == [
            ("pm", "/metrics")
        ]
        assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0
    finally:
        conn.close()


def test_disabled_returns_404(env, monkeypatch):
    monkeypatch.setenv("EGGS_METRICS", "off")
    assert _get(env).status_code == 404
    assert env.client.get("/metrics").status_code == 404


def test_hash_roundtrip_and_wrong_password():
    enc = hash_password("s3cret-pass", iterations=1000)
    assert enc.startswith("pbkdf2_sha256$1000$")
    assert verify_password("s3cret-pass", enc)
    assert not verify_password("other", enc)
    assert not verify_password("x", "garbage")


def test_account_script_prints_only_line(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location(
        "eggs_metrics_user",
        Path(__file__).resolve().parents[2] / "scripts" / "eggs_metrics_user.py",
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    answers = iter(["longenough1", "longenough1"])
    monkeypatch.setattr(mod.getpass, "getpass", lambda prompt="": next(answers))
    assert mod.main(["pm"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and out.startswith("pm:pbkdf2_sha256$")
    assert "longenough1" not in out
    assert verify_password("longenough1", out.strip().split(":", 1)[1])

    answers = iter(["longenough1", "different11"])
    assert mod.main(["pm"]) == 1
    assert mod.main(["bad:name"]) == 2


def test_unknown_username_costs_same_pbkdf2_iterations(tmp_path, monkeypatch):
    users = tmp_path / "users"
    users.write_text(f"pm:{hash_password(PW, iterations=4321)}\n")
    seen: list[int] = []
    real = auth_mod.hashlib.pbkdf2_hmac

    def spy(name, password, salt, iterations, dklen=None):
        seen.append(iterations)
        return real(name, password, salt, iterations, dklen)

    monkeypatch.setattr(auth_mod.hashlib, "pbkdf2_hmac", spy)
    ba = BasicAuth(str(users))
    assert ba.check(_basic("pm", "wrong")["Authorization"]) is None
    assert ba.check(_basic("ghost", "wrong")["Authorization"]) is None
    assert seen == [4321, 4321]


def test_unknown_username_defaults_to_default_iterations(tmp_path, monkeypatch):
    seen: list[int] = []
    monkeypatch.setattr(
        auth_mod.hashlib,
        "pbkdf2_hmac",
        lambda n, p, s, i, d=None: seen.append(i) or b"\0" * 32,
    )
    ba = BasicAuth(str(tmp_path / "absent"))
    assert ba.check(_basic("ghost", "x")["Authorization"]) is None
    assert seen == [auth_mod.DEFAULT_ITERATIONS]


def test_busy_password_verification_returns_429_without_hashing(env, monkeypatch):
    import threading

    from mcp_atlassian.eggs.metrics import web

    sem = threading.BoundedSemaphore(1)
    assert sem.acquire(blocking=False)
    monkeypatch.setattr(web, "_VERIFY_SLOTS", sem)
    calls: list[int] = []
    monkeypatch.setattr(
        auth_mod, "verify_password", lambda *a, **k: calls.append(1) or False
    )
    r = _get(env)
    assert r.status_code == 429
    assert r.headers["retry-after"]
    assert calls == []
    sem.release()
    monkeypatch.setattr(auth_mod, "verify_password", verify_password)
    assert _get(env).status_code == 200


def test_verify_runs_on_dedicated_executor(env, monkeypatch):
    import threading

    names: list[str] = []
    real = auth_mod.verify_password

    def spy(*a, **k):
        names.append(threading.current_thread().name)
        return real(*a, **k)

    monkeypatch.setattr(auth_mod, "verify_password", spy)
    assert _get(env).status_code == 200
    assert names and all(n.startswith("metrics-auth") for n in names)
