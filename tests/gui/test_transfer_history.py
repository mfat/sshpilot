"""Finished transfers stay in a Files tab's list until cleared (or the tab
closes); the strip under the panes says "Transfers complete" only briefly."""
from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


class _Transfer:
    def __init__(self):
        self.state = "running"

    def snapshot(self):
        return {"state": self.state, "title": "file", "fraction": 0.5}

    def remaining_seconds(self):
        return 30

    def cancel(self):
        pass

    def discard(self):
        pass


@pytest.fixture
def listed():
    """An indicator in panel mode (the panel closed) with two transfers that
    ran long enough to be listed, and the strip that follows it."""
    from sshpilot.file_manager.transfer_indicator import TransferIndicator, TransferStrip

    indicator = TransferIndicator(on_details=lambda _t: None, panel_mode=True)
    indicator.set_panel_open_query(lambda: False)
    strip = TransferStrip(on_open_panel=lambda: None)
    transfers = [_Transfer(), _Transfer()]
    for transfer in transfers:
        indicator.add(transfer)
    for row in indicator._rows:
        row.started -= 10
    indicator._refresh()
    try:
        yield indicator, strip, transfers
    finally:
        indicator.shutdown()


def _age_finished(indicator, seconds):
    for row in indicator._rows:
        if row.finished_at is not None:
            row.finished_at -= seconds


def test_finished_transfers_stay_while_the_panel_is_closed(listed):
    indicator, strip, transfers = listed
    transfers[0].state = "done"
    transfers[1].state = "cancelled"
    indicator._refresh()
    _age_finished(indicator, 60)
    indicator._refresh()
    assert [row.last_state for row in indicator.shown_rows()] == ["cancelled", "done"]
    # Clear Finished empties it.
    indicator.clear_finished()
    assert indicator.shown_rows() == []


def test_the_strip_says_complete_only_for_a_few_seconds(listed):
    indicator, strip, transfers = listed
    for transfer in transfers:
        transfer.state = "done"
    indicator._refresh()
    strip.update(indicator, panel_open=False)
    assert strip.get_reveal_child()
    assert strip._title.get_text() == "Transfers complete"

    _age_finished(indicator, 5)
    indicator._refresh()
    strip.update(indicator, panel_open=False)
    assert not strip.get_reveal_child()
    # The ticks stop once nothing is left to time.
    assert not indicator.recently_finished()
    assert len(indicator.shown_rows()) == 2


def test_a_failure_still_keeps_the_strip_up(listed):
    indicator, strip, transfers = listed
    transfers[0].state = "failed"
    transfers[1].state = "done"
    indicator._refresh()
    _age_finished(indicator, 60)
    indicator._refresh()
    strip.update(indicator, panel_open=False)
    assert strip.get_reveal_child()
    assert strip._title.get_text() == "Transfer failed"
