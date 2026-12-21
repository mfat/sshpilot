"""The header buttons name their shortcut from the start, before any change.

Its own file and app: a test that changes a shortcut refreshes the tooltips
and would hide a wrong one at startup.
"""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def test_tooltips_right_after_startup(phase14_harness):
    app, win = phase14_harness.gui.app, phase14_harness.gui.window
    for button, action, name in (
        (win._broadcast_toggle_btn, "broadcast-command", "Broadcast Command"),
        (win._cmd_blocks_toggle_btn, "toggle-command-blocks", "Command Snippets"),
    ):
        [accel] = app.get_effective_shortcuts(action)
        _ok, keyval, mods = Gtk.accelerator_parse(accel)
        label = Gtk.accelerator_get_label(keyval, mods)
        assert button.get_tooltip_text() == f"{name} ({label})"
