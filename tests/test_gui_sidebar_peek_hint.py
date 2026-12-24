"""Starts with a hidden sidebar explain the hover reveal until dismissed.

Opt-in only: scripts/run-gui-tests.sh tests/test_gui_sidebar_peek_hint.py
"""

import pytest

from tests._gui_harness import requires_gui  # the `gui` fixture comes from conftest
from tests.waiting import pump_until

requires_gui()

pytestmark = pytest.mark.gui


def test_hint_shows_each_start_until_dont_show_again(gui):
    from sshpilot import sidebar_peek_hint

    window, config = gui.window, gui.window.config
    key = sidebar_peek_hint.HINT_DISMISSED_KEY
    old_dismissed = config.get_setting(key, False)
    try:
        config.set_setting(key, False)
        window._apply_sidebar_visible(True)
        assert sidebar_peek_hint.show_if_needed(window) is None, 'sidebar is visible'

        window._apply_sidebar_visible(False)
        window.update_headerbar_buttons()
        assert pump_until(lambda: window.sidebar_toggle_button.get_mapped())
        popover = sidebar_peek_hint.show_if_needed(window)
        assert popover is not None
        assert pump_until(popover.get_visible)
        assert popover.get_parent() is window.sidebar_toggle_button

        popover.popdown()  # Got It / click away: comes back next start
        assert pump_until(lambda: popover.get_parent() is None), 'popover not cleaned up'
        assert not config.get_setting(key)

        popover = sidebar_peek_hint.show_if_needed(window)
        assert popover is not None, 'shown again on the next start'
        assert pump_until(popover.get_visible)
        popover.dont_show_button.emit('clicked')
        assert pump_until(lambda: popover.get_parent() is None)
        assert config.get_setting(key) is True
        assert sidebar_peek_hint.show_if_needed(window) is None, 'dismissed for good'
    finally:
        config.set_setting(key, old_dismissed)
        window._apply_sidebar_visible(True)
