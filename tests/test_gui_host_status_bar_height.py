"""Real window: the status bar lines up with the toolbar beside it."""

import pytest

pytestmark = pytest.mark.gui


def test_the_bar_is_as_tall_as_the_connection_list_toolbar(gui):
    bar = gui.window.host_status_bar
    bar._stop_timer()
    bar.set_visible(True)
    gui.pump(400)
    assert bar.get_height() == gui.window._sidebar_toolbar_clip.get_height()
