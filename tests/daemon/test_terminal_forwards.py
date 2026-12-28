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
    TerminalForwardState,
)
from sshpilot.api.transport.codec import terminal_forward_from_wire, terminal_forward_to_wire
from sshpilot.core.ssh_diagnostics import SshDiagnosticParser
from sshpilot.daemon import terminal_forwards as module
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


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Forwards of terminals on one shared connection, with a fake ssh."""
    w = SimpleNamespace(
        path=tmp_path / "abc", rules="localforward 8080 [db]:80",
        master=77, listening={(77, 8080)}, pids={}, remote={})
    monkeypatch.setattr(module, "master_pid", lambda path: w.master)
    monkeypatch.setattr(module, "listens_on", lambda pid, port, host: (pid, port) in w.listening)

    w.forwards = TerminalForwards(
        session_pid=w.pids.get, remote_forward=lambda session, port: w.remote.get((session, port)),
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
    assert terminal_forward_from_wire(terminal_forward_to_wire(found)) == found


@pytest.mark.parametrize("answer, state", [(True, ON), (False, OFF), (None, UNKNOWN)])
def test_a_remote_forward_is_what_the_server_answered(world, answer, state):
    world.rules = "remoteforward 90 [h]:22"
    world.open("one")
    world.remote["one", 90] = answer
    (found,) = world.forwards.check("x", ("one",))
    assert (found.type, found.state, found.configured) == (REMOTE, state, True)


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
