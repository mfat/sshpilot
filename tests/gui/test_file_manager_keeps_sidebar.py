"""Opening the file manager leaves a docked sidebar alone when the loaded
panes fit beside it: a pane that is still opening must not ask for more room
than it needs a moment later."""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def test_opening_files_does_not_flash_the_sidebar(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    split = win.split_view
    assert not split.get_collapsed()

    states = []
    original = split._set_collapsed_state

    def record(collapsed):
        states.append((collapsed, split._content_side_min()))
        original(collapsed)

    split._set_collapsed_state = record
    controller = h.open_file_manager(h.add_password_connection("P14KEEP"))
    toolbars = [p.toolbar for p in (controller._left_pane, controller._right_pane)]
    h.pump_until(lambda: all(t.get_width() > 0 for t in toolbars),
                 timeout=10, label="panes laid out")
    h.pump(1000)

    # The case under test: narrow panes that do fit beside the sidebar.
    assert all(t.is_compact() for t in toolbars)
    assert not split.get_collapsed()
    assert states and not any(collapsed for collapsed, _min in states), states
