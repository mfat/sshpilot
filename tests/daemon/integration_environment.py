"""Shared policy for container-backed integration prerequisites."""

from __future__ import annotations

import os

import pytest


CANONICAL_ENV = "SSHPILOT_CANONICAL_TEST_ENV"


def is_canonical_environment() -> bool:
    return os.environ.get(CANONICAL_ENV) == "1"


def current_username() -> str:
    """The login name of the user the tests run as, or "".

    A container started with ``--user UID:GID`` has neither USER nor LOGNAME,
    yet the account exists, so the account database is asked when they are
    unset.
    """

    name = os.environ.get("USER") or os.environ.get("LOGNAME")
    if name:
        return name
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return ""


def skip_or_fail(message: str) -> None:
    """Skip optional local integration, but fail the canonical integration gate."""

    if is_canonical_environment():
        pytest.fail(message)
    pytest.skip(message)
