"""Detect an agent retrying the exact same failing tool call."""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from typing import Any

REPEAT_SUFFIX = (
    " Đã lỗi giống hệt 3 lần — dừng thử lại, hỏi người dùng thông tin còn thiếu."
)
REPEAT_CODE = "repeat_error"


class RepeatGuard:
    """Count identical failures per (caller, tool, message) in a sliding window.

    State is in memory only and bounded by ``max_entries`` (oldest evicted).
    """

    def __init__(
        self,
        threshold: int = 3,
        window_seconds: float = 300.0,
        max_entries: int = 1000,
    ) -> None:
        self._threshold = threshold
        self._window = window_seconds
        self._max_entries = max_entries
        self._entries: OrderedDict[tuple[str, str, str], list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def hit(self, caller: str, tool: str, message: str, now: float) -> bool:
        """Record a failure; True when it is the threshold-th inside the window."""
        key = (caller, tool, message)
        with self._lock:
            stamps = [t for t in self._entries.pop(key, []) if now - t < self._window]
            stamps.append(now)
            self._entries[key] = stamps
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            return len(stamps) >= self._threshold

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


repeat_guard = RepeatGuard()


def caller_key(ctx: Any) -> str:
    """First 16 hex of sha256 of the request's user token, or ``"anon"``."""
    req_ctx = getattr(ctx, "request_context", None)
    request = getattr(req_ctx, "request", None) if req_ctx else None
    state = getattr(request, "state", None) if request is not None else None
    token = getattr(state, "user_atlassian_token", None) if state is not None else None
    if not token or not isinstance(token, str):
        return "anon"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
