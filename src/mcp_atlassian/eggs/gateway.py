from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from .model import Worklog


class JiraError(Exception):
    """Base exception for Jira gateway errors."""

    def __init__(
        self,
        message: str = "",
        *,
        status_code: int | None = None,
        error_messages: list[str] | None = None,
        errors: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_messages = list(error_messages) if error_messages else []
        self.errors = dict(errors) if errors else {}


@runtime_checkable
class JiraGateway(Protocol):
    """Narrow protocol defining all Jira interactions required by eggs."""

    def search(
        self,
        jql: str,
        fields: list[str],
        *,
        expand_changelog: bool = False,
        max_workers: int = 1,
    ) -> list[dict]:
        """Search issues using JQL with pagination support.

        With ``max_workers > 1`` the pages after the first are fetched in
        parallel; any page error raises (no partial result).
        """
        ...

    def server_time(self) -> datetime:
        """Return the Jira server clock as an aware datetime."""
        ...

    def browsable_projects(self) -> list[str]:
        """Return keys of projects the current credentials can browse."""
        ...

    def get_issue(self, key: str) -> dict:
        """Fetch raw issue JSON by key."""
        ...

    def get_transitions(self, key: str) -> list[dict]:
        """Fetch available transitions for an issue: [{'id': ..., 'name': ...}]."""
        ...

    def transition(
        self,
        key: str,
        transition_name: str,
        fields: dict | None = None,
        comment: str | None = None,
    ) -> None:
        """Perform transition on issue by name.
        Raises JiraError if transition is unavailable.
        """
        ...

    def update_fields(
        self,
        key: str,
        fields: dict,
        *,
        notify_users: bool = True,
    ) -> None:
        """Update fields on an issue.
        When notify_users=False, includes query param notifyUsers=false.
        """
        ...

    def add_label(
        self,
        key: str,
        label: str,
        *,
        notify_users: bool = False,
    ) -> None:
        """Add a label to an issue using Jira update syntax."""
        ...

    def remove_label(
        self,
        key: str,
        label: str,
        *,
        notify_users: bool = False,
    ) -> None:
        """Remove a label from an issue using Jira update syntax."""
        ...

    def add_comment(self, key: str, body: str) -> None:
        """Add a comment to an issue."""
        ...

    def add_attachment(self, key: str, filename: str, content: bytes) -> list[dict]:
        """Attach a file to an issue; returns Jira's attachment records."""
        ...

    def add_worklog(
        self,
        key: str,
        time_spent: str,
        comment: str,
        started: datetime | None = None,
    ) -> None:
        """Add a worklog to an issue."""
        ...

    def create_issue(self, fields: dict) -> str:
        """Create a new issue and return its key."""
        ...

    def link(self, link_type: str, inward_key: str, outward_key: str) -> None:
        """Link two issues with a link type."""
        ...

    def worklogs_since(self, since: datetime) -> list[Worklog]:
        """Fetch worklogs updated since given datetime mapped to Issue models."""
        ...

    def components(self, project: str) -> list[str]:
        """Get component names for a project."""
        ...

    def create_component(
        self, project: str, name: str, description: str | None = None
    ) -> dict[str, Any]:
        """Create a component via POST rest/api/2/component using bot client."""
        ...

    def get_components(self, project: str) -> list[dict[str, Any]]:
        """Get component objects for a project: [{'name': ..., 'description': ...}]."""
        ...

    def current_user(self) -> str:
        """Get the current authenticated user's name/key."""
        ...

    def myself(self) -> dict:
        """Fetch info about current authenticated user:
        {'name': ..., 'displayName': ...}.
        """
        ...

    def project_role_members(
        self, project: str, role_names: list[str] | None = None
    ) -> dict[str, list[str]]:
        """Fetch role members mapped by Jira role name: {role_name: [usernames]}."""
        ...

    def get_fields(self) -> list[dict]:
        """Fetch all Jira field definitions."""
        ...

    def get_subtasks(self, key: str) -> list[dict]:
        """Fetch all subtasks for an issue."""
        ...

    def get_worklogs(self, key: str) -> list[dict]:
        """Fetch all worklogs for an issue via GET /rest/api/2/issue/{key}/worklog."""
        ...

    def get_comments(self, key: str) -> list[dict]:
        """Fetch all comments for an issue via GET /rest/api/2/issue/{key}/comment."""
        ...

    def get_changelog(self, key: str) -> list[dict]:
        """Fetch full changelog histories for an issue."""
        ...

    def user_exists(self, username: str) -> bool:
        """Check whether a Jira user exists."""
        ...

    def field_allowed_values(
        self, project: str, issue_type: str, field_id: str
    ) -> list[str]:
        """Fetch allowed values for a field in a project/issue type (createmeta)."""
        ...

    def set_issue_property(self, key: str, name: str, value: Any) -> None:
        """Set an issue property via PUT rest/api/2/issue/{key}/properties/{name}."""
        ...

    def get_issue_property(self, key: str, name: str) -> Any:
        """Read an issue property, or None when it is not set."""
        ...
