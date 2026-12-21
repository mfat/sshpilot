"""Tests for modal dialog parent resolution (Wayland stacking)."""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

import pytest

if "cairo" not in sys.modules:
    sys.modules["cairo"] = types.ModuleType("cairo")

from sshpilot.window import resolve_app_modal_parent


class MainWindow:
    pass


class FileManagerWindow:
    pass


def test_resolve_app_modal_parent_prefers_application_window():
    main = MainWindow()
    app = MagicMock()
    app.window = main
    app.get_windows.return_value = [main]

    widget = MagicMock()
    widget.get_application.return_value = app

    assert resolve_app_modal_parent(widget) is main


def test_resolve_app_modal_parent_falls_back_to_transient_for():
    fm = FileManagerWindow()
    main = MainWindow()

    app = MagicMock()
    app.window = None
    app.get_windows.return_value = [fm, main]
    app.get_active_window.return_value = fm

    widget = MagicMock()
    widget.get_application.return_value = app
    widget._embedded_parent = None
    widget.get_transient_for.return_value = main
    widget.get_root.return_value = fm

    assert resolve_app_modal_parent(widget) is main


def test_resolve_app_modal_parent_embedded_uses_root():
    main = MainWindow()
    embedded = MagicMock()
    embedded.get_root.return_value = main

    app = MagicMock()
    app.window = None
    app.get_windows.return_value = []

    widget = MagicMock()
    widget._embedded_parent = embedded
    widget.get_application.return_value = app

    assert resolve_app_modal_parent(widget) is main


def test_show_ssh_password_dialog_delegates_to_shared_helper(monkeypatch):
    from sshpilot.window_dialogs import show_ssh_password_dialog

    calls = {}

    def fake_dialog(parent, **kwargs):
        calls["parent"] = parent
        calls.update(kwargs)
        return "secret"

    monkeypatch.setattr(
        "sshpilot.window_dialogs._show_password_passphrase_dialog", fake_dialog
    )
    monkeypatch.setattr(
        "sshpilot.window_dialogs.present_for_modal_dialog", lambda _w: None
    )

    main = MainWindow()
    app = MagicMock()
    app.window = main
    app.get_windows.return_value = [main]
    widget = MagicMock()
    widget.get_application.return_value = app

    conn = MagicMock(
        nickname="demo",
        username="alice",
        hostname="example.com",
    )
    result = show_ssh_password_dialog(
        from_widget=widget,
        connection=conn,
        connection_manager=MagicMock(),
    )

    assert result == "secret"
    assert calls["parent"] is main
    assert calls["prompt_type"] == "password"
    assert calls["display_name"] == "demo"
    assert calls["host"] == "example.com"
    assert calls["username"] == "alice"


def test_show_ssh_passphrase_dialog_delegates_to_shared_helper(monkeypatch):
    from sshpilot.window_dialogs import show_ssh_passphrase_dialog

    calls = {}

    def fake_dialog(parent, **kwargs):
        calls["parent"] = parent
        calls.update(kwargs)
        return "secret"

    monkeypatch.setattr(
        "sshpilot.window_dialogs._show_password_passphrase_dialog", fake_dialog
    )
    monkeypatch.setattr(
        "sshpilot.window_dialogs.present_for_modal_dialog", lambda _w: None
    )

    main = MainWindow()
    on_session_remember = MagicMock()
    result = show_ssh_passphrase_dialog(
        parent_window=main,
        key_name="id_ed25519",
        on_session_remember=on_session_remember,
    )

    assert result == "secret"
    assert calls["parent"] is main
    assert calls["prompt_type"] == "passphrase"
    assert calls["key_path"] == "id_ed25519"
    assert calls["on_session_remember"] is on_session_remember


_MINIMIZED = 1 << 1


@pytest.fixture
def fake_toplevel_state(monkeypatch):
    # Unit tests run against stand-in GI modules; give the flag real bits.
    import sshpilot.window_dialogs as wd

    state = types.SimpleNamespace(MINIMIZED=_MINIMIZED)
    monkeypatch.setattr(wd, "Gdk", types.SimpleNamespace(ToplevelState=state))


class _Window:
    """Records unminimize(); on Windows GTK that restores the window size."""

    def __init__(self, *, fullscreen=False, maximized=False, minimized=False):
        self._fullscreen, self._maximized = fullscreen, maximized
        state = _MINIMIZED if minimized else 0
        self._surface = MagicMock()
        self._surface.get_state.return_value = state
        self.unminimized = 0

    def get_surface(self):
        return self._surface

    def is_fullscreen(self):
        return self._fullscreen

    def is_maximized(self):
        return self._maximized

    def unminimize(self):
        self.unminimized += 1


def test_unminimize_leaves_a_full_screen_or_maximised_window_alone(fake_toplevel_state):
    from sshpilot.window_dialogs import unminimize_window

    for window in (_Window(fullscreen=True), _Window(maximized=True)):
        unminimize_window(window)
        assert window.unminimized == 0


def test_unminimize_still_restores_minimized_and_normal_windows(fake_toplevel_state):
    from sshpilot.window_dialogs import unminimize_window

    # Normal-sized: Wayland never reports "minimized", so keep calling it.
    for window in (_Window(fullscreen=True, minimized=True), _Window()):
        unminimize_window(window)
        assert window.unminimized == 1
