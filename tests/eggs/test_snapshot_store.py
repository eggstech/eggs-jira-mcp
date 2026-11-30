from __future__ import annotations

import dataclasses
import threading
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from mcp_atlassian.eggs import snapshot_store as ss
from mcp_atlassian.eggs.calendar import WorkCalendar
from mcp_atlassian.eggs.config import EggsConfig, ProjectConfig
from mcp_atlassian.eggs.gateway import JiraError
from mcp_atlassian.eggs.model import Worklog
from mcp_atlassian.eggs.report import build_snapshot
from mcp_atlassian.eggs.snapshot_store import SnapshotStore, config_fingerprint
from tests.eggs.fakes import FakeGateway

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
TODAY = date(2026, 11, 18)
NOW = datetime(2026, 11, 18, 10, 0, tzinfo=TZ)


@pytest.fixture
def cfg() -> EggsConfig:
    return EggsConfig(
        lead_user="lead",
        jira_url="https://jira.example.test",
        fields={"epic_link": "customfield_epic_link"},
        statuses={
            "todo": "DEV To Do",
            "in_progress": "Dev In Progress",
            "done": "Done",
        },
        issue_types={"epic": ["Epic"], "story": ["Story"], "dev_task": ["Dev Task"]},
        projects={"HMKPOS": ProjectConfig(key="HMKPOS", default_lead_ba="lead")},
    )


@pytest.fixture
def cal() -> WorkCalendar:
    return WorkCalendar(holidays=frozenset())


def raw(
    key: str,
    *,
    status: str = "DEV To Do",
    category: str = "indeterminate",
    resolved: datetime | None = None,
    parent: str | None = None,
    epic: str | None = None,
    summary: str = "S",
    project: str = "HMKPOS",
) -> dict:
    fields: dict = {
        "summary": summary,
        "project": {"key": project},
        "issuetype": {
            "name": "Dev Task" if parent else "Story",
            "subtask": bool(parent),
        },
        "status": {"name": status, "statusCategory": {"key": category}},
    }
    if resolved is not None:
        fields["resolutiondate"] = resolved.isoformat()
    if parent:
        fields["parent"] = {
            "key": parent,
            "fields": {"issuetype": {"name": "Story", "subtask": False}},
        }
    if epic:
        fields["customfield_epic_link"] = epic
    return {"key": key, "fields": fields}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make(cfg, cal, gw, clock=None, today=None):
    clock = clock or Clock()
    today_box = [today or TODAY]
    store = SnapshotStore(gw, cfg, cal, clock=clock, today_fn=lambda: today_box[0])
    return store, clock, today_box


def only_keys(jql: str, issue: dict) -> bool:
    """Search filter: `key in (...)` queries match only those keys."""
    if jql.startswith("key in ("):
        wanted = {k.strip() for k in jql[len("key in (") : -1].split(",")}
        return issue["key"] in wanted
    return True


def test_full_load_derives_snapshot_equal_to_build_snapshot(cfg, cal):
    issues = {
        "HMKPOS-100": raw("HMKPOS-100", epic="HMKPOS-10"),
        "HMKPOS-101": raw("HMKPOS-101", parent="HMKPOS-100"),
    }
    wl = [
        Worklog(
            issue_key="HMKPOS-101",
            author="dev.a",
            started=datetime(2026, 11, 17, 9, 0, tzinfo=TZ),
            seconds=3600,
        )
    ]
    gw = FakeGateway(issues=issues, worklogs=wl, server_now=NOW)
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    snap = store.snapshot()
    assert snap is not None
    expected = build_snapshot(gw, cfg, TODAY, cal, datetime(2026, 11, 18, tzinfo=TZ))
    for name in (
        "issues",
        "flags",
        "escalations",
        "flows",
        "epics",
        "not_updated",
        "today",
        "worklogs",
    ):
        assert getattr(snap, name) == getattr(expected, name), name
    assert snap.issues["HMKPOS-101"].epic_key == "HMKPOS-10"
    assert store.wait_ready(0)
    assert store.as_of() is not None
    assert store.worklog_window_start() == cal.add_working_days(TODAY, -10)


