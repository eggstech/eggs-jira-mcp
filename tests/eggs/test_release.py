"""Card Release: Dev logs merge/deploy work after QC; UAT Sign-off needs it Done."""

from datetime import date

from mcp_atlassian.eggs.actions import Actions
from mcp_atlassian.eggs.calendar import WorkCalendar
from mcp_atlassian.eggs.config import ProjectConfig
from tests.eggs.fakes import FakeGateway
from tests.eggs.test_actions import cfg  # noqa: F401 - fixture


def _link(card_key, status, card_type="Ad-hoc Task", link_type="Release"):
    return {
        "type": {"name": link_type},
        "inwardIssue": {
            "key": card_key,
            "fields": {"status": {"name": status}, "issuetype": {"name": card_type}},
        },
    }


def _story(key, status="Ready For UAT", links=(), project="EGGSBOX"):
    return {
        "key": key,
        "fields": {
            "summary": f"Story {key}",
            "project": {"key": project},
            "issuetype": {"name": "Story", "subtask": False},
            "status": {"name": status},
            "components": [{"name": "ADM - Admin"}],
            "issuelinks": list(links),
        },
    }


def _card(key, status="DEV To Do"):
    return {
        "key": key,
        "fields": {
            "summary": "[Release] Deploy",
            "project": {"key": "EGGSBOX"},
            "issuetype": {"name": "Ad-hoc Task", "subtask": False},
            "status": {"name": status},
        },
    }


def _actions(gw, cfg):  # noqa: F811
    for p in ("EGGSBOX", "RFID"):
        cfg.projects[p] = ProjectConfig(
            key=p, default_lead_ba="cuong.huynh", triage_owner="tuan.bui"
        )
    cfg.statuses.setdefault("ready_for_uat", "Ready For UAT")
    cfg.statuses.setdefault("client_uat", "Wait For Review")
    cfg.statuses.setdefault("done", "Done")
    return Actions(gw, cfg, WorkCalendar([]))


def _release(actions, stories, **kw):
    args = {"creator": "henry", "creator_roles": {"dev"}}
    args.update(kw)
    return actions.release(stories, **args)


def test_creates_card_and_links_each_story(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={
            "EGGSBOX-1": _story("EGGSBOX-1"),
            "EGGSBOX-2": _story("EGGSBOX-2", "Wait For Review"),
        }
    )
    res = _release(_actions(gw, cfg), ["eggsbox-1", "EGGSBOX-2", "EGGSBOX-1"])
    assert res.ok, res.message
    (fields,) = [c[1][0] for c in gw.calls if c[0] == "create_issue"]
    assert fields["issuetype"] == {"name": "Ad-hoc Task"}
    assert fields["summary"] == "[Release] Deploy EGGSBOX-1, EGGSBOX-2"
    assert fields["assignee"] == {"name": "henry"}
    card = next(k for k in gw.issues if k not in ("EGGSBOX-1", "EGGSBOX-2"))
    assert gw.links == [
        ("Release", card, "EGGSBOX-1"),
        ("Release", card, "EGGSBOX-2"),
    ]
    assert "eggs_schedule" in res.message


def test_summary_gets_release_prefix_once(cfg):  # noqa: F811
    gw = FakeGateway(issues={"EGGSBOX-1": _story("EGGSBOX-1")})
    res = _release(_actions(gw, cfg), ["EGGSBOX-1"], summary="[release] Sprint 12")
    assert res.ok, res.message
    (fields,) = [c[1][0] for c in gw.calls if c[0] == "create_issue"]
    assert fields["summary"] == "[release] Sprint 12"


def test_refuses_story_not_past_qc(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={
            "EGGSBOX-1": _story("EGGSBOX-1"),
            "EGGSBOX-2": _story("EGGSBOX-2", "Test In Progress"),
        }
    )
    res = _release(_actions(gw, cfg), ["EGGSBOX-1", "EGGSBOX-2"])
    assert not res.ok
    assert "EGGSBOX-2" in res.message and "EGGSBOX-1 (" not in res.message
    assert not any(c[0] in ("create_issue", "link") for c in gw.calls)


def test_refuses_mixed_projects_and_non_story(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={
            "EGGSBOX-1": _story("EGGSBOX-1"),
            "RFID-1": _story("RFID-1", project="RFID"),
            "EGGSBOX-9": _card("EGGSBOX-9"),
        }
    )
    actions = _actions(gw, cfg)
    assert not _release(actions, ["EGGSBOX-1", "RFID-1"]).ok
    res = _release(actions, ["EGGSBOX-9"])
    assert not res.ok and "không phải Story" in res.message


def test_qc_alone_cannot_create(cfg):  # noqa: F811
    gw = FakeGateway(issues={"EGGSBOX-1": _story("EGGSBOX-1")})
    res = _release(_actions(gw, cfg), ["EGGSBOX-1"], creator_roles={"qc"})
    assert not res.ok
    assert not any(c[0] == "create_issue" for c in gw.calls)


def test_adds_story_to_open_card_without_new_issue(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={
            "EGGSBOX-1": _story("EGGSBOX-1", links=[_link("EGGSBOX-9", "DEV To Do")]),
            "EGGSBOX-2": _story("EGGSBOX-2"),
            "EGGSBOX-9": _card("EGGSBOX-9", "Dev In Progress"),
        }
    )
    res = _release(_actions(gw, cfg), ["EGGSBOX-1", "EGGSBOX-2"], release="EGGSBOX-9")
    assert res.ok, res.message
    assert not any(c[0] == "create_issue" for c in gw.calls)
    assert gw.links == [("Release", "EGGSBOX-9", "EGGSBOX-2")]


