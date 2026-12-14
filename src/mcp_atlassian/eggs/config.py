from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

DEFAULT_FIELDS: dict[str, str] = {
    "epic_name": "customfield_10102",
}


@dataclass(frozen=True)
class Thresholds:
    stale_working_days: int = 2
    unscheduled_window: int = 5
    interrupt_window: int = 5
    escalate_l1_after: int = 1
    escalate_l2_after: int = 2
    internal_block_escalate_after: int = 2
    qc_flow_buffer: int = 1
    triage_working_days: int = 1
    end_day_hour: int = 17
    unfreeze_window_days: int = 4
    freeze_days: int = 30
    daily_hours_target: float = 8.0


@dataclass(frozen=True)
class ProjectConfig:
    key: str
    default_lead_ba: str
    triage_owner: str | None = None
    chat_webhook: str | None = field(default=None, repr=False)
    frozen: bool = False


DEFAULT_DEV_TASK_PARTS: tuple[str, ...] = ("FE APP", "BE", "FE WEB", "Fullstack", "AI")


@dataclass(frozen=True)
class EggsConfig:
    lead_user: str
    jira_url: str
    # Extra users with Lead rights; lead_user stays the escalation owner.
    lead_users: frozenset[str] = frozenset()
    timezone: str = "Asia/Ho_Chi_Minh"
    frozen_label: str = "legacy-frozen"
    # Jira dashboard listing everything of the viewer (currentUser() filters).
    my_work_dashboard_id: str | None = "10301"
    flagged_impediment_value: str = "Impediment"
    reschedule_pending_value: str = "Chờ duyệt"
    reschedule_interrupt_value: str = "Chen ngang"
    blocked_internal_value: str = "Nội bộ"
    blocked_by_values: list[str] = field(
        default_factory=lambda: ["Nội bộ", "Khách hàng", "Bên thứ ba"]
    )
    ops_epic_prefix: str = "[OPS]"
    ops_epic_summary: str = "[OPS] Vận hành & Hotfix {month:02d}/{year}"
    hotfix_prefix: str = "[HOTFIX]"
    bot_user: str = "eggsbot"
    fields: dict[str, str] = field(default_factory=dict)
    statuses: dict[str, str] = field(default_factory=dict)
    issue_types: dict[str, list[str]] = field(default_factory=dict)
    transitions: dict[str, str] = field(default_factory=dict)
    report_resolutions: dict[str, str] = field(default_factory=dict)
    link_types: dict[str, str] = field(
        default_factory=lambda: {
            "interrupts": "Interrupts",
            "causes": "Causes",
            "relates": "Relates",
            "duplicates": "Duplicate",
            "blocks": "Blocks",
        }
    )
    thresholds: Thresholds = field(default_factory=Thresholds)
    holidays: frozenset[date] = field(default_factory=frozenset)
    projects: dict[str, ProjectConfig] = field(default_factory=dict)
    lead_chat_webhook: str | None = field(default=None, repr=False)
    kit_min_version: str = "0.1.0"
    roles: dict[str, list[str]] = field(
        default_factory=lambda: {
            "lead_ba": ["Business Analysts", "Administrators"],
            "qc": ["Testers"],
            "dev": ["Developers"],
        }
    )
    create_roles: dict[str, list[str]] = field(
        default_factory=lambda: {
            "bug": ["qc", "lead_ba", "dev"],
            "story": ["qc", "lead_ba"],
            "adhoc": ["qc", "lead_ba", "dev"],
            "bug_sub": ["qc", "lead_ba"],
            "dev_task": ["dev", "lead_ba"],
        }
    )
    component_roles: list[str] = field(default_factory=lambda: ["lead_ba", "qc"])
    # 27/11: UAT Sign-off needs a Done Release card (JMWE validator on EGGS - Flow).
    release_gate_projects: list[str] = field(default_factory=lambda: ["EGGSBOX"])
    # Part values shown in the create_issue tool description (Jira stays the
    # source of truth when validating).
    dev_task_parts: list[str] = field(
        default_factory=lambda: list(DEFAULT_DEV_TASK_PARTS)
    )

    def __post_init__(self) -> None:
        if self.roles:
            normalized = {}
            for k, v in self.roles.items():
                if isinstance(v, list):
                    normalized[k] = [str(x) for x in v]
                elif isinstance(v, (set, tuple)):
                    normalized[k] = [str(x) for x in v]
                elif isinstance(v, str):
                    normalized[k] = [v]
                else:
                    normalized[k] = [str(v)]
            object.__setattr__(self, "roles", normalized)

    def status_logical(self, jira_name: str) -> str | None:
        """Map Jira status name to logical status name."""
        cleaned = jira_name.strip().lower()
        for logical, name in self.statuses.items():
            if name and name.strip().lower() == cleaned:
                return logical
        return None

    def resolution_logical(self, jira_name: str | None) -> str | None:
        """Map Jira resolution name to logical resolution name."""
        if not jira_name:
            return None
        cleaned = jira_name.strip().lower()
        for logical, name in self.report_resolutions.items():
            if name and name.strip().lower() == cleaned:
                return logical
        return None

    def type_logical(self, jira_name: str, *, is_subtask: bool) -> str | None:
        """Map Jira issue type name and is_subtask to logical issue type."""
        cleaned = jira_name.strip().lower()

        # Candidate types strictly match is_subtask in v2
        candidate_types = (
            ("dev_task", "bug_sub")
            if is_subtask
            else ("epic", "story", "adhoc", "bug", "report")
        )
        for logical in candidate_types:
            names = self.issue_types.get(logical, [])
            if any(name.strip().lower() == cleaned for name in names):
                return logical

        return None


