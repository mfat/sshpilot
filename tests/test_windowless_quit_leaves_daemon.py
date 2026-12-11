"""ANT-2026-GLWREOJ8: a launch that never opened a window stops no daemon.

A refused CLI destination exits before the window exists; on_shutdown then
force-stopped the user's resident daemon and every session it held for
sshpilot-cli or the MCP server.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest

from sshpilot.main import SshPilotApplication


def _app(window=None, selection=None):
    app = SshPilotApplication.__new__(SshPilotApplication)
    app.window = window
    app._api_client_selection = selection
    app._api_client_bridge = None
    app._config_handler = None
    app.config = None
    app.get_windows = list
    app.clear_api_event_subscription = lambda: None
    app._update_accelerators_enabled_flag = lambda: None
    app._stop_daemon_for_quit = mock.Mock()
    return app


def test_windowless_shutdown_leaves_the_daemon_alone():
    app = _app()
    SshPilotApplication.on_shutdown(app, app)
    app._stop_daemon_for_quit.assert_not_called()


@pytest.mark.parametrize(
    "window, selection",
    [
        (SimpleNamespace(client=mock.Mock(), _daemon_shutdown_intent=None), None),
        (SimpleNamespace(client=None, _daemon_shutdown_intent=None), None),
        (None, SimpleNamespace(client=None, daemon_process=None)),
    ],
)
def test_a_quit_that_touched_a_daemon_still_stops_it(window, selection):
    app = _app(window, selection)
    SshPilotApplication.on_shutdown(app, app)
    app._stop_daemon_for_quit.assert_called_once()
