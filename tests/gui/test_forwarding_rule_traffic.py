"""A forwarding rule made in the connection editor carries traffic.

Other tests stop at the line the editor writes, or open a forward through the
daemon without the editor. Here a rule is added with the editor's own controls,
the connection is opened in a terminal tab, and a token that exists only on the
far side of the tunnel is fetched through it. The switch of a rule is then
turned off and on again, with a new connection each time.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_forwarding_rule_traffic.py
"""
from __future__ import annotations

import secrets
import shutil
import socket
import tempfile
import threading
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from sshpilot.api.models.common import ConnectionId
from sshpilot.api.models.host_info import HostInfoProbe, HostInfoRequest
from sshpilot.api.models.operations import CheckTerminalForwardsRequest
from sshpilot.ssh_multiplex import expire_all_masters, multiplexing_available
from tests._gui_harness import requires_gui
from tests.daemon.phase10_helpers import free_port
from tests.gui._tab_proof import evidence, open_tab, prove_session_shell
from tests.gui.test_forward_warning_banner import _connection as _with_rules
from tests.integration.test_forward_phase10 import _socks5_connect
from tests._gui_editor import (
    _open,
    _opened_by,
    _press,
    _rule_rows,
    _save,
    _walk,
)
from tests.waiting import pump_until

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui

LOCAL, REMOTE, DYNAMIC = 0, 1, 2  # as the rule editor's type list orders them


@pytest.fixture
def tmp_path():
    """Short: pytest's own is too long a place for the sockets of shared
    connections, and the app looks for one when it starts."""
    path = Path(tempfile.mkdtemp(prefix="sp-", dir="/tmp"))
    yield path
    expire_all_masters(background=False, mode="exit")
    shutil.rmtree(path, ignore_errors=True)


# -- the editor --------------------------------------------------------------

def _add_rule(h, name: str, kind: int, values: dict[str, str]) -> None:
    editor = _open(h.gui, name)
    window = _opened_by(
        lambda: _press(editor, "Add a new port forwarding rule"), "Add rule")
    _rule_rows(window)[0].set_selected(kind)
    rows = _rule_rows(window)[1]
    for title, value in values.items():
        rows[title].set_text(value)
    _press(window, "Save")
    pump_until(lambda: not window.get_visible(), "the rule was not accepted")
    _save(editor)


def _switch_rule(h, name: str, on: bool) -> None:
    """Turn the only rule on or off in a newly opened editor, and save."""
    editor = _open(h.gui, name)
    (switch,) = [w for w in _walk(editor.rules_list) if isinstance(w, Gtk.Switch)]
    assert switch.get_active() is not on, "the editor does not show the saved state"
    switch.set_active(on)
    _save(editor)


# -- the terminal tab --------------------------------------------------------

def _connect(h, name: str):
    """A new tab with a live shell: ssh has set up its forwards by then."""
    connection = h.gui.window.connection_manager.find_connection_by_nickname(name)
    term = open_tab(h, connection)
    prove_session_shell(h, term, label=name)
    return term


def _disconnect(h, term) -> None:
    """Close the tab and wait for its session to end, so that no later check
    meets the forward of an earlier connection."""
    window = h.gui.window
    window.config.set_setting("confirm-disconnect", False)
    window.tab_view.close_page(window.tab_view.get_page(term))
    pump_until(lambda: not h._daemon_session_running(term), "the session outlived its tab")


# -- the traffic -------------------------------------------------------------

def _refuses(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=60).close()
    except ConnectionRefusedError:
        return True
    return False


def _fetch(port: int) -> str:
    connection = HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        connection.request("GET", "/token")
        return connection.getresponse().read().decode()
    finally:
        connection.close()


@pytest.fixture
def server_token(phase14_harness) -> str:
    """Served on the SSH server's own loopback: only a tunnel reaches it."""
    token = secrets.token_hex(16)
    written = phase14_harness.openssh.exec_in_container(
        "sh", "-c", f"printf {token} > /tmp/forward-http/token", timeout=60)
    assert written.returncode == 0, written.stderr
    return token


