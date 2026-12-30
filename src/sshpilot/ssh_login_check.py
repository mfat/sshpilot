"""Reading what OpenSSH said about one login (``LoginCheck`` commands).

The launch asks for ``LogLevel=VERBOSE``, so OpenSSH names the method that let
the user in, and ends a refused login with the methods the server still
accepts. OpenSSH does not translate these lines.

Only the log of the ``ssh`` that reached the target (``-E``) says whether the
login worked. Standard error also carries the server's banner, which can say
anything, and the messages of a jump host's ``ssh``, whose own login succeeds
before the target refuses.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Tuple

_AUTHENTICATED = re.compile(r'^Authenticated to .+ using "([^"]+)"\.?$')
#: The server ends a login after its limit of tries; a key is one each.
_TOO_MANY_TRIES = re.compile(
    r"^Received disconnect from .+:2: Too many authentication failures")
#: The peer of a connection made through a jump host or a proxy command.
_NO_PEER = "UNKNOWN port 65535"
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
    #: The app's own code when no login was tried (``FAILED`` only).
    code: str = ""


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


def _login_method(lines) -> Optional[str]:
    for line in lines:
        # What follows can be the server's own text, line breaks included.
        if line.startswith("Received disconnect from "):
            return None
        match = _AUTHENTICATED.match(line)
        if match:
            return match[1]
    return None


def _named_failure(lines) -> Optional[LoginResult]:
    for line in reversed(lines):
        for text, outcome in _FAILURES:
            if text in line.lower():
                return LoginResult(outcome, detail=_short(line))
    return None


def read_login(
    exit_code: Optional[int], log: str, stderr: str = "", *, timed_out: bool = False
) -> LoginResult:
    """The outcome of one login: *log* is OpenSSH's own (``-E``), *stderr*
    everything else, used only to explain a failure.

    A login counts even when the command after it failed: a router or a
    restricted account runs no ``true``.
    """
    lines = [line.strip() for line in (log or "").splitlines() if line.strip()]
    method = _login_method(lines)
    if method is not None:
        return LoginResult(LoginOutcome.LOGGED_IN, method=method)
    if exit_code == 0:
        return LoginResult(LoginOutcome.LOGGED_IN)
    denied = _DENIED.match(lines[-1]) if lines else None
    if denied:
        return LoginResult(
            LoginOutcome.DENIED,
            accepted=tuple(name for name in denied[1].split(",") if name),
        )
    if any(_TOO_MANY_TRIES.match(line) for line in lines):
        return LoginResult(LoginOutcome.DENIED)
    if timed_out:
        return LoginResult(LoginOutcome.TIMED_OUT)
    others = [
        line.strip() for line in (stderr or "").splitlines()
        if line.strip() and not line.startswith("Killed by signal")
    ]
    if any(_NO_PEER in line for line in lines):
        # The jump host's (or proxy command's) ssh ended first, and said why
        # on stderr. That is not about the target, so it is quoted.
        if any(_DENIED.match(line) for line in others):
            return LoginResult(LoginOutcome.JUMP_HOST, detail=_short(others[-1]))
        return LoginResult(LoginOutcome.FAILED, detail=_short((others or lines)[-1]))
    # Without a log ssh ended before it opened it: a line it cannot read.
    last = (lines or others or [""])[-1]
    return _named_failure(lines) or LoginResult(LoginOutcome.FAILED, detail=_short(last))
