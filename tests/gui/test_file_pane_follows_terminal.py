"""The file pane below a terminal opens in the terminal's folder.

Real SSH tab, daemon and SFTP. The file pane items are the ones of the
terminal's own right-click menu.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_file_pane_follows_terminal.py
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import open_tab, prove_session_shell, terminal_text, type_into

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui

SHOW, GO, HIDE = "Show File Pane", "Go to This Folder in File Pane", "Hide File Pane"


def _until(h, predicate, label):
    h.pump_until(predicate, timeout=60.0, label=label)


def _labels(widget):
    """The visible labels below *widget*, by text."""
    found = {}
    if isinstance(widget, Gtk.Label) and widget.get_mapped():
        found[widget.get_text()] = widget
    child = widget.get_first_child()
    while child is not None:
        found.update(_labels(child))
        child = child.get_next_sibling()
    return found


def _click(h, widget, button):
    from gi.repository import GdkX11, Graphene  # noqa: F401  (get_xid)

    native = widget.get_native()
    ok, point = widget.compute_point(
        native, Graphene.Point().init(widget.get_width() / 2, widget.get_height() / 2))
    assert ok
    dx, dy = native.get_surface_transform()
    subprocess.run(["xdotool", "mousemove", "--window", str(native.get_surface().get_xid()),
                    str(int(point.x + dx)), str(int(point.y + dy))], check=True)
    h.pump(150)
    subprocess.run(["xdotool", "click", str(button)], check=True)


def _choose(h, term, name, offered):
    """Right-click the terminal, check the file pane items, click *name*."""
    _click(h, term.backend.widget, 3)
    menu = term._menu_popover
    _until(h, menu.get_mapped, "menu shown")
    h.pump(300)
    labels = _labels(menu)
    assert {SHOW, GO, HIDE} & set(labels) == offered
    _click(h, labels[name], 1)
    _until(h, lambda: not menu.get_mapped(), "menu closed")
    h.pump(300)


@pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool")
@pytest.mark.skipif(os.environ.get("GDK_BACKEND") == "wayland", reason="needs X input")
def test_file_pane_opens_and_moves_to_the_terminals_folder(phase14_harness, monkeypatch):
    h = phase14_harness
    win = h.gui.window
    h.stop_auth_helper()
    win.config.set_setting("file_manager.terminal_follows_navigation", True)
    # On the server, which can be a container.
    first, second = "/tmp/sshpilot-pane/first dir", "/tmp/sshpilot-pane/second"
    inner = f"{second}/inner"
    toasts = []
    monkeypatch.setattr(win, "toast_overlay", type("Overlay", (), {
        "add_toast": staticmethod(lambda t: toasts.append(t.get_title()))})())

    conn = h.add_key_connection("FilePaneFolder", encrypted=False)
    term = open_tab(h, conn)
    prove_session_shell(h, term, label="SSH")
    typed = []
    feed = term.feed_child_data_when_shell_ready
    monkeypatch.setattr(term, "feed_child_data_when_shell_ready",
                        lambda data: (typed.append(data), feed(data)))

    def shown():
        return term.get_file_panel()._controller._right_pane._current_path

    def terminal_goes_to(folder):
        type_into(h, term, f"mkdir -p '{folder}/inner' && cd '{folder}' && printf '\\033]7;file://%s%s\\007' \"$HOSTNAME\" '"
                  + folder.replace(" ", "%20") + "'\n")
        _until(h, lambda: term.get_current_remote_directory() == folder, "folder reported")

    terminal_goes_to(first)
    _choose(h, term, SHOW, {SHOW})
    _until(h, lambda: term.has_file_panel() and shown() == first, "pane in first folder")

    terminal_goes_to(second)
    assert shown() == first
    _choose(h, term, GO, {GO, HIDE})
    _until(h, lambda: shown() == second, "pane in second folder")
    h.pump(500)
    assert typed == [], "the pane followed the terminal; no cd goes back"
    assert toasts == []

    # Browsing in the pane still moves the terminal, as the setting says.
    controller = term.get_file_panel()._controller
    controller._right_pane.emit("path-changed", inner)
    _until(h, lambda: shown() == inner, "browsed")
    assert typed == [f" cd {inner}\n".encode()]

    # Unknown folder: the open pane stays; a new one starts at home.
    term._reset_shell_reports()
    monkeypatch.setattr(term, "get_current_remote_directory", lambda: None)
    typed.clear()
    _choose(h, term, GO, {GO, HIDE})
    assert len(toasts) == 1 and shown() == inner
    _choose(h, term, HIDE, {GO, HIDE})
    _until(h, lambda: not term.has_file_panel(), "pane hidden")
    _choose(h, term, SHOW, {SHOW})
    _until(h, lambda: term.has_file_panel() and shown() is not None, "pane at home")
    assert shown() not in (first, second, inner)
    assert toasts == ["Could not find the terminal's current folder"] * 2
    h.pump(500)
    assert typed == []
    assert "command not found" not in terminal_text(h, term)
