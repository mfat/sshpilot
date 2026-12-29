"""Which forwards terminals opened are still on."""
import ipaddress
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from sshpilot.api.models.operations import (
    ForwardType,
    SharedLogin,
    TerminalForwardFailure,
    TerminalForwardState,
)
from sshpilot.api.transport.codec import (
    shared_login_from_wire,
    shared_login_to_wire,
    terminal_forward_from_wire,
    terminal_forward_to_wire,
)
from sshpilot.core.ssh_diagnostics import SshDiagnosticParser
from sshpilot.daemon import terminal_forwards as module
from sshpilot.daemon.shared_login import connected_processes
from sshpilot.daemon.ssh_readiness import _SessionDiagnostics
from sshpilot.daemon.terminal_forwards import OpenedForward, TerminalForwards, parse_forwards

ON, OFF, UNKNOWN = TerminalForwardState
LOCAL, REMOTE, DYNAMIC = ForwardType

RULES = """Host x
    LocalForward 8080 db:80
    LocalForward localhost:8081 [::1]:80
    LocalForward 8083 /tmp/socket
    LocalForward /tmp/listen.sock h:1
    DynamicForward 127.0.0.1:1080
    RemoteForward 90 h:22
    RemoteForward 92
"""


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs OpenSSH")
def test_forwards_are_read_as_openssh_prints_them(tmp_path):
    config = tmp_path / "config"
    config.write_text(RULES)

    def ask(*options):
        return parse_forwards(subprocess.run(
            ["ssh", "-G", "-F", str(config), *options, "x"],
            capture_output=True, text=True, check=True).stdout)

    assert set(ask()) == {
        OpenedForward(LOCAL, "8080", "[db]:80"),
        OpenedForward(LOCAL, "[localhost]:8081", "[::1]:80"),
        OpenedForward(LOCAL, "8083", "/tmp/socket"),
        OpenedForward(DYNAMIC, "[127.0.0.1]:1080"),
        OpenedForward(REMOTE, "90", "[h]:22"),
        OpenedForward(REMOTE, "92"),
    }
    assert ask("-o", "ClearAllForwardings=yes") == ()


@pytest.fixture(params=["linux", "darwin"])
def look_at(request, monkeypatch):
    """This process's sockets: from the system on Linux, else through psutil."""
    if request.param == "linux" and not sys.platform.startswith("linux"):
        pytest.skip("reads /proc")
    if request.param == "darwin":
        pytest.importorskip("psutil")
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform=request.param))
    return lambda pid=os.getpid(): module.sockets_of(pid)


def test_the_owner_of_a_listening_port_is_told_apart(look_at):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert look_at().listens(port) is True
        parent = look_at(os.getppid())
        assert parent is None or parent.listens(port) is False
    assert look_at().listens(port) is False


def test_connections_taken_on_a_port_are_counted_while_open(look_at):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert look_at().connections(port) == 0
        # The other end is on another port, and is not one that was taken.
        with socket.create_connection(("127.0.0.1", port)) as client, server.accept()[0]:
            assert look_at().connections(port, "127.0.0.1") == 1
            client.shutdown(socket.SHUT_WR)           # it can still receive
            assert look_at().connections(port, "127.0.0.1") == 1
            server.close()
            assert look_at().listens(port) is False
            assert look_at().connections(port) == 1
        assert look_at().connections(port) == 0


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS has 127.0.0.1 only")
def test_forwards_on_one_port_of_two_addresses_are_told_apart(look_at):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)), server.accept()[0]:
            now = look_at()
            for host, state in {"127.0.0.1": (True, 1), "localhost": (True, 1), "": (True, 1),
                                "127.0.0.2": (False, 0), "::1": (False, 0), "*": (False, 0),
                                "0.0.0.0": (False, 0)}.items():
                assert (now.listens(port, host), now.connections(port, host)) == state, host
            with socket.create_server(("127.0.0.2", port)) as other, \
                    socket.create_connection(("127.0.0.2", port)), other.accept()[0]:
                now = look_at()
                for host in ("127.0.0.1", "127.0.0.2"):
                    assert (now.listens(port, host), now.connections(port, host)) == (True, 1), host


