"""Dev Task kế thừa QC Owner của issue cha; đổi QC Owner cha thì xác nhận rồi đồng bộ."""

from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

from mcp_atlassian.eggs.agenda import build_agenda
from mcp_atlassian.eggs.identity import Identity
from mcp_atlassian.eggs.mapping import issue_from_json, qc_owner_history
from mcp_atlassian.eggs.plan import Plan, PlanEpic, PlanPart
from mcp_atlassian.eggs.plan_apply import apply_plan
from mcp_atlassian.eggs.plan_validate import load_plan_context
from mcp_atlassian.eggs.report import Snapshot
from tests.eggs.fakes import FakeGateway
from tests.eggs.test_actions import cfg  # noqa: F401 - fixture
from tests.eggs.test_agenda import (
    _make_issue,
    cal,  # noqa: F401 - fixture
)
from tests.eggs.test_create_dev_task import _actions, _create, _created, _gw, _parent
from tests.eggs.test_plan_apply import (
    DEFAULT_FLOW_TRANSITIONS,
    _epic,
    _flow,
    _story,
    make_cfg,
)

QC = "customfield_qc_owner"


def _qc_change(old: str | None, new: str, created: str) -> dict:
    return {
        "created": created,
        "items": [{"field": "QC Owner", "fieldId": None, "from": old, "to": new}],
    }


def _dev_task(key, parent, qc=None, status="DEV To Do", qc_key=None):
    fields = {
        "summary": f"[BE] {key}",
        "project": {"key": "EGGSBOX"},
        "issuetype": {"name": "Dev Task", "subtask": True},
        "status": {"name": status},
        "parent": {"key": parent},
    }
    if qc:
        fields[QC] = {"name": qc, "key": qc_key or qc}
    return {"key": key, "fields": fields}


# --- mapping ---------------------------------------------------------------


def test_history_lists_previous_user_keys_oldest_first(cfg):  # noqa: F811
    log = {
        "histories": [
            _qc_change("JIRAUSER2", "JIRAUSER3", "2026-11-12T10:00:00.000+0700"),
            _qc_change(None, "JIRAUSER1", "2026-11-10T10:00:00.000+0700"),
            _qc_change("JIRAUSER1", "JIRAUSER2", "2026-11-11T10:00:00.000+0700"),
        ]
    }
    assert qc_owner_history(log, cfg) == ("JIRAUSER1", "JIRAUSER2")


def test_dev_task_maps_own_qc_owner_and_user_key(cfg):  # noqa: F811
    raw = _dev_task("EGGSBOX-9", "EGGSBOX-1", qc="tuan.bui", qc_key="JIRAUSER10302")
    issue = issue_from_json(raw, cfg)
    assert issue.qc_owner == "tuan.bui"
    assert issue.qc_owner_key == "JIRAUSER10302"


# --- create Dev Task ---------------------------------------------------------


def test_new_dev_task_copies_story_qc_owner(cfg):  # noqa: F811
    story = _parent("EGGSBOX-1", "Story", "Dev In Progress")
    story["fields"][QC] = {"name": "tuan.bui"}
    gw = _gw(story)
    res = _create(_actions(gw, cfg))
    assert res.ok, res.message
    (fields,) = _created(gw)
    assert fields[QC] == {"name": "tuan.bui"}
    assert "QC Owner: tuan.bui (theo EGGSBOX-1)" in res.changes


def test_dry_run_shows_inherited_qc_owner(cfg):  # noqa: F811
    story = _parent("EGGSBOX-1", "Ad-hoc Task", "DEV To Do")
    story["fields"][QC] = {"name": "tuan.bui"}
    gw = _gw(story)
    res = _create(_actions(gw, cfg), dry_run=True)
    assert res.ok, res.message
    assert "QC Owner: tuan.bui (theo EGGSBOX-1)" in res.changes
    assert _created(gw) == []


def test_parent_without_qc_owner_leaves_it_empty_and_says_how_to_sync(cfg):  # noqa: F811
    gw = _gw(_parent("EGGSBOX-1", "Story", "Ready For Dev"))
    res = _create(_actions(gw, cfg))
    assert res.ok, res.message
    (fields,) = _created(gw)
    assert QC not in fields
    assert "eggs_sync_qc_owner" in res.message


