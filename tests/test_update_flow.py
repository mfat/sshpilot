"""The update banner's steps (gtk/update_flow.py)."""

from __future__ import annotations

import types
from unittest.mock import Mock

import pytest

from sshpilot import self_update
from sshpilot.gtk import update_flow
from sshpilot.gtk.update_flow import UpdateFlow

UPDATE = self_update.PreparedUpdate("1.1.1", self_update.APPIMAGE, "x", "0" * 64)


class Banner:
    def set_title(self, value):
        self.title = value

    def set_button_label(self, value):
        self.button = value

    def set_sensitive(self, value):
        self.sensitive = value


class ProgressBar:
    def set_visible(self, value):
        self.visible = value

    def set_fraction(self, value):
        self.fraction = value


@pytest.fixture
def make(monkeypatch):
    """A flow whose workers run when ``run()`` is called, not on a thread."""
    work = []
    monkeypatch.setattr(update_flow.threading, "Thread", lambda target, **_kw:
                        types.SimpleNamespace(start=lambda: work.append(target)))
    monkeypatch.setattr(update_flow.GLib, "idle_add", lambda fn, *a: fn(*a))
    monkeypatch.setattr(self_update, "prepare", Mock(return_value=UPDATE))
    monkeypatch.setattr(self_update, "stage", Mock())
    self_update.take_restart_request()

    def build(kind=self_update.APPIMAGE):
        monkeypatch.setattr(self_update, "install_kind", lambda: kind)
        app = Mock()
        window = types.SimpleNamespace(
            update_banner=Banner(), update_progress_bar=ProgressBar(),
            get_application=lambda: app)
        flow = UpdateFlow(window, Mock())
        flow.offer("1.1.0")
        return types.SimpleNamespace(
            flow=flow, banner=window.update_banner, app=app,
            progress=window.update_progress_bar,
            page=flow._open_download_page, run=lambda: work.pop(0)(), work=work)

    yield build
    self_update.take_restart_request()


def test_update_then_restart(make):
    ui = make()
    assert ui.banner.button == "Update"

    ui.flow.clicked()
    assert ui.banner.button == "Cancel"
    ui.run()
    assert ui.banner.button == "Restart to Update"
    assert "1.1.1" in ui.banner.title
    ui.app.quit.assert_not_called()
    assert self_update.take_restart_request() is None

    ui.flow.clicked()
    assert ui.banner.sensitive is False
    ui.run()
    self_update.stage.assert_called_once_with(UPDATE)
    ui.app.quit.assert_called_once()
    assert self_update.take_restart_request() is UPDATE


def test_other_packages_open_the_download_page(make):
    ui = make(kind=None)
    assert ui.banner.button == "Download"
    ui.flow.clicked()
    ui.page.assert_called_once()
    assert ui.work == []


def test_a_failed_download_offers_the_page(make):
    ui = make()
    self_update.prepare.side_effect = self_update.UpdateError("offline")
    ui.flow.clicked()
    ui.run()
    assert ui.banner.button == "Download"
    ui.flow.clicked()
    ui.page.assert_called_once()


def test_a_failed_swap_does_not_quit(make):
    ui = make()
    ui.flow.clicked()
    ui.run()
    self_update.stage.side_effect = self_update.UpdateError("disk full")
    ui.flow.clicked()
    ui.run()
    ui.app.quit.assert_not_called()
    assert self_update.take_restart_request() is None
    assert ui.banner.button == "Download"


def test_a_cancelled_download_is_ignored_when_it_ends(make):
    ui = make()
    ui.flow.clicked()
    ui.flow.clicked()
    assert ui.banner.button == "Update"
    ui.run()
    assert ui.banner.button == "Update"


def test_the_progress_bar_shows_only_while_downloading(make):
    ui = make()
    assert ui.progress.visible is False

    def prepare(_kind, on_progress, _cancel):
        on_progress(42)
        assert (ui.progress.visible, ui.progress.fraction) == (True, 0.42)
        return UPDATE

    self_update.prepare.side_effect = prepare
    ui.flow.clicked()
    assert (ui.progress.visible, ui.progress.fraction) == (True, 0)
    ui.run()
    assert ui.banner.button == "Restart to Update"
    assert ui.progress.visible is False


def test_a_second_check_keeps_a_finished_download(make):
    ui = make()
    ui.flow.clicked()
    ui.run()
    ui.flow.offer("1.1.0")
    assert ui.banner.button == "Restart to Update"


def test_cancelling_quit_withdraws_the_update(monkeypatch):
    """Staying in the app means a later quit neither updates nor reopens."""
    from sshpilot import file_manager_window as fmw
    from sshpilot import sidebar_views
    from sshpilot.window import MainWindow

    answers = {}
    monkeypatch.setattr(sidebar_views, "confirm_quit", lambda *_a: False)
    monkeypatch.setattr(fmw, "running_transfer_count_everywhere", lambda: 1)
    monkeypatch.setattr(
        fmw, "confirm_cancel_transfers",
        lambda *_a, on_confirm, **_kw: answers.update(quit=on_confirm))
    app = Mock()
    window = types.SimpleNamespace(
        _is_quitting=False, session_manager=None, close=Mock(),
        get_application=lambda: app)
    self_update.request_restart(UPDATE)

    assert MainWindow.on_close_request(window, window) is True
    assert self_update.take_restart_request() is None

    answers["quit"]()
    app.quit.assert_called_once()
    assert self_update.take_restart_request() is UPDATE
