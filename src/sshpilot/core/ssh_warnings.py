"""Pick out of OpenSSH's own log the warnings a user should see (GTK-free).

ssh goes on after each of these. Its messages go to the app's log, not to the
terminal, so without this nobody sees them. Chosen are those where something
the user set up does not work, or that touch on security; not the ones that
come with every first or every old server ("Permanently added ...",
post-quantum key exchange). The words are ssh's, and stay as they are.
"""

from __future__ import annotations

import re
from typing import List, Tuple

MAX_LINE_CHARS = 300
MAX_MESSAGES = 10
MAX_LINES = 60

#: One line that says it all.
_MESSAGE_RE = re.compile(
    r"^(?:"
    r"no such identity: .+"
    # Damaged, or not readable. "bad permissions" ends the framed message below.
    r"|Load key \".+\": (?!bad permissions$).+"
    # The agent or the server would not use a key.
    r"|sign_and_send_pubkey: signing failed for .+ from agent: .+"
    r"|sign_and_send_pubkey: no mutual signature supported"
    r"|(?:identity_sign: )?private key .+ contents do not match public"
    r"|Cannot forward agent socket path \".+\": .+"
    r"|DISPLAY \".*\" invalid; disabling X11 forwarding"
    r"|Could not request tunnel forwarding\."
    r"|Failed to add the host to the list of known hosts \(.+\)\."
    r"|X11 forwarding request failed on channel \d+"
    r"|Warning: untrusted X11 forwarding setup failed: .+"
    r"|Warning: ssh server tried (?:X11|agent) forwarding\."
    r"|ControlSocket .+ already exists, disabling multiplexing"
    r")$"
)
#: Lines of a message in a frame of "@", up to ssh's next debug line.
_FRAME_RE = re.compile(r"^@{20,}$")
_FRAME_TITLE_RE = re.compile(
    r"^@\s+(WARNING: (?:UNPROTECTED PRIVATE KEY FILE"
    r"|REMOTE HOST IDENTIFICATION HAS CHANGED|POSSIBLE DNS SPOOFING DETECTED)!)\s+@$"
)
#: Says more than the title above it.
_KEY_PERMISSIONS_RE = re.compile(r"^Permissions \d+ for '.+' are too open\.$")
#: Only in Details: they belong to a message already shown.
_MORE_RE = re.compile(
    r"^(?:Warning: this is probably a break-in attempt by a malicious server\."
    r"|.+ is disabled to avoid man-in-the-middle attacks\.)$"
)
_DEBUG_RE = re.compile(r"^debug\d: ")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class SshWarningReader:
    """Collects the warnings of one ssh; feed it the log as it is read."""

    def __init__(self) -> None:
        self._rest = b""
        self._messages: List[str] = []
        self._lines: List[str] = []
        self._frame: List[str] = []
        self._in_frame = self._frame_shown = False

    def feed(self, data: bytes) -> bool:
        """Whether *data* held a warning not known before."""

        *lines, self._rest = (self._rest + data).split(b"\n")
        self._rest = self._rest[-4 * MAX_LINE_CHARS:]
        found = False
        for raw in lines:
            line = _CONTROL_RE.sub("", raw.decode("utf-8", "replace")).strip()[:MAX_LINE_CHARS]
            if line:
                found = self._line(line) or found
        return found

    def _line(self, line: str) -> bool:
        if _DEBUG_RE.match(line):
            self._in_frame = False
            return False
        if _FRAME_RE.match(line) and not self._in_frame:
            self._in_frame, self._frame_shown, self._frame = True, False, []
        if self._in_frame:
            return self._framed(line)
        if _MESSAGE_RE.match(line):
            self._keep(line)
            return self._show(line)
        if (_MORE_RE.match(line) and self._messages) or line == "Tunnel device open failed.":
            self._keep(line)
        return False

    def _framed(self, line: str) -> bool:
        if self._frame_shown:
            self._keep(line, again=True)
        else:
            self._frame.append(line)
        title = _FRAME_TITLE_RE.match(line)
        if title is not None:
            self._frame_shown = True
            for held in self._frame:
                self._keep(held, again=True)
            self._frame = []
            # ssh says next which key file it is about.
            return "KEY FILE" not in title[1] and self._show(title[1])
        return self._frame_shown and bool(_KEY_PERMISSIONS_RE.match(line)) and self._show(line)

    def _show(self, message: str) -> bool:
        if message in self._messages or len(self._messages) >= MAX_MESSAGES:
            return False
        self._messages.append(message)
        return True

    def _keep(self, line: str, *, again: bool = False) -> None:
        if len(self._lines) < MAX_LINES and (again or line not in self._lines):
            self._lines.append(line)

    @property
    def messages(self) -> Tuple[str, ...]:
        """The line to show of each warning."""
        return tuple(self._messages)

    @property
    def output(self) -> str:
        """All ssh wrote about them."""
        return "\n".join(self._lines)
