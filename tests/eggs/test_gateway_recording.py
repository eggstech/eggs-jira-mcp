"""RecordingGateway: touched keys come from actual writes, never from text."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from mcp_atlassian.eggs.gateway import JiraError, JiraGateway
from mcp_atlassian.eggs.gateway_recording import (
    ISSUE_WRITE_METHODS,
    NO_ISSUE_WRITE_METHODS,
    RecordingGateway,
)

# Every protocol method that only reads. A method missing from every set below
# fails test_every_protocol_method_is_classified.
READ_METHODS = {
    "search",
    "server_time",
    "browsable_projects",
    "get_issue",
    "get_transitions",
    "worklogs_since",
    "components",
    "get_components",
    "current_user",
    "myself",
    "project_role_members",
    "get_fields",
    "get_subtasks",
    "get_worklogs",
    "get_comments",
    "get_changelog",
    "user_exists",
    "field_allowed_values",
    "get_issue_property",
}


def _protocol_methods() -> list[str]:
    return [
        n
        for n, v in inspect.getmembers(JiraGateway)
        if not n.startswith("_") and inspect.isfunction(v)
    ]


def test_every_protocol_method_is_classified():
    known = READ_METHODS | set(ISSUE_WRITE_METHODS) | set(NO_ISSUE_WRITE_METHODS)
    unknown = [m for m in _protocol_methods() if m not in known]
    assert not unknown, (
        f"JiraGateway methods neither READ nor recorded by RecordingGateway: {unknown}"
        " - record the issue keys of a write in gateway_recording.py"
    )
    # sets must not contain stale names either
    stale = known - set(_protocol_methods())
    assert not stale, f"classified but not on the protocol: {stale}"


_ARGS: dict[str, Any] = {
    "key": "abc-1",
    "transition_name": "Done",
    "fields": {},
    "label": "x",
    "body": "b",
    "filename": "f.txt",
    "content": b"x",
    "time_spent": "1h",
    "comment": "c",
    "link_type": "Blocks",
    "inward_key": "abc-2",
    "outward_key": "abc-3",
    "name": "n",
    "value": 1,
    "project": "ABC",
}


@pytest.mark.parametrize("method", sorted(ISSUE_WRITE_METHODS))
def test_each_issue_write_records_after_success(method: str):
    inner = MagicMock()
    inner.create_issue.return_value = "abc-9"
    rec = RecordingGateway(inner)
    params = inspect.signature(getattr(JiraGateway, method)).parameters
    kwargs = {n: _ARGS[n] for n in params if n not in ("self",) and n in _ARGS}
    getattr(rec, method)(**kwargs)
    assert getattr(inner, method).called
    expected = {
        "create_issue": ["ABC-9"],
        "link": ["ABC-2", "ABC-3"],
    }.get(method, ["ABC-1"])
    assert rec.touched_keys() == expected


@pytest.mark.parametrize("method", sorted(NO_ISSUE_WRITE_METHODS))
def test_no_issue_writes_delegate_and_record_nothing(method: str):
    inner = MagicMock()
    rec = RecordingGateway(inner)
    getattr(rec, method)("ABC", "n")
    assert getattr(inner, method).called
    assert rec.touched_keys() == []


def test_failed_write_records_nothing():
    inner = MagicMock()
    inner.transition.side_effect = JiraError("boom", status_code=400)
    rec = RecordingGateway(inner)
    with pytest.raises(JiraError):
        rec.transition("ABC-1", "Done")
    assert rec.touched_keys() == []


def test_failed_create_issue_records_nothing():
    inner = MagicMock()
    inner.create_issue.side_effect = JiraError("boom")
    rec = RecordingGateway(inner)
    with pytest.raises(JiraError):
        rec.create_issue({})
    assert rec.touched_keys() == []


def test_order_dedup_and_uppercase():
    rec = RecordingGateway(MagicMock())
    rec.add_comment("rfid-2", "x")
    rec.transition("RFID-1", "Done")
    rec.add_label("Rfid-2", "l")
    assert rec.touched_keys() == ["RFID-2", "RFID-1"]


def test_touched_keys_returns_copy():
    rec = RecordingGateway(MagicMock())
    rec.add_comment("RFID-2", "x")
    rec.touched_keys().append("ZZ-1")
    assert rec.touched_keys() == ["RFID-2"]


def test_reads_pass_through_and_record_nothing():
    inner = MagicMock()
    inner.get_issue.return_value = {"key": "RFID-1"}
    inner.search.return_value = [{"key": "RFID-1"}]
    rec = RecordingGateway(inner)
    assert rec.get_issue("RFID-1") == {"key": "RFID-1"}
    assert rec.search("project = X", ["summary"]) == [{"key": "RFID-1"}]
    assert rec.touched_keys() == []


def test_unknown_attributes_delegate_to_inner():
    inner = MagicMock()
    inner.jira = "raw-client"
    inner._cfg = "cfg"
    rec = RecordingGateway(inner)
    assert rec.jira == "raw-client"
    assert rec._cfg == "cfg"


def test_return_values_pass_through():
    inner = MagicMock()
    inner.add_attachment.return_value = [{"id": "1"}]
    rec = RecordingGateway(inner)
    assert rec.add_attachment("RFID-1", "f", b"x") == [{"id": "1"}]
    inner.add_worklog.return_value = None
    assert rec.add_worklog("RFID-1", "1h", "c", datetime(2026, 1, 1, tzinfo=UTC)) is None


def test_double_wrap_is_not_needed_but_safe():
    rec = RecordingGateway(RecordingGateway(MagicMock()))
    rec.add_comment("RFID-1", "x")
    assert rec.touched_keys() == ["RFID-1"]
