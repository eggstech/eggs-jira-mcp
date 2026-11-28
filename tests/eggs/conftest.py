from __future__ import annotations

import pytest

from mcp_atlassian.eggs import kit_version


@pytest.fixture(autouse=True)
def _no_kit_version_fetch(monkeypatch: pytest.MonkeyPatch):
    """Tests never call GitHub for the latest kit version."""
    kit_version.clear_cache()
    monkeypatch.setattr(kit_version, "_fetch", lambda: None)
    yield
    kit_version.clear_cache()


@pytest.fixture(autouse=True)
def _snapshot_cache_off(monkeypatch: pytest.MonkeyPatch):
    """Tool tests use the per-user path unless they inject a store."""
    from mcp_atlassian.eggs import tools

    monkeypatch.setenv("EGGS_SNAPSHOT_CACHE", "off")
    tools.reset_snapshot_store()
    yield
    tools.reset_snapshot_store()
