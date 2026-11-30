"""Gateway wrapper that records the issue keys real writes acted on.

The next-agenda refresh after a write tool needs to know which issues changed.
Guessing them from result text is unsafe (file names look like issue keys), so
every write method here records its keys, but only after the inner call returned.
"""

from __future__ import annotations

import threading
from typing import Any

# Writes that act on issues: name -> how the keys are found.
ISSUE_WRITE_METHODS: dict[str, str] = {
    "transition": "key",
    "update_fields": "key",
    "add_label": "key",
    "remove_label": "key",
    "add_comment": "key",
    "add_attachment": "key",
    "add_worklog": "key",
    "set_issue_property": "key",
    "create_issue": "result",
    "link": "inward_key+outward_key",
}
# Writes that touch no issue (project components).
NO_ISSUE_WRITE_METHODS: dict[str, str] = {"create_component": "none"}


def _norm(key: Any) -> str | None:
    if isinstance(key, str) and key.strip():
        return key.strip().upper()
    return None


class RecordingGateway:
    """Delegates to ``inner`` and remembers issue keys written successfully."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._keys: dict[str, None] = {}
        self._lock = threading.Lock()

    def touched_keys(self) -> list[str]:
        with self._lock:
            return list(self._keys)

    def _record(self, *keys: Any) -> None:
        with self._lock:
            for key in keys:
                norm = _norm(key)
                if norm:
                    self._keys.setdefault(norm, None)

    def __getattr__(self, name: str) -> Any:
        # Only reached for attributes not defined here: reads and internals.
        return getattr(self._inner, name)

    # ------------------------------------------------------------ writes

    def transition(self, key: str, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.transition(key, *args, **kwargs)
        self._record(key)
        return out

    def update_fields(self, key: str, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.update_fields(key, *args, **kwargs)
        self._record(key)
        return out

    def add_label(self, key: str, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.add_label(key, *args, **kwargs)
        self._record(key)
        return out

    def remove_label(self, key: str, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.remove_label(key, *args, **kwargs)
        self._record(key)
        return out

    def add_comment(self, key: str, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.add_comment(key, *args, **kwargs)
        self._record(key)
        return out

    def add_attachment(self, key: str, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.add_attachment(key, *args, **kwargs)
        self._record(key)
        return out

    def add_worklog(self, key: str, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.add_worklog(key, *args, **kwargs)
        self._record(key)
        return out

    def set_issue_property(self, key: str, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.set_issue_property(key, *args, **kwargs)
        self._record(key)
        return out

    def create_issue(self, *args: Any, **kwargs: Any) -> Any:
        out = self._inner.create_issue(*args, **kwargs)
        self._record(out)
        return out

    def link(
        self, link_type: str, inward_key: str, outward_key: str, *args: Any, **kw: Any
    ) -> Any:
        out = self._inner.link(link_type, inward_key, outward_key, *args, **kw)
        self._record(inward_key, outward_key)
        return out

    def create_component(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.create_component(*args, **kwargs)
