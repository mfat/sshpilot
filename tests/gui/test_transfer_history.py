"""Finished transfers stay in the pie's list until cleared (or the Files tab
closes), with the list closed; the pie then shows a check."""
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
    """A pie with two transfers that ran long enough to be listed."""
    from sshpilot.file_manager.transfer_indicator import TransferIndicator

    indicator = TransferIndicator(on_details=lambda _t: None)
    transfers = [_Transfer(), _Transfer()]
    for transfer in transfers:
        indicator.add(transfer)
    for row in indicator._rows:
        row.started -= 10
    indicator._refresh()
    try:
        yield indicator, transfers
    finally:
        indicator.shutdown()


def _age_finished(indicator, seconds):
    for row in indicator._rows:
        if row.finished_at is not None:
            row.finished_at -= seconds


def test_finished_transfers_stay_while_the_list_is_closed(listed):
    indicator, transfers = listed
    assert not indicator.get_popover().get_visible()
    transfers[0].state = "done"
    transfers[1].state = "cancelled"
    indicator._refresh()
    _age_finished(indicator, 60)
    indicator._refresh()
    assert [row.last_state for row in indicator.shown_rows()] == ["cancelled", "done"]
    # The pie stays, with a check, and the ticks stop.
    assert indicator.get_visible()
    assert indicator._status_icon.get_visible() and not indicator._ring.get_visible()
    assert indicator._tick_id is None or indicator._on_tick() is False
    # Clear Finished empties the list and hides the pie.
    indicator.clear_finished()
    assert indicator.shown_rows() == []
    assert not indicator.get_visible()


def test_a_failure_stays_with_retry(listed):
    indicator, transfers = listed
    transfers[0].retry_transfer = lambda: None
    transfers[0].state = "failed"
    transfers[1].state = "done"
    indicator._refresh()
    _age_finished(indicator, 60)
    indicator._refresh()
    failed = [row for row in indicator.shown_rows() if row.last_state == "failed"]
    assert len(failed) == 1 and failed[0].retry.get_visible()
