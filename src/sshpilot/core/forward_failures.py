"""Read from OpenSSH's own log which port forwards it could not open (GTK-free).

ssh warns and carries on, unless ``ExitOnForwardFailure`` is set::

    bind [127.0.0.1]:8080: Address already in use
    channel_setup_fwd_listener_tcpip: cannot listen to port: 8080
    Could not request local forwarding.
    Warning: remote port forwarding failed for listen port 9090

For ``localhost`` it opens an IPv4 and an IPv6 socket and is content with one:
then only the ``bind`` line is there, and the forward works in part.
"""

from __future__ import annotations

import re
from typing import Dict, List, Tuple

from sshpilot.api.models.operations import TerminalForwardFailure

MAX_FAILURES = 50
MAX_LINE_CHARS = 300

_BIND_RE = re.compile(r"^bind \[[^\]\s]*\]:(\d{1,5}): (.+)$")
_CANNOT_LISTEN_RE = re.compile(r"^channel_setup_fwd_listener\w*: cannot listen to port: (\d{1,5})$")
_REMOTE_RE = re.compile(
    r"^(?:Warning|Error): remote port forwarding failed for listen port (\d{1,5})$"
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class ForwardFailureReader:
    """Collects the failures of one ssh; feed it the log as it is read."""

    def __init__(self) -> None:
        self._rest = b""
        self._failures: Dict[Tuple[bool, int], TerminalForwardFailure] = {}
        self._lines: List[str] = []

    def feed(self, data: bytes) -> bool:
        """Whether *data* told of a failure not known before."""

        *lines, self._rest = (self._rest + data).split(b"\n")
        self._rest = self._rest[-4 * MAX_LINE_CHARS:]
        found = False
        for raw in lines:
            line = _CONTROL_RE.sub("", raw.decode("utf-8", "replace")).strip()[:MAX_LINE_CHARS]
            found = self._line(line) or found
        return found

    def _line(self, line: str) -> bool:
        if line == "Could not request local forwarding." and self._failures:
            self._keep(line)
            return False
        for pattern in (_BIND_RE, _CANNOT_LISTEN_RE, _REMOTE_RE):
            match = pattern.match(line)
            if match is None:
                continue
            port, remote = int(match[1]), pattern is _REMOTE_RE
            if not 0 < port <= 65535:
                return False
            known = self._failures.get((remote, port))
            if known is None and len(self._failures) >= MAX_FAILURES:
                return False
            failure = TerminalForwardFailure(
                port=port, remote=remote,
                reason=match[2] if pattern is _BIND_RE else known.reason if known else "",
                partial=pattern is _BIND_RE and (known is None or known.partial),
            )
            self._keep(line)
            self._failures[remote, port] = failure
            return failure != known
        return False

    def _keep(self, line: str) -> None:
        if line not in self._lines:
            self._lines.append(line)

    @property
    def failures(self) -> Tuple[TerminalForwardFailure, ...]:
        return tuple(self._failures.values())

    @property
    def output(self) -> str:
        """ssh's own lines about them, each once."""
        return "\n".join(self._lines)
