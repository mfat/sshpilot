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
from sshpilot.ssh_multiplex import expire_all_masters, multiplexing_available
from tests._gui_harness import requires_gui
from tests.daemon.phase10_helpers import free_port
from tests.gui._tab_proof import evidence, open_tab, prove_session_shell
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


def _reconnect_question(h, name: str, terminals: int) -> str:
    """Switch the rule off with *terminals* open; what the app then says."""
    from sshpilot import terminal_manager

    asked = []
    real = terminal_manager.TerminalManager._present_reconnect_prompt

    def note(manager, connection, body=None):
        asked.append(body)

    terminal_manager.TerminalManager._present_reconnect_prompt = note
    try:
        connection = h.gui.window.connection_manager.find_connection_by_nickname(name)
        assert len(h.gui.window.connection_to_terminals[connection]) == terminals
        _switch_rule(h, name, on=False)
        pump_until(lambda: asked, "saving did not offer to reconnect")
    finally:
        terminal_manager.TerminalManager._present_reconnect_prompt = real
    return asked[0]


@pytest.mark.parametrize("sharing", [False, True], ids=["separate", "shared"])
def test_a_rule_switched_off_is_off_after_the_terminals_close(
    phase14_harness, server_token, sharing
):
    h = phase14_harness
    h.stop_auth_helper()
    if sharing:
        assert multiplexing_available(), "no shared connection is possible here"
        h.gui.window.config.set_setting("ssh.controlmaster", True)
    name = "ForwardOff"
    h.add_key_connection(name, encrypted=False)
    port = free_port()
    _add_rule(h, name, LOCAL, {
        "Local Port": str(port),
        "Target Host": "127.0.0.1",
        "Target Port": str(h.openssh.remote_echo_port),
    })
    first = _connect(h, name)
    second = _connect(h, name)
    assert _fetch(port) == server_token

    # The rule belongs to the next terminal; the app says what is still on.
    assert _reconnect_question(h, name, terminals=2) == (
        f"Port {port} stays forwarded until you close all terminals to this server.")
    assert _fetch(port) == server_token

    if sharing:
        _disconnect(h, first)              # the ssh that opened the shared login
        assert _fetch(port) == server_token, "closing one terminal took the other's forward"
        _disconnect(h, second)
    else:
        _disconnect(h, second)
        _disconnect(h, first)
    pump_until(lambda: _refuses(port), "the forward outlived its terminals")

    term = _connect(h, name)
    assert _refuses(port), evidence(h, term)
    if sharing:
        assert _logins(h) == 1, "the shared login ended with its forwards"

    # On again, over the same login, while nothing else is open.
    _disconnect(h, term)
    _switch_rule(h, name, on=True)
    _connect(h, name)
    assert _fetch(port) == server_token


def test_reconnecting_a_shared_terminal_applies_a_rule_switched_off(
    phase14_harness, server_token
):
    """Reconnect replaces the terminal at once, on the same shared login."""
    h = phase14_harness
    h.stop_auth_helper()
    assert multiplexing_available(), "no shared connection is possible here"
    window = h.gui.window
    window.config.set_setting("ssh.controlmaster", True)
    name = "ForwardReconnect"
    h.add_key_connection(name, encrypted=False)
    port = free_port()
    _add_rule(h, name, LOCAL, {
        "Local Port": str(port),
        "Target Host": "127.0.0.1",
        "Target Port": str(h.openssh.remote_echo_port),
    })
    term = _connect(h, name)
    assert _fetch(port) == server_token
    assert _reconnect_question(h, name, terminals=1) == (
        f"Port {port} stays forwarded until you reconnect or close this terminal.")

    before = term._daemon_tab_state.session_id
    window.terminal_manager.reconnect_now(
        window.connection_manager.find_connection_by_nickname(name))
    pump_until(lambda: getattr(term._daemon_tab_state, "session_id", None) not in (None, before))
    prove_session_shell(h, term, label="reconnected")
    assert _refuses(port), evidence(h, term)
    assert _logins(h) == 1, "it logged in again instead of sharing"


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
