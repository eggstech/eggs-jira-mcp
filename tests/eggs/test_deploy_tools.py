from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from mcp_atlassian.eggs.tools import (
    ALL_EGGS_TOOL_NAMES,
    DEPLOY_ENABLED_TOOLS,
    DEPLOY_RAW_READ_TOOLS,
    DEPLOY_RAW_SAFE_WRITE_TOOLS,
    DEPLOY_TOOLSETS,
    register_eggs_tools,
)
from mcp_atlassian.jira import JiraConfig
from mcp_atlassian.servers.jira import jira_mcp
from mcp_atlassian.servers.main import MainAppContext, main_mcp
from mcp_atlassian.utils.tools import get_enabled_tools
from mcp_atlassian.utils.toolsets import get_enabled_toolsets


class TestDeployToolFiltering:
    """Test suite ensuring deployment configuration guarantees tool allow-list boundaries."""

    def test_env_parsing_yields_exact_deploy_allow_list(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        register_eggs_tools(jira_mcp, force=True)
        monkeypatch.setenv("ENABLED_TOOLS", ",".join(DEPLOY_ENABLED_TOOLS))
        monkeypatch.setenv("TOOLSETS", ",".join(DEPLOY_TOOLSETS))

        parsed_tools = get_enabled_tools()
        assert parsed_tools is not None
        assert sorted(parsed_tools) == sorted(DEPLOY_ENABLED_TOOLS)

        parsed_toolsets = get_enabled_toolsets()
        assert parsed_toolsets == set(DEPLOY_TOOLSETS)

    @pytest.mark.asyncio
    async def test_deploy_tool_list_enforces_read_only_and_eggs_present(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        register_eggs_tools(jira_mcp, force=True)
        monkeypatch.setenv("EGGS_ENABLED", "true")
        monkeypatch.setenv("JIRA_URL", "https://jira.eggstech.io.vn")
        monkeypatch.setenv("JIRA_PERSONAL_TOKEN", "placeholder")
        monkeypatch.setenv("ALLOW_GLOBAL_CRED_FALLBACK", "false")
        monkeypatch.setenv("MCP_ALLOWED_URL_DOMAINS", "jira.eggstech.io.vn")
        monkeypatch.setenv("TOOLSETS", ",".join(DEPLOY_TOOLSETS))
        monkeypatch.setenv("ENABLED_TOOLS", ",".join(DEPLOY_ENABLED_TOOLS))

        jira_config = JiraConfig.from_env()
        app_context = MainAppContext(
            full_jira_config=jira_config,
            enabled_tools=get_enabled_tools(),
            enabled_toolsets=get_enabled_toolsets(),
        )
        request_context = MagicMock()
        request_context.request = None
        request_context.lifespan_context = {"app_lifespan_context": app_context}

        with patch.object(main_mcp, "_mcp_server") as mcp_server:
            mcp_server.request_context = request_context
            exposed_tools = await main_mcp._list_tools_mcp()
            exposed_names = {t.name for t in exposed_tools}

        # 1. Every exposed raw jira_* tool MUST be in the read-only allow-list or safe writes
        raw_jira_exposed = {
            name
            for name in exposed_names
            if name.startswith("jira_") and not name.startswith("jira_eggs_")
        }
        allowed_raw = DEPLOY_RAW_READ_TOOLS | DEPLOY_RAW_SAFE_WRITE_TOOLS
        assert raw_jira_exposed.issubset(allowed_raw), (
            f"Unauthorized raw Jira tools exposed: {raw_jira_exposed - allowed_raw}"
        )

        # 2. Exposed tool list contains every safe write
        assert DEPLOY_RAW_SAFE_WRITE_TOOLS.issubset(exposed_names)

        # 3. Allowed write set is exactly these seven safe write tools plus eggs tools
        raw_writes_exposed = raw_jira_exposed - DEPLOY_RAW_READ_TOOLS
        assert raw_writes_exposed == DEPLOY_RAW_SAFE_WRITE_TOOLS
        assert len(DEPLOY_RAW_SAFE_WRITE_TOOLS) == 7
        assert DEPLOY_RAW_SAFE_WRITE_TOOLS == {
            "jira_edit_comment",
            "jira_add_watcher",
            "jira_remove_watcher",
            "jira_create_issue_link",
            "jira_create_remote_issue_link",
            "jira_remove_issue_link",
            "jira_link_to_epic",
        }

        # 4. Contains required read tools
        assert {"jira_search", "jira_download_attachments"}.issubset(exposed_names)

        # 5. Contains no cloud_only tool
        tools_by_name = {t.name: t for t in exposed_tools}
        for name, t in tools_by_name.items():
            tags = getattr(t, "tags", set()) or set()
            assert "cloud_only" not in tags, f"cloud_only tool exposed: {name}"
        assert "jira_batch_get_changelogs" not in exposed_names

        # 6. All EGGS tools MUST be present
        eggs_exposed = {
            name
            for name in exposed_names
            if name.startswith("eggs_") or name.startswith("jira_eggs_")
        }
        assert len(eggs_exposed) == len(ALL_EGGS_TOOL_NAMES)
        for base_name in ALL_EGGS_TOOL_NAMES:
            assert f"jira_{base_name}" in exposed_names or base_name in exposed_names

        # 7. No blocked raw write tools are exposed
        forbidden_raw_writes = {
            "jira_create_issue",
            "jira_update_issue",
            "jira_delete_issue",
            "jira_assign_issue",
            "jira_create_worklog",
            "jira_perform_bulk_issue_transitions",
            "jira_add_attachment",
            "jira_create_version",
            "jira_create_component",
        }
        assert not (exposed_names & forbidden_raw_writes)

    def test_deploy_raw_safe_write_tools_has_exact_seven_tools(self):
        expected = {
            "jira_edit_comment",
            "jira_add_watcher",
            "jira_remove_watcher",
            "jira_create_issue_link",
            "jira_create_remote_issue_link",
            "jira_remove_issue_link",
            "jira_link_to_epic",
        }
        assert DEPLOY_RAW_SAFE_WRITE_TOOLS == expected

    def test_deploy_raw_read_tools_is_exact_whitelist(self):
        assert DEPLOY_RAW_READ_TOOLS == frozenset(
            {
                "jira_get_issue",
                "jira_search",
                "jira_search_assignable_users",
                "jira_get_issue_watchers",
                "jira_get_link_types",
                "jira_download_attachments",
                "jira_get_issue_images",
            }
        )

    @pytest.mark.asyncio
    async def test_registered_raw_tools_are_only_whitelist(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        register_eggs_tools(jira_mcp, force=True)
        monkeypatch.setenv("EGGS_ENABLED", "true")
        monkeypatch.setenv("JIRA_URL", "https://jira.eggstech.io.vn")
        monkeypatch.setenv("JIRA_PERSONAL_TOKEN", "placeholder")
        monkeypatch.setenv("ALLOW_GLOBAL_CRED_FALLBACK", "false")
        monkeypatch.setenv("MCP_ALLOWED_URL_DOMAINS", "jira.eggstech.io.vn")
        monkeypatch.setenv("TOOLSETS", ",".join(DEPLOY_TOOLSETS))
        monkeypatch.setenv("ENABLED_TOOLS", ",".join(DEPLOY_ENABLED_TOOLS))

        app_context = MainAppContext(
            full_jira_config=JiraConfig.from_env(),
            enabled_tools=get_enabled_tools(),
            enabled_toolsets=get_enabled_toolsets(),
        )
        request_context = MagicMock()
        request_context.request = None
        request_context.lifespan_context = {"app_lifespan_context": app_context}

        with patch.object(main_mcp, "_mcp_server") as mcp_server:
            mcp_server.request_context = request_context
            exposed_names = {t.name for t in await main_mcp._list_tools_mcp()}

        eggs = {f"jira_{n}" for n in ALL_EGGS_TOOL_NAMES}
        assert exposed_names - eggs == (
            DEPLOY_RAW_READ_TOOLS | DEPLOY_RAW_SAFE_WRITE_TOOLS
        )
        assert len(exposed_names) == 52

    @pytest.mark.asyncio
    async def test_raw_jira_write_tool_is_not_authorized(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        register_eggs_tools(jira_mcp, force=True)
        monkeypatch.setenv("EGGS_ENABLED", "true")
        monkeypatch.setenv("JIRA_URL", "https://jira.eggstech.io.vn")
        monkeypatch.setenv("JIRA_PERSONAL_TOKEN", "placeholder")
        monkeypatch.setenv("TOOLSETS", ",".join(DEPLOY_TOOLSETS))
        monkeypatch.setenv("ENABLED_TOOLS", ",".join(DEPLOY_ENABLED_TOOLS))

        jira_config = JiraConfig.from_env()
        app_context = MainAppContext(
            full_jira_config=jira_config,
            enabled_tools=get_enabled_tools(),
            enabled_toolsets=get_enabled_toolsets(),
        )
        ctx = {
            "read_only": False,
            "enabled_tools_filter": get_enabled_tools(),
            "enabled_toolsets_filter": get_enabled_toolsets(),
            "app_lifespan_state": app_context,
            "header_based_services": {"jira": False, "confluence": False},
            "jira_is_cloud": False,
        }

        # Create mock write tool
        mock_write_tool = MagicMock()
        mock_write_tool.tags = {"jira", "write", "toolset:jira_issues"}

        assert not main_mcp._is_tool_authorized(
            "jira_create_issue", mock_write_tool, ctx
        )
        assert not main_mcp._is_tool_authorized(
            "jira_delete_issue", mock_write_tool, ctx
        )

    @pytest.mark.asyncio
    async def test_read_only_raw_tools_contain_no_write_tags(self):
        register_eggs_tools(jira_mcp, force=True)
        tools = await main_mcp.list_tools()
        tools_by_name = {t.name: t for t in tools}

        for raw_tool in DEPLOY_RAW_READ_TOOLS:
            if raw_tool in tools_by_name:
                tags = tools_by_name[raw_tool].tags
                assert "write" not in tags, f"Tool {raw_tool} has write tag!"
                assert "read" in tags, f"Tool {raw_tool} missing read tag!"

        for safe_write in DEPLOY_RAW_SAFE_WRITE_TOOLS:
            if safe_write in tools_by_name:
                tags = tools_by_name[safe_write].tags
                assert "write" in tags, (
                    f"Safe write tool {safe_write} missing write tag!"
                )

    def test_docker_compose_environment_matches_deploy_constants(self):
        compose_path = (
            Path(__file__).resolve().parent.parent.parent
            / "deploy"
            / "eggs"
            / "docker-compose.yml"
        )
        with compose_path.open() as f:
            data = yaml.safe_load(f)

        mcp_env = data["services"]["mcp"]["environment"]
        toolsets_env = [t.strip() for t in mcp_env["TOOLSETS"].split(",") if t.strip()]
        enabled_tools_env = [
            t.strip() for t in mcp_env["ENABLED_TOOLS"].split(",") if t.strip()
        ]

        assert tuple(enabled_tools_env) == DEPLOY_ENABLED_TOOLS
        assert tuple(toolsets_env) == DEPLOY_TOOLSETS

        mcp_healthcheck = data["services"]["mcp"]["healthcheck"]["test"]
        assert any("http://127.0.0.1:9000/healthz" in part for part in mcp_healthcheck)


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_compose_mounts_metrics_volume_and_env():
    data = yaml.safe_load((REPO_ROOT / "deploy" / "eggs" / "docker-compose.yml").read_text())
    mcp = data["services"]["mcp"]
    env = mcp["environment"]
    assert env["EGGS_METRICS"] == "on"
    assert env["EGGS_METRICS_DB"] == "/data/metrics.db"
    assert env["EGGS_METRICS_USERS"] == "/config/metrics-users"
    assert "eggs-metrics:/data" in mcp["volumes"]
    assert "eggs-metrics" in data["volumes"]
    # the accounts file lives only on the server (override file), never committed
    assert not any("metrics-users" in v for v in mcp["volumes"])
    ignore = (REPO_ROOT / ".gitignore").read_text().splitlines()
    assert "deploy/eggs/metrics-users" in ignore


def test_dockerfile_data_dir_owned_by_runtime_user():
    lines = [
        ln.strip() for ln in (REPO_ROOT / "Dockerfile").read_text().splitlines()
    ]
    final = lines[max(i for i, ln in enumerate(lines) if ln.startswith("FROM ")) :]
    user_idx = next(i for i, ln in enumerate(final) if ln.startswith("USER "))
    user = final[user_idx].split()[1]
    assert user != "root"
    # /data must be created and chowned to that user before dropping privileges
    # (a fresh named volume inherits the image directory's ownership).
    prep = [ln for ln in final[:user_idx] if "/data" in ln]
    assert any("mkdir" in ln and f"chown {user}" in ln for ln in prep)
