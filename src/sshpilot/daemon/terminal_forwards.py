"""Whether the port forwards that terminals opened are still on.

OpenSSH has no command that lists its forwards. What a terminal asks for is
what ``ssh -G`` resolves for its command line just before it starts; whether a
local forward is on is a question for the system: does the ``ssh`` that
carries it (the terminal's own, or the master of its shared connection) listen
on the port? For a remote forward it is the server's answer, in OpenSSH's log.
That is unknown where the app has no such log, as for a shared login it opened
for itself. It is the answer from when the forward was opened: OpenSSH logs
nothing when one is cancelled (``ssh -O cancel``), which the app never does.

A shared connection keeps the forwards of terminals that have closed, so what
those asked for is kept until it ends.

This only looks. Nothing connects through a forward, and nothing is closed.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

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
from .forward_runtime import _proc_net_address
from .process_registry import KIND_SFTP, active_registry, identify_process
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


_LOOPBACK = frozenset(map(ipaddress.ip_address, ("127.0.0.1", "::1")))
_ANY = frozenset(map(ipaddress.ip_address, ("0.0.0.0", "::")))


def _bound_addresses(host: str) -> Optional[FrozenSet[Any]]:
    """The addresses ssh may listen on for a rule's *host*, as its
    ``channel_fwd_bind_addr`` has it; None when the name is not found."""

    if host == "":
        return _LOOPBACK | _ANY             # as GatewayPorts has it
    if host == "*":
        return _ANY
    if host == "localhost":
        return _LOOPBACK
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        return frozenset(_address(item[4][0]) for item in found)
    except (OSError, ValueError):           # ValueError: not a name at all
        return None


def _address(text: str):
    address = ipaddress.ip_address(text.partition("%")[0])
    return getattr(address, "ipv4_mapped", None) or address


@dataclass(frozen=True)
class ProcessSockets:
    """The TCP sockets of one process at one moment."""

    listening: FrozenSet[Tuple[Any, int]] = frozenset()
    #: The local end of each open connection. ssh closes one when it is over,
    #: so one it still holds counts, also when an end has finished sending.
    connected: Tuple[Tuple[Any, int], ...] = ()
    #: Where other programs listen, and which when it is known. macOS does not
    #: tell.
    others: Tuple[Tuple[Any, int, Optional[int]], ...] = ()

    def listens(
        self, port: int, host: str = "", partners: FrozenSet[int] = frozenset(),
    ) -> Optional[bool]:
        """Whether the process listens on *port* for a rule with *host*; None
        when it cannot be told.

        Nor can it when another program has the port on part of *host*: for
        ``localhost`` ssh opens an IPv4 and an IPv6 socket, and is content
        with one. On Windows two programs can listen on the very same address,
        and one of them is served; *partners* are those it does not matter for.
        """

        ours = {address for address, taken in self.listening if taken == port}
        if not ours:
            return False
        wanted = _bound_addresses(host)
        if wanted is None:
            return None
        if not ours & wanted:
            return False
        part = wanted if host else _LOOPBACK
        shared = any(
            taken == port and pid not in partners
            and (address is None or address in part or address in _ANY or part & _ANY)
            for address, taken, pid in self.others)
        return None if shared else True

    def connections(self, port: int, host: str = "") -> Optional[int]:
        """How many connections it took on *port* for that rule and still
        holds; None when it cannot be told."""

        ours = {address for address, taken in self.listening if taken == port}
        ends = [address for address, taken in self.connected if taken == port]
        if not ends:
            return 0
        wanted = _bound_addresses(host)
        if wanted is None:
            return None

        def is_ours(end) -> bool:
            if end in ours:                 # the system prefers the exact address
                return end in wanted
            anywhere = {item for item in _ANY if item.version == end.version}
            return bool(wanted & anywhere) or (not ours & anywhere and end in wanted)

        return sum(map(is_ours, ends))


def sockets_of(pid: int) -> Optional[ProcessSockets]:
    """The process's TCP sockets now, none when it has ended; None when they
    cannot be told."""

    if not sys.platform.startswith("linux"):
        return _psutil_sockets(pid)
    own = set()
    try:
        for name in os.listdir(f"/proc/{pid}/fd"):
            try:
                own.add(os.readlink(f"/proc/{pid}/fd/{name}"))
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        return ProcessSockets()
    except OSError:
        return None
    listening, connected, others = set(), [], []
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
            text, _colon, port = fields[1].rpartition(":")
            listens = fields[3] == "0A"
            end = (_proc_net_address(text), int(port, 16))
            if f"socket:[{fields[9]}]" not in own:
                if listens:
                    others.append((*end, None))
                continue
            if listens:
                listening.add(end)
            else:
                connected.append(end)
    return ProcessSockets(frozenset(listening), tuple(connected), tuple(others))


def _psutil_sockets(pid: int) -> Optional[ProcessSockets]:
    try:
        import psutil
    except ImportError:
        return None
    try:
        process = psutil.Process(pid)
        # Its name before psutil 6.
        ask = getattr(process, "net_connections", None) or process.connections
        found = [(item.status == psutil.CONN_LISTEN, (_address(item.laddr.ip), item.laddr.port))
                 for item in ask(kind="tcp") if item.laddr]
        # Only an administrator may ask macOS about all processes.
        everybody = psutil.net_connections(kind="tcp") if sys.platform == "win32" else ()
        others = tuple(
            (_address(item.laddr.ip), item.laddr.port, item.pid) for item in everybody
            if item.laddr and item.status == psutil.CONN_LISTEN and item.pid != pid)
    except psutil.NoSuchProcess:
        return ProcessSockets()
    except (psutil.Error, OSError, ValueError):
        return None
    return ProcessSockets(frozenset(end for listens, end in found if listens),
                          tuple(end for listens, end in found if not listens), others)


def _now() -> float:
    """The time, on the clock of :func:`_started_at`."""

    if sys.platform.startswith("linux"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.time()


def _started_at(pid: int) -> Optional[float]:
    """When the process started; None when it cannot be told.

    Not as a date on Linux: the system counts from its start, whose date it
    gives in whole seconds only.
    """

    if not sys.platform.startswith("linux"):
        found = identify_process(pid)
        return found.create_time if found is not None else None
    try:
        # After the name, which is in brackets and may hold anything.
        fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
        return int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return None


class _Look:
    """What one check has found out so far: each thing is asked once."""

    def __init__(self) -> None:
        self._masters: Dict[Path, Optional[int]] = {}
        self._sockets: Dict[int, Optional[ProcessSockets]] = {}
        self.configured: Dict[Tuple[str, ...], Any] = {}
        #: The processes that carry a forward for the terminals asked about.
        self.carriers: Dict[OpenedForward, Set[int]] = {}

    def master(self, path: Optional[Path]) -> Optional[int]:
        if path is None:
            return None
        if path not in self._masters:
            self._masters[path] = master_pid(path)
        return self._masters[path]

    def master_since(self, path: Path) -> Optional[float]:
        """When the master there started, None without one."""

        pid = self.master(path)
        return _started_at(pid) if pid is not None else None

    def sockets(self, pid: int) -> Optional[ProcessSockets]:
        if pid not in self._sockets:
            self._sockets[pid] = sockets_of(pid)
        return self._sockets[pid]


@dataclass
class _Terminal:
    connection_id: str
    argv: Tuple[str, ...]
    environment: Dict[str, str]
    forwards: Tuple[OpenedForward, ...] = ()
    #: Forwards that listen on a socket file: (on the server, the file).
    sockets: Tuple[Tuple[bool, str], ...] = ()
    path: Optional[Path] = None        # of the shared connection, if any
    #: The server's answers from its log, once its ssh has ended.
    answers: Optional[Dict[Tuple[int, Optional[str]], bool]] = None
    logged_in_alone: bool = False
    opened_at: float = 0.0
    closed_at: float = 0.0
    #: It has nothing on a shared connection that began after this.
    asked_until: float = 0.0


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
        remote_forward: Callable[[str, int, Optional[str]], Optional[bool]],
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
        #: Closed terminals whose forwards a shared connection may still have.
        self._left: Dict[str, _Terminal] = {}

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
        # Windows finds it as "ssh.EXE".
        if not argv or os.path.basename(argv[0]).lower() not in ("ssh", "ssh.exe"):
            return
        terminal = _Terminal(
            str(connection_id), argv, dict(environment), opened_at=_now())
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
            terminal = self._terminals.pop(session_id, None)
            if (terminal is None or terminal.path is None or not terminal.forwards
                    or terminal.logged_in_alone):
                return
            terminal.closed_at = _now()
            # Nobody may ever ask, so drop what is certainly over or the same.
            self._left = {
                key: item for key, item in self._left.items()
                if item.path.exists()
                and (item.connection_id, item.path, item.forwards, item.answers)
                != (terminal.connection_id, terminal.path, terminal.forwards, terminal.answers)
            }
            self._left[session_id] = terminal

    def finished(
        self, session_id: str, shared: bool,
        answers: Mapping[Tuple[int, Optional[str]], bool], left_it: bool = False,
    ) -> None:
        """Its ssh has ended, before or after :meth:`closed`: whether it may
        have been on the shared connection, and what the server answered.
        One that *left_it* was on the one there when it opened, no later one."""

        with self._lock:
            terminal = self._terminals.get(session_id) or self._left.get(session_id)
            if terminal is None:
                return
            terminal.answers = dict(answers)
            terminal.logged_in_alone = not shared
            terminal.asked_until = terminal.opened_at if left_it else 0.0
            if not shared:
                self._left.pop(session_id, None)

    def _left_on(self, path: Optional[Path], look: _Look) -> Dict[str, _Terminal]:
        """The closed terminals whose shared connection is still open. One
        that was opened since at the same place has none of their forwards."""

        with self._lock:
            left = {key: item for key, item in self._left.items() if item.path == path}
        if not left:
            return left
        since = look.master_since(path)
        over = [key for key, item in left.items()
                if since is None or since > (item.asked_until or item.closed_at)]
        with self._lock:
            for key in over:
                self._left.pop(key, None)
                del left[key]
        return left

    # -- the question --------------------------------------------------------

    def check(self, connection_id: str, session_ids: Sequence[str]) -> List[TerminalForward]:
        """The forwards those terminals asked for, each with its state and
        whether *connection_id* is still configured to open it. Also those
        that its closed terminals left on a shared connection."""

        with self._lock:
            terminals = [
                (key, self._terminals[key]) for key in session_ids if key in self._terminals
            ]
            paths = {item.path for item in self._left.values()
                     if item.connection_id == str(connection_id)}
        look = _Look()
        terminals += [
            found for path in paths for found in self._left_on(path, look).items()
            if found[1].connection_id == str(connection_id)
        ]
        for session_id, terminal in terminals:
            pid = self._carrier(session_id, terminal, look)
            for item in terminal.forwards if pid is not None else ():
                look.carriers.setdefault(item, set()).add(pid)
        answers: Dict[OpenedForward, TerminalForward] = {}
        for session_id, terminal in terminals:
            configured = self._configured(terminal, connection_id, look)
            for item in terminal.forwards:
                state = self._state(session_id, terminal, item, look)
                if terminal.closed_at and state is TerminalForwardState.OFF:
                    continue
                known = answers.get(item)
                if known is not None and _RANK[known.state] >= _RANK[state]:
                    continue
                answers[item] = TerminalForward(
                    type=item.type, bind_host=item.host, bind_port=item.port, state=state,
                    configured=None if configured is None else item in configured,
                    connections=self._connections(item, state, look),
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
            look = _Look()
            return bool(wanted) and not any(
                item in other.forwards
                and self._state(key, other, item, look) is not TerminalForwardState.OFF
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

    def _configured(self, terminal: _Terminal, connection_id: str, look: _Look):
        """What it would open now; None when ssh does not say."""

        argv = terminal.argv
        if terminal.connection_id in argv:      # the connection may have been renamed
            at = len(argv) - 1 - argv[::-1].index(terminal.connection_id)
            argv = (*argv[:at], str(connection_id))
        if argv not in look.configured:
            resolved = self._resolve(argv, terminal.environment)
            look.configured[argv] = None if resolved is None else set(parse_forwards(resolved))
        return look.configured[argv]

    def _state(self, session_id, terminal, item, look) -> TerminalForwardState:
        own = None if terminal.closed_at else self._session_pid(session_id)
        carrier = look.master(terminal.path)
        if item.type is ForwardType.REMOTE:
            if own is None and not terminal.closed_at:
                return TerminalForwardState.OFF
            return self._remote_state(session_id, terminal, item, look)
        for pid in (carrier, own):
            if pid is None:
                continue
            sockets = look.sockets(pid)
            listening = None if sockets is None else sockets.listens(
                item.port, item.host, frozenset(look.carriers.get(item, ())))
            if listening is None:
                return TerminalForwardState.UNKNOWN
            if listening:
                # Beside a master, the terminal's own ssh holds either a copy
                # of a cancelled forward or, not sharing after all, its own.
                return (TerminalForwardState.ON if pid == (carrier or own)
                        else TerminalForwardState.UNKNOWN)
        return TerminalForwardState.OFF

    def _carrier(self, session_id, terminal, look) -> Optional[int]:
        return look.master(terminal.path) or (
            None if terminal.closed_at else self._session_pid(session_id))

    @staticmethod
    def _connections(item, state, look) -> Optional[int]:
        if item.type is ForwardType.REMOTE or state is TerminalForwardState.UNKNOWN:
            return None
        total = 0
        for pid in look.carriers.get(item, ()):
            sockets = look.sockets(pid)
            count = None if sockets is None else sockets.connections(item.port, item.host)
            if count is None:
                return None
            total += count
        return total

    def _remote_state(self, session_id, terminal, item, look) -> TerminalForwardState:
        """From the server's answer, in the log of whichever ssh carries it."""

        with self._lock:
            sharing = {session_id: terminal}
            if terminal.path is not None:
                sharing.update((key, other) for key, other in self._terminals.items()
                               if other.path == terminal.path)
        if terminal.path is not None:
            sharing.update(self._left_on(terminal.path, look))
        named = {self._answer(key, user, item.port, item.host) for key, user in sharing.items()}
        if True in named:
            return TerminalForwardState.ON
        # What a master logs for a terminal that joined it names no address, so
        # it says nothing where they ask for the port on more than one.
        unnamed = {self._answer(key, user, item.port, None)
                   for key, user in sharing.items()} - {None}
        if unnamed and any(
                other.type is ForwardType.REMOTE and other.port == item.port
                and other.host != item.host
                for user in sharing.values() for other in user.forwards):
            return TerminalForwardState.UNKNOWN
        if True in unnamed:
            return TerminalForwardState.ON
        return (TerminalForwardState.OFF if False in named | unnamed
                else TerminalForwardState.UNKNOWN)

    def _answer(self, session_id, terminal, port, host) -> Optional[bool]:
        if terminal.answers is not None:
            return terminal.answers.get((port, host))
        return self._remote_forward(session_id, port, host)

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
