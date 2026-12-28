"""The port forwards terminals opened: whether each is still on, and closing
the ones a shared connection would keep.

OpenSSH has no command that lists its forwards. What a terminal asks for is
what ``ssh -G`` resolves for its command line just before it starts; whether a
local forward is on is a question for the system: does the ``ssh`` that
carries it (the terminal's own, or the master of its shared connection) listen
on the port?

A master keeps a forward until it ends, long after the terminals that asked
for it. With sharing on in Settings, a rule switched off therefore stayed on
over a reconnect. So when no terminal is left on such a connection, its
forwards are cancelled; the connection itself stays for the next one. Only the
app's own socket directory is touched: a master at a path of the user's own
configuration may be carrying an ``ssh`` started outside the app.

They are not cancelled earlier, while a terminal is open. The ``ssh`` that
became the master hands its listening sockets on and keeps copies, so the port
would stay taken, and answer nobody, until that terminal closes.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from sshpilot.api.models.operations import (
    ForwardType,
    TerminalForward,
    TerminalForwardState,
)
from sshpilot.platform.process import hidden_console_kwargs

from .control_masters import cancel_forward, control_master_directory, master_pid

logger = logging.getLogger(__name__)

RESOLVE_TIMEOUT_SECONDS = 10.0
#: How long a new terminal waits for ones being closed on its connection: until
#: the last is gone, a forward they had cannot be opened again.
CLOSING_WAIT_SECONDS = 5.0

_FLAGS = {ForwardType.LOCAL: "-L", ForwardType.REMOTE: "-R", ForwardType.DYNAMIC: "-D"}
_LISTEN = re.compile(r"^(?:\[(?P<host>.*)\]:)?(?P<port>\d+)$")
_REMOTE_RESULT = re.compile(
    r"remote[ _]forward(?::)? (success|failure) for: listen (?:\S*:)?(\d+)", re.IGNORECASE
)


@dataclass(frozen=True)
class OpenedForward:
    """One forward as ``ssh -G`` prints it."""

    type: ForwardType
    listen: str
    target: str = ""

    @property
    def host(self) -> str:
        return _LISTEN.match(self.listen).group("host") or ""

    @property
    def port(self) -> int:
        return int(_LISTEN.match(self.listen).group("port"))

    def option(self) -> Tuple[str, str]:
        """The command-line option that names this forward to ``ssh -O``."""
        spec = f"{self.listen}:{self.target}" if self.target else self.listen
        return _FLAGS[self.type], spec


def parse_forwards(resolved: str) -> Tuple[OpenedForward, ...]:
    """The TCP forwards in ``ssh -G`` output; those on socket files are left out."""

    found: List[OpenedForward] = []
    # ``ssh -G`` prints a LocalForward to a socket file as a DynamicForward too.
    not_dynamic: Set[str] = set()
    for line in resolved.splitlines():
        keyword, _space, value = line.strip().partition(" ")
        listen, _space, target = value.strip().partition(" ")
        if keyword == "clearallforwardings" and listen == "yes":
            return ()
        if keyword == "localforward":
            if target.startswith("/"):
                not_dynamic.add(listen)
            kind = ForwardType.LOCAL
        elif keyword == "remoteforward":
            kind = ForwardType.REMOTE
            if target == "[socks]:0":
                target = ""
        elif keyword == "dynamicforward":
            kind = ForwardType.DYNAMIC
        else:
            continue
        if _LISTEN.match(listen):
            found.append(OpenedForward(kind, listen, target))
    return tuple(
        item for item in found
        if not (item.type is ForwardType.DYNAMIC and item.listen in not_dynamic)
    )


def listens_on(pid: int, port: int) -> Optional[bool]:
    """Whether process *pid* listens on TCP *port*; None when it cannot be told."""

    if sys.platform.startswith("linux"):
        try:
            sockets = set()
            for name in os.listdir(f"/proc/{pid}/fd"):
                try:
                    sockets.add(os.readlink(f"/proc/{pid}/fd/{name}"))
                except FileNotFoundError:
                    continue
        except FileNotFoundError:
            return False
        except OSError:
            return None
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                rows = Path(table).read_text(encoding="ascii", errors="replace").splitlines()[1:]
            except FileNotFoundError:
                continue             # no IPv6 here
            except OSError:
                return None
            for row in rows:
                fields = row.split()
                if (
                    len(fields) > 9 and fields[3] == "0A"
                    and int(fields[1].rpartition(":")[2], 16) == port
                    and f"socket:[{fields[9]}]" in sockets
                ):
                    return True
        return False
    try:
        import psutil
    except ImportError:
        return None
    try:
        process = psutil.Process(pid)
        connections = getattr(process, "net_connections", process.connections)(kind="tcp")
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        return None
    return any(
        item.status == psutil.CONN_LISTEN and item.laddr and item.laddr.port == port
        for item in connections
    )


@dataclass
class _Terminal:
    connection_id: str
    argv: Tuple[str, ...]
    environment: Dict[str, str]
    forwards: Tuple[OpenedForward, ...] = ()
    path: Optional[Path] = None
    closing: bool = False


@dataclass
class _Connection:
    """One shared connection of the app's own; ``lock`` orders its closings."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    asked: List[OpenedForward] = field(default_factory=list)