# --- eggs_sync_qc_owner ------------------------------------------------------


def _sync_gw(story_qc="new.qc", history=("old.qc",)):
    story = _parent("EGGSBOX-1", "Story", "Dev In Progress")
    story["fields"][QC] = {"name": story_qc}
    gw = _gw(
        story,
        _dev_task("EGGSBOX-2", "EGGSBOX-1"),  # trống
        _dev_task("EGGSBOX-3", "EGGSBOX-1", qc="old.qc"),  # còn QC cũ
        _dev_task("EGGSBOX-4", "EGGSBOX-1", qc="other.qc"),  # đã chuyển tay
        _dev_task("EGGSBOX-5", "EGGSBOX-1", qc=story_qc),  # đã đúng
        _dev_task("EGGSBOX-6", "EGGSBOX-1", status="Done"),  # đã xong
    )
    gw.changelogs_map["EGGSBOX-1"] = [
        _qc_change(old, "x", f"2026-11-1{i}T10:00:00.000+0700")
        for i, old in enumerate(history)
    ]
    return gw


def _updates(gw):
    return [(c[1][0], c[1][1], c[2]) for c in gw.calls if c[0] == "update_fields"]


def test_sync_dry_run_lists_empty_and_former_qc_only(cfg):  # noqa: F811
    gw = _sync_gw()
    res = _actions(gw, cfg).sync_qc_owner(
        "EGGSBOX-1", user="ba.user", user_roles={"lead_ba"}
    )
    assert res.ok, res.message
    assert res.changes == [
        "EGGSBOX-2: QC Owner (trống) → new.qc",
        "EGGSBOX-3: QC Owner old.qc → new.qc",
    ]
    assert "EGGSBOX-4" in res.message  # giữ nguyên, có báo
    assert "dry_run=false" in res.message
    assert _updates(gw) == []


def test_sync_apply_writes_without_email(cfg):  # noqa: F811
    gw = _sync_gw()
    res = _actions(gw, cfg).sync_qc_owner(
        "EGGSBOX-1", user="new.qc", user_roles={"qc"}, dry_run=False
    )
    assert res.ok, res.message
    assert _updates(gw) == [
        ("EGGSBOX-2", {QC: {"name": "new.qc"}}, {"notify_users": False}),
        ("EGGSBOX-3", {QC: {"name": "new.qc"}}, {"notify_users": False}),
    ]


def test_sync_matches_former_owner_by_user_key(cfg):  # noqa: F811
    gw = _sync_gw(history=("JIRAUSER1",))
    gw.issues["EGGSBOX-3"]["fields"][QC] = {"name": "old.qc", "key": "JIRAUSER1"}
    res = _actions(gw, cfg).sync_qc_owner(
        "EGGSBOX-1", user="ba", user_roles={"lead_ba"}
    )
    assert "EGGSBOX-3: QC Owner old.qc → new.qc" in res.changes


def test_sync_refused_for_plain_dev(cfg):  # noqa: F811
    gw = _sync_gw()
    res = _actions(gw, cfg).sync_qc_owner(
        "EGGSBOX-1", user="henry", user_roles={"dev"}, dry_run=False
    )
    assert not res.ok
    assert _updates(gw) == []


def test_parent_qc_owner_may_sync_without_qc_role(cfg):  # noqa: F811
    gw = _sync_gw()
    res = _actions(gw, cfg).sync_qc_owner("EGGSBOX-1", user="New.QC", user_roles=set())
    assert res.ok, res.message


def test_sync_needs_parent_qc_owner(cfg):  # noqa: F811
    gw = _gw(_parent("EGGSBOX-1", "Story", "Dev In Progress"))
    res = _actions(gw, cfg).sync_qc_owner("EGGSBOX-1", is_lead=True)
    assert not res.ok
    assert "chưa có QC Owner" in res.message


