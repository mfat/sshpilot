"""The connection editor says that a changed forward stays on, and until when.

Real app, real sshd, a terminal whose shared connection holds the forward.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_forward_stays_banner.py
"""
from __future__ import annotations

import shutil
import socket
import tempfile
from pathlib import Path

import pytest

from sshpilot.ssh_multiplex import expire_all_masters, multiplexing_available
from tests._gui_editor import _editors, _open, _opened_by, _press, _rule_rows, _walk
from tests._gui_harness import requires_gui
from tests.daemon.phase10_helpers import free_port
from tests.gui.test_forward_warning_banner import _connection
from tests.gui.test_shared_login_users import _Login
from tests.waiting import pump_until

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


@pytest.fixture
def tmp_path():
    """Short: pytest's own is too long a place for the sockets."""
    path = Path(tempfile.mkdtemp(prefix="sp-", dir="/tmp"))
    yield path
    expire_all_masters(background=False, mode="exit")
    shutil.rmtree(path, ignore_errors=True)


def _said(editor) -> str:
    banner = getattr(editor, "_forward_stays_banner", None)
    return banner.get_title() if banner is not None and banner.get_revealed() else ""


def _forwarding_page(h, name):
    """The editor on its Port Forwarding page, with the rule in the file: the
    app reads the file again a moment after it changed."""
    pump_until(lambda: h.daemon_client.get_connection_editor(name).forwarding_rules)
    editor = _open(h.gui, name)
    editor.select_page("forwarding")
    return editor


def _switch(editor):
    return next(w for w in _walk(editor.rules_list) if isinstance(w, Gtk.Switch))


def _answers(editor):
    """Until the daemon has answered the last change."""
    done = []
    editor.parent_window.client_bridge.submit(
        lambda: None, on_success=done.append, on_error=done.append)
    pump_until(lambda: done)


def _close(editor):
    editor.close()
    pump_until(lambda: editor not in _editors())


def test_a_changed_forward_is_said_to_stay_until_all_is_closed(phase14_harness):
    h = phase14_harness
    assert multiplexing_available(), "no shared connection is possible here"
    h.gui.window.config.set_setting("ssh.controlmaster", True)
    port = free_port()
    login = _Login(h, _connection(h, "Stays", f"LocalForward 127.0.0.1:{port} 127.0.0.1:22"))

    # Nothing is open: there is nothing to say.
    editor = _forwarding_page(h, "Stays")
    _switch(editor).set_active(False)
    _answers(editor)
    assert _said(editor) == ""
    _close(editor)

    login.terminal()
    login.until(open=True, terminals=1)
    editor = _forwarding_page(h, "Stays")
    assert _said(editor) == ""
    _switch(editor).set_active(False)
    pump_until(lambda: _said(editor))
    first, second = _said(editor).splitlines()
    assert first == ("Connection sharing is on. Forwards you turn off, change or delete stay on "
                     "until 1 minute after everything using this host is closed.")
    assert second.startswith("Open now: 1 terminal")
    # It is true: the forward is only told about, not touched.
    socket.create_connection(("127.0.0.1", port)).close()

    # Only on the page it is about.
    editor.select_page("connection")
    assert _said(editor) == ""
    editor.select_page("forwarding")
    assert _said(editor)

    _switch(editor).set_active(True)              # undone
    pump_until(lambda: not _said(editor))

    # Another destination: the open forward still leads to the old one.
    rule_editor = _opened_by(lambda: _press(editor.rules_list, "Edit Rule"), "Edit Rule")
    _kind, rows = _rule_rows(rule_editor)
    rows["Target Port"].set_text("2222")
    _press(rule_editor, "Save")
    pump_until(lambda: _said(editor))

    _press(editor.rules_list, "Delete Rule")
    _answers(editor)
    assert _said(editor)
    _close(editor)


def test_a_terminal_with_a_login_of_its_own_is_not_warned_about(phase14_harness):
    """The forward ends with that terminal; there is nobody to wait for."""
    h = phase14_harness
    port = free_port()
    login = _Login(h, _connection(h, "Alone", f"LocalForward 127.0.0.1:{port} 127.0.0.1:22"))
    login.terminal()
    editor = _forwarding_page(h, "Alone")
    _switch(editor).set_active(False)
    _answers(editor)
    assert _said(editor) == ""
    _close(editor)
