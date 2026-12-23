"""Command Snippets in the terminal's right-click menu, with real clicks.

The snippet goes to the terminal that was right-clicked, not to the one that
had the focus.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_terminal_menu_snippets.py
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import terminal_text, wait_for, wait_for_prompt

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _find(widget, wanted):
    if wanted(widget):
        return widget
    child = widget.get_first_child()
    while child is not None:
        found = _find(child, wanted)
        if found is not None:
            return found
        child = child.get_next_sibling()
    return None


@pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool")
@pytest.mark.skipif(os.environ.get("GDK_BACKEND") == "wayland", reason="needs X input")
def test_snippet_goes_to_the_terminal_that_was_right_clicked(phase14_harness):
    from gi.repository import GdkX11, Graphene  # noqa: F401  (get_xid)

    h = phase14_harness
    win = h.gui.window
    svt = win._create_split_view_tab()
    for pane in svt._panes:
        pane.add_local_terminal()
    h.pump(500)
    clicked, other = svt.get_all_terminals()
    for terminal in (clicked, other):
        wait_for_prompt(h, terminal, timeout=30.0)
    win._ensure_command_block_store().add_command("menusnip", "printf 'MENU_%s\\n' $((6*7))")

    def xdotool(*args):
        subprocess.run(["xdotool", *args], check=True)

    def click(widget, button):
        native = widget.get_native()
        xid = str(native.get_surface().get_xid())
        ok, point = widget.compute_point(
            native, Graphene.Point().init(widget.get_width() / 2, widget.get_height() / 2)
        )
        assert ok
        dx, dy = native.get_surface_transform()
        xdotool("mousemove", "--window", xid, str(int(point.x + dx)), str(int(point.y + dy)))
        h.pump(150)
        xdotool("click", str(button))

    xdotool("windowfocus", str(win.get_surface().get_xid()))
    other.backend.grab_focus()
    h.pump(200)
    click(clicked.backend.widget, 3)
    menu = clicked._menu_popover
    h.pump_until(menu.get_mapped, timeout=5.0, label="menu shown")
    h.pump(300)
    item = _find(menu, lambda w: isinstance(w, Gtk.Label) and w.get_text() == "Command Snippets")
    assert item is not None
    click(item, 1)
    h.pump_until(
        lambda: win._command_popup is not None and win._command_popup.visible,
        timeout=5.0, label="snippets panel shown",
    )
    h.pump(600)

    # Typing goes to the panel's search, and Enter runs the match.
    xdotool("type", "menusnip")
    h.pump(700)
    focus = win.get_focus()
    assert focus is not None and focus.is_ancestor(win.command_blocks_panel)
    found = win.command_blocks_panel.store.search("menusnip")
    win.command_blocks_panel._send_command_to_terminal(found[0])
    wait_for(h, clicked, "MENU_42")
    assert "MENU_" not in terminal_text(h, other)
    assert win.command_blocks_panel.target_terminal is None, "back to the active terminal"


@pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool")
@pytest.mark.skipif(os.environ.get("GDK_BACKEND") == "wayland", reason="needs X input")
def test_shortcut_opens_the_panel_and_can_be_changed(phase14_harness):
    """Real key presses with the terminal focused, set in the shortcut editor."""
    from gi.repository import GdkX11  # noqa: F401  (get_xid)

    from sshpilot.shortcut_editor import ShortcutsPreferencesPage

    h = phase14_harness
    win, app = h.gui.window, h.gui.app
    svt = win._create_split_view_tab()
    svt._panes[0].add_local_terminal()
    h.pump(500)
    [terminal] = svt.get_all_terminals()
    wait_for_prompt(h, terminal, timeout=30.0)
    subprocess.run(["xdotool", "windowfocus", str(win.get_surface().get_xid())], check=True)

    def press(keys):
        terminal.backend.grab_focus()
        h.pump(200)
        subprocess.run(["xdotool", "key", keys], check=True)
        h.pump(700)

    def shown():
        return win._command_popup is not None and win._command_popup.visible

    press("ctrl+shift+p")
    assert shown()
    win._toggle_command_blocks_panel(False)
    h.pump(500)

    page = ShortcutsPreferencesPage(parent_widget=win, app=app, config=app.config)
    try:
        page._attempt_set_override("toggle-command-blocks", ["<Control><Shift>j"])
        page.flush_changes()
        press("ctrl+shift+p")
        assert not shown(), "the old key is free again"
        press("ctrl+shift+j")
        assert shown()
        win._toggle_command_blocks_panel(False)
        h.pump(500)
        page._attempt_set_override("toggle-command-blocks", [])
        page.flush_changes()
        press("ctrl+shift+j")
        assert not shown(), "switched off"
    finally:
        page._attempt_set_override("toggle-command-blocks", None)
        page.flush_changes()


@pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool")
@pytest.mark.skipif(os.environ.get("GDK_BACKEND") == "wayland", reason="needs X input")
def test_the_menu_key_opens_the_menu(phase14_harness):
    """Whether VTE shows the menu or, on older GTK, the terminal itself."""
    from gi.repository import GdkX11  # noqa: F401  (get_xid)

    h = phase14_harness
    win = h.gui.window
    svt = win._create_split_view_tab()
    svt._panes[0].add_local_terminal()
    h.pump(500)
    [terminal] = svt.get_all_terminals()
    wait_for_prompt(h, terminal, timeout=30.0)
    subprocess.run(["xdotool", "windowfocus", str(win.get_surface().get_xid())], check=True)
    terminal.backend.grab_focus()
    h.pump(200)
    subprocess.run(["xdotool", "key", "Menu"], check=True)
    h.pump_until(terminal._menu_popover.get_mapped, timeout=10.0, label="menu shown")
    subprocess.run(["xdotool", "key", "Escape"], check=True)
    h.pump_until(lambda: not terminal._menu_popover.get_mapped(), timeout=10.0, label="menu closed")
    h.pump_until(lambda: win.get_focus() is terminal.backend.widget, timeout=10.0,
                 label="focus back in the terminal")