@pytest.fixture
def local_service():
    """(port, token) of a web server on this computer's loopback."""
    token = secrets.token_hex(16)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(token)))
            self.end_headers()
            self.wfile.write(token.encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_port, token
    server.shutdown()
    server.server_close()
    thread.join(timeout=60)


def test_local_rule_carries_traffic_only_while_switched_on(phase14_harness, server_token):
    h = phase14_harness
    h.stop_auth_helper()
    name = "ForwardLocal"
    h.add_key_connection(name, encrypted=False)
    port = free_port()
    _add_rule(h, name, LOCAL, {
        "Local Port": str(port),
        "Target Host": "127.0.0.1",
        "Target Port": str(h.openssh.remote_echo_port),
    })
    assert _refuses(port), "something listens before the connection is opened"

    term = _connect(h, name)
    assert not _refuses(port), evidence(h, term)
    assert _fetch(port) == server_token
    _disconnect(h, term)
    pump_until(lambda: _refuses(port), "the port stayed open after the tab closed")

    _switch_rule(h, name, on=False)
    term = _connect(h, name)
    assert _refuses(port), "a rule that is off was forwarded"
    _disconnect(h, term)

    _switch_rule(h, name, on=True)
    term = _connect(h, name)
    assert not _refuses(port), evidence(h, term)
    assert _fetch(port) == server_token


def _logins(h) -> int:
    """How many connections the SSH server has open."""
    listed = h.openssh.exec_in_container("netstat", "-tn", timeout=60)
    assert listed.returncode == 0, listed.stderr
    rows = [line.split() for line in listed.stdout.splitlines()]
    return sum(row[-1:] == ["ESTABLISHED"] and row[3].endswith(":22") for row in rows)


def test_a_terminal_opens_its_forward_on_a_login_the_app_already_shares(
    phase14_harness, server_token
):
    """The app's own login opens no forwards, so the terminal that joins it
    has to add them: nothing else would."""
    h = phase14_harness
    h.stop_auth_helper()
    assert multiplexing_available(), "no shared connection is possible here"
    h.gui.window.config.set_setting("ssh.controlmaster", True)   # as Settings does
    name = "ForwardShared"
    connection = h.add_key_connection(name, encrypted=False)
    port = free_port()
    _add_rule(h, name, LOCAL, {
        "Local Port": str(port),
        "Target Host": "127.0.0.1",
        "Target Port": str(h.openssh.remote_echo_port),
    })

    reading = h.daemon_client.start_host_info(
        HostInfoRequest(ConnectionId(connection.id), HostInfoProbe.LIVE)).operation.operation_id
    pump_until(lambda: h.daemon_client.get_host_info(reading).live is not None,
               lambda: str(h.daemon_client.get_host_info(reading)))
    assert _logins(h) == 1
    assert _refuses(port), "the app's own login opened the forward"

    term = _connect(h, name)
    assert _logins(h) == 1, "the terminal logged in by itself instead of sharing"
    assert not _refuses(port), evidence(h, term)
    assert _fetch(port) == server_token


def _ask(h, name: str, *terminals):
    connection = h.gui.window.connection_manager.find_connection_by_nickname(name)
    return h.daemon_client.check_terminal_forwards(CheckTerminalForwardsRequest(
        ConnectionId(connection.id),
        tuple(term._daemon_tab_state.session_id for term in terminals)))


def _checked(h, name: str, *terminals) -> dict[int, tuple[str, bool]]:
    """What the daemon says of the terminals' forwards: {port: (state, configured)}."""
    return {item.bind_port: (item.state.value, item.configured)
            for item in _ask(h, name, *terminals)}


def _connections(h, name: str, *terminals) -> dict[int, int | None]:
    return {item.bind_port: item.connections for item in _ask(h, name, *terminals)}


def _check_follows_the_forwards(h, name: str) -> None:
    h.stop_auth_helper()
    target = {"Target Host": "127.0.0.1", "Target Port": str(h.openssh.remote_echo_port)}
    h.add_key_connection(name, encrypted=False)
    port = free_port()
    _add_rule(h, name, LOCAL, {"Local Port": str(port), **target})
    _add_rule(h, name, REMOTE, {
        "Remote port": "19091", "Destination host": "127.0.0.1", "Destination port": "22"})
    term = _connect(h, name)
    # The server's answer comes on its own time.
    pump_until(lambda: _checked(h, name, term) == {port: ("on", True), 19091: ("on", True)},
               lambda: f"{_checked(h, name, term)}; {evidence(h, term)}")

    # In use for as long as something is connected through it.
    assert _connections(h, name, term) == {port: 0, 19091: None}
    with socket.create_connection(("127.0.0.1", port)):
        pump_until(lambda: _connections(h, name, term)[port] == 1, lambda: evidence(h, term))
    pump_until(lambda: _connections(h, name, term)[port] == 0, lambda: evidence(h, term))

    editor = _open(h.gui, name)
    next(w for w in _walk(editor.rules_list) if isinstance(w, Gtk.Switch)).set_active(False)
    _save(editor)
    assert _checked(h, name, term) == {port: ("on", False), 19091: ("on", True)}


def test_the_check_follows_the_forwards_of_a_terminal(phase14_harness):
    h = phase14_harness
    _check_follows_the_forwards(h, "CheckOwn")

    # Another program has the port, so ssh could not open it.
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        h.add_key_connection("CheckBusy", encrypted=False)
        _add_rule(h, "CheckBusy", LOCAL, {
            "Bind address (optional)": "127.0.0.1",
            "Local Port": str(port),
            "Target Host": "127.0.0.1",
            "Target Port": str(h.openssh.remote_echo_port),
        })
        assert _checked(h, "CheckBusy", _connect(h, "CheckBusy")) == {port: ("off", True)}


def test_the_check_follows_forwards_on_a_shared_login(phase14_harness):
    assert multiplexing_available(), "no shared connection is possible here"
    phase14_harness.gui.window.config.set_setting("ssh.controlmaster", True)
    _check_follows_the_forwards(phase14_harness, "CheckShared")


def test_a_taken_port_does_not_keep_a_sharing_terminal_from_opening(phase14_harness):
    """As plain ssh: the shell opens without the forward."""
    h = phase14_harness
    h.stop_auth_helper()
    assert multiplexing_available(), "no shared connection is possible here"
    h.gui.window.config.set_setting("ssh.controlmaster", True)
    h.add_key_connection("SharedFirst", encrypted=False)
    _connect(h, "SharedFirst")
    with socket.create_server(("127.0.0.1", 0)) as taken:
        h.add_key_connection("SharedBusy", encrypted=False)
        _add_rule(h, "SharedBusy", LOCAL, {
            "Bind address (optional)": "127.0.0.1",
            "Local Port": str(taken.getsockname()[1]),
            "Target Host": "127.0.0.1",
            "Target Port": str(h.openssh.remote_echo_port),
        })
        _connect(h, "SharedBusy")

        # Unless the host asks for the opposite.
        editor = _open(h.gui, "SharedBusy")
        editor.exit_on_forward_failure_row.set_active(True)
        _save(editor)
        term = open_tab(h, h.gui.window.connection_manager.find_connection_by_nickname("SharedBusy"))
        pump_until(lambda: "Address already in use" in (term.last_error_message or ""),
                   lambda: evidence(h, term))
        assert not term.is_connected


def test_remote_rule_reaches_a_service_on_this_computer(phase14_harness, local_service):
    h = phase14_harness
    h.stop_auth_helper()
    service_port, token = local_service
    name = "ForwardRemote"
    h.add_key_connection(name, encrypted=False)
    remote_port = 19090  # the container is this test's own
    _add_rule(h, name, REMOTE, {
        "Remote port": str(remote_port),
        "Destination host": "127.0.0.1",
        "Destination port": str(service_port),
    })

    term = _connect(h, name)
    fetched = h.openssh.exec_in_container(
        "wget", "-q", "-O", "-", f"http://127.0.0.1:{remote_port}/token", timeout=60)
    assert fetched.stdout == token, f"{fetched.stderr}; {evidence(h, term)}"


def test_dynamic_rule_works_as_a_socks_proxy(phase14_harness, server_token):
    h = phase14_harness
    h.stop_auth_helper()
    name = "ForwardDynamic"
    h.add_key_connection(name, encrypted=False)
    port = free_port()
    _add_rule(h, name, DYNAMIC, {"Local port": str(port)})

    term = _connect(h, name)
    assert not _refuses(port), evidence(h, term)
    with _socks5_connect("127.0.0.1", port, "127.0.0.1", h.openssh.remote_echo_port) as sock:
        sock.settimeout(60)
        sock.sendall(b"GET /token HTTP/1.0\r\n\r\n")
        with HTTPResponse(sock) as response:
            response.begin()
            assert response.read().decode() == server_token


def test_the_check_tells_forwards_on_one_port_apart(phase14_harness, tmp_path):
    """On this computer and on the server; and what a shared login has open is
    on, also for a terminal that had to log in by itself."""
    h = phase14_harness
    port = free_port()
    shared = ("ControlMaster auto", f"ControlPath {tmp_path}/cm", "ControlPersist 60")
    here = [f"LocalForward {host}:{port} 127.0.0.1:22" for host in ("127.0.0.1", "127.0.0.2")]
    there = [f"RemoteForward {host}:19092 127.0.0.1:22" for host in ("127.0.0.1", "127.0.0.2")]

    def states(name, term):
        return {(item.bind_host, item.bind_port): item.state.value for item in _ask(h, name, term)}

    with socket.create_server(("127.0.0.2", port)):
        _with_rules(h, "OnePort", *here, *there)
        term = _connect(h, "OnePort")
        expected = {("127.0.0.1", port): "on", ("127.0.0.2", port): "off",
                    ("127.0.0.1", 19092): "on", ("127.0.0.2", 19092): "on"}
        pump_until(lambda: states("OnePort", term) == expected,
                   lambda: f"{states('OnePort', term)}; {evidence(h, term)}")

    # The server lets nobody but root have port 22.
    _with_rules(h, "Leaves", *shared, "RemoteForward 19093 127.0.0.1:22",
                "RemoteForward 22 127.0.0.1:22")
    first, second = _connect(h, "Leaves"), _connect(h, "Leaves")
    expected = {("", 19093): "on", ("", 22): "off"}
    for term in (first, second):
        pump_until(lambda: states("Leaves", term) == expected,
                   lambda: f"{states('Leaves', term)}; {evidence(h, term)}")
