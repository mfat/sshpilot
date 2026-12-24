"""A progress dialog over work that ends at once still closes.

libadwaita 1.5 (Ubuntu 24.04, where CI runs this) drops a close within the
first milliseconds of ``present()``; the editor's "Saving passwords…" stayed
up for good and the editor behind it never finished its save.
"""

import pytest
from tests.waiting import pump_for, pump_until

pytestmark = pytest.mark.gui


@pytest.mark.parametrize("after", [0, 0.002, 0.005, 0.05])
def test_a_spinner_closed_at_once_closes_and_says_so(gui, after):
    from sshpilot.secret_unlock_dialog import _spinner_dialog

    _set_status, close, dialog = _spinner_dialog(gui.window, "Saving", "…")
    closed = []
    pump_for(after)
    dialog.connect("closed", lambda *_args: closed.append(True))
    close()
    assert pump_until(lambda: bool(closed)), "the dialog never closed"
    pump_for(0.2)
    assert closed == [True]
    assert gui.window.get_visible_dialog() is None
