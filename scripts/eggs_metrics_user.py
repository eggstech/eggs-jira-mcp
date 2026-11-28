#!/usr/bin/env python3
"""Print one accounts-file line for the eggs metrics page.

Usage: eggs_metrics_user.py USERNAME

The password is prompted twice with getpass; it is never taken from argv or
the environment and never printed. Append the printed line to the server's
``/config/metrics-users`` file.
"""

from __future__ import annotations

import getpass
import re
import sys

from mcp_atlassian.eggs.metrics.auth import hash_password

MIN_LENGTH = 8
_USERNAME = re.compile(r"^[^\s:]+$")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or not _USERNAME.match(args[0]):
        print(
            "Usage: eggs_metrics_user.py USERNAME (no spaces or ':')",
            file=sys.stderr,
        )
        return 2
    username = args[0]
    first = getpass.getpass("Password: ")
    second = getpass.getpass("Repeat password: ")
    if first != second:
        print("Passwords do not match.", file=sys.stderr)
        return 1
    if len(first) < MIN_LENGTH:
        print(f"Password must be at least {MIN_LENGTH} characters.", file=sys.stderr)
        return 1
    print(f"{username}:{hash_password(first)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
