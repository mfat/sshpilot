"""The alert a plugin raises when something must be set up first.

Real dialog, real processes: the commands are plain ``sh`` lines, so no
plugin and no outside tool is needed.
"""

from __future__ import annotations

import os
import time

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

from sshpilot.gtk.setup_dialog import SetupRequiredDialog
from sshpilot.plugins.api import (
    PluginContext,
    SetupAction,
    SetupRequired,
    local_command_line,
)
from sshpilot.window_dialogs import force_close_dialog

pytestmark = [
    pytest.mark.gui,
    pytest.mark.skipif(os.name == "nt", reason="POSIX shell lines"),
]


@pytest.fixture
def window():
    Adw.init()
    win = Adw.Window(default_width=700, default_height=600, content=Gtk.Box())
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


def _sh(script):
    """One program, as a sign-in tool is."""
    return local_command_line(["sh", "-c", script])


def _open(window, commands, *, choices=()):
    ready = []
    alert = SetupRequiredDialog(
        window,
        SetupRequired("Sign in", "With R&D <your> browser.", action=SetupAction(
            label="Go", waiting="Waiting", commands=commands,
            choices=choices, choice_label="Region", default="b")),
        PluginContext.for_editor(plugin_id="probe", protocol_registry=None),
        on_ready=lambda: ready.append(True),
    )
    return alert, ready


def test_commands_run_in_order_with_the_choice_then_go_on(window, tmp_path):
    log = tmp_path / "log"
    alert, ready = _open(
        window,
        lambda choice: [_sh(f"echo one-{choice} >> {log}"), _sh(f"echo two-{choice} >> {log}")],
        choices=[("a", "Alpha"), ("b", "Beta")],
    )
    alert.button.emit("clicked")
    assert alert.waiting.get_visible() and not alert.button.get_visible()
    _pump(lambda: ready)
    assert log.read_text().split() == ["one-b", "two-b"]
    assert ready == [True]


def test_a_failure_says_why_stops_and_can_be_repeated(window, tmp_path):
    marker = tmp_path / "second"
    alert, ready = _open(window, lambda _c: [_sh("echo no such account; exit 3"), f"touch {marker}"])
    alert.button.emit("clicked")
    _pump(lambda: alert.failure.get_visible())
    assert alert.failure.get_text() == "no such account"
    assert alert.button.get_visible() and not alert.waiting.get_visible()
    assert not marker.exists() and not ready


def test_closing_stops_the_program_not_only_its_shell_and_does_not_go_on(window, tmp_path):
    pid_file = tmp_path / "pid"
    alert, ready = _open(window, lambda _c: [_sh(f"echo $$ > {pid_file}; exec sleep 600")])
    alert.button.emit("clicked")
    _pump(lambda: pid_file.exists() and pid_file.read_text().strip())
    pid = int(pid_file.read_text())
    # libadwaita 1.5 ignores a close this soon after the alert opened.
    force_close_dialog(alert.dialog)

    def gone():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    _pump(gone)
    assert not ready
