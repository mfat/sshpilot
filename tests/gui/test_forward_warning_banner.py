"""The amber banner of a terminal that works: what ssh warned about.

ssh's own warning goes to the app's log, not to the terminal, so without the
banner nobody is told. Real app, real sshd, a port another program has.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_forward_warning_banner.py
"""
from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import evidence, open_tab, prove_session_shell
from tests.waiting import pump_for, pump_until

requires_gui()

pytestmark = pytest.mark.gui

REASON = "Address already in use"


def _connection(h, name: str, *rules: str):
    """A connection with these lines in its Host block."""
    h.stop_auth_helper()
    h.add_key_connection(name, encrypted=False)
    from sshpilot.api.models.daemon import OperationMode

    mode = h.daemon_client.get_operation_mode()
    files = mode.isolated_files if mode.active_mode == OperationMode.ISOLATED else mode.default_files
    config = Path(files.root_config_path)
    lines = config.read_text().splitlines()
    at = next(i for i, line in enumerate(lines) if line.split() == ["Host", name])
    lines[at + 1:at + 1] = [f"    {rule}" for rule in rules]
    config.write_text("\n".join(lines) + "\n")
    return h.gui.window.connection_manager.find_connection_by_nickname(name)


def _shown(term) -> bool:
    return term.disconnected_revealer.get_reveal_child()


def _warned(term) -> bool:
    return _shown(term) and term.disconnected_banner.has_css_class("warning-toolbar")


def _connect(h, connection):
    term = open_tab(h, connection)
    prove_session_shell(h, term, label=connection.nickname)
    return term


@pytest.fixture
def taken_port():
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def test_a_taken_port_is_an_amber_warning_and_a_failure_still_wins(phase14_harness, taken_port):
    h = phase14_harness
    term = _connect(h, _connection(
        h, "Warned", f"LocalForward 127.0.0.1:{taken_port} 127.0.0.1:22"))
    pump_until(lambda: _warned(term), lambda: evidence(h, term))
    assert term.disconnected_banner_label.get_text() == (
        f"bind [127.0.0.1]:{taken_port}: {REASON}")
    assert term.disconnected_banner.has_css_class("error-toolbar") is False
    assert not term.reconnect_button.get_visible() and term.error_details_button.get_visible()
    assert not term.known_hosts_button.get_visible()
    assert term.is_connected
    assert f"bind [127.0.0.1]:{taken_port}: {REASON}" in term._banner_warning

    # A prompt sets the title, which hides the red banner of a connected tab.
    h.emit_terminal_input("printf '\\033]0;a title\\007'\n", term)
    pump_for(0.5)
    assert _warned(term)

    # The session is lost: red, with Reconnect.
    h.emit_terminal_input("kill -9 $PPID\n", term)
    pump_until(lambda: _shown(term) and not _warned(term), lambda: evidence(h, term))
    assert term.disconnected_banner.has_css_class("error-toolbar")
    assert term.reconnect_button.get_visible()
    # The taken port is not why.
    assert REASON not in term.disconnected_banner_label.get_text()
    assert "Connection to 127.0.0.1 closed by remote host." in (
        term.disconnected_banner_label.get_text())
    assert REASON not in term._format_error_detail()


def test_dismiss_closes_the_warning_and_leaves_the_terminal(phase14_harness, taken_port):
    h = phase14_harness
    term = _connect(h, _connection(
        h, "Dismissed", f"LocalForward 127.0.0.1:{taken_port} 127.0.0.1:22",
        "RemoteForward 22 127.0.0.1:22"))
    pump_until(lambda: _warned(term) and "listen port 22" in term.disconnected_banner_label.get_text(),
               lambda: evidence(h, term))
    assert term.disconnected_banner_label.get_text() == (
        f"bind [127.0.0.1]:{taken_port}: {REASON}\n"
        "Warning: remote port forwarding failed for listen port 22")
    term.dismiss_button.emit("clicked")
    assert not _shown(term) and term.is_connected


def test_a_second_terminal_is_not_warned_of_what_the_first_has_open(phase14_harness):
    h = phase14_harness
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    connection = _connection(h, "Twice", f"LocalForward 127.0.0.1:{port} 127.0.0.1:22")
    first, second = _connect(h, connection), _connect(h, connection)
    pump_for(2)                                  # the report comes within a second
    assert not _shown(first) and not _shown(second)


def test_ssh_s_other_warnings_are_shown_in_its_own_words(phase14_harness, tmp_path, taken_port):
    """A key others can read, said before the login, together with a forward
    that failed after it."""
    h = phase14_harness
    key = tmp_path / "open_key"
    key.write_bytes(h.openssh.plain_key_path.read_bytes())
    key.chmod(0o644)
    term = _connect(h, _connection(
        h, "OtherWarnings", f"IdentityFile {key}",
        f"LocalForward 127.0.0.1:{taken_port} 127.0.0.1:22"))
    expected = [
        f"Permissions 0644 for '{key}' are too open.",
        f"bind [127.0.0.1]:{taken_port}: {REASON}",
    ]
    pump_until(lambda: term.disconnected_banner_label.get_text().splitlines() == expected,
               lambda: f"{term.disconnected_banner_label.get_text()!r} {evidence(h, term)}")
    assert _warned(term) and term.is_connected
    assert "This private key will be ignored." in term._banner_warning
    assert f"bind [127.0.0.1]:{taken_port}: {REASON}" in term._banner_warning


