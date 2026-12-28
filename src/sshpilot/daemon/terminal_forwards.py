"""Whether the port forwards that terminals opened are still on.

OpenSSH has no command that lists its forwards. What a terminal asks for is
what ``ssh -G`` resolves for its command line just before it starts; whether a
local forward is on is a question for the system: does the ``ssh`` that
carries it (the terminal's own, or the master of its shared connection) listen
on the port? For a remote forward it is the server's answer, in OpenSSH's log.
That is unknown where the app has no such log, as for a shared login it opened
for itself.

This only looks. Nothing connects through a forward, and nothing is closed.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from sshpilot.api.models.operations import (
    ForwardType,
    SharedLogin,
    TerminalForward,
    TerminalForwardFailure,
    TerminalForwardState,
)
from sshpilot.platform.process import hidden_console_kwargs
from sshpilot.ssh_multiplex import socket_dir

from .control_masters import master_pid
from .forward_runtime import _answers_for
from .process_registry import KIND_SFTP, active_registry
from .shared_login import connected_processes

logger = logging.getLogger(__name__)

RESOLVE_TIMEOUT_SECONDS = 10.0
_SOCKET_RULE_RE = re.compile(r"^(local|remote)forward (/\S+) ", re.MULTILINE)
_LISTEN = re.compile(r"^(?:\[(?P<host>.*)\]:)?(?P<port>\d+)$")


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


def _own_sockets(pid: int) -> Optional[Set[str]]:
    """The process's sockets as /proc names them; None when not allowed."""

    found = set()
    try:
        for name in os.listdir(f"/proc/{pid}/fd"):
            try:
                found.add(os.readlink(f"/proc/{pid}/fd/{name}"))
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        return set()                        # the process has ended
    except OSError:
        return None
    return found


def _tcp_sockets(port: int) -> Optional[List[Tuple[str, bool, str]]]:
    """(address, whether it listens, name) of the sockets on local *port*."""

    found = []
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = Path(table).read_text(encoding="ascii", errors="replace").splitlines()[1:]
        except FileNotFoundError:
            continue                        # no IPv6 here
        except OSError:
            return None
        for row in rows:
            fields = row.split()
            if len(fields) < 10:
                continue
            address, _colon, local = fields[1].rpartition(":")
            if int(local, 16) == port:
                found.append((address, fields[3] == "0A", f"socket:[{fields[9]}]"))
    return found


def _psutil_sockets(pid: int, port: int) -> Optional[List[bool]]:
    """Whether each socket of the process on local *port* listens."""

    try:
        import psutil
    except ImportError:
        return None
    try:
        process = psutil.Process(pid)
        # Its name before psutil 6.
        ask = getattr(process, "net_connections", None) or process.connections
        return [item.status == psutil.CONN_LISTEN for item in ask(kind="tcp")
                if item.laddr and item.laddr.port == port]
    except psutil.NoSuchProcess:
        return []
    except (psutil.Error, OSError):
        return None


def listens_on(pid: int, port: int, host: str = "") -> Optional[bool]:
    """Whether process *pid* listens on TCP *port*; None when it cannot be told.

    Nor can it when another program has the port on part of *host*: for
    ``localhost`` ssh opens an IPv4 and an IPv6 socket, and is content with one.
    """

    if not sys.platform.startswith("linux"):
        found = _psutil_sockets(pid, port)
        return None if found is None else any(found)
    own, sockets = _own_sockets(pid), _tcp_sockets(port)
    if own is None or sockets is None:
        return None
    ours = any(listens and name in own for _address, listens, name in sockets)
    others = any(listens and name not in own and _answers_for(address, host or "localhost")
                 for address, listens, name in sockets)
    return None if ours and others else ours


def connections_on(pid: int, port: int, host: str = "") -> Optional[int]:
    """How many connections process *pid* has taken on TCP *port* and still
    holds; None when it cannot be told."""

    if not sys.platform.startswith("linux"):
        found = _psutil_sockets(pid, port)
        return None if found is None else found.count(False)
    own, sockets = _own_sockets(pid), _tcp_sockets(port)
    if own is None or sockets is None:
        return None
    anywhere = host in ("", "*", "0.0.0.0", "::")
    return sum(not listens and name in own and (anywhere or _answers_for(address, host))
               for address, listens, name in sockets)