def test_incremental_merges_updated_issue(cfg, cal):
    gw = FakeGateway(
        issues={"HMKPOS-1": raw("HMKPOS-1"), "HMKPOS-2": raw("HMKPOS-2")},
        server_now=NOW,
        search_filter=lambda jql, i: "updated >=" not in jql or i["key"] == "HMKPOS-1",
    )
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    assert store.snapshot().issues["HMKPOS-1"].status == "todo"
    gw.issues["HMKPOS-1"] = raw("HMKPOS-1", status="Dev In Progress")
    gw.issues["HMKPOS-2"] = raw("HMKPOS-2", status="Dev In Progress")  # not "updated"
    store.refresh_incremental()
    snap = store.snapshot()
    assert snap.issues["HMKPOS-1"].status == "in_progress"
    assert snap.issues["HMKPOS-2"].status == "todo"


def test_incremental_evicts_done_issue_resolved_over_7_days_ago(cfg, cal):
    gw = FakeGateway(
        issues={f"HMKPOS-{i}": raw(f"HMKPOS-{i}") for i in (1, 2, 3, 4)},
        server_now=NOW,
        search_filter=lambda jql, i: "updated >=" not in jql or True,
    )
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    old = NOW - timedelta(days=8)
    gw.issues["HMKPOS-1"] = raw(
        "HMKPOS-1", status="Done", category="done", resolved=old
    )
    gw.issues["HMKPOS-2"] = raw(
        "HMKPOS-2", status="Done", category="done", resolved=NOW - timedelta(days=3)
    )
    gw.issues["HMKPOS-3"] = raw("HMKPOS-3", status="Done", category="done")  # no date
    store.refresh_incremental()
    issues = store.snapshot().issues
    assert "HMKPOS-1" not in issues
    assert "HMKPOS-2" in issues
    assert "HMKPOS-3" in issues
    assert "HMKPOS-4" in issues


def test_incremental_uses_server_time_minus_two_minutes(cfg, cal):
    t0 = datetime(2026, 11, 18, 10, 0, 30, tzinfo=TZ)
    t1 = datetime(2026, 11, 18, 10, 1, 30, tzinfo=TZ)
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=t0)
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    gw.server_now = t1
    store.refresh_incremental()
    jql = gw.jql_queries[-1]
    # window starts at the previous good cycle (t0) minus the overlap
    # relative JQL: independent of the bot user's profile timezone
    assert jql == "project in (HMKPOS) AND updated >= -3m"  # 10:01:30 - 09:58:30
    gw.server_now = t1 + timedelta(minutes=5)
    store.refresh_incremental()
    assert gw.jql_queries[-1].endswith("updated >= -7m")  # 10:06:30 - 09:59:30


def test_refresh_keys_updates_only_those_keys(cfg, cal):
    gw = FakeGateway(
        issues={"HMKPOS-1": raw("HMKPOS-1"), "HMKPOS-2": raw("HMKPOS-2")},
        server_now=NOW,
        search_filter=only_keys,
    )
    store, clock, _ = make(cfg, cal, gw)
    store.full_load()
    gw.issues["HMKPOS-1"] = raw("HMKPOS-1", status="Dev In Progress")
    gw.issues["HMKPOS-2"] = raw("HMKPOS-2", status="Dev In Progress")
    as_of = store.as_of()
    clock.t += 100
    store.refresh_keys(["HMKPOS-1", "bad key); drop", ""])
    assert "key in (HMKPOS-1)" == gw.jql_queries[-1]
    issues = store.snapshot().issues
    assert issues["HMKPOS-1"].status == "in_progress"
    assert issues["HMKPOS-2"].status == "todo"
    assert store.as_of() == as_of  # keyed refresh does not advance freshness


def test_snapshot_none_before_load_and_after_stale(cfg, cal):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, clock, _ = make(cfg, cal, gw)
    assert store.snapshot() is None
    store.full_load()
    assert store.snapshot() is not None
    gw.errors_on_search = {"updated >=": JiraError("boom", status_code=500)}
    clock.t += 601
    store.refresh_incremental()  # fails, swallowed
    assert store.snapshot() is None


def test_failed_full_load_keeps_previous_data(cfg, cal):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    before = store.snapshot()
    gw.errors_on_search = {"project in": JiraError("down", status_code=503)}
    store.full_load()  # must not raise
    assert store.snapshot() is before


def test_failed_first_full_load_not_ready(cfg, cal):
    gw = FakeGateway(server_now=NOW, errors_on_search={"project in": JiraError("down")})
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    assert store.snapshot() is None
    assert not store.wait_ready(0)