def test_a_terminal_that_does_not_join_a_shared_connection_says_so(phase14_harness, tmp_path):
    h = phase14_harness
    connection = _connection(
        h, "NotJoined", "ControlMaster yes", f"ControlPath {tmp_path}/cm")
    first = _connect(h, connection)
    second = _connect(h, connection)
    pump_until(lambda: _warned(second), lambda: evidence(h, second))
    assert second.disconnected_banner_label.get_text() == (
        f"ControlSocket {tmp_path}/cm already exists, disabling multiplexing")
    assert not _shown(first)


@pytest.mark.parametrize("strict", ["no", "yes"], ids=["warned", "refused"])
def test_a_changed_host_key_offers_the_known_hosts_editor(phase14_harness, tmp_path, strict):
    """ssh goes on with a warning, or gives up: both banners have the button."""
    from gi.repository import Gtk

    from sshpilot.known_hosts_editor import KnownHostsEditorWindow

    h = phase14_harness
    other = h.openssh.plain_key_path.with_name(h.openssh.plain_key_path.name + ".pub").read_text()
    # The app's own setting comes before the host's line.
    h.gui.window.config.set_setting("ssh.strict_host_key_checking", strict)
    known = tmp_path / "known_hosts"
    known.write_text(f"[127.0.0.1]:{h.openssh.port} {other}")
    connection = _connection(
        h, "Changed", f"UserKnownHostsFile {known}", f"StrictHostKeyChecking {strict}")
    term = open_tab(h, connection)
    pump_until(lambda: _shown(term), lambda: evidence(h, term))
    assert _warned(term) is (strict == "no")
    text = term.disconnected_banner_label.get_text()
    assert ("REMOTE HOST IDENTIFICATION HAS CHANGED" if strict == "no"
            else "Host key verification failed") in text
    assert term.known_hosts_button.get_visible()

    def editors():
        return [w for w in Gtk.Window.list_toplevels()
                if isinstance(w, KnownHostsEditorWindow) and w.get_visible()]

    term.known_hosts_button.emit("clicked")
    pump_until(editors)
    for window in editors():
        window.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_key_file_that_cannot_be_read_is_skipped_not_the_end(phase14_harness, tmp_path):
    """ssh tries the next key, and logs in with it."""
    h = phase14_harness
    good, key = h.openssh.plain_key_path, tmp_path / "locked"
    for ending in ("", ".pub"):
        (tmp_path / f"locked{ending}").write_bytes(Path(f"{good}{ending}").read_bytes())
    key.chmod(0)
    term = _connect(h, _connection(h, "LockedKey", f"IdentityFile {key}"))
    pump_until(lambda: _warned(term), lambda: evidence(h, term))
    assert term.disconnected_banner_label.get_text() == f'Load key "{key}": Permission denied'


def test_a_server_that_stops_answering_is_named_as_the_reason(phase14_harness):
    h = phase14_harness
    term = _connect(h, _connection(
        h, "Silent", "ServerAliveInterval 1", "ServerAliveCountMax 2"))
    # Its side of the connection stays open, and says nothing more.
    frozen = h.openssh.exec_in_container("sh", "-c", "pkill -STOP sshd", timeout=60)
    assert frozen.returncode == 0, frozen.stderr
    pump_until(lambda: _shown(term), lambda: evidence(h, term))
    assert not _warned(term)
    assert "Timeout, server 127.0.0.1 not responding." in (
        term.disconnected_banner_label.get_text())


def test_a_listen_name_or_socket_file_that_fails_is_shown(phase14_harness, tmp_path):
    h = phase14_harness
    taken = tmp_path / "taken"
    taken.write_text("not a socket")
    term = _connect(h, _connection(
        h, "NoPort", "LocalForward no-such-name.invalid:18777 127.0.0.1:22",
        f"LocalForward {taken} 127.0.0.1:22", "RemoteForward /none/s 127.0.0.1:22"))
    pump_until(lambda: len(term.disconnected_banner_label.get_text().splitlines()) == 3,
               lambda: f"{term.disconnected_banner_label.get_text()!r} {evidence(h, term)}")
    assert _warned(term)
    name, file, remote = term.disconnected_banner_label.get_text().splitlines()
    assert name.startswith("channel_setup_fwd_listener_tcpip: getaddrinfo(no-such-name.invalid): ")
    assert file == f"unix_listener: cannot bind to path {taken}: {REASON}"
    assert remote == "Warning: remote port forwarding failed for listen path /none/s"


def test_a_shared_login_warns_only_the_terminal_that_asked(phase14_harness, tmp_path, taken_port):
    """ssh writes the failure to the log of the terminal that carries the login."""
    h = phase14_harness
    shared = ("ControlMaster auto", f"ControlPath {tmp_path}/cm", "ControlPersist 60")
    first = _connect(h, _connection(h, "Carrier", *shared))
    second = _connect(h, _connection(
        h, "Joins", *shared, f"LocalForward 127.0.0.1:{taken_port} 127.0.0.1:22"))
    pump_until(lambda: _warned(second), lambda: evidence(h, second))
    pump_for(2)                                  # a report comes within a second
    assert not _shown(first), first.disconnected_banner_label.get_text()


def test_a_second_terminal_is_not_warned_of_a_socket_file_the_first_has(phase14_harness, tmp_path):
    h = phase14_harness
    connection = _connection(h, "SocketTwice", f"LocalForward {tmp_path}/s 127.0.0.1:22")
    first, second = _connect(h, connection), _connect(h, connection)
    pump_for(2)
    assert not _shown(first) and not _shown(second)
