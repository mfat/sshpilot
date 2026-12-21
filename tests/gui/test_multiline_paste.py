"""Pasting several lines asks first where each would run at once.

The test server's shell has no bracketed paste, like a router's command line.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_multiline_paste.py
"""

from __future__ import annotations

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
    assert not term._paste_may_run_lines()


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
