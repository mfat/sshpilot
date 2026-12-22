"""What a broadcast or a snippet does to a live session, on a real server.

Its shell has no bracketed paste, so a line break in raw input runs a line.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_broadcast_and_snippet_delivery.py
"""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import open_tab, terminal_text, wait_for, wait_for_prompt

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _ready_tab(h, name):
    h.stop_auth_helper()
    term = open_tab(h, h.add_key_connection(name, encrypted=False))
    wait_for_prompt(h, term, timeout=45.0)
    h.ensure_input_ready(term)
    return term


def _password_rows(widget):
    rows = [widget] if isinstance(widget, Adw.PasswordEntryRow) and widget.get_mapped() else []
    child = widget.get_first_child()
    while child is not None:
        rows += _password_rows(child)
        child = child.get_next_sibling()
    return rows


def test_insert_only_never_runs_a_line_by_itself(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    term = _ready_tab(h, "InsertOnly")
    panel = win._ensure_command_blocks_panel()
    win.config.set_setting("command_blocks.insert_only", True)
    # Also with the paste question switched off: Insert Only is a promise.
    win.config.set_setting("terminal.warn_multiline_paste", False)
    snippet = panel.store.add_command("two", "echo $((40+2))A\necho $((40+2))B")

    def used():
        [stored] = [c for c in panel.store.get_commands() if c["id"] == snippet["id"]]
        return stored["use_count"]

    panel._send_command_to_terminal(snippet, terminal=term)
    h.pump(700)
    question = win.get_visible_dialog()
    assert question is not None and question.get_heading() == "Paste Multiple Lines?"
    question.close()
    h.pump(500)
    assert "42A" not in terminal_text(h, term) and used() == 0

    # One line goes to the prompt and waits there.
    single = panel.store.add_command("one", "echo $((40+2))C")
    panel._send_command_to_terminal(single, terminal=term)
    wait_for(h, term, "echo $((40+2))C")
    h.pump(500)
    assert win.get_visible_dialog() is None
    assert "42C" not in terminal_text(h, term)
    h.emit_terminal_input("\n", term)
    wait_for(h, term, "42C")


def test_broadcast_waits_for_a_large_paste(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    term = _ready_tab(h, "BigPaste")
    lines = 6000
    h.emit_terminal_input("stty -echo; cat > /tmp/big; stty echo\n", term)
    h.pump(800)
    term.feed_child_data(b"".join(b"line %05d %s\n" % (n, b"x" * 50) for n in range(lines)))
    assert term._daemon_controller.input_is_held, "the paste is sent in pieces"
    sent = []
    win.terminal_manager.broadcast_command(
        "BROADCAST", terminals=[term], on_success=lambda _r: sent.append(True)
    )
    assert sent
    h.pump_until(lambda: not term._daemon_controller.input_is_held, timeout=60.0,
                 label="paste sent")
    h.pump(1500)
    h.emit_terminal_input("\x04", term)
    h.emit_terminal_input(
        "echo LINES_$(grep -c '^line [0-9]* x*$' /tmp/big)_LAST_$(tail -n 1 /tmp/big)\n", term)
    wait_for(h, term, f"LINES_{lines}_LAST_BROADCAST")


def test_a_password_prompt_is_not_a_target(phase14_harness):
    from sshpilot.split_broadcast_bar import broadcast_targets

    h = phase14_harness
    win = h.gui.window
    ready = _ready_tab(h, "LoggedIn")
    asking = h.add_password_connection("Asking", store_password=False)
    seen = []

    def look():
        """Runs inside the password dialog's own loop, which blocks this test."""
        waiting = h.find_terminal_widget(asking)
        if waiting is not None:
            seen.append((waiting.is_connected, waiting.session_is_running,
                         waiting in broadcast_targets([ready, waiting])))
        if len(seen) < 8:
            return True
        rows = _password_rows(win)
        assert rows, "the password dialog is open"
        rows[0].set_text(h.openssh.password)
        rows[0].emit("entry-activated")
        return False

    GLib.timeout_add(250, look)
    win.terminal_manager.connect_to_host(asking, force_new=True)
    h.pump_until(lambda: len(seen) >= 8, timeout=30.0, label="looked while it asks")
    # The tab already counts as connected: that alone let a command through.
    assert any(connected for connected, _running, _target in seen), seen
    assert not any(running or target for _connected, running, target in seen), seen

    waiting = h.find_terminal_widget(asking)
    h.pump_until(lambda: broadcast_targets([ready, waiting]) == [ready, waiting],
                 timeout=30.0, label="a target once logged in")