@dataclass
class _Terminal:
    connection_id: str
    argv: Tuple[str, ...]
    environment: Dict[str, str]
    forwards: Tuple[OpenedForward, ...] = ()
    #: Forwards that listen on a socket file: (on the server, the file).
    sockets: Tuple[Tuple[bool, str], ...] = ()
    path: Optional[Path] = None        # of the shared connection, if any


def _lingers(resolved: str) -> Optional[int]:
    """``ControlPersist`` in ``ssh -G`` output, in seconds; None for good."""

    found = re.search(r"^controlpersist (\S+)$", resolved, re.MULTILINE)
    value = found[1] if found else "no"
    if value in ("yes", "true"):
        return None
    return int(value) if value.isdigit() else 0


class TerminalForwards:
    """See the module's text. Thread-safe; nothing here fails a launch."""

    def __init__(
        self,
        *,
        session_pid: Callable[[str], Optional[int]],
        remote_forward: Callable[[str, int], Optional[bool]],
        forward_failed: Callable[[str, TerminalForwardFailure], bool] = lambda *_args: False,
        run: Callable[..., Any] = subprocess.run,
    ) -> None:
        self._session_pid = session_pid
        self._remote_forward = remote_forward
        self._forward_failed = forward_failed
        self._run = run
        self._lock = threading.Lock()
        self._terminals: Dict[str, _Terminal] = {}
        #: Where the last terminal of a connection shared, and how long that
        #: connection stays open unused. Kept when the terminal has closed.
        self._shared: Dict[str, Tuple[Path, Optional[int]]] = {}

    # -- a terminal's life ---------------------------------------------------

    def opening(
        self, session_id: str, connection_id: str,
        argv: Sequence[str], environment: Mapping[str, str],
    ) -> None:
        """Note what a terminal about to start will ask for (its worker thread)."""

        argv = [str(item) for item in argv]
        if "-E" in argv:                        # ``ssh -G`` would write to the log too
            at = argv.index("-E")
            del argv[at:at + 2]
        argv = tuple(argv)
        if not argv or os.path.basename(argv[0]) not in ("ssh", "ssh.exe"):
            return
        terminal = _Terminal(str(connection_id), argv, dict(environment))
        resolved = self._resolve(argv, terminal.environment)
        if resolved is None:
            return
        terminal.forwards = parse_forwards(resolved)
        terminal.sockets = tuple(
            (found[1] == "remote", found[2]) for found in _SOCKET_RULE_RE.finditer(resolved))
        terminal.path = self._socket(resolved)
        with self._lock:
            self._terminals[session_id] = terminal
            if terminal.path is None:
                self._shared.pop(terminal.connection_id, None)
            else:
                self._shared[terminal.connection_id] = (terminal.path, _lingers(resolved))

    def closed(self, session_id: str) -> None:
        with self._lock:
            self._terminals.pop(session_id, None)

    # -- the question --------------------------------------------------------

    def check(self, connection_id: str, session_ids: Sequence[str]) -> List[TerminalForward]:
        """The forwards those terminals asked for, each with its state and
        whether *connection_id* is still configured to open it."""

        with self._lock:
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
                    connections=self._connections(session_id, terminal, item, state),
                )
        return list(answers.values())

    def shared_login(self, connection_id: str) -> SharedLogin:
        """Who is on the shared connection *connection_id*'s terminals use."""

        with self._lock:
            shared = self._shared.get(str(connection_id))
            sessions = [key for key, item in self._terminals.items()
                        if shared is not None and item.path == shared[0]]
        carrier = master_pid(shared[0]) if shared is not None else None
        if carrier is None:
            return SharedLogin(open=False)
        path, lingers = shared
        background = path.parent == Path(socket_dir())
        terminals = {pid: key for key in sessions
                     if (pid := self._session_pid(key)) is not None}
        connected = connected_processes(path)
        if connected is None:
            return SharedLogin(
                open=True, terminals=tuple(terminals.values()),
                carrier=terminals.get(carrier), lingers_seconds=lingers,
                background=background, complete=False)
        pids, unseen = connected
        pids = (pids | ({carrier} & terminals.keys())) - {os.getpid()}
        if carrier not in terminals:
            pids.discard(carrier)
        registry = active_registry()
        ours = {item.pid: item.kind for item in registry.entries()} if registry else {}
        kinds = [ours.get(pid) for pid in pids if pid not in terminals]
        return SharedLogin(
            open=True,
            terminals=tuple(terminals[pid] for pid in sorted(pids & terminals.keys())),
            file_managers=kinds.count(KIND_SFTP),
            commands=sum(kind not in (None, KIND_SFTP) for kind in kinds),
            outside=kinds.count(None) + unseen,
            carrier=terminals.get(carrier),
            lingers_seconds=lingers,
            background=background,
        )

    def is_missing(self, session_id: str, failure: TerminalForwardFailure) -> bool:
        """Whether this terminal has to do without the forward ssh reported.

        Not when it never asked for it: a master logs what it could not open
        for the terminals that share its connection. And not when another
        terminal of the connection has it open, which is why ssh could not.
        """

        with self._lock:
            terminal = self._terminals.get(session_id)
            others = [
                (key, other) for key, other in self._terminals.items()
                if terminal is not None and key != session_id
                and other.connection_id == terminal.connection_id
            ]
        if terminal is None:
            return True                         # what it asked for is not known
        if failure.port:
            wanted = [item for item in terminal.forwards
                      if item.port == failure.port
                      and (item.type is ForwardType.REMOTE) == failure.remote]
            return bool(wanted) and not any(
                item in other.forwards
                and self._state(key, other, item) is not TerminalForwardState.OFF
                for item in wanted for key, other in others)
        rule = (failure.remote, failure.listen)
        if rule in terminal.sockets:
            return not any(
                rule in other.sockets and not self._forward_failed(key, failure)
                for key, other in others)
        # An address, of which ssh prints the first 64 characters.
        return not failure.remote and any(
            item.type is not ForwardType.REMOTE and item.host[:64] == failure.listen
            for item in terminal.forwards)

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
            listening = listens_on(pid, item.port, item.host)
            if listening is None:
                return TerminalForwardState.UNKNOWN
            if listening:
                # Beside a master, the terminal's own ssh holds either a copy
                # of a cancelled forward or, not sharing after all, its own.
                return (TerminalForwardState.ON if pid == (carrier or own)
                        else TerminalForwardState.UNKNOWN)
        return TerminalForwardState.OFF

    def _connections(self, session_id, terminal, item, state) -> Optional[int]:
        if item.type is ForwardType.REMOTE or state is TerminalForwardState.UNKNOWN:
            return None
        pid = master_pid(terminal.path) if terminal.path is not None else None
        pid = pid or self._session_pid(session_id)
        return 0 if pid is None else connections_on(pid, item.port, item.host)

    def _remote_state(self, session_id, terminal, item) -> TerminalForwardState:
        """From the server's answer, in the log of whichever ssh carries it."""

        with self._lock:
            keys = [session_id] + [
                key for key, other in self._terminals.items()
                if terminal.path is not None and other.path == terminal.path
                and key != session_id
            ]
        for key in keys:
            accepted = self._remote_forward(key, item.port)
            if accepted is not None:
                return TerminalForwardState.ON if accepted else TerminalForwardState.OFF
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
    def _socket(resolved: str) -> Optional[Path]:
        for line in resolved.splitlines():
            keyword, _space, value = line.partition(" ")
            if keyword == "controlpath" and value not in ("", "none"):
                return Path(value)
        return None


_RANK = {
    TerminalForwardState.OFF: 0,
    TerminalForwardState.UNKNOWN: 1,
    TerminalForwardState.ON: 2,
}