def test_a_connection_belongs_to_the_address_the_system_prefers():
    here, everywhere = (ipaddress.ip_address(text) for text in ("127.0.0.1", "0.0.0.0"))
    now = module.ProcessSockets(frozenset({(here, 80), (everywhere, 80)}), ((here, 80),))
    assert (now.connections(80, "127.0.0.1"), now.connections(80, "0.0.0.0")) == (1, 0)
    now = module.ProcessSockets(frozenset({(everywhere, 80)}), ((here, 80),))
    assert (now.connections(80, "127.0.0.1"), now.connections(80, "0.0.0.0")) == (0, 1)


def test_two_programs_on_one_address_are_told_apart_by_who_asks():
    """As Windows allows; one of them is served, and it does not say which."""
    here, any_ = (ipaddress.ip_address(text) for text in ("127.0.0.1", "0.0.0.0"))
    now = module.ProcessSockets(frozenset({(here, 80)}), (), ((here, 80, 7), (here, 81, 8)))
    assert now.listens(80, "127.0.0.1") is None
    assert now.listens(80, "127.0.0.1", frozenset({7})) is True
    now = module.ProcessSockets(frozenset({(here, 80)}), (), ((any_, 80, 7),))
    assert now.listens(80) is None
    elsewhere = module.ProcessSockets(
        frozenset({(here, 80)}), (), ((ipaddress.ip_address("192.0.2.1"), 80, 7),))
    assert elsewhere.listens(80) is True


def test_terminals_that_listen_together_are_one_forward(world, monkeypatch):
    here = ipaddress.ip_address("127.0.0.1")
    world.master = None
    for session, pid in (("one", 1), ("two", 2)):
        world.open(session)
        world.pids[session] = pid
    monkeypatch.setattr(module, "sockets_of", lambda pid: module.ProcessSockets(
        frozenset({(here, 8080)}), ((here, 8080),) * (3 * (pid - 1)), ((here, 8080, 3 - pid),)))
    (both,) = world.forwards.check("x", ("one", "two"))
    assert (both.state, both.connections) == (ON, 3)
    (alone,) = world.forwards.check("x", ("one",))
    assert (alone.state, alone.connections) == (UNKNOWN, None)


def test_a_name_that_is_not_found_leaves_it_open(monkeypatch):
    def fail(*_args, **_kwargs):
        raise socket.gaierror

    monkeypatch.setattr(module.socket, "getaddrinfo", fail)
    end = (ipaddress.ip_address("127.0.0.1"), 80)
    now = module.ProcessSockets(frozenset({end}), (end,))
    assert (now.listens(80, "gone"), now.connections(80, "gone")) == (None, None)
    assert (now.listens(81, "gone"), now.connections(81, "gone")) == (False, 0)


@pytest.mark.parametrize("names", [("net_connections",), ("connections",)])
def test_either_name_psutil_has_for_a_process_s_sockets_works(monkeypatch, names):
    taken = [SimpleNamespace(status=status, laddr=SimpleNamespace(ip="127.0.0.1", port=80))
             for status in ("LISTEN", "ESTABLISHED")]
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(
        CONN_LISTEN="LISTEN", Error=ValueError, NoSuchProcess=KeyError,
        Process=lambda pid: SimpleNamespace(**{name: lambda kind: taken for name in names})))
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    now = module.sockets_of(1)
    assert (now.listens(80), now.connections(80)) == (True, 1)


@pytest.mark.parametrize("program, known", [("ssh", 1), ("ssh.EXE", 1), ("ssh.exe", 1), ("mosh", 0)])
def test_ssh_is_known_by_any_of_its_names(world, program, known):
    world.pids["one"] = 100
    world.forwards.opening("one", "x", (f"/somewhere/{program}", "x"), {})
    assert len(world.forwards.check("x", ("one",))) == known


