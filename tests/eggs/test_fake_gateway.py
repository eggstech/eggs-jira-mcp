from datetime import datetime, timezone

import pytest

from mcp_atlassian.eggs.gateway import JiraError, JiraGateway
from mcp_atlassian.eggs.model import Worklog
from tests.eggs.fakes import FakeGateway


def test_fake_gateway_implements_protocol():
    fake = FakeGateway(issues={}, worklogs=[], transitions={})
    assert isinstance(fake, JiraGateway)


def test_transition_not_available_raises_jira_error():
    fake = FakeGateway(
        issues={"PROJ-1": {"key": "PROJ-1", "fields": {"status": {"name": "Open"}}}},
        transitions={"PROJ-1": ["Start", "Cancel"]},
    )
    with pytest.raises(
        JiraError, match="Transition 'QC Pass' not available for PROJ-1"
    ):
        fake.transition("PROJ-1", "QC Pass")

    # Happy path transition works
    fake.transition("PROJ-1", "Start")
    assert any(c[0] == "transition" and c[1] == ("PROJ-1", "Start") for c in fake.calls)


def test_update_fields_recorded_and_mutates():
    fake = FakeGateway(
        issues={
            "PROJ-1": {
                "key": "PROJ-1",
                "fields": {"summary": "Original", "customfield_10108": "2026-11-01"},
            }
        }
    )
    fake.update_fields(
        "PROJ-1", {"customfield_10108": "2026-11-10"}, notify_users=False
    )

    # Assert record contains notify_users flag
    matching_calls = [
        c
        for c in fake.calls
        if c[0] == "update_fields" and c[2].get("notify_users") is False
    ]
    assert len(matching_calls) == 1
    assert fake.issues["PROJ-1"]["fields"]["customfield_10108"] == "2026-11-10"


def test_create_issue_and_get():
    fake = FakeGateway(issues={})
    key = fake.create_issue({"project": {"key": "PROJ"}, "summary": "New Issue"})
    assert key.startswith("PROJ-")
    fetched = fake.get_issue(key)
    assert fetched["fields"]["summary"] == "New Issue"


def test_worklogs_since():
    w1 = Worklog(
        issue_key="P-1",
        author="alice",
        started=datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc),
        seconds=3600,
    )
    w2 = Worklog(
        issue_key="P-2",
        author="bob",
        started=datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc),
        seconds=7200,
    )
    fake = FakeGateway(issues={}, worklogs=[w1, w2])

    logs = fake.worklogs_since(datetime(2026, 11, 11, 0, 0, tzinfo=timezone.utc))
    assert len(logs) == 1
    assert logs[0].author == "bob"


def test_fake_gateway_transition_status_mutation():
    fake = FakeGateway(
        issues={
            "PROJ-1": {"key": "PROJ-1", "fields": {"status": {"name": "DEV To Do"}}}
        },
        transitions={"PROJ-1": ["Start"]},
        status_after={"Start": "Dev In Progress"},
    )
    fake.transition("PROJ-1", "Start")
    assert fake.issues["PROJ-1"]["fields"]["status"]["name"] == "Dev In Progress"


def test_fake_gateway_search_filter():
    issues = {
        "P-1": {"key": "P-1", "fields": {"summary": "Issue 1"}},
        "P-2": {"key": "P-2", "fields": {"summary": "Issue 2"}},
        "P-3": {"key": "P-3", "fields": {"summary": "Issue 3"}},
    }
    fake = FakeGateway(
        issues=issues,
        search_filter=lambda jql, iss: iss["key"] == "P-2",
    )
    res = fake.search("dummy jql", fields=["key"])
    assert len(res) == 1
    assert res[0]["key"] == "P-2"


def test_search_returns_only_requested_fields():
    fake = FakeGateway(
        issues={
            "P-1": {
                "id": "1",
                "key": "P-1",
                "fields": {
                    "summary": "Issue 1",
                    "description": "Long text",
                    "issuetype": {"name": "Story"},
                },
            }
        }
    )
    res = fake.search("project = P", fields=["summary", "issuetype"])
    assert res[0]["key"] == "P-1"
    assert res[0]["fields"] == {"summary": "Issue 1", "issuetype": {"name": "Story"}}


def test_get_subtasks_matches_jira_stub_shape():
    fake = FakeGateway(
        issues={
            "P-1": {
                "id": "1",
                "key": "P-1",
                "fields": {"summary": "Story", "issuetype": {"name": "Story"}},
            }
        }
    )
    key = fake.create_issue(
        {
            "project": {"key": "P"},
            "parent": {"key": "P-1"},
            "issuetype": {"name": "Dev Task"},
            "summary": "[BE] Do it",
            "customfield_10701": {"value": "BE"},
            "assignee": {"name": "dev"},
            "timetracking": {"originalEstimate": "1d"},
        }
    )

    stub = fake.get_subtasks("P-1")[0]
    assert stub["key"] == key
    assert set(stub["fields"]) == {"summary", "status", "issuetype", "priority"}
    assert "assignee" not in stub["fields"]
    assert "timetracking" not in stub["fields"]
    assert "customfield_10701" not in stub["fields"]


def test_search_can_raise():
    fake = FakeGateway(
        issues={}, errors_on_search={'parent = "P-1"': JiraError("boom")}
    )
    with pytest.raises(JiraError, match="boom"):
        fake.search('parent = "P-1"', fields=["key"])


def test_fake_gateway_pagination_and_jql_recording():
    issues = {
        f"P-{i}": {"key": f"P-{i}", "fields": {"summary": f"Issue {i}"}}
        for i in range(1, 6)
    }
    fake = FakeGateway(issues=issues)

    # Test recording JQL
    page1 = fake.search("project = P", fields=["key"], startAt=0, maxResults=2)
    assert [x["key"] for x in page1] == ["P-1", "P-2"]

    page2 = fake.search(
        "project = P ORDER BY id", fields=["key"], startAt=2, maxResults=2
    )
    assert [x["key"] for x in page2] == ["P-3", "P-4"]

    page3 = fake.search("project = P FINAL", fields=["key"], startAt=4, maxResults=2)
    assert [x["key"] for x in page3] == ["P-5"]

    assert hasattr(fake, "jql_queries")
    assert fake.jql_queries == [
        "project = P",
        "project = P ORDER BY id",
        "project = P FINAL",
    ]


def test_fake_server_time_and_browsable_defaults():
    fake = FakeGateway(
        issues={
            "RIV-1": {"key": "RIV-1", "fields": {}},
            "CP-2": {"key": "CP-2", "fields": {}},
        }
    )
    assert fake.server_time().tzinfo is not None
    assert sorted(fake.browsable_projects()) == ["CP", "RIV"]
    fixed = datetime(2026, 11, 28, tzinfo=timezone.utc)
    fake2 = FakeGateway(server_now=fixed, browsable=["X"])
    assert fake2.server_time() == fixed
    assert fake2.browsable_projects() == ["X"]
    assert fake2.search("q", [], max_workers=6) == []