class TerminalForwards:
    """See the module's text. Thread-safe; nothing here fails a launch."""

    def __init__(
        self,
        *,
        session_pid: Callable[[str], Optional[int]],
        session_log: Callable[[str], Optional[Path]],
        run: Callable[..., Any] = subprocess.run,
    ) -> None:
        self._session_pid = session_pid
        self._session_log = session_log
        self._run = run
        self._changed = threading.Condition()
        self._terminals: Dict[str, _Terminal] = {}
        self._connections: Dict[Path, _Connection] = {}

    # -- a terminal's life ---------------------------------------------------

    def opening(
        self, session_id: str, connection_id: str,
        argv: Sequence[str], environment: Mapping[str, str],
    ) -> None:
        """Note what a terminal about to start will ask for (its worker thread)."""

        argv = tuple(str(item) for item in argv)
        if not argv or os.path.basename(argv[0]) not in ("ssh", "ssh.exe"):
            return
        terminal = _Terminal(str(connection_id), argv, dict(environment))
        resolved = self._resolve(argv, terminal.environment)
        if resolved is None:
            return
        terminal.forwards = parse_forwards(resolved)
        terminal.path = self._own_socket(resolved)
        path = terminal.path
        if path is None:
            with self._changed:
                self._terminals[session_id] = terminal
            return
        with self._changed:
            connection = self._connections.setdefault(path, _Connection())
            deadline = time.monotonic() + CLOSING_WAIT_SECONDS
            while self._only_closing(path):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._changed.wait(left)
        with connection.lock:
            self._close_unused(path, connection)
            with self._changed:
                self._terminals[session_id] = terminal
                connection.asked.extend(
                    item for item in terminal.forwards if item not in connection.asked)

    def closing(self, session_id: str) -> None:
        with self._changed:
            terminal = self._terminals.get(session_id)
            if terminal is not None:
                terminal.closing = True

    def closed(self, session_id: str) -> None:
        """The terminal's ``ssh`` has ended. Does not block."""

        with self._changed:
            terminal = self._terminals.pop(session_id, None)
            self._changed.notify_all()
            path = terminal.path if terminal is not None else None
            connection = self._connections.get(path) if path is not None else None
        if connection is not None:
            threading.Thread(
                target=self._last_closed, args=(path, connection),
                name="sshpilot-forwards-close", daemon=True,
            ).start()

    def _last_closed(self, path: Path, connection: _Connection) -> None:
        with connection.lock:
            self._close_unused(path, connection)

    def _only_closing(self, path: Path) -> bool:
        users = [item for item in self._terminals.values() if item.path == path]
        return bool(users) and all(item.closing for item in users)

    def _close_unused(self, path: Path, connection: _Connection) -> None:
        """Cancel the forwards left on *path* when no terminal uses it."""

        with self._changed:
            if any(item.path == path for item in self._terminals.values()):
                return
            left, connection.asked = connection.asked, []
        if not left:
            return
        carrier = master_pid(path)
        if carrier is None:
            return                              # they ended with it
        for item in left:
            cancel_forward(path, item.option())
            # Its exit status says nothing: OpenSSH before 10.3 reports
            # success for a cancel that was refused.
            if item.type is not ForwardType.REMOTE and listens_on(carrier, item.port):
                logger.warning("A forward on port %d outlived its terminals", item.port)

    # -- the question --------------------------------------------------------

    def check(self, connection_id: str, session_ids: Sequence[str]) -> List[TerminalForward]:
        """The forwards those terminals asked for, each with its state and
        whether *connection_id* is still configured to open it."""

        with self._changed:
            terminals = [
                (key, self._terminals[key]) for key in session_ids if key in self._terminals
            ]
        answers: Dict[OpenedForward, TerminalForward] = {}
        for session_id, terminal in terminals:
            configured = self._configured(terminal, connection_id)
            for item in terminal.forwards:
                state = self._state(session_id, terminal, item)
                known = answers.get(item)
                if known is not None and _RANK[known.state] >= _RANK[state]:
                    continue
                answers[item] = TerminalForward(
                    type=item.type, bind_host=item.host, bind_port=item.port, state=state,
                    configured=configured is None or item in configured,
                )
        return list(answers.values())

    def _configured(self, terminal: _Terminal, connection_id: str):
        argv = terminal.argv
        if terminal.connection_id in argv:      # the connection may have been renamed
            at = len(argv) - 1 - argv[::-1].index(terminal.connection_id)
            argv = (*argv[:at], str(connection_id))
        resolved = self._resolve(argv, terminal.environment)
        return None if resolved is None else set(parse_forwards(resolved))

    def _state(self, session_id, terminal, item) -> TerminalForwardState:
        own = self._session_pid(session_id)
        carrier = master_pid(terminal.path) if terminal.path is not None else None
        if item.type is ForwardType.REMOTE:
            if own is None:
                return TerminalForwardState.OFF
            return self._remote_state(session_id, terminal, item)
        for pid in (carrier, own):
            if pid is None:
                continue
            listening = listens_on(pid, item.port)
            if listening is None:
                return TerminalForwardState.UNKNOWN
            if listening:
                # Beside a master, the terminal's own ssh holds either a copy
                # of a cancelled forward or, not sharing after all, its own.
                return (TerminalForwardState.ON if pid == (carrier or own)
                        else TerminalForwardState.UNKNOWN)
        return TerminalForwardState.OFF

    def _remote_state(self, session_id, terminal, item) -> TerminalForwardState:
        """From the server's answer, in the log of whichever ssh carries it."""

        with self._changed:
            keys = [session_id] + [
                key for key, other in self._terminals.items()
                if terminal.path is not None and other.path == terminal.path
                and key != session_id
            ]
        for key in keys:
            log = self._session_log(key)
            try:
                text = log.read_text(errors="replace") if log is not None else ""
            except OSError:
                continue
            results = [m[1].lower() for m in _REMOTE_RESULT.finditer(text)
                       if int(m[2]) == item.port]
            if results:
                return (TerminalForwardState.ON if results[-1] == "success"
                        else TerminalForwardState.OFF)
        return TerminalForwardState.UNKNOWN

    # -- ssh -G --------------------------------------------------------------

    def _resolve(self, argv, environment) -> Optional[str]:
        try:
            result = self._run(
                [argv[0], "-G", *argv[1:]], env=environment or None,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                errors="replace", timeout=RESOLVE_TIMEOUT_SECONDS, check=False,
                **hidden_console_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            logger.debug("Could not resolve a terminal's forwards", exc_info=True)
            return None
        return result.stdout if result.returncode == 0 else None

    @staticmethod
    def _own_socket(resolved: str) -> Optional[Path]:
        for line in resolved.splitlines():
            keyword, _space, value = line.partition(" ")
            if keyword == "controlpath" and value not in ("", "none"):
                path = Path(value)
                return path if path.parent == control_master_directory() else None
        return None


_RANK = {
    TerminalForwardState.OFF: 0,
    TerminalForwardState.UNKNOWN: 1,
    TerminalForwardState.ON: 2,
}
