"""Pasting several lines asks first where each would run at once.

The test server's shell has no bracketed paste, like a router's command line.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_multiline_paste.py
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import open_tab, terminal_text, wait_for, wait_for_prompt
from tests.gui.test_terminal_backends import _assert_backend, _select_backend
from tests.gui.test_terminal_clipboard_backends import _set_clipboard

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui

SETTING = "terminal.warn_multiline_paste"


def _lines(tag):
    return f"printf '{tag}A_%s\\n' $((6*7))\nprintf '{tag}B_%s\\n' $((6*7))\n"


@pytest.mark.parametrize("name", ["vte", "xterm.js", "libghostty-vt"])
def test_asks_only_when_the_lines_would_run(phase14_harness, monkeypatch, name):
    h = phase14_harness
    win = h.gui.window
    _select_backend(h, name, monkeypatch)
    h.stop_auth_helper()
    term = open_tab(h, h.add_key_connection("PasteTest", encrypted=False))
    _assert_backend(h, term, name)
    wait_for_prompt(h, term, timeout=45.0)
    h.ensure_input_ready(term)
    def paste(text):
        _set_clipboard(h, text)
        term.paste_text()
        h.pump(700)

    def dialog():
        return win.get_visible_dialog()

    # One line, even with its line break along, is pasted as always.
    paste("printf 'ONE_%s\\n' $((6*7))\n")
    assert dialog() is None
    wait_for(h, term, "ONE_42")

    # Several lines wait for an answer; cancelling pastes nothing.
    paste(_lines("NO"))
    assert dialog().get_heading() == "Paste Multiple Lines?"
    dialog().emit("response", "cancel")
    dialog().force_close()
    h.pump(500)
    assert "NOA" not in terminal_text(h, term)

    # What was shown is pasted, whatever the clipboard holds by then.
    paste(_lines("YES"))
    _set_clipboard(h, "something else\nentirely\n")
    question = dialog()
    question.emit("response", "paste")
    question.force_close()
    wait_for(h, term, "YESB_42")
    assert "YESA_42" in terminal_text(h, term)

    # A program with bracketed paste takes it as one piece: no question.
    h.emit_terminal_input("printf '\\033[?2004h'; cat > /dev/null\n", term)
    h.pump_until(lambda: not term._mouse_tracking.paste_runs_lines, timeout=10.0,
                 label="bracketed paste on")
    paste("first\nsecond\n")
    assert dialog() is None
    h.emit_terminal_input("\x03", term)
    h.emit_terminal_input("printf '\\033[?2004l'\n", term)
    h.pump_until(lambda: term._mouse_tracking.paste_runs_lines, timeout=10.0,
                 label="bracketed paste off")

    # "Don't ask again" counts with Paste, and is the switch in Settings.
    paste(_lines("LAST"))
    question = dialog()
    check = question.get_extra_child().get_last_child()
    check.set_active(True)
    question.emit("response", "paste")
    question.force_close()
    wait_for(h, term, "LASTB_42")
    assert term.config.get_setting(SETTING, True) is False
    paste(_lines("QUIET"))
    assert dialog() is None
    wait_for(h, term, "QUIETB_42")


def test_a_local_shell_is_not_asked_about(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    svt = win._create_split_view_tab()
    svt._panes[0].add_local_terminal()
    h.pump(500)
    [term] = svt.get_all_terminals()
    wait_for_prompt(h, term, timeout=30.0)
    assert not term._guards_paste()


def test_preview_of_the_question(phase14_harness, tmp_path):
    """The dialog fits a small window with a long paste."""
    from sshpilot.terminal_paste_guard import ask_before_paste

    h = phase14_harness
    win = h.gui.window
    closed = []
    question = ask_before_paste(
        win, "\n".join(f"interface Gi0/{n}" for n in range(3000)), win.config,
        lambda: closed.append("paste"), lambda: closed.append("closed"),
    )
    h.pump(600)
    assert question.get_height() <= win.get_height()
    question.close()
    h.pump(400)
    assert closed == ["closed"], "closing it is Cancel"


@pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool")
@pytest.mark.skipif(os.environ.get("GDK_BACKEND") == "wayland", reason="needs X input")
@pytest.mark.parametrize("name", ["vte", "xterm.js", "libghostty-vt"])
def test_no_key_or_click_pastes_around_the_question(phase14_harness, monkeypatch, name):
    """Every terminal pastes on Shift+Insert and middle-click by itself."""
    from gi.repository import Gdk, GdkX11, Graphene  # noqa: F401  (get_xid)

    h = phase14_harness
    win = h.gui.window
    _select_backend(h, name, monkeypatch)
    h.stop_auth_helper()
    term = open_tab(h, h.add_key_connection("PasteInput", encrypted=False))
    _assert_backend(h, term, name)
    wait_for_prompt(h, term, timeout=45.0)
    h.ensure_input_ready(term)
    _set_clipboard(h, "echo CLIPBOARD\necho two\n")
    Gdk.Display.get_default().get_primary_clipboard().set("echo PRIMARY\necho two\n")
    h.pump(300)
    xid = str(win.get_surface().get_xid())
    subprocess.run(["xdotool", "windowfocus", xid], check=True)
    h.pump_until(win.is_active, timeout=5.0, label="window has the keyboard")
    widget = term.backend.widget
    ok, point = widget.compute_point(
        win, Graphene.Point().init(widget.get_width() / 2, widget.get_height() / 2)
    )
    assert ok
    dx, dy = win.get_surface_transform()
    x, y = int(point.x + dx), int(point.y + dy)

    def do(*action):
        term.backend.grab_focus()
        # Move each time: a dialog that closed under a still pointer keeps it.
        for offset in (40, 0):
            subprocess.run(["xdotool", "mousemove", "--window", xid,
                            str(x + offset), str(y)], check=True)
            h.pump(200)
        subprocess.run(["xdotool", *action], check=True)
        h.pump(900)
        return win.get_visible_dialog()

    def shown(question):
        box = question.get_extra_child()
        label = box.get_first_child().get_child().get_child()
        return label.get_text()

    inputs = {"middle": ("click", "2"), "shift+insert": ("key", "shift+Insert"),
              "ctrl+shift+insert": ("key", "ctrl+shift+Insert")}
    for key, source in {**term.backend.paste_inputs, "v": "clipboard"}.items():
        question = do(*inputs.get(key, ("key", "ctrl+shift+v")))
        assert question is not None, (
            f"{key}: no question; the terminal shows {terminal_text(h, term)[-200:]!r}"
        )
        assert source.upper() in shown(question), f"{key} offers the wrong text"
        question.close()
        h.pump(400)
    text = terminal_text(h, term)
    assert "CLIPBOARD" not in text and "PRIMARY" not in text

    # A program that uses the mouse gets the middle click itself.
    h.emit_terminal_input("printf '\\033[?1000h'; cat > /dev/null\n", term)
    h.pump_until(lambda: term._mouse_tracking.active, timeout=10.0, label="mouse in use")
    assert do("click", "2") is None


def test_the_remote_state_counts_when_the_text_arrives(phase14_harness):
    """A program can leave for the prompt while the clipboard is being read."""
    h = phase14_harness
    win = h.gui.window
    h.stop_auth_helper()
    term = open_tab(h, h.add_key_connection("PasteRace", encrypted=False))
    wait_for_prompt(h, term, timeout=45.0)
    h.ensure_input_ready(term)
    _set_clipboard(h, _lines("RACE"))
    term._mouse_tracking.feed(b"\x1b[?1049h")
    term.paste_text()
    term._mouse_tracking.feed(b"\x1b[?1049l")  # before the text is delivered
    h.pump(700)
    question = win.get_visible_dialog()
    assert question is not None
    question.close()
    h.pump(300)
    assert "RACEA" not in terminal_text(h, term)
