"""GTK-free parsing of local OpenSSH diagnostics for daemon session readiness.

The daemon instruments owned SSH terminal launches with a private
``-o LogLevel=DEBUG1 -E`` pair so OpenSSH's own verbose stream becomes authoritative local evidence of a
successful login.  This module turns that stream into typed results without
ever exposing the diagnostics to the user terminal:

* ``AUTHENTICATED`` — a direct connection completed::
    ``Authenticated to <target> (...) using "<method>".``
* ``MUX_SESSION_OPENED`` — a ControlMaster client session was handed off::
    ``... master session id: <integer>``
* ``FAILED`` — OpenSSH gave up (``Permission denied``, ``Connection refused``,
  ``Host key verification failed``, ExitOnForwardFailure bind errors, ...).
* ``PENDING`` — no decisive marker yet (prompts, KEX, retries).

The parser is stateful and feeds incrementally.  Authentication success is
reported once; after that the parser keeps reading so post-auth fatals that
OpenSSH writes only to ``-E`` (notably ExitOnForwardFailure) can still become
``FAILED``.  A ``FAILED`` verdict is terminal.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from .connection_evidence import (
    SSH_FAILURE_MARKERS,
    forward_could_not_be_opened,
    said_in_passing,
    shared_forward_refused,
)
from .connection_sharing import ConnectionSharingTracker

# ``debug1: Authenticated to example.com ([127.0.0.1]:22) using "publickey".``
# OpenSSH before 8.9 does not name the method: ``Authenticated to example.com
# ([127.0.0.1]:22).``
_AUTHENTICATED_RE = re.compile(
    r"authenticated to \S+ \([^)]*\)(?: using \"[^\"]+\"\.?|\.\s*$)",
    re.IGNORECASE,
)
# ``debug1: mux_client_request_session: master session id: 0``
_MUX_SESSION_RE = re.compile(r"master session id:\s*(\d+)", re.IGNORECASE)
# ``debug1: channel 1: new session [client-session] (inactive timeout: 0)`` and
# ``debug1: Entering interactive session.``: past the forwards, and going on.
_SESSION_STARTS_RE = re.compile(
    r"new session \[client-session\]|entering interactive session", re.IGNORECASE
)
# Why a connection that worked is gone: the server stopped answering
# (ServerAliveInterval), or closed it with a reason of its own:
# ``Received disconnect from 192.0.2.1 port 22:2: Too many authentication failures``
_ENDED_RE = re.compile(
    r"^(?:Timeout, server .+ not responding\.$|Received disconnect from \S+ port \d+:\d+: )"
)
# OpenSSH debug chatter is prefixed ``debug1:``/``debug2:``/``debug3:``.
_DEBUG_LINE_RE = re.compile(r"debug\d*:", re.IGNORECASE)
# A terminal ``Permission denied`` line carries the ``user@host:`` prefix:
# ``alice@example.com: Permission denied (publickey,password).``
_TERMINAL_PERMISSION_DENIED_RE = re.compile(
    r"\S+@\S+:\s*permission denied"
)


def is_login_failure(exit_code, stderr: str) -> bool:
    """Whether a finished ``ssh`` command failed because it could not log in.

    255 is OpenSSH's own exit status; a remote command that happens to return
    it prints none of these lines. OpenSSH never translates them.
    """
    if exit_code != 255:
        return False
    lowered = (stderr or "").lower()
    return (
        "host key verification failed" in lowered
        or "too many authentication failures" in lowered
        or any(_is_terminal_permission_denied(line) for line in lowered.splitlines())
    )


def _is_terminal_permission_denied(lowered: str) -> bool:
    """``_TERMINAL_PERMISSION_DENIED_RE.search`` in linear time.

    The server can put text on these lines (an SSH_MSG_DEBUG message with a
    newline), and on a run of "@" the regex backtracked quadratically while
    the readiness lock was held.
    """
    start = lowered.find("permission denied")
    while start != -1:
        head = lowered[:start].rstrip()
        if head.endswith(":"):
            token = head[:-1]
            space = max(token.rfind(" "), token.rfind("\t"))
            token = token[space + 1:]
            if "@" in token[1:-1]:
                return True
        start = lowered.find("permission denied", start + 1)
    return False


# The retriable form appears once per failed password attempt and is not
# terminal; OpenSSH keeps prompting until NumberOfPasswordPrompts is spent.
_RETRIABLE_PERMISSION_DENIED_RE = re.compile(
    r"permission denied,?\s+please try again\.?"
)
# ``debug1: Next authentication method: publickey``: OpenSSH is about to
# attempt a method the server accepts and the configuration allows.
_NEXT_METHOD_RE = re.compile(r"next authentication method:\s*(\S+)", re.IGNORECASE)
# The methods the server would still accept, from the final
# ``Permission denied (publickey,password).`` line.
_DENIED_METHODS_RE = re.compile(r"permission denied \(([^)]*)\)", re.IGNORECASE)

_AUTH_SUCCESS_STATES = frozenset(
    {
        "authenticated",
        "mux_session_opened",
    }
)


class SshDiagnosticState(str, Enum):
    """Decisive readiness verdicts for one daemon SSH terminal session.

    Internal daemon vocabulary; never exposed through the public API.
    """

    PENDING = "pending"
    AUTHENTICATED = "authenticated"
    MUX_SESSION_OPENED = "mux_session_opened"
    FAILED = "failed"


@dataclass(frozen=True)
class SshDiagnosticResult:
    """One decisive verdict plus the triggering diagnostic line.

    ``no_accepted_method_tried`` marks a ``Permission denied`` where OpenSSH
    attempted none of the methods the server accepts: the configuration
    (``PreferredAuthentications``, a method switched off) leaves all of them
    out, so no key was offered and nothing was asked.
    """

    state: SshDiagnosticState
    detail: str = ""
    no_accepted_method_tried: bool = False


def _terminal_failure_detail(line: str) -> Optional[str]:
    """Return the failure detail for a non-debug line, or ``None``.

    Only genuinely terminal failures are returned: connect/name errors and
    the final ``user@host: Permission denied (...).`` line.  Retriable
    password rejections stay pending so interactive auth can continue.
    """
    lowered = line.lower()
    if (
        _RETRIABLE_PERMISSION_DENIED_RE.search(lowered)
        or shared_forward_refused(line)
        or said_in_passing(line)
    ):
        return None
    if _is_terminal_permission_denied(lowered) or _ENDED_RE.match(line.strip()):
        return line.strip()
    for marker in SSH_FAILURE_MARKERS:
        if marker in lowered:
            return line.strip()
    return None


class SshDiagnosticParser:
    """Incremental parser for one session's private ``-E`` diagnostic stream.

    Feed raw bytes as they are appended; partial lines are retained across
    calls.  Authentication success is returned once; further input is still
    scanned for post-auth ``FAILED`` lines (ExitOnForwardFailure).  ``FAILED``
    latches permanently, except for a forward that could not be opened: when
    ssh starts the session after all, the authentication result is returned
    again, and the forward is not what a later end is about.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._latched: Optional[SshDiagnosticResult] = None
        self._pending_emit: Optional[SshDiagnosticResult] = None
        self._attempted: set = set()
        # The authentication to go back to when ssh goes on without a forward.
        self._without_forward: Optional[SshDiagnosticResult] = None
        #: What the launch did with the host's shared connection; read with
        #: ``sharing.take()`` after each :meth:`feed`. It sees every line the
        #: parser consumes, including the one that latches a failure.
        self.sharing = ConnectionSharingTracker()

    def feed(self, data: bytes) -> Optional[SshDiagnosticResult]:
        """Consume *data* and return a newly observed decisive result."""
        if self.ended:
            return None
        if data:
            self._buffer.extend(data)
        while b"\n" in self._buffer:
            line = self._buffer.partition(b"\n")[0]
            del self._buffer[: len(line) + 1]
            if self.ended:
                break
            self._consume_line(line.decode("utf-8", errors="replace"))
            # One decisive event per feed() so AUTHENTICATED is not skipped
            # when ExitOnForwardFailure lines arrive in the same read chunk.
            if self._pending_emit is not None:
                break
        return self._take_pending()

    def close(self) -> Optional[SshDiagnosticResult]:
        """Flush a trailing unterminated line and return any new result."""
        if self.ended:
            return None
        if self._buffer:
            line = bytes(self._buffer)
            self._buffer.clear()
            self._consume_line(line.decode("utf-8", errors="replace"))
        return self._take_pending()

    @property
    def ended(self) -> bool:
        """Whether nothing further can change the result."""
        return (
            self._latched is not None
            and self._latched.state is SshDiagnosticState.FAILED
            and self._without_forward is None
        )

    @property
    def pending(self) -> bool:
        return self._latched is None

    def _take_pending(self) -> Optional[SshDiagnosticResult]:
        result = self._pending_emit
        self._pending_emit = None
        return result

    def _emit(self, result: SshDiagnosticResult) -> None:
        self._latched = result
        self._pending_emit = result

    def _consume_line(self, line: str) -> None:
        if not line:
            return
        self.sharing.feed_line(line)
        if self._without_forward is not None:
            if _SESSION_STARTS_RE.search(line):
                self._emit(self._without_forward)
                self._without_forward = None
            return
        if (
            self._latched is not None
            and self._latched.state.value in _AUTH_SUCCESS_STATES
        ):
            # Auth already proven. OpenSSH still writes ExitOnForwardFailure
            # lines to -E after Authenticated to; keep scanning for those.
            if _DEBUG_LINE_RE.match(line):
                return
            detail = _terminal_failure_detail(line)
            if detail is not None:
                if forward_could_not_be_opened(line):
                    self._without_forward = self._latched
                self._emit(SshDiagnosticResult(SshDiagnosticState.FAILED, detail))
            return
        if _AUTHENTICATED_RE.search(line):
            self._emit(
                SshDiagnosticResult(SshDiagnosticState.AUTHENTICATED, line.strip())
            )
            return
        if _MUX_SESSION_RE.search(line):
            self._emit(
                SshDiagnosticResult(
                    SshDiagnosticState.MUX_SESSION_OPENED, line.strip()
                )
            )
            return
        if _DEBUG_LINE_RE.match(line):
            attempt = _NEXT_METHOD_RE.search(line)
            if attempt:
                self._attempted.add(attempt.group(1).lower())
            return
        detail = _terminal_failure_detail(line)
        if detail is not None:
            self._emit(
                SshDiagnosticResult(
                    SshDiagnosticState.FAILED,
                    detail,
                    no_accepted_method_tried=self._none_accepted_tried(detail),
                )
            )

    def _none_accepted_tried(self, detail: str) -> bool:
        """The server named the methods it accepts and none was attempted."""
        denied = _DENIED_METHODS_RE.search(detail)
        if not denied:
            return False
        accepted = {m.strip().lower() for m in denied.group(1).split(",") if m.strip()}
        return bool(accepted) and not (accepted & self._attempted)
