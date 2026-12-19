"""Hide Sidebar When a Tab Opens covers every kind of tab, not only
terminals: opening a Files tab hides it too."""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def test_a_files_tab_hides_the_sidebar(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    win.config.set_setting("ui.sidebar_on_terminal_open", "hide")
    win._apply_sidebar_visible(True)
    h.pump(500)
    assert win._sidebar_shown()
    conn = h.add_password_connection("P14SIDEBAR")
    h.open_file_manager(conn)
    h.pump_until(lambda: not win._sidebar_shown(), timeout=5, label="sidebar hidden")
