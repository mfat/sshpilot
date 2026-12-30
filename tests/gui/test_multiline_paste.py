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
ALWAYS_SETTING = "terminal.warn_multiline_paste_always"


def _shown(question):
    """The preview in the dialog, and the note below it if there is one."""
    preview = question.get_extra_child().get_first_child()
    note = preview.get_next_sibling()
    buffer = preview.get_child().get_buffer()
    text = buffer.get_text(*buffer.get_bounds(), True)
    return text, note.get_label() if isinstance(note, Gtk.Label) else None


def _lines(tag):
    return f"printf '{tag}A_%s\\n' $((6*7))\nprintf '{tag}B_%s\\n' $((6*7))\n"


@pytest.mark.parametrize("name", ["vte", "xterm.js", "gtkghostty", "pyte", "libghostty-vt"])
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

    # One line is not asked about, and waits for Enter without its line break.
    paste("printf 'ONE_%s\\n' $((6*7))\r\n")
    assert dialog() is None
    wait_for(h, term, "ONE_%s")
    h.pump(500)
    assert "ONE_42" not in terminal_text(h, term)
    h.emit_terminal_input("\n", term)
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
    # Asked about all the same if the user wants that; "Don't ask again" then
    # ends only this, not the question where lines run.
    term.config.set_setting(ALWAYS_SETTING, True)
    paste("one line\n")
    assert dialog() is None
    paste("third\nfourth\n")
    question = dialog()
    assert question is not None and not question.get_body()
    question.get_extra_child().get_last_child().set_active(True)
    question.emit("response", "paste")
    question.force_close()
    h.pump(300)
    assert term.config.get_setting(ALWAYS_SETTING, False) is False
    assert term.config.get_setting(SETTING, True) is True
    paste("fifth\nsixth\n")
    assert dialog() is None
    h.emit_terminal_input("\x03", term)
    # The shell drops what is typed while it comes back from Ctrl+C.
    for _ in range(60):
        h.emit_terminal_input("printf '\\033[?2004l'\n", term)
        h.pump(500)
        if term._mouse_tracking.paste_runs_lines:
            break
    assert term._mouse_tracking.paste_runs_lines, "bracketed paste still on"

    # A full-screen program alone does not make line breaks harmless (GNU
    # screen); Insert Only asks there even with bracketed paste (tmux).
    h.emit_terminal_input("printf '\\033[?1049h'\n", term)
    h.pump_until(lambda: term._mouse_tracking.alternate_screen, timeout=10.0,
                 label="alternate screen")
    paste(_lines("FULL"))
    dialog().close()
    h.pump(400)
    term._mouse_tracking.feed(b"\x1b[?2004h")
    term.insert_text(_lines("INSERT"))
    h.pump(400)
    dialog().close()
    h.pump(400)
    term._mouse_tracking.feed(b"\x1b[?2004l")
    text = terminal_text(h, term)
    assert "FULLA" not in text and "INSERTA" not in text
    h.emit_terminal_input("printf '\\033[?1049l'\n", term)
    h.pump_until(lambda: not term._mouse_tracking.alternate_screen, timeout=10.0,
                 label="alternate screen left")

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

    # Unless the user wants the question everywhere.
    term.config.set_setting(ALWAYS_SETTING, True)
    _set_clipboard(h, _lines("LOCAL"))
    term.paste_text()
    h.pump(700)
    question = win.get_visible_dialog()
    assert question is not None
    question.close()
    h.pump(400)
    assert "LOCALA" not in terminal_text(h, term)
    # One line goes in as it is: what a local shell does with it is not known.
    pasted = []
    term.backend.paste_text = pasted.append
    _set_clipboard(h, "echo one\n")
    term.paste_text()
    h.pump(500)
    assert pasted == ["echo one\n"] and win.get_visible_dialog() is None
    # It is part of the question, and off with it.
    term.config.set_setting(SETTING, False)
    assert not term._guards_paste()


def test_one_very_long_line_does_not_reach_the_preview():
    from sshpilot.terminal_paste_guard import PREVIEW_CHARACTERS, preview_of

    assert preview_of("a\nb") == "a\nb"
    assert len(preview_of("a\n" * PREVIEW_CHARACTERS)) == PREVIEW_CHARACTERS
    assert preview_of("a\n" + "x" * 50_000 + "\nb") == "a\n" + "x" * 5000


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
    text, note = _shown(question)
    assert text.endswith("Gi0/2999") and note is None, "all of it can be read"
    question.close()
    h.pump(400)
    assert closed == ["closed"], "closing it is Cancel"

    # What is left out is said, with how much is pasted.
    question = ask_before_paste(
        win, "echo 12345\r\n" * 20000, win.config, lambda: None, lambda: None,
    )
    h.pump(600)
    text, note = _shown(question)
    assert len(text) < 200_000 and "20000 lines" in note
    question.close()
    h.pump(400)


@pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool")
@pytest.mark.skipif(os.environ.get("GDK_BACKEND") == "wayland", reason="needs X input")
@pytest.mark.parametrize("name", ["vte", "xterm.js", "gtkghostty", "pyte", "libghostty-vt"])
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

    def held(*modifiers):
        return (
            [part for name in modifiers for part in ("keydown", name)],
            [part for name in modifiers for part in ("keyup", name)],
        )

    inputs = [("ctrl+shift+v", ("key", "ctrl+shift+v"), "clipboard")]
    for key, source in term.backend.paste_inputs.items():
        if key == "middle":  # with any modifier
            for names in ((), ("shift",), ("ctrl",), ("alt",), ("ctrl", "alt", "shift")):
                down, up = held(*names)
                inputs.append(("+".join([*names, key]), (*down, "click", "2", *up), source))
        else:
            *names, _insert = key.split("+")
            down, up = held(*names)
            inputs.append((key, (*down, "key", "Insert", *up), source))
    for key, action, source in inputs:
        question = do(*action)
        assert question is not None, (
            f"{key}: no question; the terminal shows {terminal_text(h, term)[-200:]!r}"
        )
        assert source.upper() in _shown(question)[0], f"{key} offers the wrong text"
        question.close()
        h.pump(400)
    # What is not listed goes to the remote: it must not paste either.
    for names in (("alt", "shift"), ("ctrl", "shift"), ("ctrl", "alt", "shift")):
        if "+".join([*names, "insert"]) not in term.backend.paste_inputs:
            down, up = held(*names)
            assert do(*down, "key", "Insert", *up) is None
    text = terminal_text(h, term)
    assert "CLIPBOARD" not in text and "PRIMARY" not in text

    # Choosing how clicks are encoded does not ask for them.
    h.emit_terminal_input("printf '\\033[?1006hENC%s\\n' $((6*7))\n", term)
    wait_for(h, term, "ENC42")
    question = do("click", "2")
    assert question is not None
    question.close()
    h.pump(400)
    # A program that uses the mouse gets the middle click itself.
    h.emit_terminal_input("printf '\\033[?1000h'; cat > /dev/null\n", term)
    h.pump_until(lambda: term._mouse_tracking.active, timeout=10.0, label="mouse in use")
    assert do("click", "2") is None
    text = terminal_text(h, term)
    assert "CLIPBOARD" not in text and "PRIMARY" not in text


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


def test_a_question_does_not_outlive_its_session(phase14_harness):
    """Answered after a reconnect or in another terminal, it pastes nothing."""
    h = phase14_harness
    win = h.gui.window
    h.stop_auth_helper()
    term = open_tab(h, h.add_key_connection("PasteStale", encrypted=False))
    wait_for_prompt(h, term, timeout=45.0)
    h.ensure_input_ready(term)

    def ask(tag):
        _set_clipboard(h, _lines(tag))
        term.paste_text()
        h.pump_until(lambda: win.get_visible_dialog() is not None, timeout=5.0,
                     label="question")
        return win.get_visible_dialog()

    def answer_late(question, tag):
        h.pump_until(lambda: win.get_visible_dialog() is not question, timeout=5.0,
                     label="question closed by itself")
        question.emit("response", "paste")
        h.emit_terminal_input(f"echo {tag}_$((40+2))\n", term)
        wait_for(h, term, f"{tag}_42")
        assert f"{tag}A" not in terminal_text(h, term)

    question = ask("GONE")
    controller = term._daemon_controller
    h.emit_terminal_input("kill -9 $PPID\n", term)
    h.pump_until(lambda: not term.is_connected, timeout=20.0, label="dropped")
    term.reconnect()
    h.pump_until(lambda: term.is_connected and term._daemon_controller is not controller,
                 timeout=30.0, label="reconnected")
    h.ensure_input_ready(term)
    answer_late(question, "GONE")

    question = ask("SWAP")
    term.ensure_backend("pyxterm" if term.get_backend_name() == "vte" else "vte")
    h.ensure_input_ready(term)
    answer_late(question, "SWAP")


@pytest.mark.parametrize("name", ["vte", "xterm.js", "gtkghostty", "pyte", "libghostty-vt"])
def test_the_terminal_has_the_last_word_on_bracketed_paste(phase14_harness, monkeypatch, name):
    """The app reads the modes from the output, the terminal frames the paste:
    where they differ, nothing runs unasked."""
    h = phase14_harness
    win = h.gui.window
    _select_backend(h, name, monkeypatch)
    h.stop_auth_helper()
    term = open_tab(h, h.add_key_connection("PasteState", encrypted=False))
    _assert_backend(h, term, name)
    wait_for_prompt(h, term, timeout=45.0)
    h.ensure_input_ready(term)

    def refused(action):
        action()
        h.pump_until(lambda: win.get_visible_dialog() is not None, timeout=5.0,
                     label="question")
        win.get_visible_dialog().close()
        h.pump(400)

    # Switched on, then off with the one-character form of CSI.
    h.emit_terminal_input("printf '\\033[?2004h\\302\\233?2004lC1%s\\n' $((6*7))\n", term)
    wait_for(h, term, "C142")
    _set_clipboard(h, _lines("CSI"))
    refused(term.paste_text)

    # Any other difference: the app believes in bracketed paste, wrongly.
    # (libghostty does not know the form above and has to be told again.)
    h.emit_terminal_input("printf '\\033[?2004lOFF%s\\n' $((6*7))\n", term)
    wait_for(h, term, "OFF42")
    term._mouse_tracking.feed(b"\x1b[?2004h")
    assert not term._mouse_tracking.paste_runs_lines
    _set_clipboard(h, _lines("WRONG"))
    refused(term.paste_text)
    inserted = []
    refused(lambda: term.insert_text(_lines("INSERT"), lambda: inserted.append(1)))
    assert not inserted
    _set_clipboard(h, "printf 'ONE_%s\\n' $((6*7))\n")
    term.paste_text()
    wait_for(h, term, "ONE_%s")
    h.pump(500)
    text = terminal_text(h, term)
    assert not any(ran in text for ran in ("CSIA", "WRONGA", "INSERTA", "ONE_42"))
