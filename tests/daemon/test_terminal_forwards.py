"""Which forwards terminals opened are still on, and closing the leftovers."""
import os
import shutil
import socket
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from sshpilot.api.models.operations import (
    ForwardType,
    TerminalForward,
    TerminalForwardState,
)
from sshpilot.api.transport.codec import terminal_forward_from_wire, terminal_forward_to_wire
from sshpilot.daemon import terminal_forwards as module
from sshpilot.daemon.terminal_forwards import OpenedForward, TerminalForwards, parse_forwards
from sshpilot.gtk.forward_messages import leftover_forwards_message
from tests.waiting import assert_never, wait_until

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

    assert {item.option() for item in ask()} == {
        ("-L", "8080:[db]:80"), ("-L", "[localhost]:8081:[::1]:80"),
        ("-L", "8083:/tmp/socket"), ("-D", "[127.0.0.1]:1080"),
        ("-R", "90:[h]:22"), ("-R", "92"),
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
    sockets = tmp_path / "cm"
    w = SimpleNamespace(
        path=sockets / "abc", rules="localforward 8080 [db]:80", cancelled=[],
        master=77, listening={(77, 8080)}, pids={}, logs={})
    monkeypatch.setattr(module, "control_master_directory", lambda: sockets)
    monkeypatch.setattr(module, "master_pid", lambda path: w.master)
    monkeypatch.setattr(module, "listens_on", lambda pid, port: (pid, port) in w.listening)

    def cancel(path, option):
        w.cancelled.append(option)
        w.listening.discard((77, 8080))

    monkeypatch.setattr(module, "cancel_forward", cancel)
    w.forwards = TerminalForwards(
        session_pid=w.pids.get, session_log=w.logs.get,
        run=lambda argv, **_kw: SimpleNamespace(
            returncode=0, stdout=f"{w.rules}\ncontrolpath {w.path}\n"))
    w.open = lambda session: (
        w.pids.__setitem__(session, 100),
        w.forwards.opening(session, "x", ("ssh", "x"), {}))
    return w


def test_leftovers_are_closed_with_the_last_terminal_only(world):
    world.open("one")
    world.open("two")
    world.forwards.closed("one")
    assert_never(lambda: world.cancelled, seconds=0.2)
    world.forwards.closed("two")
    wait_until(lambda: world.cancelled == [("-L", "8080:[db]:80")])


def test_a_connection_of_the_users_own_configuration_is_left_alone(world, tmp_path):
    world.path = tmp_path / "elsewhere" / "abc"
    world.open("one")
    world.forwards.closed("one")
    assert_never(lambda: world.cancelled, seconds=0.2)


def test_a_reconnect_waits_for_the_old_terminal_and_starts_clean(world):
    world.open("old")
    world.forwards.closing("old")
    world.rules = ""                                 # switched off meanwhile
    opened = threading.Thread(target=world.open, args=("new",))
    opened.start()
    assert_never(lambda: world.cancelled or not opened.is_alive(), seconds=0.2)
    world.forwards.closed("old")
    opened.join(60)
    assert world.cancelled == [("-L", "8080:[db]:80")]
    world.forwards.closed("new")
    assert_never(lambda: len(world.cancelled) > 1, seconds=0.2)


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


@pytest.mark.parametrize("line, state", [
    ("debug1: remote forward success for: listen 90, connect h:22", ON),
    ("debug1: mux_confirm_remote_forward: success for: listen 90, connect h:22", ON),
    ("debug1: remote forward failure for: listen 90, connect h:22", OFF),
    ("debug1: remote forward success for: listen 9090, connect h:22", UNKNOWN),
])
def test_a_remote_forward_is_what_the_server_answered(world, tmp_path, line, state):
    world.rules = "remoteforward 90 [h]:22"
    world.open("one")
    world.logs["one"] = Path(tmp_path / "log")
    world.logs["one"].write_text(line + "\n")
    (found,) = world.forwards.check("x", ("one",))
    assert (found.type, found.state, found.configured) == (REMOTE, state, True)


def test_the_message_names_only_what_is_left():
    def forward(port, state=ON, configured=False):
        return TerminalForward(LOCAL, "", port, state, configured)

    assert leftover_forwards_message([forward(1, configured=True), forward(2, OFF)], 1) is None
    assert leftover_forwards_message([forward(8080)], 1) == (
        "Port 8080 stays forwarded until you reconnect or close this terminal.")
    assert leftover_forwards_message([forward(81), forward(80)], 2) == (
        "Ports 80, 81 stay forwarded until you close all terminals to this server.")
    assert "may stay on" in leftover_forwards_message([forward(80, UNKNOWN)], 1)


def test_an_opened_forward_names_its_address_and_port():
    assert (OpenedForward(DYNAMIC, "[::1]:1080").host,
            OpenedForward(DYNAMIC, "1080").port) == ("::1", 1080)