def test_zero_change_refresh_counts_as_success(cfg, cal):
    gw = FakeGateway(
        issues={"HMKPOS-1": raw("HMKPOS-1")},
        server_now=NOW,
        search_filter=lambda jql, i: "updated >=" not in jql,
    )
    store, clock, _ = make(cfg, cal, gw)
    store.full_load()
    clock.t += 500
    store.refresh_incremental()  # nothing changed
    clock.t += 500  # 1000 s after load, 500 s after last success
    assert store.snapshot() is not None


def test_day_change_never_serves_yesterdays_derivation(cfg, cal):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, today = make(cfg, cal, gw)
    store.full_load()
    assert store.snapshot().today == TODAY
    today[0] = TODAY + timedelta(days=1)
    assert store.snapshot().today == TODAY + timedelta(days=1)


def test_day_change_with_failing_derive_returns_none(cfg, cal, monkeypatch):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, today = make(cfg, cal, gw)
    store.full_load()
    today[0] = TODAY + timedelta(days=1)

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(ss, "derive_snapshot", boom)
    assert store.snapshot() is None


def test_config_change_rederives_and_fingerprint_stable(cfg):
    assert config_fingerprint(cfg) == config_fingerprint(dataclasses.replace(cfg))
    changed = dataclasses.replace(cfg, holidays=frozenset({date(2026, 12, 1)}))
    assert config_fingerprint(changed) != config_fingerprint(cfg)
    a = dataclasses.replace(cfg, lead_users=frozenset({"a", "b", "c"}))
    b = dataclasses.replace(cfg, lead_users=frozenset({"c", "b", "a"}))
    assert config_fingerprint(a) == config_fingerprint(b)


def test_subtask_epic_reinherited_when_parent_epic_changes(cfg, cal):
    gw = FakeGateway(
        issues={
            "HMKPOS-100": raw("HMKPOS-100", epic="HMKPOS-10"),
            "HMKPOS-101": raw("HMKPOS-101", parent="HMKPOS-100"),
        },
        server_now=NOW,
        search_filter=lambda jql, i: (
            "updated >=" not in jql or i["key"] == "HMKPOS-100"
        ),
    )
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    assert store.snapshot().issues["HMKPOS-101"].epic_key == "HMKPOS-10"
    gw.issues["HMKPOS-100"] = raw("HMKPOS-100", epic="HMKPOS-20")
    store.refresh_incremental()
    assert store.snapshot().issues["HMKPOS-101"].epic_key == "HMKPOS-20"


def test_incremental_before_any_load_does_full_load(cfg, cal):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, _ = make(cfg, cal, gw)
    store.refresh_incremental()
    assert store.snapshot() is not None


def test_refresh_keys_during_full_load_survives_swap(cfg, cal):
    release = threading.Event()
    started = threading.Event()

    class SlowGateway(FakeGateway):
        def search(self, jql, fields, *a, **k):
            result = super().search(jql, fields, *a, **k)  # snapshot taken now
            if jql.startswith("project in") and "updated" not in jql:
                started.set()
                release.wait(5)
            return result

    gw = SlowGateway(
        issues={"HMKPOS-1": raw("HMKPOS-1")},
        server_now=NOW,
        search_filter=only_keys,
    )
    store, _, _ = make(cfg, cal, gw)
    release.set()  # initial load must not block
    store.full_load()
    release.clear()
    started.clear()
    t = threading.Thread(target=store.full_load)
    t.start()
    assert started.wait(5)
    gw.issues["HMKPOS-1"] = raw("HMKPOS-1", status="Dev In Progress")
    store.refresh_keys(["HMKPOS-1"])  # writer during full load
    release.set()
    t.join(5)
    assert store.snapshot().issues["HMKPOS-1"].status == "in_progress"


def test_concurrent_refresh_keys_and_incremental(cfg, cal):
    keys = [f"HMKPOS-{i}" for i in range(1, 11)]
    gw = FakeGateway(
        issues={k: raw(k) for k in keys}, server_now=NOW, search_filter=only_keys
    )
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    errors: list[BaseException] = []
    stop = threading.Event()

    def reader() -> None:
        try:
            while not stop.is_set():
                snap = store.snapshot()
                assert snap is not None
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    def writer(i: int, key: str) -> None:
        try:
            gw.issues[key] = raw(key, summary=f"new-{i}")
            store.refresh_keys([key])
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    def incremental() -> None:
        try:
            for _ in range(5):
                store.refresh_incremental()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    readers = [threading.Thread(target=reader) for _ in range(3)]
    writers = [threading.Thread(target=writer, args=(i, k)) for i, k in enumerate(keys)]
    inc = threading.Thread(target=incremental)
    for t in readers:
        t.start()
    inc.start()
    for t in writers:
        t.start()
    for t in writers:
        t.join(10)
    inc.join(10)
    stop.set()
    for t in readers:
        t.join(10)
    assert not errors
    issues = store.snapshot().issues
    for i, k in enumerate(keys):
        assert issues[k].summary == f"new-{i}"