def test_sync_rejects_dev_task_key(cfg):  # noqa: F811
    gw = _sync_gw()
    res = _actions(gw, cfg).sync_qc_owner("EGGSBOX-3", is_lead=True)
    assert not res.ok
    assert "issue cha" in res.message


# --- eggs_next reminder -----------------------------------------------------


def _snapshot(*issues):
    return Snapshot(
        issues={i.key: i for i in issues},
        flags={},
        escalations={},
        flows={},
        epics={},
        not_updated=[],
        today=date(2026, 11, 16),
    )


def _who(username, roles):
    return Identity(
        username=username, display_name=username, roles={"RFID": roles}, is_lead=False
    )


NOW = datetime(2026, 11, 16, 10, 0, tzinfo=ZoneInfo("Asia/Ho_Chi_Minh"))


def _sync_items(agenda):
    return [a for a in agenda if any(x.tool == "eggs_sync_qc_owner" for x in a.actions)]


def _story_changed_by_hand():
    story = replace(
        _make_issue(
            "RFID-1", issue_type="story", status="dev_in_progress", qc_owner="new.qc"
        ),
        qc_owner_history=("JIRAUSER1",),
    )
    stale = replace(
        _make_issue("RFID-2", parent_key="RFID-1", qc_owner="old.qc"),
        qc_owner_key="JIRAUSER1",
    )
    moved = replace(
        _make_issue("RFID-3", parent_key="RFID-1", qc_owner="other.qc"),
        qc_owner_key="JIRAUSER9",
    )
    return story, stale, moved


def test_next_asks_new_qc_owner_to_confirm_sync(cfg, cal):  # noqa: F811
    snap = _snapshot(*_story_changed_by_hand())
    agenda = build_agenda(snap, _who("new.qc", {"qc"}), cfg, NOW, cal)
    (item,) = _sync_items(agenda)
    assert item.key == "RFID-1"
    assert "RFID-2" in item.say
    assert "RFID-3" not in item.say  # chuyển tay cho người khác thì giữ
    assert item.actions[0].args == {"key": "RFID-1", "dry_run": True}


def test_next_reminder_not_shown_to_devs_or_when_in_sync(cfg, cal):  # noqa: F811
    story, stale, moved = _story_changed_by_hand()
    cfg_ = cfg
    dev_view = build_agenda(
        _snapshot(story, stale, moved), _who("alice", {"dev"}), cfg_, NOW, cal
    )
    assert _sync_items(dev_view) == []
    synced = replace(stale, qc_owner="new.qc", qc_owner_key="JIRAUSER2")
    ba_view = build_agenda(
        _snapshot(story, synced, moved), _who("ba", {"lead_ba"}), cfg_, NOW, cal
    )
    assert _sync_items(ba_view) == []


# --- eggs_plan_apply --------------------------------------------------------


def _plan_gw(dev_tasks):
    issues = {
        "HMK-1": _epic(),
        "HMK-10": _story(
            "HMK-10",
            "[CH-01] Check-in",
            customfield_10100="HMK-1",
            customfield_10110={"name": "old.qc"},
            duedate="2026-11-25",
            description="h2. Acceptance Criteria\n- AC 1",
        ),
    }
    for key, qc in dev_tasks:
        f = {
            "summary": f"[BE] {key}",
            "issuetype": {"name": "Dev Task"},
            "status": {"name": "DEV To Do"},
            "parent": {"key": "HMK-10"},
            "customfield_10701": {"value": "BE"},
            "assignee": {"name": f"dev.{key}"},
            "timetracking": {"originalEstimate": "1d"},
        }
        if qc:
            f["customfield_10110"] = {"name": qc}
        issues[key] = {"key": key, "fields": f}
    gw = FakeGateway(
        components_map={"HMK": ["CH - CỬA HÀNG"]},
        issues=issues,
        default_transitions=DEFAULT_FLOW_TRANSITIONS,
    )
    gw.allowed_field_values = {("HMK", "Dev Task", "customfield_10701"): ["BE"]}
    return gw


def _plan(qc="new.qc", parts=()):
    return Plan(
        project="HMK",
        epic=PlanEpic(existing="HMK-1"),
        flows=[_flow("CH-01", "Check-in", key="HMK-10", qc=qc, parts=list(parts))],
    )


