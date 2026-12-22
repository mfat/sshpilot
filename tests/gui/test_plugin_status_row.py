"""The account row of a plugin's connection form, with a stand-in plugin."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

from sshpilot.gtk.plugin_status_row import PluginStatusRow
from sshpilot.plugins.api import EditorStatus, PluginContext, SetupAction, SetupRequired

pytestmark = pytest.mark.gui


@pytest.fixture
def window():
    Adw.init()
    box = Gtk.ListBox()
    win = Adw.Window(default_width=700, default_height=600, content=box)
    win.box = box
    win.present()
    _pump(lambda: win.get_mapped())
    yield win
    win.destroy()


def _pump(done, timeout=20.0):
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < deadline, "timed out"
        while context.pending():
            context.iteration(False)
        time.sleep(0.01)


class _Account:
    """Signed out until its sign-in command has run."""

    status_title = "Account"
    status_fields = ("profile",)

    def __init__(self, marker, **status):
        self.marker, self.status, self.asked = marker, status, []

    def editor_status(self, values, ctx):
        self.asked.append(values["profile"])
        if self.marker.exists():
            return EditorStatus("sam")
        return EditorStatus("Not signed in", button="Sign In", suggested=True, setup=SetupRequired(
            "Sign in", action=SetupAction("Sign In", lambda _c: [f"touch {self.marker}"])),
            **self.status)


def _row(window, backend, *, announce=True):
    entry = Adw.EntryRow(title="Profile")
    status = PluginStatusRow(
        window, backend, PluginContext.for_editor(plugin_id="probe", protocol_registry=None),
        lambda: {"profile": entry.get_text()}, announce=announce)
    status.watch({"profile": (SimpleNamespace(key="profile"), entry, None, None)})
    window.box.append(status.row)
    window.box.append(entry)
    return status, entry


def test_one_click_signs_in_and_the_row_follows(window, tmp_path):
    status, _entry = _row(window, _Account(tmp_path / "in"))
    assert not status.button.get_visible()
    _pump(status.button.get_visible)
    assert status.row.get_subtitle() == "Not signed in"
    assert status.button.has_css_class("suggested-action")
    status.button.emit("clicked")
    _pump(lambda: status.row.get_subtitle() == "sam")
    assert not status.button.get_visible()


def test_typing_a_profile_asks_once_more_not_per_letter(window, tmp_path):
    backend = _Account(tmp_path / "in")
    status, entry = _row(window, backend)
    _pump(status.button.get_visible)
    for text in ("p", "pr", "prod"):
        entry.set_text(text)
    assert not status.button.get_visible()
    _pump(status.button.get_visible)
    assert backend.asked == ["", "prod"]


@pytest.mark.parametrize("new_connection", [True, False])
def test_only_a_new_connection_opens_the_alert_by_itself(
        window, tmp_path, monkeypatch, new_connection):
    # Recorded as it opens: its command is quick, and the alert may have run
    # it and closed again before the test looks.
    from sshpilot.gtk import plugin_status_row

    opened = []
    real = plugin_status_row.SetupRequiredDialog
    monkeypatch.setattr(plugin_status_row, "SetupRequiredDialog",
                        lambda *args, **kwargs: opened.append(True) or real(*args, **kwargs))
    status, _entry = _row(
        window, _Account(tmp_path / "in", announce=True), announce=new_connection)
    _pump(lambda: status._status is not None)
    assert bool(opened) is new_connection


def test_a_removed_row_ignores_a_late_answer(window, tmp_path):
    backend = _Account(tmp_path / "in", announce=True)
    answer, may_answer = backend.editor_status, threading.Event()

    def slow(values, ctx):
        result = answer(values, ctx)
        may_answer.wait(20)
        return result

    backend.editor_status = slow
    status, _entry = _row(window, backend)
    _pump(lambda: backend.asked)
    status.dispose()
    may_answer.set()
    end = time.monotonic() + 0.5
    _pump(lambda: time.monotonic() > end)
    assert status._alert is None and status._status is None