def test_background_thread_loads_and_stops(cfg, cal, monkeypatch):
    monkeypatch.setattr(ss, "INCREMENTAL_SECONDS", 0.01)
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, _ = make(cfg, cal, gw)
    store.start()
    store.start()  # idempotent
    assert store.wait_ready(5)
    store.stop()
    store._thread.join(5)
    assert not store._thread.is_alive()


def test_tick_runs_full_when_due_else_incremental(cfg, cal, monkeypatch):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, clock, today = make(cfg, cal, gw)
    calls: list[str] = []
    monkeypatch.setattr(store, "full_load", lambda: calls.append("full") or True)
    monkeypatch.setattr(store, "refresh_incremental", lambda: calls.append("inc"))
    store._tick()  # nothing loaded
    SnapshotStore.full_load(store)
    monkeypatch.setattr(store, "full_load", lambda: calls.append("full") or True)
    store._tick()
    clock.t += ss.FULL_RELOAD_SECONDS
    store._tick()
    SnapshotStore.full_load(store)
    today[0] += timedelta(days=1)
    store._tick()
    assert calls == ["full", "inc", "full", "full"]
    _ = timezone  # silence unused import in some linters


def test_tick_falls_back_to_incremental_when_full_load_fails(cfg, cal):
    gw = FakeGateway(
        issues={"HMKPOS-1": raw("HMKPOS-1")},
        server_now=NOW,
        search_filter=lambda jql, i: "updated >=" not in jql or True,
    )
    store, clock, _ = make(cfg, cal, gw)
    store.full_load()
    clock.t += ss.FULL_RELOAD_SECONDS  # full reload now due
    gw.errors_on_search = {"statusCategory": JiraError("down", status_code=503)}
    store._tick()  # full load due and failing; incremental must still run
    clock.t += 500
    store._tick()
    assert store.snapshot() is not None  # > 600 s since the full load


def test_snapshot_rederives_on_day_change_while_writer_holds_lock(cfg, cal):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, today = make(cfg, cal, gw)
    store.full_load()
    today[0] = TODAY + timedelta(days=1)
    result: list = []
    with store._lock:  # simulated in-flight incremental
        t = threading.Thread(target=lambda: result.append(store.snapshot()))
        t.start()
        t.join(2)
        assert not t.is_alive()
    assert result[0] is not None
    assert result[0].today == TODAY + timedelta(days=1)


def test_refresh_keys_propagates_errors_and_keeps_data(cfg, cal):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    before = store.snapshot()
    gw.errors_on_search = {"key in": JiraError("down", status_code=503)}
    with pytest.raises(JiraError):
        store.refresh_keys(["HMKPOS-1"])
    assert store.snapshot() is before


def _filter_fixture(cfg):
    from mcp_atlassian.eggs.escalation import Escalation
    from mcp_atlassian.eggs.forecast import EpicMetrics, FlowMetrics
    from mcp_atlassian.eggs.mapping import issue_from_json
    from mcp_atlassian.eggs.report import Snapshot

    keys = ["RIV-1", "RIV-2", "CP-1", "CP-2"]
    issues = {}
    for k in keys:
        proj = k.split("-")[0]
        r = raw(k, project=proj, summary=f"title {k}", parent=f"{proj}-100")
        r["fields"]["status"] = {
            "name": "Dev In Progress",
            "statusCategory": {"key": "indeterminate"},
        }
        r["fields"]["assignee"] = {"name": "ann" if proj == "RIV" else "cpguy"}
        issues[k] = issue_from_json(r, cfg)
    esc = Escalation(level=1, owner="x", since=TODAY)
    fm = FlowMetrics(
        key="",
        due=None,
        forecast_end=None,
        slip_days=None,
        unscheduled=0,
        at_risk=False,
    )
    em = EpicMetrics(
        key="",
        due=None,
        forecast_end=None,
        slip_days=None,
        unscheduled=0,
        unknown_eta=False,
        actors=[],
    )
    wl = [Worklog(issue_key=k, author="w", started=NOW, seconds=60) for k in keys]
    snap = Snapshot(
        issues=issues,
        flags={k: frozenset({"F"}) for k in keys},
        escalations=dict.fromkeys(keys, esc),
        flows={k: dataclasses.replace(fm, key=k) for k in keys},
        epics={k: dataclasses.replace(em, key=k) for k in keys},
        not_updated=["ann", "cpguy"],
        today=TODAY,
        worklogs=wl,
    )
    return snap


