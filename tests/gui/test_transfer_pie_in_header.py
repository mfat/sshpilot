"""The file manager's transfer pie sits in the app window's header bar while
its Files tab is in front, and its list opens there."""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


class _Transfer:
    def __init__(self):
        self.state = "running"

    def snapshot(self):
        return {"state": self.state, "title": "big.iso", "fraction": 0.4}

    def remaining_seconds(self):
        return 30

    def cancel(self):
        pass

    def discard(self):
        pass


def test_pie_shows_in_the_header_bar(phase14_harness):
    h = phase14_harness
    conn = h.add_password_connection("P14PIE")
    controller = h.open_file_manager(conn)
    assert controller is not None
    win = h.gui.window
    slot = win._headerbar_transfers_slot
    pie = controller._transfer_indicator

    # The Files tab is in front: its pie is in the header (hidden until a
    # transfer is listed); the bar above the panes and the side panel are gone.
    h.pump_until(lambda: pie.get_parent() is slot, timeout=10, label="pie in header")
    assert not pie.get_visible()
    assert not hasattr(controller, "_transfer_panel")

    transfer = _Transfer()
    pie.add(transfer)
    for row in pie._rows:
        row.started -= 10
    pie._refresh()
    h.pump_until(lambda: pie.get_mapped(), timeout=10, label="pie on screen")
    assert pie.get_parent() is slot and slot.get_visible()
    assert pie._ring.get_visible()

    # Its list opens from the header.
    pie.popup()
    h.pump_until(lambda: pie.get_popover().get_visible(), timeout=5, label="list open")
    assert [row.last_state for row in pie.shown_rows()] == ["running"]
    pie.popdown()

    # Finished: it stays listed, the pie shows a check.
    transfer.state = "done"
    pie._refresh()
    h.pump(300)
    assert pie.get_mapped() and pie._status_icon.get_visible()
    assert [row.last_state for row in pie.shown_rows()] == ["done"]
