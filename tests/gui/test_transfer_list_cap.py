"""The transfers list keeps at most 20 finished transfers, counting the ones
that were still running when a newer one started."""
from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


class _Transfer:
    def __init__(self):
        self.state = "running"

    def snapshot(self):
        snap = {"state": self.state, "title": "file", "fraction": 0.5}
        if self.state == "failed":
            snap["error"] = "Permission denied"
        return snap

    def remaining_seconds(self):
        return 30

    def cancel(self):
        pass

    def discard(self):
        pass


def test_at_most_twenty_finished_transfers_are_kept():
    from sshpilot.file_manager.transfer_indicator import TransferIndicator, _MAX_FINISHED

    indicator = TransferIndicator(on_details=lambda _t: None, panel_mode=True)
    try:
        transfers = []
        for _ in range(_MAX_FINISHED + 2):
            transfer = _Transfer()
            transfers.append(transfer)
            indicator.add(transfer)
        for row in indicator._rows:
            row.started -= 10  # long enough to be listed
        indicator._refresh()
        # They fail after the last one started: the cap applies as they end.
        for transfer in transfers:
            transfer.state = "failed"
        indicator._refresh()
        failed = [row for row in indicator._rows if row.last_state == "failed"]
        assert len(failed) == _MAX_FINISHED
        # The newest are the ones kept.
        assert [row.transfer for row in failed] == list(reversed(transfers))[:_MAX_FINISHED]
    finally:
        indicator.shutdown()
