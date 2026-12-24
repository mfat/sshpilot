"""What a shell reports about itself in its terminal output (GTK-free).

Shells with integration scripts announce their folder, and where each command
starts and ends, in escape sequences::

    ESC ] 7 ; file://HOST/PATH ST          current folder
    ESC ] 0|2 ; TITLE ST                   window title (often user@host: folder)
    ESC ] 133 ; A | C | D[;EXIT] ST        prompt, command started, finished
    ESC ] 666 ; vte.shell.precmd! ...      the same three, VTE's own spelling

ST is BEL or ``ESC \\``. The emulators do not agree on these: VTE (0.84) has no
event for OSC 133 and none for a folder reported twice, and the built-in view
reports no folder at all. Every byte of a daemon session goes through Python
before it is painted, so ``ShellReportScanner`` reads them there, for all
backends alike. It never alters the bytes. Local tabs whose shell the emulator
runs itself have only the emulator's events (``events_from_termprops``).

``ShellTracker`` keeps what the reports add up to for one session.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import List, Mapping, Optional, Tuple
from urllib.parse import unquote, urlparse

from .terminal_model_common import is_console_host_title

FOLDER = "folder"      # value: the URI
TITLE = "title"        # value: the title
PROMPT = "prompt"
STARTED = "started"
FINISHED = "finished"  # value: the exit status, or None when not reported

Event = Tuple[str, object]

_CODES = (b"0;", b"2;", b"7;", b"133;", b"666;")
_REPORT_RE = re.compile(
    rb"\x1b\](0|2|7|133|666);([^\x07\x18\x1a\x1b]*)(?:\x07|\x1b\\)"
)
# What ends or cancels a sequence: BEL, CAN, SUB, or ESC and its next byte.
_END_RE = re.compile(rb"[\x07\x18\x1a]|\x1b.", re.DOTALL)
# An unfinished sequence longer than this is not one of ours.
_MAX_REPORT = 16384

#: A shell title that names its host: ``user@host: /folder``.
_TITLE_HOST_RE = re.compile(r"^\s*(?:SSH:\s*)?[^\s@:/]+@([\w.-]+)\s*:")


class ShellReportScanner:
    """Find shell reports in an output stream, also when split across chunks."""

    def __init__(self) -> None:
        self._tail = b""

    def feed(self, data: bytes) -> List[Event]:
        """Scan one chunk; return the reports it completed, in order."""
        buf = self._tail + bytes(data)
        self._tail = b""
        events: List[Event] = []
        end = 0
        for match in _REPORT_RE.finditer(buf):
            end = match.end()
            event = _event(match.group(1), match.group(2).decode("utf-8", "replace"))
            if event is not None:
                events.append(event)
        self._tail = _unfinished(buf, end)
        return events


def _unfinished(buf: bytes, pos: int) -> bytes:
    """The start of a report at the end of *buf* that the next chunk completes."""
    start = buf.rfind(b"\x1b]", pos)
    if start < 0:
        return b"\x1b" if buf.endswith(b"\x1b") else b""
    if len(buf) - start > _MAX_REPORT:
        return b""
    if _END_RE.search(buf, start + 2):
        return b"\x1b" if buf.endswith(b"\x1b") else b""
    head = buf[start + 2:start + 6]
    if any(head.startswith(code) or code.startswith(head) for code in _CODES):
        return buf[start:]
    return b""


def _event(code: bytes, text: str) -> Optional[Event]:
    if code == b"7":
        return FOLDER, text
    if code in (b"0", b"2"):
        return TITLE, text
    if code == b"666":
        name, _sep, value = text.partition("=")
        if name == "vte.shell.precmd!":
            return PROMPT, None
        if name == "vte.shell.preexec!":
            return STARTED, None
        if name == "vte.shell.postexec":
            return FINISHED, _exit_code(value)
        return None
    kind, *options = text.split(";")
    if kind == "A":
        # A continuation (k=s, k=c) or right-hand (k=r) prompt is no new prompt.
        if any(option in ("k=s", "k=c", "k=r") for option in options):
            return None
        return PROMPT, None
    if kind == "C":
        return STARTED, None
    if kind == "D":
        return FINISHED, _exit_code(options[0] if options else "")
    return None


def _exit_code(text: str) -> Optional[int]:
    try:
        return int(text)
    except ValueError:
        return None


def events_from_termprops(event: Mapping, running: bool) -> List[Event]:
    """The command events in one emulator notification.

    VTE merges what one read contained and drops the order. A command that was
    already running must have finished first; otherwise it started first.
    """
    started: List[Event] = [(STARTED, None)] if "preexec" in event else []
    ended: List[Event] = []
    if "postexec" in event:
        ended.append((FINISHED, event["postexec"]))
    if "precmd" in event:
        ended.append((PROMPT, None))
    return ended + started if running else started + ended


@dataclass(frozen=True)
class FinishedCommand:
    exit_code: Optional[int]
    seconds: float

    @property
    def failed(self) -> bool:
        return bool(self.exit_code)


def _host_key(host: Optional[str]) -> str:
    """*host* for comparing: its short name, or '' when it says nothing."""
    name = (host or "").strip().lower()
    if not name or name == "localhost":
        return ""
    if ":" in name or name.replace(".", "").isdigit():
        return name  # an address
    return name.split(".", 1)[0]


class ShellTracker:
    """The folder and the running command of one terminal session."""

    #: The folder and the title of one prompt arrive together; a first report
    #: later than this comes from a shell started since.
    SAME_PROMPT_SECONDS = 2.0

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._folder: Optional[str] = None
        self._folder_reported = False
        # The login shell's host, as its folder reports and as its titles name
        # it. The two can differ: a prompt may show a nickname.
        self._login_hosts: dict = {}
        self._login_seen_at = 0.0
        self._elsewhere = False
        self._started_at: Optional[float] = None
        self.saw_prompt = False

    @property
    def folder(self) -> Optional[str]:
        """The login shell's folder. None while a shell on another machine
        (``ssh`` typed in the terminal, a container) is in front: its folder
        does not exist on the server this tab is connected to."""
        return None if self._elsewhere else self._folder

    @property
    def command_running(self) -> bool:
        return self._started_at is not None

    def note_folder_uri(self, uri: str) -> None:
        try:
            parsed = urlparse(uri)
            host = parsed.hostname
        except ValueError:
            return
        if parsed.scheme != "file" or not parsed.path:
            return
        self._note_host(FOLDER, host)
        if not self._elsewhere:
            self._folder = unquote(parsed.path)
            self._folder_reported = True

    def note_title(self, title: str, folder: Optional[str]) -> None:
        """A window title, and the folder it shows if any. Titles give the
        folder only while the shell does not report it properly."""
        if is_console_host_title(title):
            return
        match = _TITLE_HOST_RE.match(title)
        if match is not None:
            self._note_host(TITLE, match.group(1))
        if folder and not self._folder_reported and not self._elsewhere:
            self._folder = folder

    def _note_host(self, source: str, host: Optional[str]) -> None:
        key = _host_key(host)
        if not key:
            return
        login = self._login_hosts.get(source)
        if login is None:
            others = set(self._login_hosts.values())
            now = self._clock()
            if (others and key not in others
                    and now - self._login_seen_at > self.SAME_PROMPT_SECONDS):
                self._elsewhere = True
                return
            if not others:
                self._login_seen_at = now
            login = self._login_hosts[source] = key
        self._elsewhere = key != login

    def note_command_event(self, kind: str, value=None) -> Optional[FinishedCommand]:
        """Apply PROMPT, STARTED or FINISHED; return the command that ended."""
        if kind == STARTED:
            if self._started_at is None:
                self._started_at = self._clock()
            return None
        if kind == PROMPT:
            # Also after a command that never reported its end, such as an
            # ``ssh`` whose remote shell now shows its own prompt.
            self.saw_prompt = True
            self._started_at = None
            return None
        started, self._started_at = self._started_at, None
        if started is None:
            return None
        return FinishedCommand(value, self._clock() - started)

    def forget_command(self) -> None:
        """The session ended or output was lost: nothing is known to run."""
        self._started_at = None
