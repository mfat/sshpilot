"""A connection row's hover buttons take room only while the row is hovered.

Opt-in only: scripts/run-gui-tests.sh tests/test_gui_sidebar_row_hover.py
"""

from types import SimpleNamespace

import pytest

from tests._gui_harness import requires_gui  # the `gui` fixture comes from conftest

requires_gui()

pytestmark = pytest.mark.gui

LONG_NAME = "a-rather-long-connection-name-for-one-row"


@pytest.mark.parametrize("dashboard", [False, True])
def test_hover_buttons_cost_nothing_at_rest(gui, dashboard):
    from gi.repository import Gtk
    from sshpilot.sidebar import ConnectionRow

    config = gui.window.config
    keys = {
        'ui.sidebar_show_file_manager_button': True,
        'ui.sidebar_show_dashboard_button': dashboard,
    }
    saved = {k: config.get_setting(k, v) for k, v in keys.items()}
    host = None
    try:
        for key, value in keys.items():
            config.set_setting(key, value)
        connection = SimpleNamespace(
            nickname=LONG_NAME, display_name=LONG_NAME, protocol='ssh',
            hostname='example.test', host='example.test', username='me', port=22,
            forwarding_rules=[], is_connected=False)
        row = ConnectionRow(
            connection, gui.window.group_manager, config,
            file_manager_callback=lambda _c: None,
            dashboard_callback=lambda _c: None)
        listbox = Gtk.ListBox()
        listbox.append(row)
        host = Gtk.Window(child=listbox, default_width=300, default_height=200)
        host.present()
        gui.pump(300)

        def state():
            return SimpleNamespace(
                name=row.nickname_label.get_width(),
                height=row.get_height(),
                minimum=row.measure(Gtk.Orientation.HORIZONTAL, -1)[0],
                files=row.file_manager_button.get_mapped(),
                dashboard=row.dashboard_button.get_mapped())

        row._reveal_hover_actions(False)
        gui.pump(200)
        rest = state()
        row._reveal_hover_actions(True)
        gui.pump(200)
        hovered = state()
        row._reveal_hover_actions(False)
        gui.pump(200)
        after = state()

        assert (rest.files, rest.dashboard) == (False, False)
        assert (hovered.files, hovered.dashboard) == (True, dashboard)
        buttons = row.file_manager_button.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        assert rest.name >= hovered.name + buttons, (rest, hovered)
        # The sidebar's floor is measured from its rows, so neither may move.
        assert hovered.minimum == rest.minimum, (rest, hovered)
        assert hovered.height == rest.height, (rest, hovered)
        assert after == rest
    finally:
        if host is not None:
            host.destroy()
        for key, value in saved.items():
            config.set_setting(key, value)