def _apply(gw, plan, *, dry_run):
    cfg_ = make_cfg()
    ctx = load_plan_context(gw, cfg_, plan, today=date(2026, 11, 10))
    return apply_plan(gw, cfg_, plan, ctx, dry_run=dry_run)


DEV_TASKS = [("HMK-101", "old.qc"), ("HMK-102", None), ("HMK-103", "other.qc")]


def test_plan_dry_run_lists_dev_tasks_following_story_qc_change():
    gw = _plan_gw(DEV_TASKS)
    res = _apply(gw, _plan(), dry_run=True)
    assert res.ok, res.errors
    qc_lines = [c for c in res.changes if "QC Owner" in c]
    assert qc_lines == [
        "[Dry-run] Dev Task HMK-101: QC Owner old.qc → new.qc (theo Story HMK-10)",
        "[Dry-run] Dev Task HMK-102: QC Owner (trống) → new.qc (theo Story HMK-10)",
    ]
    assert not [c for c in gw.calls if c[0] == "update_fields"]


def test_plan_apply_moves_dev_tasks_and_keeps_hand_transfer():
    gw = _plan_gw(DEV_TASKS)
    res = _apply(gw, _plan(), dry_run=False)
    assert res.ok, res.errors
    dt_updates = {
        c[1][0]: c[1][1]
        for c in gw.calls
        if c[0] == "update_fields" and c[1][0] != "HMK-10"
    }
    assert dt_updates == {
        "HMK-101": {"customfield_10110": {"name": "new.qc"}},
        "HMK-102": {"customfield_10110": {"name": "new.qc"}},
    }


def test_plan_creates_dev_task_with_story_qc_owner():
    gw = _plan_gw([])
    res = _apply(
        gw,
        _plan(parts=[PlanPart(part="BE", assignee="dev.user", estimate="1d")]),
        dry_run=False,
    )
    assert res.ok, res.errors
    (payload,) = [
        c[1][0]
        for c in gw.calls
        if c[0] == "create_issue" and c[1][0]["issuetype"]["name"] == "Dev Task"
    ]
    assert payload["customfield_10110"] == {"name": "new.qc"}


# --- review follow-ups -------------------------------------------------------


def test_inactive_parent_qc_owner_is_not_copied(cfg):  # noqa: F811
    story = _parent("EGGSBOX-1", "Story", "Dev In Progress")
    story["fields"][QC] = {"name": "left.qc"}
    gw = _gw(story)
    gw.existing_users = {"henry"}
    res = _create(_actions(gw, cfg))
    assert res.ok, res.message
    (fields,) = _created(gw)
    assert QC not in fields
    assert "left.qc" in res.message


def test_sync_skips_frozen_dev_task(cfg):  # noqa: F811
    gw = _sync_gw()
    gw.issues["EGGSBOX-2"]["fields"]["labels"] = ["legacy-frozen"]
    res = _actions(gw, cfg).sync_qc_owner("EGGSBOX-1", is_lead=True)
    assert [c.split(":")[0] for c in res.changes] == ["EGGSBOX-3"]


def test_plan_qc_compare_ignores_case():
    gw = _plan_gw([("HMK-101", "New.QC")])
    res = _apply(gw, _plan(qc="new.qc"), dry_run=True)
    assert res.ok, res.errors
    assert not [c for c in res.changes if "QC Owner" in c]


def test_plan_qc_update_failure_is_a_warning_not_a_flow_error():
    gw = _plan_gw(DEV_TASKS)
    real = gw.update_fields

    def flaky(key, fields, *, notify_users=True):
        if key == "HMK-101":
            raise RuntimeError("no permission")
        return real(key, fields, notify_users=notify_users)

    gw.update_fields = flaky
    res = _apply(gw, _plan(), dry_run=False)
    assert res.errors == []
    assert any("HMK-101" in w and "no permission" in w for w in res.warnings)
    assert any(c.startswith("Dev Task HMK-102: QC Owner") for c in res.changes)