def test_filter_snapshot_drops_other_projects_everywhere(cfg, cal):
    snap = _filter_fixture(cfg)
    before = (dict(snap.issues), dict(snap.flags), list(snap.worklogs))
    out = ss.filter_snapshot(snap, frozenset({"RIV"}), cfg, cal)
    assert out is not snap
    assert set(out.issues) == {"RIV-1", "RIV-2"}
    for field in (out.flags, out.escalations, out.flows, out.epics):
        assert set(field) == {"RIV-1", "RIV-2"}
    assert {w.issue_key for w in out.worklogs} == {"RIV-1", "RIV-2"}
    assert all(k.startswith("RIV-") for k in out.issues)
    assert all(i.project == "RIV" for i in out.issues.values())
    assert "cpguy" not in out.not_updated
    assert all(not w.issue_key.startswith("CP-") for w in out.worklogs)
    assert out.today == snap.today
    # shared snapshot untouched
    assert (dict(snap.issues), dict(snap.flags), list(snap.worklogs)) == before
    assert len(snap.issues) == 4


def test_filter_snapshot_empty_projects_returns_nothing(cfg, cal):
    out = ss.filter_snapshot(_filter_fixture(cfg), frozenset(), cfg, cal)
    assert not out.issues and not out.flags and not out.worklogs
    assert out.not_updated == []


def test_filter_snapshot_recomputes_not_updated(cfg, cal):
    snap = _filter_fixture(cfg)
    full = ss.filter_snapshot(snap, frozenset({"RIV", "CP"}), cfg, cal)
    assert set(full.not_updated) == {"ann", "cpguy"}
    out = ss.filter_snapshot(snap, frozenset({"RIV"}), cfg, cal)
    assert out.not_updated == ["ann"]


def test_filter_snapshot_recomputes_cross_project_epic(cfg, cal):
    from mcp_atlassian.eggs.report import derive_snapshot

    def story(key, proj, assignee, epic):
        r = raw(key, project=proj, epic=epic)
        r["fields"]["status"] = {
            "name": "Dev In Progress",
            "statusCategory": {"key": "indeterminate"},
        }
        r["fields"]["assignee"] = {"name": assignee}
        r["fields"]["components"] = [
            {"name": "C1 - CPActor" if proj == "CP" else "R1 - RIVActor"}
        ]
        return r

    epic = raw("RIV-10", project="RIV")
    epic["fields"]["issuetype"] = {"name": "Epic", "subtask": False}
    raws = [
        epic,
        story("RIV-1", "RIV", "ann", "RIV-10"),
        story("CP-1", "CP", "cpguy", "RIV-10"),
    ]
    from mcp_atlassian.eggs.mapping import issue_from_json

    issues = {r["key"]: issue_from_json(r, cfg) for r in raws}
    since = datetime(2026, 11, 18, tzinfo=TZ)
    full = derive_snapshot(issues, [], cfg, TODAY, cal, since)
    assert any(a.actor == "C1 - CPActor" for a in full.epics["RIV-10"].actors)
    out = ss.filter_snapshot(full, frozenset({"RIV"}), cfg, cal)
    only = derive_snapshot(
        {k: v for k, v in issues.items() if k != "CP-1"}, [], cfg, TODAY, cal, since
    )
    assert out.epics["RIV-10"] == only.epics["RIV-10"]
    assert all(a.actor != "C1 - CPActor" for a in out.epics["RIV-10"].actors)
    assert full.epics["RIV-10"] is not out.epics["RIV-10"]


