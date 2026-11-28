"""HTTP Basic auth for the metrics page: PBKDF2 accounts file + lockout."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger("mcp-atlassian.eggs.metrics")

ALGO = "pbkdf2_sha256"
DEFAULT_ITERATIONS = 600_000
MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60
DEFAULT_USERS_PATH = "/config/metrics-users"
_DUMMY_SALT = base64.b64encode(b"\0" * 16).decode("ascii")
_DUMMY_HASH = base64.b64encode(b"\0" * 32).decode("ascii")


def _dummy_hash(iterations: int) -> str:
    """A never-matching encoded hash costing the same PBKDF2 work as a real one."""
    return f"{ALGO}${iterations}${_DUMMY_SALT}${_DUMMY_HASH}"


def hash_password(password: str, *, iterations: int = DEFAULT_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "$".join(
        [
            ALGO,
            str(iterations),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        ]
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iters, salt_b64, hash_b64 = encoded.split("$")
        if algo != ALGO:
            return False
        iterations = int(iters)
        salt = base64.b64decode(salt_b64, validate=True)
        expected = base64.b64decode(hash_b64, validate=True)
        if iterations < 1:
            return False
    except (ValueError, binascii.Error):
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, len(expected) or 32
    )
    return hmac.compare_digest(actual, expected)


def parse_basic(header: str | None) -> tuple[str, str] | None:
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "basic" or not token.strip():
        return None
    try:
        raw = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except (ValueError, binascii.Error):
        return None
    user, sep, password = raw.partition(":")
    if not sep or not user:
        return None
    return user, password


class BasicAuth:
    def __init__(
        self, users_path: str, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._path = users_path
        self._clock = clock
        self._lock = threading.Lock()
        self._users: dict[str, str] = {}
        self._dummy = _dummy_hash(DEFAULT_ITERATIONS)
        self._mtime: float | None = None
        self._warned = False
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}

    def _set_users(self, users: dict[str, str], mtime: float | None) -> None:
        self._users, self._mtime = users, mtime
        iterations = []
        for encoded in users.values():
            parts = encoded.split("$")
            if len(parts) == 4 and parts[1].isdigit() and int(parts[1]) > 0:
                iterations.append(int(parts[1]))
        self._dummy = _dummy_hash(max(iterations, default=DEFAULT_ITERATIONS))

    def _reload(self) -> None:
        try:
            mtime = os.stat(self._path).st_mtime
        except OSError as exc:
            if self._users or not self._warned:
                logger.warning(
                    "eggs metrics: accounts file unreadable (%s): %s",
                    self._path,
                    exc,
                )
                self._warned = True
            self._set_users({}, None)
            return
        if mtime == self._mtime:
            return
        users: dict[str, str] = {}
        try:
            text = Path(self._path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            if not self._warned:
                logger.warning("eggs metrics: cannot read %s: %s", self._path, exc)
                self._warned = True
            self._set_users({}, None)
            return
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, sep, encoded = line.partition(":")
            if sep and name:
                users[name] = encoded
        self._set_users(users, mtime)

    def is_locked(self, authorization_header: str | None) -> bool:
        creds = parse_basic(authorization_header)
        if creds is None:
            return False
        with self._lock:
            return self._locked(creds[0])

    def _locked(self, username: str) -> bool:
        until = self._locked_until.get(username)
        if until is None:
            return False
        if self._clock() < until:
            return True
        del self._locked_until[username]
        self._failures.pop(username, None)
        return False

    def check(self, authorization_header: str | None) -> str | None:
        creds = parse_basic(authorization_header)
        if creds is None:
            return None
        username, password = creds
        with self._lock:
            self._reload()
            known = username in self._users
            if known and self._locked(username):
                return None
            encoded = self._users.get(username, self._dummy)
        ok = verify_password(password, encoded) and known
        with self._lock:
            if ok:
                self._failures.pop(username, None)
                return username
            if known:
                n = self._failures.get(username, 0) + 1
                self._failures[username] = n
                if n >= MAX_FAILURES:
                    self._locked_until[username] = self._clock() + LOCKOUT_SECONDS
        return None


_auth: BasicAuth | None = None
_auth_lock = threading.Lock()


def get_basic_auth() -> BasicAuth:
    global _auth
    with _auth_lock:
        if _auth is None:
            _auth = BasicAuth(os.environ.get("EGGS_METRICS_USERS", DEFAULT_USERS_PATH))
        return _auth


def set_basic_auth(auth: BasicAuth | None) -> None:
    """Replace the process-wide instance (tests)."""
    global _auth
    with _auth_lock:
        _auth = auth