def test_refuses_done_card(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={
            "EGGSBOX-1": _story("EGGSBOX-1"),
            "EGGSBOX-9": _card("EGGSBOX-9", "Done"),
        }
    )
    res = _release(_actions(gw, cfg), ["EGGSBOX-1"], release="EGGSBOX-9")
    assert not res.ok and "mới" in res.message


def test_dry_run_writes_nothing(cfg):  # noqa: F811
    gw = FakeGateway(issues={"EGGSBOX-1": _story("EGGSBOX-1")})
    res = _release(_actions(gw, cfg), ["EGGSBOX-1"], estimate="1h", dry_run=True)
    assert res.ok and res.message.startswith("[Dry-run]")
    assert not any(c[0] in ("create_issue", "link", "transition") for c in gw.calls)


def test_estimate_schedules_card(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={"EGGSBOX-1": _story("EGGSBOX-1")}, default_transitions=["Schedule"]
    )
    res = _release(
        _actions(gw, cfg), ["EGGSBOX-1"], estimate="1h", deploy_date=date(2026, 11, 30)
    )
    assert res.ok, res.message
    assert any("2026-11-30" in c for c in res.changes), res.changes
    assert "eggs_schedule" not in res.message


def test_gate_lists_stories_without_done_card(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={
            "EGGSBOX-1": _story("EGGSBOX-1", links=[_link("EGGSBOX-9", "Done")]),
            "EGGSBOX-2": _story("EGGSBOX-2", links=[_link("EGGSBOX-8", "DEV To Do")]),
            "EGGSBOX-3": _story("EGGSBOX-3"),
            # a Story "releasing" a Done Story is not a Release card
            "EGGSBOX-4": _story(
                "EGGSBOX-4", links=[_link("EGGSBOX-5", "Done", card_type="Story")]
            ),
            "RFID-1": _story("RFID-1", project="RFID"),
        }
    )
    missing = _actions(gw, cfg)._release_gate_missing(
        ["EGGSBOX-1", "EGGSBOX-2", "EGGSBOX-3", "EGGSBOX-4", "RFID-1"]
    )
    assert missing == [
        "EGGSBOX-2 (card Release EGGSBOX-8 chưa Done)",
        "EGGSBOX-3 (chưa có card Release)",
        "EGGSBOX-4 (chưa có card Release)",
    ]


def test_uat_signoff_blocked_before_any_transition(cfg):  # noqa: F811
    story = _story("EGGSBOX-1", "Wait For Review")
    story["fields"]["customfield_epic_link"] = "EGGSBOX-100"
    gw = FakeGateway(issues={"EGGSBOX-1": story}, default_transitions=["UAT Sign-off"])
    actions = _actions(gw, cfg)
    cfg.transitions.setdefault("uat_signoff", "UAT Sign-off")
    res = actions.uat("EGGSBOX-100", "ADM", "signoff", note="Biên bản ký")
    assert not res.ok, res.message
    assert "eggs_release" in res.message
    assert not any(c[0] == "transition" for c in gw.calls)


def test_redeploy_card_open_blocks_even_with_older_done_card(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={
            "EGGSBOX-1": _story(
                "EGGSBOX-1",
                links=[_link("EGGSBOX-8", "Done"), _link("EGGSBOX-9", "DEV To Do")],
            ),
            "EGGSBOX-2": _story(
                "EGGSBOX-2",
                links=[_link("EGGSBOX-8", "Done"), _link("EGGSBOX-7", "Cancelled")],
            ),
        }
    )
    cfg.statuses.setdefault("cancelled", "Cancelled")
    missing = _actions(gw, cfg)._release_gate_missing(["EGGSBOX-1", "EGGSBOX-2"])
    assert missing == ["EGGSBOX-1 (card Release EGGSBOX-9 chưa Done)"]


def test_release_param_must_be_a_release_card(cfg):  # noqa: F811
    other = _card("EGGSBOX-9")
    other["fields"]["summary"] = "Sửa cấu hình máy in"
    gw = FakeGateway(issues={"EGGSBOX-1": _story("EGGSBOX-1"), "EGGSBOX-9": other})
    res = _release(_actions(gw, cfg), ["EGGSBOX-1"], release="EGGSBOX-9")
    assert not res.ok and "[Release]" in res.message
    assert gw.links == []


def test_retry_reuses_card_and_skips_linked_story(cfg):  # noqa: F811
    gw = FakeGateway(
        issues={
            "EGGSBOX-1": _story("EGGSBOX-1", links=[_link("EGGSBOX-9", "DEV To Do")]),
            "EGGSBOX-2": _story("EGGSBOX-2"),
            "EGGSBOX-9": _card("EGGSBOX-9"),
        }
    )
    gw.issues["EGGSBOX-9"]["fields"]["summary"] = (
        "[Release] Deploy EGGSBOX-1, EGGSBOX-2"
    )
    gw.issues["EGGSBOX-9"]["fields"]["assignee"] = {"name": "henry"}
    gw.issues["EGGSBOX-9"]["fields"]["creator"] = {"name": "henry"}
    res = _release(_actions(gw, cfg), ["EGGSBOX-1", "EGGSBOX-2"])
    assert res.ok, res.message
    assert not any(c[0] == "create_issue" for c in gw.calls)
    assert gw.links == [("Release", "EGGSBOX-9", "EGGSBOX-2")]


def test_release_gate_projects_parsing():
    from mcp_atlassian.eggs.config import _release_gate_projects

    assert _release_gate_projects({}) == ["EGGSBOX"]
    assert _release_gate_projects({"release_gate_projects": None}) == []
    assert _release_gate_projects({"release_gate_projects": "rfid"}) == ["RFID"]
    assert _release_gate_projects({"release_gate_projects": ["hh", " "]}) == ["HH"]