def _expand_env_vars(data: Any) -> Any:
    """Recursively expand ${VAR} and $VAR in string values."""
    if isinstance(data, str):
        # Expand ${VAR} or $VAR using os.environ
        def replace_var(m: re.Match) -> str:
            var_name = m.group(1) or m.group(2)
            val = os.getenv(var_name)
            if val is None:
                msg = f"Unresolved environment variable: {var_name}"
                raise ValueError(msg)
            return val

        pattern = re.compile(r"\$\{([^}]+)\}|\$([a-zA-Z_][a-zA-Z0-9_]*)")
        return pattern.sub(replace_var, data)
    elif isinstance(data, dict):
        return {k: _expand_env_vars(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [_expand_env_vars(v) for v in data]
    return data


_CHAT_WEBHOOK_PREFIX = "https://chat.googleapis.com/"


def _apply_webhooks_file(
    config_path: Path,
    lead_chat_webhook: str | None,
    projects: dict[str, ProjectConfig],
) -> tuple[str | None, dict[str, ProjectConfig]]:
    """Overlay Google Chat webhooks from webhooks.yaml (11/11).

    The file sits next to config.yaml (or at $EGGS_WEBHOOKS) and holds
    ``lead: <url>`` plus ``projects: {KEY: <url>}``. It is read on every load, so
    the guardian picks up edits on its next run. Only Google Chat URLs are used;
    URLs are never logged because they carry the webhook secret.
    """
    env_path = os.getenv("EGGS_WEBHOOKS")
    wh_path = Path(env_path) if env_path else config_path.parent / "webhooks.yaml"
    if not wh_path.is_file():
        if env_path or wh_path.exists():
            logger.warning(
                "Không đọc được %s (thiếu file hoặc là thư mục): không gửi Google Chat",
                wh_path.name,
            )
        return lead_chat_webhook, projects
    try:
        raw = yaml.safe_load(wh_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        # The parser error quotes the offending line, which may hold a secret URL.
        logger.error(
            "%s sai cú pháp YAML, bỏ qua (không gửi Google Chat)", wh_path.name
        )
        return lead_chat_webhook, projects
    proj_raw = raw.get("projects") if isinstance(raw, dict) else None
    if not isinstance(raw, dict) or not isinstance(proj_raw or {}, dict):
        logger.warning("%s không đúng định dạng, bỏ qua", wh_path.name)
        return lead_chat_webhook, projects

    def _valid(target: str, url: Any) -> str | None:
        if not url:
            return None
        if isinstance(url, str) and url.strip().startswith(_CHAT_WEBHOOK_PREFIX):
            return url.strip()
        logger.warning("webhooks.yaml: %s không phải URL Google Chat, bỏ qua", target)
        return None

    # An empty value means "not set here": config.yaml's value (if any) stays.
    if raw.get("lead"):
        lead_chat_webhook = _valid("lead", raw.get("lead"))
    new_projects = dict(projects)
    for key, url in (proj_raw or {}).items():
        if key not in new_projects:
            logger.warning("webhooks.yaml: dự án %s không có trong config, bỏ qua", key)
            continue
        if url:
            new_projects[key] = replace(
                new_projects[key], chat_webhook=_valid(key, url)
            )
    return lead_chat_webhook, new_projects


def _release_gate_projects(data: dict[str, Any]) -> list[str]:
    """Project keys whose UAT Sign-off needs a Done Release card."""
    raw = data.get("release_gate_projects", ["EGGSBOX"])
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ValueError("'release_gate_projects' must be a list of project keys")
    return [str(k).strip().upper() for k in raw if str(k).strip()]


def load_config(path: str | None = None) -> EggsConfig:
    """Load EggsConfig from a YAML file path or EGGS_CONFIG env var."""
    if not path:
        path = os.getenv("EGGS_CONFIG")
    if not path:
        raise ValueError("No configuration path provided and EGGS_CONFIG is not set.")

    config_path = Path(path)
    if not config_path.is_file():
        msg = f"Config file not found: {path}"
        raise FileNotFoundError(msg)

    raw_text = config_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_text) or {}
    data = _expand_env_vars(parsed)

    # Parse thresholds
    thresholds_data = data.get("thresholds", {})
    thresholds = Thresholds(
        stale_working_days=thresholds_data.get("stale_working_days", 2),
        unscheduled_window=thresholds_data.get("unscheduled_window", 5),
        interrupt_window=thresholds_data.get("interrupt_window", 5),
        escalate_l1_after=thresholds_data.get("escalate_l1_after", 1),
        escalate_l2_after=thresholds_data.get("escalate_l2_after", 2),
        internal_block_escalate_after=thresholds_data.get(
            "internal_block_escalate_after", 2
        ),
        qc_flow_buffer=thresholds_data.get("qc_flow_buffer", 1),
        triage_working_days=thresholds_data.get("triage_working_days", 1),
        end_day_hour=thresholds_data.get("end_day_hour", 17),
        unfreeze_window_days=thresholds_data.get("unfreeze_window_days", 4),
        freeze_days=thresholds_data.get("freeze_days", 30),
        daily_hours_target=float(thresholds_data.get("daily_hours_target", 8)),
    )

    # Parse holidays
    holidays_raw = data.get("holidays", [])
    holidays_set: set[date] = set()
    for h in holidays_raw:
        if isinstance(h, date):
            holidays_set.add(h)
        elif isinstance(h, str):
            holidays_set.add(date.fromisoformat(h))

    if "lead_user" not in data or not data["lead_user"]:
        raise ValueError("Missing required configuration key: 'lead_user'")

    if "jira_url" not in data or not data["jira_url"]:
        raise ValueError("Missing required configuration key: 'jira_url'")

    lead_users_data = data.get("lead_users") or []
    if isinstance(lead_users_data, str):
        lead_users_data = [lead_users_data]
    if not isinstance(lead_users_data, list):
        raise ValueError("'lead_users' must be a list of usernames")
    lead_users = frozenset(
        str(u).strip().lower() for u in lead_users_data if str(u).strip()
    ) | {str(data["lead_user"]).strip().lower()}

    link_types_data = data.get("link_types")
    if not isinstance(link_types_data, dict):
        raise ValueError("Missing required configuration key: 'link_types'")
    required_links = {"interrupts", "causes", "relates", "duplicates"}
    missing_links = required_links - set(link_types_data.keys())
    if missing_links:
        msg = f"Missing required link types in 'link_types': {sorted(missing_links)}"
        raise ValueError(msg)
    link_types_data.setdefault("blocks", "Blocks")
    link_types_data.setdefault("release", "Release")

    valid_link_values = {
        "Blocks",
        "Causes",
        "Duplicate",
        "Interrupts",
        "Relates",
        "Release",
    }
    for lt_key, lt_val in link_types_data.items():
        if lt_val not in valid_link_values:
            logger.warning(
                "link_types['%s'] có giá trị '%s' không thuộc chuẩn: %s",
                lt_key,
                lt_val,
                sorted(valid_link_values),
            )

    # Parse projects
    projects_data = data.get("projects", {})
    projects: dict[str, ProjectConfig] = {}
    for key, pdata in projects_data.items():
        if isinstance(pdata, dict):
            if "default_lead_ba" not in pdata or not pdata["default_lead_ba"]:
                msg = f"Missing required 'default_lead_ba' for project '{key}'"
                raise ValueError(msg)
            frozen = bool(pdata.get("frozen", False))
            projects[key] = ProjectConfig(
                key=pdata.get("key", key),
                default_lead_ba=pdata["default_lead_ba"],
                triage_owner=pdata.get("triage_owner") or None,
                chat_webhook=pdata.get("chat_webhook"),
                frozen=frozen,
            )

    roles_data = data.get("roles")
    if roles_data and isinstance(roles_data, dict):
        normalized_roles = {}
        for r_k, r_v in roles_data.items():
            if isinstance(r_v, list):
                normalized_roles[r_k] = [str(x) for x in r_v]
            elif isinstance(r_v, str):
                normalized_roles[r_k] = [r_v]
            else:
                normalized_roles[r_k] = [str(r_v)]
    else:
        normalized_roles = {
            "lead_ba": ["Business Analysts", "Administrators"],
            "qc": ["Testers"],
            "dev": ["Developers"],
        }

    fields_raw = data.get("fields") or {}
    clean_fields = {k: v for k, v in fields_raw.items() if v is not None}

    lead_chat_webhook = data.get("lead_chat_webhook")
    lead_chat_webhook, projects = _apply_webhooks_file(
        config_path, lead_chat_webhook, projects
    )

    return EggsConfig(
        lead_user=data["lead_user"],
        jira_url=data["jira_url"],
        lead_users=lead_users,
        timezone=data.get("timezone", "Asia/Ho_Chi_Minh"),
        frozen_label=data.get("frozen_label", "legacy-frozen"),
        my_work_dashboard_id=(
            str(data["my_work_dashboard_id"])
            if data.get("my_work_dashboard_id")
            else (None if "my_work_dashboard_id" in data else "10301")
        ),
        flagged_impediment_value=data.get("flagged_impediment_value", "Impediment"),
        reschedule_pending_value=data.get("reschedule_pending_value", "Chờ duyệt"),
        reschedule_interrupt_value=data.get("reschedule_interrupt_value", "Chen ngang"),
        blocked_internal_value=data.get("blocked_internal_value", "Nội bộ"),
        blocked_by_values=data.get(
            "blocked_by_values", ["Nội bộ", "Khách hàng", "Bên thứ ba"]
        ),
        ops_epic_prefix=data.get("ops_epic_prefix", "[OPS]"),
        ops_epic_summary=data.get(
            "ops_epic_summary", "[OPS] Vận hành & Hotfix {month:02d}/{year}"
        ),
        hotfix_prefix=data.get("hotfix_prefix", "[HOTFIX]"),
        bot_user=data.get("bot_user", "eggsbot"),
        fields=dict(DEFAULT_FIELDS, **clean_fields),
        statuses=data.get("statuses", {}),
        issue_types=data.get("issue_types", {}),
        transitions=data.get("transitions", {}),
        report_resolutions=data.get("report_resolutions", {}),
        link_types=link_types_data,
        thresholds=thresholds,
        holidays=frozenset(holidays_set),
        projects=projects,
        lead_chat_webhook=lead_chat_webhook,
        kit_min_version=data.get("kit_min_version", "0.1.0"),
        roles=normalized_roles,
        create_roles=data.get(
            "create_roles",
            {
                "bug": ["qc", "lead_ba", "dev"],
                "story": ["qc", "lead_ba"],
                "adhoc": ["qc", "lead_ba", "dev"],
                "bug_sub": ["qc", "lead_ba"],
                "dev_task": ["dev", "lead_ba"],
            },
        ),
        component_roles=data.get("component_roles", ["lead_ba", "qc"]),
        release_gate_projects=_release_gate_projects(data),
        dev_task_parts=[
            str(p) for p in data.get("dev_task_parts", DEFAULT_DEV_TASK_PARTS)
        ],
    )
