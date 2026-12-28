"""Which forwards terminals opened are still on."""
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


def test_the_owner_of_a_listening_port_is_told_apart():
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert module.listens_on(os.getpid(), port) in (True, None)
        assert module.listens_on(os.getppid(), port) in (False, None)
    assert module.listens_on(os.getpid(), port) in (False, None)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_connections_taken_on_a_port_are_counted_while_open(monkeypatch, platform):
    """Linux from the system, elsewhere through psutil."""
    if platform == "linux" and not sys.platform.startswith("linux"):
        pytest.skip("reads /proc")
    if platform == "darwin":
        pytest.importorskip("psutil")
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform))
    count, me = module.connections_on, os.getpid()
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert (module.listens_on(me, port), count(me, port)) == (True, 0)
        # The other end is on another port, and is not one that was taken.
        with socket.create_connection(("127.0.0.1", port)), server.accept()[0]:
            assert (count(me, port), count(me, port, "127.0.0.1"), count(me, port, "*")) == (1, 1, 1)
            if platform == "linux":
                assert count(me, port, "127.0.0.2") == 0
            server.close()
            assert (module.listens_on(me, port), count(me, port)) == (False, 1)
        assert count(me, port) == 0


@pytest.mark.parametrize("names", [("net_connections",), ("connections",)])
def test_either_name_psutil_has_for_a_process_s_sockets_works(monkeypatch, names):
    taken = [SimpleNamespace(status=status, laddr=SimpleNamespace(port=80))
             for status in ("LISTEN", "ESTABLISHED")]
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(
        CONN_LISTEN="LISTEN", Error=ValueError, NoSuchProcess=KeyError,
        Process=lambda pid: SimpleNamespace(**{name: lambda kind: taken for name in names})))
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    assert (module.listens_on(1, 80), module.connections_on(1, 80)) == (True, 1)


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Forwards of terminals on one shared connection, with a fake ssh."""
    w = SimpleNamespace(
        path=tmp_path / "abc", rules="localforward 8080 [db]:80",
        master=77, listening={(77, 8080)}, pids={}, remote={}, failed=set())
    monkeypatch.setattr(module, "master_pid", lambda path: w.master)
    monkeypatch.setattr(module, "listens_on", lambda pid, port, host: (pid, port) in w.listening)
    monkeypatch.setattr(module, "connections_on", lambda pid, port, host: {(77, 8080): 2}.get((pid, port), 0))

    w.forwards = TerminalForwards(
        session_pid=w.pids.get, remote_forward=lambda session, port: w.remote.get((session, port)),
        forward_failed=lambda session, _failure: session in w.failed,
        run=lambda argv, **_kw: SimpleNamespace(
            returncode=0, stdout=f"{w.rules}\ncontrolpath {w.path}\n"))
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
    world.remote["one", 90] = answer
    (found,) = world.forwards.check("x", ("one",))
    assert (found.type, found.state, found.configured) == (REMOTE, state, True)
    assert found.connections is None


@pytest.mark.parametrize("line, answer", [
    (b"debug1: remote forward success for: listen 90, connect h:22", True),
    (b"debug1: mux_confirm_remote_forward: success for: listen 90, connect h:22", True),
    (b"debug1: remote forward failure for: listen 90, connect h:22", False),
    (b"debug1: remote forward success for: listen 9090, connect h:22", None),
])
def test_the_servers_answer_is_read_from_the_log(line, answer):
    record = _SessionDiagnostics("s", Path(), SshDiagnosticParser(), None, None)
    record.note_remote_forwards(line[:25])               # as it is read: in pieces
    record.note_remote_forwards(line[25:] + b"\n")
    assert record.remote_forwards.get(90) is answer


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
            assert module.listens_on(child.pid, port, "localhost") is None
            assert module.listens_on(child.pid, port, "::1") is True
        finally:
            child.communicate("\n", timeout=60)


def test_an_opened_forward_names_its_address_and_port():
    assert (OpenedForward(DYNAMIC, "[::1]:1080").host,
            OpenedForward(DYNAMIC, "1080").port) == ("::1", 1080)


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
