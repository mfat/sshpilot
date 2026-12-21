"""Exercise the real window controller without a remote RDP server."""

from unittest.mock import Mock

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def test_connected_rdp_tab_can_leave_fullscreen(phase14_harness, monkeypatch):
    from sshpilot.rdp_tab import RdpTab

    window = phase14_harness.gui.window
    monkeypatch.setattr(RdpTab, "connect_session", lambda self: None)
    monkeypatch.setattr(window.terminal_manager, "record_last_used", Mock())
    connection = Mock(id="fullscreen-test", nickname="Desktop", host="desk.example")
    tab = window.open_rdp_tab(connection, {"host": "desk.example", "display_mode": "fullscreen"})
    assert not window.is_fullscreen_active()
    display = Gtk.Entry()
    tab._overlay.set_child(display)
    tab._display = display
    try:
        tab._on_connected(display)
        assert window.fullscreen_controller.terminal_presentation_active
        assert window.fullscreen_button.get_visible()
        window.fullscreen_button.emit("clicked")
        assert not window.is_fullscreen_active()
    finally:
        tab._display = None
        window.close_rdp_tab(tab)
