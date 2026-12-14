"""Connection-row status lock lives in ``status_box``, like forwarding badges
in ``indicator_box``. Its width is reserved whenever status is shown, so the
lock appearing on connect never pushes the name or the forwarding badge aside:
an idle row keeps an empty (transparent) slot; preference-off hides the box.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock

from sshpilot.connection_model import ConnectionState


def _row(*, state=ConnectionState.UNKNOWN, show_status=True):
    mod = importlib.import_module('sshpilot.sidebar')
    row = mod.ConnectionRow.__new__(mod.ConnectionRow)
    row.config = SimpleNamespace(
        get_setting=lambda key, default=None: (
            show_status if key == 'ui.sidebar_show_connection_status' else default
        )
    )
    row.connection = SimpleNamespace(nickname='host')
    row.status_box = MagicMock(name='status_box')
    row.status_icon = MagicMock(name='status_icon')
    row._resolve_status = lambda: (state, '')
    row._apply_group_color_style = MagicMock()
    return row, mod


def test_idle_reserves_the_slot_but_draws_nothing():
    row, mod = _row(state=ConnectionState.UNKNOWN)

    mod.ConnectionRow.update_status(row)

    row.status_box.set_visible.assert_called_with(True)
    row.status_icon.set_opacity.assert_called_with(0.0)


def test_idle_slot_hidden_when_status_pref_off():
    row, mod = _row(state=ConnectionState.UNKNOWN, show_status=False)

    mod.ConnectionRow.update_status(row)

    row.status_box.set_visible.assert_called_with(False)


def test_connected_shows_the_status_box():
    row, mod = _row(state=ConnectionState.CONNECTED)

    mod.ConnectionRow.update_status(row)

    row.status_box.set_visible.assert_called_with(True)
    row.status_icon.set_opacity.assert_called_with(1.0)
    row.status_icon.add_css_class.assert_called_with('success')


def test_failed_uses_error_style_class():
    row, mod = _row(state=ConnectionState.FAILED)

    mod.ConnectionRow.update_status(row)

    row.status_box.set_visible.assert_called_with(True)
    row.status_icon.add_css_class.assert_called_with('error')


def test_status_pref_off_hides_the_status_box():
    row, mod = _row(state=ConnectionState.CONNECTED, show_status=False)

    mod.ConnectionRow.update_status(row)

    row.status_box.set_visible.assert_called_with(False)
