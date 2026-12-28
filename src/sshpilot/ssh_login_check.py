"""Reading what OpenSSH said about one login (``LoginCheck`` commands).

The launch asks for ``LogLevel=VERBOSE``, so OpenSSH names the method that let
the user in, and ends a refused login with the methods the server still
accepts. OpenSSH does not translate these lines.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Tuple

_AUTHENTICATED = re.compile(r'^Authenticated to .+ using "([^"]+)"\.?$')
_DENIED = re.compile(r"^\S+@\S+: Permission denied \(([^)]*)\)\.?$")


class LoginOutcome(Enum):
    LOGGED_IN = "logged_in"
    DENIED = "denied"
    JUMP_HOST = "jump_host"
    HOST_KEY = "host_key"
    NAME_NOT_FOUND = "name_not_found"
    REFUSED = "refused"
    UNREACHABLE = "unreachable"
    #: Nothing came back in time; it does not say why.
    NO_RESPONSE = "no_response"
    #: The whole check took too long, questions included.
    TIMED_OUT = "timed_out"
    FAILED = "failed"


@dataclass(frozen=True)
class LoginResult:
    outcome: LoginOutcome
    #: What let the user in ("none": the server asked for nothing).
    method: str = ""
    #: The methods the server accepts, in its order (``DENIED`` only).
    accepted: Tuple[str, ...] = ()
    #: OpenSSH's own last line, for a failure with no name here.
    detail: str = ""


#: Characters kept of OpenSSH's own words: a server can write part of them.
DETAIL_LIMIT = 200

_FAILURES = (
    ("host key verification failed", LoginOutcome.HOST_KEY),
    ("could not resolve hostname", LoginOutcome.NAME_NOT_FOUND),
    ("connection refused", LoginOutcome.REFUSED),
    ("no route to host", LoginOutcome.UNREACHABLE),
    ("network is unreachable", LoginOutcome.UNREACHABLE),
    ("host is down", LoginOutcome.UNREACHABLE),
    ("timed out", LoginOutcome.NO_RESPONSE),
)


def _short(line: str) -> str:
    return line if len(line) <= DETAIL_LIMIT else line[:DETAIL_LIMIT - 1] + "…"


def read_login(exit_code: Optional[int], stderr: str, *, timed_out: bool = False) -> LoginResult:
    """The outcome of one ``ssh`` run with ``LogLevel=VERBOSE``.

    A login counts even when the command after it failed: a router or a
    restricted account runs no ``true``.
    """
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    for line in lines:
        match = _AUTHENTICATED.match(line)
        if match:
            return LoginResult(LoginOutcome.LOGGED_IN, method=match[1])
    if exit_code == 0:
        return LoginResult(LoginOutcome.LOGGED_IN)
    last = lines[-1] if lines else ""
    denied = _DENIED.match(last)
    if denied:
        return LoginResult(
            LoginOutcome.DENIED,
            accepted=tuple(name for name in denied[1].split(",") if name),
        )
    # A jump host's refusal is followed by the destination's lost connection.
    if any(_DENIED.match(line) for line in lines):
        return LoginResult(LoginOutcome.JUMP_HOST, detail=_short(last))
    if timed_out:
        return LoginResult(LoginOutcome.TIMED_OUT)
    for line in reversed(lines):
        for text, outcome in _FAILURES:
            if text in line.lower():
                return LoginResult(outcome, detail=_short(line))
    return LoginResult(LoginOutcome.FAILED, detail=_short(last))