def test_filter_snapshot_recomputes_escalation_with_hidden_epic(cfg, cal):
    from mcp_atlassian.eggs.escalation import escalate
    from mcp_atlassian.eggs.mapping import issue_from_json

    epic = raw("CP-10", project="CP")
    epic["fields"]["issuetype"] = {"name": "Epic", "subtask": False}
    epic["fields"]["assignee"] = {"name": "cp.owner"}
    child = raw("RIV-1", project="RIV", epic="CP-10")
    child["fields"]["status"] = {
        "name": "Dev In Progress",
        "statusCategory": {"key": "indeterminate"},
    }
    issues = {r["key"]: issue_from_json(r, cfg) for r in (epic, child)}
    flags = frozenset({"STALE"})
    esc = escalate(
        issues["RIV-1"],
        flags,
        story=None,
        epic=issues["CP-10"],
        today=TODAY,
        cal=cal,
        cfg=cfg,
    )
    assert esc is not None and esc.owner == "cp.owner"  # leaks before filtering
    snap = _filter_fixture(cfg)
    snap = dataclasses.replace(
        snap,
        issues=issues,
        flags={"RIV-1": flags},
        escalations={"RIV-1": esc},
        flows={},
        epics={},
        worklogs=[],
    )
    out = ss.filter_snapshot(snap, frozenset({"RIV"}), cfg, cal)
    got = out.escalations["RIV-1"]
    assert got.owner != "cp.owner"
    assert got.owner is None or "cp.owner" not in got.owner
    assert snap.escalations["RIV-1"].owner == "cp.owner"  # input untouched


def test_wait_ready_returns_promptly_when_first_load_fails(cfg, cal):
    import time

    gw = FakeGateway(server_now=NOW, errors_on_search={"project in": JiraError("down")})
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    t0 = time.monotonic()
    assert store.wait_ready(5) is False
    assert time.monotonic() - t0 < 1


def test_wait_ready_wakes_when_failed_attempt_finishes_in_background(cfg, cal):
    import time

    gw = FakeGateway(server_now=NOW, errors_on_search={"project in": JiraError("down")})
    store, _, _ = make(cfg, cal, gw)
    threading.Timer(0.05, store.full_load).start()
    t0 = time.monotonic()
    assert store.wait_ready(5) is False
    assert time.monotonic() - t0 < 2


def test_ensure_config_same_config_is_noop(cfg, cal):
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    assert store.ensure_config(dataclasses.replace(cfg), cal) is False
    assert store.snapshot() is not None


def test_ensure_config_change_stops_serving_old_data_until_reload(cfg, cal):
    gw = FakeGateway(
        issues={
            "HMKPOS-1": raw("HMKPOS-1"),
            "NEWP-1": raw("NEWP-1", project="NEWP"),
        },
        server_now=NOW,
    )
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    new_cfg = dataclasses.replace(
        cfg,
        projects={
            **cfg.projects,
            "NEWP": ProjectConfig(key="NEWP", default_lead_ba="lead"),
        },
    )
    assert store.ensure_config(new_cfg, cal) is True
    # derived under the old config must not be served as fresh
    assert store.snapshot() is None
    assert store.full_load() is True
    snap = store.snapshot()
    assert snap is not None and "NEWP-1" in snap.issues


def test_ensure_config_change_triggers_background_reload(cfg, cal, monkeypatch):
    monkeypatch.setattr(ss, "INCREMENTAL_SECONDS", 60)
    gw = FakeGateway(issues={"HMKPOS-1": raw("HMKPOS-1")}, server_now=NOW)
    store, _, _ = make(cfg, cal, gw)
    store.start()
    assert store.wait_ready(5)
    new_cfg = dataclasses.replace(cfg, holidays=frozenset({date(2026, 12, 1)}))
    store.ensure_config(new_cfg, WorkCalendar(new_cfg.holidays))
    deadline = threading.Event()
    for _ in range(200):
        if store.snapshot() is not None:
            break
        deadline.wait(0.025)
    store.stop()
    assert store.snapshot() is not None
    assert store._state.loaded_for[1] == config_fingerprint(new_cfg)


def _bad_key_store(cfg, cal, keys, errors):
    gw = FakeGateway(
        issues={k: raw(k) for k in keys},
        server_now=NOW,
        search_filter=only_keys,
    )
    store, clock, _ = make(cfg, cal, gw)
    store.full_load()
    gw.errors_on_search = errors
    return store, gw


