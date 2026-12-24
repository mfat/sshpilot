"""The shell's folder and commands, followed in a real SSH tab.

A shell without integration scripts is enough: the test types the ``printf``
that such a script would run, so the reports travel the whole way (sshd,
daemon, window) on every terminal backend.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_shell_reports_in_tabs.py
"""

from __future__ import annotations

import re

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import open_tab, prove_session_shell, type_into, wait_for
from tests.gui.test_terminal_backends import PARAMS, _assert_backend, _select_backend

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _report(h, term, *codes: str) -> None:
    for code in codes:
        type_into(h, term, f"printf '\\033]{code}\\007'\n")


def _until(h, predicate, label: str) -> None:
    h.pump_until(predicate, timeout=60.0, label=label)


def _ssh_tab(h, monkeypatch, name: str):
    _select_backend(h, name, monkeypatch)
    h.stop_auth_helper()
    conn = h.add_key_connection(
        f"Reports{name.title().replace('.', '').replace('-', '')}", encrypted=False)
    term = open_tab(h, conn)
    _assert_backend(h, term, name)
    prove_session_shell(h, term, label=f"SSH ({name})")
    return term


@pytest.mark.parametrize("name", PARAMS)
def test_folder_and_commands_of_an_ssh_tab(phase14_harness, monkeypatch, name):
    h = phase14_harness
    win = h.gui.window
    term = _ssh_tab(h, monkeypatch, name)
    # bash's own title names this computer; only the reports below count here.
    monkeypatch.setattr("sshpilot.terminal_shell_reports._TITLE_HOST_RE", re.compile("(?!)"))
    term._reset_shell_reports()

    folder = term.get_current_remote_directory
    _report(h, term, "7;file://web/srv/app")
    _until(h, lambda: folder() == "/srv/app", "folder reported")
    _report(h, term, "7;file://db/var/lib")
    _until(h, lambda: folder() is None, "another machine's folder is not used")
    _report(h, term, "7;file://web/srv/app")
    _until(h, lambda: folder() == "/srv/app", "back on the first machine")

    assert not term.is_command_running()
    _report(h, term, "133;C")
    _until(h, term.is_command_running, "command running")

    # Closing the tab says so; cancelling keeps it.
    page = win._page_for_child(term)
    win.tab_view.close_page(page)
    _until(h, lambda: win.get_visible_dialog() is not None, "close dialog")
    dialog = win.get_visible_dialog()
    assert dialog.get_body().startswith("A command is still running.")
    dialog.close()  # Escape
    _until(h, lambda: win.get_visible_dialog() is None, "close dialog gone")
    assert win._page_for_child(term) is page

    # It ends while another tab is in front, first with the window in use.
    monkeypatch.setattr(type(win), "_COMMAND_NOTICE_SECONDS", 0)
    toasts, notices = [], []
    app = win.get_application()
    monkeypatch.setattr(win, "toast_overlay", type("Overlay", (), {
        "add_toast": staticmethod(toasts.append)})())
    monkeypatch.setattr(app, "send_notification", lambda *args: notices.append(args))
    other = win.tab_view.append(Gtk.Label(label="other"))
    win.tab_view.set_selected_page(other)
    monkeypatch.setattr(win, "is_active", lambda: True)
    _report(h, term, "133;D;1")
    _until(h, lambda: toasts, "toast")
    assert toasts[0].get_title() == f"Command failed in {page.get_title()}"
    assert page.get_needs_attention() and not notices
    toasts[0].emit("button-clicked")
    _until(h, lambda: win.tab_view.get_selected_page() is page, "tab shown")
    assert not page.get_needs_attention()

    # Then with the window in the background; the notice opens the tab.
    win.tab_view.set_selected_page(other)
    monkeypatch.setattr(win, "is_active", lambda: False)
    _report(h, term, "133;C", "133;D;0")
    _until(h, lambda: notices, "desktop notification")
    assert len(toasts) == 1
    app.activate_action("show-terminal", GLib.Variant("s", term.session_id))
    _until(h, lambda: win.tab_view.get_selected_page() is page, "tab shown again")

    # A program's own notification, led by the tab's name; the next at once is dropped.
    monkeypatch.setattr(type(win), "_PROGRAM_NOTICE_SECONDS", 3600)
    win.tab_view.set_selected_page(other)
    monkeypatch.setattr(win, "is_active", lambda: True)
    _report(h, term, "9;<b>Build</b> done {x}", "9;again")
    _until(h, lambda: len(toasts) == 2, "the program's toast")
    assert toasts[1].get_title() == f"{page.get_title()}: <b>Build</b> done {{x}}"
    win.tab_view.set_selected_page(page)
    assert not page.get_needs_attention()

    # The bell only marks the tab.
    win.tab_view.set_selected_page(other)
    type_into(h, term, "printf '\\a'\n")
    _until(h, page.get_needs_attention, "tab marked by the bell")
    win.tab_view.set_selected_page(page)

    # In front of the user, nothing is announced.
    term._program_notice_at = None
    _report(h, term, "133;C", "133;D;0", "9;seen")
    type_into(h, term, "echo END_$((6*7))\n")
    wait_for(h, term, "END_42")
    assert (len(toasts), len(notices)) == (2, 1)
    assert not page.get_needs_attention()
    win.tab_view.close_page(other)


def test_jump_between_commands_on_gtkghostty(phase14_harness, monkeypatch):
    h = phase14_harness
    term = _ssh_tab(h, monkeypatch, "gtkghostty")
    app = h.gui.window.get_application()
    assert not term.can_jump_between_commands()
    # A prompt that marks itself, as an integration script sets it up.
    type_into(h, term, "PS1='\\[\\033]133;A\\007\\]MARK$ '\n")
    _until(h, term.can_jump_between_commands, "prompt mark seen")
    for name in ("FIRST", "SECOND"):
        type_into(h, term, f"echo {name}; seq 1 200; echo {name}_$((6*7))\n")
        wait_for(h, term, f"{name}_42")

    position = term.backend.view.get_vadjustment().get_value
    h.pump_until(lambda: position() > 300, timeout=60.0, label="at the newest output")
    bottom = position()
    app.activate_action("previous-command", None)
    _until(h, lambda: position() < bottom, "jumped to the second command")
    second = position()
    app.activate_action("previous-command", None)
    _until(h, lambda: position() < second, "jumped to the first command")
    app.activate_action("next-command", None)
    _until(h, lambda: position() == second, "and back")