def test_a_process_one_may_not_look_into_is_not_known(monkeypatch, look_at):
    def refuse(*_args):
        raise PermissionError

    if module.sys is sys:
        monkeypatch.setattr(module.os, "listdir", refuse)
    else:
        import psutil

        def denied(_pid):
            raise psutil.AccessDenied
        monkeypatch.setattr(psutil, "Process", denied)
    assert look_at() is None


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Forwards of terminals on one shared connection, with a fake ssh."""
    w = SimpleNamespace(
        path=tmp_path / "abc", rules="localforward 8080 [db]:80",
        master=77, listening={(77, 8080)}, pids={}, remote={}, failed=set(), looked=[],
        resolves=0)
    monkeypatch.setattr(module, "master_pid", lambda path: (w.looked.append("master"), w.master)[1])
    here = ipaddress.ip_address("127.0.0.1")
    monkeypatch.setattr(module, "sockets_of", lambda pid: (w.looked.append(pid), module.ProcessSockets(
        frozenset((here, port) for owner, port in w.listening if owner == pid),
        ((here, 8080),) * 2 if pid == 77 else ()))[1])

    w.forwards = TerminalForwards(
        session_pid=w.pids.get, remote_forward=lambda *asked: w.remote.get(asked),
        forward_failed=lambda session, _failure: session in w.failed,
        run=lambda argv, **_kw: SimpleNamespace(
            returncode=w.resolves, stdout=f"{w.rules}\ncontrolpath {w.path}\n"))
    w.open = lambda session: (
        w.pids.__setitem__(session, 100),
        w.forwards.opening(session, "x", ("ssh", "x"), {}))
    return w


@pytest.mark.parametrize("listening, state", [
    ({(77, 8080)}, ON), (set(), OFF),
    ({(100, 8080)}, UNKNOWN),        # only a copy in the terminal's own ssh
])
def test_a_local_forward_is_on_when_its_carrier_listens(world, listening, state):
    world.open("one")
    world.listening = listening
    world.rules = ""
    (found,) = world.forwards.check("x", ("one", "gone"))
    assert (found.bind_port, found.state, found.configured) == (8080, state, False)
    assert found.connections == (None if state is UNKNOWN else 2)
    assert terminal_forward_from_wire(terminal_forward_to_wire(found)) == found


@pytest.mark.parametrize("answer, state", [(True, ON), (False, OFF), (None, UNKNOWN)])
def test_a_remote_forward_is_what_the_server_answered(world, answer, state):
    world.rules = "remoteforward 90 [h]:22"
    world.open("one")
    world.remote["one", 90, ""] = answer
    (found,) = world.forwards.check("x", ("one",))
    assert (found.type, found.state, found.configured) == (REMOTE, state, True)
    assert found.connections is None


def _states(world, *sessions):
    return {item.bind_host: item.state for item in world.forwards.check("x", sessions)}


def test_remote_forwards_on_one_port_of_two_addresses_are_told_apart(world):
    world.rules = "remoteforward [127.0.0.1]:90 [h]:22\nremoteforward [127.0.0.2]:90 [h]:22"
    world.open("one")
    world.remote.update({("one", 90, "127.0.0.1"): True, ("one", 90, "127.0.0.2"): False})
    assert _states(world, "one") == {"127.0.0.1": ON, "127.0.0.2": OFF}
    # For a terminal that joined, the log does not say which of them it was.
    world.remote = {("one", 90, None): True}
    assert _states(world, "one") == {"127.0.0.1": UNKNOWN, "127.0.0.2": UNKNOWN}


@pytest.mark.parametrize("answer, state", [(True, ON), (False, OFF)])
def test_an_answer_without_an_address_counts_where_the_port_is_asked_once(world, answer, state):
    world.rules = "remoteforward [127.0.0.1]:90 [h]:22"
    world.open("one")
    world.remote["one", 90, None] = answer
    assert _states(world, "one") == {"127.0.0.1": state}


def test_each_thing_is_asked_once_a_check(world):
    world.rules = "\n".join(f"localforward {port} [db]:80" for port in range(8080, 8090))
    world.listening = {(77, port) for port in range(8080, 8090)}
    world.open("one")
    world.open("two")
    world.looked.clear()
    assert [item.state for item in world.forwards.check("x", ("one", "two"))] == [ON] * 10
    assert sorted(map(str, world.looked)) == ["77", "master"]


def test_what_the_connection_would_open_may_not_be_known(world):
    world.open("one")
    world.resolves = 255
    (found,) = world.forwards.check("x", ("one",))
    assert (found.state, found.configured) == (ON, None)
    assert terminal_forward_from_wire(terminal_forward_to_wire(found)) == found


#: As OpenSSH 10.2 logs them.
OWN = b"debug1: remote forward %s for: listen %s, connect h:22\n"
JOINED = b"debug1: mux_confirm_remote_forward: %s for: listen %s, connect h:22\n"


@pytest.mark.parametrize("log, answers", [
    (OWN % (b"success", b"90"), {(90, ""): True}),
    (OWN % (b"failure", b"90"), {(90, ""): False}),
    (JOINED % (b"success", b"90"), {(90, None): True}),
    (OWN % (b"success", b"127.0.0.1:90") + OWN % (b"failure", b"127.0.0.2:90"),
     {(90, "127.0.0.1"): True, (90, "127.0.0.2"): False}),
    (OWN % (b"success", b"::1:90") + OWN % (b"success", b"*:91"), {(90, "::1"): True, (91, "*"): True}),
    # Refused because the shared connection it left has it.
    (b"mux_client_forward: forwarding request failed: why\n" + OWN % (b"failure", b"90")
     + OWN % (b"success", b"91"), {(91, ""): True}),
])
def test_the_servers_answer_is_read_from_the_log(log, answers):
    record = _SessionDiagnostics("s", Path(), SshDiagnosticParser(), None, None)
    record.note_remote_forwards(log[:25])               # as it is read: in pieces
    record.note_remote_forwards(log[25:])
    assert record.remote_forwards == answers


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_port_another_program_has_on_one_address_is_not_certain():
    """What ssh is left with for ``localhost`` when 127.0.0.1 is taken."""
    with socket.create_server(("127.0.0.1", 0)) as other:
        port = other.getsockname()[1]
        code = (f"import socket; s = socket.create_server(('::1', {port}), "
                "family=socket.AF_INET6); print('up', flush=True); input()")
        child = subprocess.Popen([sys.executable, "-c", code], text=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            if child.stdout.readline() != "up\n":
                pytest.skip("no IPv6 here")
            assert module.sockets_of(child.pid).listens(port, "localhost") is None
            assert module.sockets_of(child.pid).listens(port, "::1") is True
        finally:
            child.communicate("\n", timeout=60)


def test_an_opened_forward_names_its_address_and_port():
    assert (OpenedForward(DYNAMIC, "[::1]:1080").host,
            OpenedForward(DYNAMIC, "1080").port) == ("::1", 1080)


@pytest.mark.parametrize("log, shared, answers", [
    (b"debug1: channel 0: new mux listener [/s] (inactive timeout: 0)\n", True, True),
    (b"debug1: mux_client_request_session: master session id: 3\n", True, True),
    (b"ControlSocket /s already exists, disabling multiplexing\n", False, False),
    (b"mux_client_forward: forwarding request failed: why\n", True, False),
    (b"", True, False),                                    # it did not say
])
def test_only_what_is_on_the_shared_connection_is_left_behind(log, shared, answers):
    record = _SessionDiagnostics("s", Path(), SshDiagnosticParser(), None, None)
    log += OWN % (b"success", b"90")
    record.note_remote_forwards(log)
    record.parser.feed(log)
    left_it = b"mux_client_forward" in log
    assert record.left_behind() == (shared, {(90, ""): True} if answers else {}, left_it)


def _failure(port=0, listen="", remote=False):
    return TerminalForwardFailure(port, remote, "why", listen=listen)


def test_a_forward_is_missing_only_for_the_terminal_that_asked(world):
    world.rules = "localforward 8080 [db]:80\nlocalforward [nohost]:90 [db]:80"
    world.open("one")
    world.listening = set()
    assert world.forwards.is_missing("one", _failure(8080))
    assert world.forwards.is_missing("one", _failure(listen="nohost"))
    # What the master logs for others that share its connection.
    assert not world.forwards.is_missing("one", _failure(8081))
    assert not world.forwards.is_missing("one", _failure(listen="other"))
    assert not world.forwards.is_missing("one", _failure(listen="/t/s"))
    assert world.forwards.is_missing("unknown", _failure(8081))


@pytest.mark.parametrize("remote", [False, True])
def test_a_socket_file_the_first_terminal_has_is_not_missing(world, remote):
    world.rules = f"{'remote' if remote else 'local'}forward /t/s [db]:80"
    world.open("one")
    world.open("two")
    failure = _failure(listen="/t/s", remote=remote)
    assert not world.forwards.is_missing("two", failure)
    world.failed.add("one")                     # it does not have it either
    assert world.forwards.is_missing("two", failure)


@pytest.fixture
def leaving(world, monkeypatch):
    """A terminal with a local and a remote forward on a shared connection
    that began at ``world.since``."""
    world.path.touch()
    world.since = 0
    monkeypatch.setattr(module, "_started_at", lambda pid: world.since)
    world.rules = "localforward 8080 [db]:80\nremoteforward 90 [h]:22"
    world.open("one")
    return world


def _left(world, *sessions, connection="x"):
    return {item.bind_port: item.state for item in world.forwards.check(connection, sessions)}


@pytest.mark.parametrize("closed_first", [True, False])
def test_what_a_closed_terminal_left_on_a_shared_connection_is_checked(leaving, closed_first):
    steps = [lambda: leaving.forwards.closed("one"),
             lambda: leaving.forwards.finished("one", True, {(90, ""): True})]
    for step in steps if closed_first else reversed(steps):
        step()
    assert _left(leaving) == {8080: ON, 90: ON}
    assert _left(leaving, connection="another") == {}
    leaving.rules = ""
    assert {item.configured for item in leaving.forwards.check("x", ())} == {False}
    # A later terminal profits from what the server told the first.
    leaving.rules = "remoteforward 90 [h]:22"
    leaving.open("two")
    assert _left(leaving, "two") == {8080: ON, 90: ON}
    leaving.listening = set()
    assert _left(leaving) == {90: ON}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_process_starts_between_two_looks_at_the_clock():
    """To a hundredth of a second, though its date is known to a second."""
    before = module._now()
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        after = module._now()
        assert before - 0.02 <= module._started_at(child.pid) <= after
    finally:
        child.communicate(b"\n")


def test_the_answer_is_not_known_without_the_log(leaving):
    leaving.forwards.closed("one")
    leaving.forwards.finished("one", True, {})
    assert _left(leaving) == {8080: ON, 90: UNKNOWN}


@pytest.mark.parametrize("over", ["no login", "another login", "logged in alone"])
def test_nothing_is_left_when_the_connection_is_not_there(leaving, over):
    leaving.forwards.finished("one", over != "logged in alone", {(90, ""): True})
    leaving.forwards.closed("one")
    if over == "no login":
        leaving.master = None
    elif over == "another login":
        leaving.since = float("inf")
    assert _left(leaving) == {}
    leaving.master, leaving.since = 77, 0          # it was forgotten
    assert _left(leaving) == {}


@pytest.mark.parametrize("left_it, states", [(False, {8080: ON, 90: UNKNOWN}), (True, {})])
def test_a_terminal_that_left_has_nothing_on_a_later_connection(leaving, left_it, states):
    opened = leaving.forwards._terminals["one"].opened_at
    leaving.forwards.finished("one", True, {}, left_it)
    leaving.forwards.closed("one")
    leaving.since = opened + (leaving.forwards._left["one"].closed_at - opened) / 2
    assert _left(leaving) == states


def test_closed_terminals_do_not_pile_up(leaving):
    for session in ("one", "two", "three"):
        leaving.open(session)
        leaving.forwards.finished(session, True, {})
        leaving.forwards.closed(session)
    assert list(leaving.forwards._left) == ["three"]
    leaving.path.unlink()
    leaving.rules = "localforward 1 [db]:80"
    leaving.open("four")
    leaving.forwards.closed("four")
    assert list(leaving.forwards._left) == ["four"]


@pytest.fixture
def users(world, monkeypatch):
    """Two terminals and others on the shared connection of ``world``."""
    world.rules += "\ncontrolpersist 60"
    world.connected = ({100, 200, 300, 400, 500, os.getpid()}, 1)
    monkeypatch.setattr(module, "connected_processes", lambda path: world.connected)
    monkeypatch.setattr(module, "socket_dir", lambda: str(world.path.parent))
    monkeypatch.setattr(module, "active_registry", lambda: SimpleNamespace(entries=lambda: [
        SimpleNamespace(pid=300, kind="sftp"), SimpleNamespace(pid=400, kind="helper")]))
    world.open("one")
    world.open("two")
    world.pids["two"] = 200
    return world


def test_everybody_on_a_shared_login_is_named(users, monkeypatch):
    login = users.forwards.shared_login("x")
    assert login == SharedLogin(
        open=True, terminals=("one", "two"), file_managers=1, commands=1, outside=2,
        lingers_seconds=60, background=True)
    assert shared_login_from_wire(shared_login_to_wire(login)) == login
    # The host's own sharing: the app's readings use another login.
    monkeypatch.setattr(module, "socket_dir", lambda: "/elsewhere")
    assert not users.forwards.shared_login("x").background


def test_a_login_is_known_after_its_terminals_closed(users):
    for session in ("one", "two"):
        users.forwards.closed(session)
    users.connected = (set(), 0)
    assert users.forwards.shared_login("x") == SharedLogin(
        open=True, lingers_seconds=60, background=True)
    users.master = None
    assert users.forwards.shared_login("x") == SharedLogin(open=False)
    assert users.forwards.shared_login("another") == SharedLogin(open=False)


def test_the_terminal_that_carries_the_login_is_told(users):
    users.master, users.connected = 100, ({200}, 0)
    login = users.forwards.shared_login("x")
    assert (login.carrier, login.terminals) == ("one", ("one", "two"))
    users.connected = None                                 # not Linux
    login = users.forwards.shared_login("x")
    assert (login.carrier, set(login.terminals), login.complete) == ("one", {"one", "two"}, False)


@pytest.mark.parametrize("value, seconds", [("60", 60), ("no", 0), ("yes", None), ("0", None)])
@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs OpenSSH")
def test_how_long_an_unused_login_stays(value, seconds):
    resolved = subprocess.run(
        ["ssh", "-G", "-F", os.devnull, "-o", f"ControlPersist={value}", "x"],
        capture_output=True, text=True, check=True).stdout
    assert module._lingers(resolved) == seconds


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="asks the Linux kernel")
def test_the_processes_on_a_socket_are_found(tmp_path):
    # ssh binds under a longer name first; the kernel keeps that one.
    path = Path(os.path.relpath(tmp_path / "s"))
    with socket.socket(socket.AF_UNIX) as server:
        bound = f"{path}.{'a1' * 8}"
        server.bind(bound)
        server.listen()
        assert connected_processes(path) == (set(), 0)
        client = subprocess.Popen(
            [sys.executable, "-c", "import socket, sys\ns = socket.socket(socket.AF_UNIX)\n"
             "s.connect(sys.argv[1])\nprint(1, flush=True)\nsys.stdin.read()", bound],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        client.stdout.readline()
        end, _address = server.accept()
        with end:
            assert connected_processes(path) == ({client.pid}, 0)
            assert connected_processes(tmp_path / "other") == (set(), 0)
        client.communicate()
    assert connected_processes(path) == (set(), 0)