def test_refresh_keys_skips_bad_key_and_merges_the_rest(cfg, cal, caplog):
    store, gw = _bad_key_store(
        cfg,
        cal,
        ["HMKPOS-1", "HMKPOS-2"],
        {
            "ROCKY-9": JiraError(
                "An issue with key 'ROCKY-9' does not exist", status_code=400
            )
        },
    )
    gw.issues["HMKPOS-1"] = raw("HMKPOS-1", status="Dev In Progress")
    gw.issues["HMKPOS-2"] = raw("HMKPOS-2", status="Dev In Progress")
    with caplog.at_level("WARNING"):
        store.refresh_keys(["HMKPOS-1", "ROCKY-9", "HMKPOS-2"])
    issues = store.snapshot().issues
    assert issues["HMKPOS-1"].status == "in_progress"
    assert issues["HMKPOS-2"].status == "in_progress"
    skipped = [r for r in caplog.records if "ROCKY-9" in r.getMessage()]
    assert skipped and all(r.levelname == "WARNING" for r in skipped)
    assert all(r.exc_info is None for r in skipped)


@pytest.mark.parametrize(
    "err",
    [
        JiraError("bad", status_code=400),
        JiraError("not found", status_code=404),
        JiraError("An issue with key 'ROCKY-9' does not exist"),
    ],
)
def test_refresh_keys_bad_key_error_kinds(cfg, cal, err):
    store, gw = _bad_key_store(cfg, cal, ["HMKPOS-1"], {"ROCKY-9": err})
    gw.issues["HMKPOS-1"] = raw("HMKPOS-1", status="Dev In Progress")
    store.refresh_keys(["ROCKY-9", "HMKPOS-1"])
    assert store.snapshot().issues["HMKPOS-1"].status == "in_progress"


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_refresh_keys_other_errors_still_raise_without_retry(cfg, cal, status):
    store, gw = _bad_key_store(
        cfg, cal, ["HMKPOS-1"], {"key in": JiraError("x", status_code=status)}
    )
    n = len(gw.jql_queries)
    with pytest.raises(JiraError):
        store.refresh_keys(["HMKPOS-1", "ROCKY-9"])
    assert len(gw.jql_queries) == n + 1


def test_refresh_keys_network_error_raises(cfg, cal):
    store, gw = _bad_key_store(
        cfg, cal, ["HMKPOS-1"], {"key in": ConnectionError("down")}
    )
    with pytest.raises(ConnectionError):
        store.refresh_keys(["HMKPOS-1"])


def test_refresh_keys_retry_hits_other_error_raises(cfg, cal):
    class Flaky(FakeGateway):
        def search(self, jql, fields, *a, **k):
            if jql.count(",") >= 1:
                raise JiraError("bad", status_code=400)
            if "HMKPOS-2" in jql:
                raise JiraError("down", status_code=503)
            return super().search(jql, fields, *a, **k)

    gw = Flaky(
        issues={"HMKPOS-1": raw("HMKPOS-1"), "HMKPOS-2": raw("HMKPOS-2")},
        server_now=NOW,
        search_filter=only_keys,
    )
    store, _, _ = make(cfg, cal, gw)
    store.full_load()
    with pytest.raises(JiraError, match="down"):
        store.refresh_keys(["HMKPOS-1", "HMKPOS-2"])


def test_refresh_keys_one_by_one_retry_capped_at_20(cfg, cal):
    keys = [f"HMKPOS-{i}" for i in range(1, 22)]  # 21 keys
    store, gw = _bad_key_store(
        cfg, cal, keys, {"key in": JiraError("bad key", status_code=400)}
    )
    n = len(gw.jql_queries)
    with pytest.raises(JiraError, match="bad key"):
        store.refresh_keys(keys)
    assert len(gw.jql_queries) == n + 1  # no one-by-one retry beyond the cap


def test_refresh_keys_retry_budget_is_per_call_across_chunks(cfg, cal, monkeypatch):
    monkeypatch.setattr(ss, "_KEY_CHUNK", 15)
    keys = [f"HMKPOS-{i}" for i in range(1, 31)]  # 2 chunks of 15
    store, gw = _bad_key_store(
        cfg, cal, keys, {"HMKPOS-1,": JiraError("bad", status_code=400)}
    )
    # first chunk fails (15 retries ok), second chunk fails too -> over 20 total
    gw.errors_on_search = {"key in": JiraError("bad", status_code=400)}
    with pytest.raises(JiraError):
        store.refresh_keys(keys)
