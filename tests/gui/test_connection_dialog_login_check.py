"""Test Connection and the server's login methods, in the real dialog.

A disposable sshd answers; nothing is saved before or by a check.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_connection_dialog_login_check.py
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from sshpilot.api.models.broadcast import LoginCheck
from sshpilot.ssh_login_check import LoginOutcome, LoginResult
from tests._gui_harness import requires_gui
from tests.gui.test_connection_dialog_saved_secrets import (
    _fill_host,
    _new_connection_dialog,
    _save,
    _trust_host_key,
    _visible_dialogs,
)

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _result(h, dialog, row):
    row.emit("activated") if row is dialog.test_connection_button \
        else dialog.accepted_methods_button.emit("clicked")
    assert dialog._login_check_running is not None
    h.pump_until(lambda: dialog._login_check_running is None, timeout=60.0, label="check done")
    return row.get_subtitle()


def _colour(h, row):
    """How the result is drawn: "green", "red" or "" (the row's own colour)."""
    h.pump(400)     # the colour fades in

    def find(widget):
        if isinstance(widget, Gtk.Label) and widget.has_css_class("subtitle"):
            return widget
        child = widget.get_first_child()
        while child is not None:
            found = find(child)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None

    colour = find(row).get_color()
    if max(colour.red, colour.green, colour.blue) - min(colour.red, colour.green, colour.blue) < 0.2:
        return ""
    return "green" if colour.green > colour.red else "red"


def _form(h, name):
    h.stop_auth_helper()
    _trust_host_key(h)
    dialog = _new_connection_dialog(h)
    _fill_host(h, dialog, name)
    h.pump_until(dialog.effective_settled, timeout=15.0, label="OpenSSH answered the form")
    return dialog


def _open_editor(h, connection):
    before = set(map(id, _visible_dialogs()))
    h.gui.window.show_connection_dialog(connection)
    found = []
    h.pump_until(
        lambda: found.extend(d for d in _visible_dialogs() if id(d) not in before) or found,
        timeout=15.0, label="editor")
    h.pump_until(lambda: found[0]._daemon_editor_loaded and found[0].effective_settled(),
                 timeout=30.0, label="editor filled in")
    return found[0]


def test_an_unsaved_connection_is_tested(phase14_harness):
    h = phase14_harness
    dialog = _form(h, "CheckNew")
    config = Path(os.environ["SSHPILOT_SSH_DIR"]) / "config"
    before = config.read_text()
    prompt = h.answer_password_dialog("wrong")

    accepted = _result(h, dialog, dialog.accepted_methods_row)
    assert "Password" in accepted and "Keys (publickey)" in accepted
    assert _colour(h, dialog.accepted_methods_row) == ""
    assert not prompt["answered"], "asking what the server accepts needs no password"

    # The password typed in the form is used, without a question.
    dialog.password_row.set_text(h.openssh.password)
    text = _result(h, dialog, dialog.test_connection_button)
    assert text.startswith("Connected using "), text
    assert _colour(h, dialog.test_connection_button) == "green"
    assert not prompt["answered"]
    assert config.read_text() == before
    assert h.gui.window.connection_manager.find_connection_by_nickname("CheckNew") is None

    # A result is about the form it was asked for.
    dialog.port_row.set_text("1")
    h.pump_until(lambda: not dialog.test_connection_button.get_subtitle(),
                 timeout=15.0, label="result cleared")
    assert not dialog.accepted_methods_row.get_subtitle()
    h.pump_until(dialog.effective_settled, timeout=15.0, label="OpenSSH answered the form")
    assert _result(h, dialog, dialog.test_connection_button) == "The server refused the connection"
    assert _colour(h, dialog.test_connection_button) == "red"

    # However long, one line; all of it in the tooltip.
    row, height = dialog.test_connection_button, dialog.test_connection_button.get_height()
    detail = "a <b>long</b> message " * 9
    dialog._show_login_check(LoginCheck.LOGIN, LoginResult(LoginOutcome.FAILED, detail=detail))
    h.pump(300)
    assert row.get_height() == height
    assert detail in row.get_tooltip_text()
    dialog.close()


def test_closing_the_dialog_ends_the_check(phase14_harness):
    h = phase14_harness
    dialog = _form(h, "CheckClose")
    # A server that never answers: the check waits, and asks nothing.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        dialog.port_row.set_text(str(silent.getsockname()[1]))
        h.pump_until(dialog.effective_settled, timeout=15.0, label="OpenSSH answered the form")
        dialog.test_connection_button.emit("activated")
        prompts = dialog._login_check_prompts
        h.pump_until(lambda: prompts._session_id is not None, timeout=30.0, label="started")
        operation = prompts._session_id
        dialog.close()
        assert dialog._login_check_prompts is None and not dialog.get_visible()
        h.pump_until(
            lambda: h.daemon_client.get_broadcast_command(operation).operation.state.value
            == "cancelled",
            timeout=30.0, label="command cancelled")


@pytest.mark.parametrize("check", ["test", "methods"])
def test_a_silent_server(phase14_harness, check):
    """It can be cancelled, and is given up on by itself without a verdict."""
    h = phase14_harness
    dialog = _form(h, "CheckSilent")
    row, press = (
        (dialog.test_connection_button, lambda: dialog.test_connection_button.emit("activated"))
        if check == "test" else
        (dialog.accepted_methods_row, lambda: dialog.accepted_methods_button.emit("clicked"))
    )
    with socket.create_server(("127.0.0.1", 0)) as silent:
        dialog.port_row.set_text(str(silent.getsockname()[1]))
        h.pump_until(dialog.effective_settled, timeout=15.0, label="OpenSSH answered the form")
        press()
        prompts = dialog._login_check_prompts
        h.pump_until(lambda: prompts._session_id is not None, timeout=30.0, label="started")
        operation = prompts._session_id
        press()
        assert dialog._login_check_running is None and not row.get_subtitle()
        assert dialog.accepted_methods_button.get_label() == "Check"
        h.pump_until(
            lambda: h.daemon_client.get_broadcast_command(operation).operation.state.value
            == "cancelled",
            timeout=30.0, label="command cancelled")

        press()
        # Well under the two minutes the whole check may take.
        h.pump_until(lambda: dialog._login_check_running is None, timeout=60.0, label="gave up")
        assert row.get_subtitle() == "No response"
        assert _colour(h, row) == "red"
    dialog.close()


def test_a_jump_host_is_never_given_the_typed_password(phase14_harness):
    """The jump host asks for a password too; the one in the form is not its."""
    h = phase14_harness
    dialog = _form(h, "CheckJump")
    # The same server under another name. The app runs in Isolated Mode here,
    # which has a known_hosts of its own.
    known = Path(os.environ["XDG_CONFIG_HOME"]) / "sshpilot" / "known_hosts"
    keys = [line.split()[1:3] for line in known.read_text().splitlines()
            if line and not line.startswith("#")]
    with known.open("a") as handle:
        handle.writelines(f"[localhost]:{h.openssh.port} {kind} {key}\n" for kind, key in keys)
    dialog.proxy_jump_row.set_text(f"{h.openssh.username}@localhost:{h.openssh.port}")
    dialog.password_row.set_text(h.openssh.password)
    h.pump_until(dialog.effective_settled, timeout=15.0, label="OpenSSH answered the form")
    dialog.test_connection_button.emit("activated")
    prompts = dialog._login_check_prompts
    h.pump_until(lambda: prompts._dialogs, timeout=30.0, label="the jump host's question")
    [question] = prompts._dialogs.values()
    assert question.get_heading() == "SSH authentication challenge", question.get_heading()
    assert "localhost" in question.get_body()
    assert prompts.typed == h.openssh.password, "still unused"
    h.pump(1000)
    # Closing the window answers the question first, as in every dialog.
    dialog.close()
    h.pump_until(lambda: dialog._login_check_running is None, timeout=30.0, label="check ended")
    assert not dialog.test_connection_button.get_subtitle(), "cancelled: nothing to report"
    dialog.close()
    h.pump_until(lambda: not dialog.get_visible(), timeout=10.0, label="closed")


def test_a_saved_connection_is_tested_with_its_saved_password(phase14_harness):
    h = phase14_harness
    h.stop_auth_helper()
    _trust_host_key(h)
    connection = h.add_password_connection("CheckSaved")
    prompt = h.answer_password_dialog(h.openssh.password)
    dialog = _open_editor(h, connection)
    text = _result(h, dialog, dialog.test_connection_button)
    assert text.startswith("Connected using "), text
    assert not prompt["answered"]

    # Changed: the old result goes, and the saved password is not used.
    h.pump_until(dialog.password_row.get_text, timeout=15.0, label="saved password shown")
    dialog.password_row.set_text("not the password")
    assert not dialog.test_connection_button.get_subtitle()
    text = _result(h, dialog, dialog.test_connection_button)
    assert prompt["answered"], "the typed one was refused, so it asked"
    assert text.startswith("Connected using "), text
    dialog.close()


def test_a_cleared_password_is_not_used(phase14_harness):
    h = phase14_harness
    h.stop_auth_helper()
    _trust_host_key(h)
    dialog = _open_editor(h, h.add_password_connection("CheckCleared"))
    h.pump_until(dialog.password_row.get_text, timeout=15.0, label="saved password shown")
    dialog.password_row.set_text("")
    # It asks, as the connection would after a save.
    prompt = h.answer_password_dialog(h.openssh.password)
    text = _result(h, dialog, dialog.test_connection_button)
    assert prompt["answered"], text
    assert text.startswith("Connected using "), text
    dialog.close()


def test_a_password_cleared_and_saved_is_not_used(phase14_harness):
    """Another connection to the same account keeps the shared password; this
    one is told not to use it, and so is a test of it."""
    h = phase14_harness
    h.stop_auth_helper()
    _trust_host_key(h)
    h.add_password_connection("KeepsPassword")
    connection = h.add_password_connection("LosesPassword")
    dialog = _open_editor(h, connection)
    h.pump_until(dialog.password_row.get_text, timeout=15.0, label="saved password shown")
    dialog.password_row.set_text("")
    connection = _save(h, dialog, "LosesPassword")

    dialog = _open_editor(h, connection)
    h.pump(1500)
    assert not dialog.password_row.get_text()
    prompt = h.answer_password_dialog(h.openssh.password)
    text = _result(h, dialog, dialog.test_connection_button)
    assert prompt["answered"], f"not asked: {text}"
    dialog.close()


def _assert_no_agent():
    """A key in an agent needs no passphrase, and would prove nothing.

    The daemon runs in this process, so its ssh gets this environment.
    """
    assert "SSH_AUTH_SOCK" not in os.environ
    listed = subprocess.run(["ssh-add", "-l"], capture_output=True, text=True)
    assert listed.returncode == 2, f"an agent answers: {listed.stdout}{listed.stderr}"


def test_a_key_passphrase_is_asked_for(phase14_harness):
    h = phase14_harness
    _assert_no_agent()
    h.stop_auth_helper()
    _trust_host_key(h)
    dialog = _open_editor(h, h.add_key_connection("CheckPassphrase", encrypted=True))
    prompt = h.answer_password_dialog(h.openssh.encrypted_key_passphrase)
    text = _result(h, dialog, dialog.test_connection_button)
    assert prompt["title"] == "Passphrase Required", (prompt, text)
    assert text == "Connected using Keys (publickey)"
    _assert_no_agent()
    dialog.close()


def test_a_saved_key_passphrase_is_used(phase14_harness):
    h = phase14_harness
    _assert_no_agent()
    # A short path: ssh cuts a long one in its question, and the saved
    # passphrase is found by it.
    key = Path(os.environ["HOME"]) / "id_check"
    shutil.copyfile(h.openssh.encrypted_key_path, key)
    key.chmod(0o600)
    shutil.copyfile(f"{h.openssh.encrypted_key_path}.pub", f"{key}.pub")
    dialog = _form(h, "CheckSavedPassphrase")
    dialog.key_editor.add_path(str(key))
    [(entry, _path, _norm)] = dialog.key_editor._passphrase_rows()
    entry.set_text(h.openssh.encrypted_key_passphrase)
    connection = _save(h, dialog, "CheckSavedPassphrase")

    dialog = _open_editor(h, connection)
    prompt = h.answer_password_dialog("wrong")
    text = _result(h, dialog, dialog.test_connection_button)
    assert text == "Connected using Keys (publickey)"
    assert not prompt["answered"]
    _assert_no_agent()
    dialog.close()


def test_a_jump_hosts_login_is_not_a_result(phase14_harness):
    """The jump host lets a key in, and says so, but does not connect onward."""
    h = phase14_harness
    h.stop_auth_helper()
    _trust_host_key(h)
    h._add_ssh_connection(
        "KeyHop",
        {"auth_method": 0, "key_select_mode": 1,
         "identity_files": [str(h.openssh.plain_key_path)]},
        extra_config="PreferredAuthentications publickey\nLogLevel VERBOSE\n")
    dialog = _new_connection_dialog(h)
    _fill_host(h, dialog, "BehindHop")
    dialog.proxy_jump_row.set_text("KeyHop")
    h.pump_until(dialog.effective_settled, timeout=15.0, label="OpenSSH answered the form")
    for row in (dialog.test_connection_button, dialog.accepted_methods_row):
        text = _result(h, dialog, row)
        assert text.startswith("Could not connect"), text
        assert _colour(h, row) == "red"
    dialog.close()


def test_a_jump_host_at_the_same_address_is_not_given_the_typed_password(phase14_harness):
    """Same user, same address, another port: its question reads the same."""
    h = phase14_harness
    dialog = _form(h, "CheckSameAddress")

    def pump(source, sink):
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass
        for end in (source, sink):
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def serve(listener):
        while True:
            try:
                client, _address = listener.accept()
            except OSError:
                return
            server = socket.create_connection(("127.0.0.1", h.openssh.port))
            for ends in ((client, server), (server, client)):
                threading.Thread(target=pump, args=ends, daemon=True).start()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        threading.Thread(target=serve, args=(listener,), daemon=True).start()
        port = listener.getsockname()[1]
        known = Path(os.environ["XDG_CONFIG_HOME"]) / "sshpilot" / "known_hosts"
        keys = [line.split()[1:3] for line in known.read_text().splitlines()
                if line and not line.startswith("#")]
        with known.open("a") as handle:
            handle.writelines(f"[127.0.0.1]:{port} {kind} {key}\n" for kind, key in keys)
        dialog.proxy_jump_row.set_text(f"{h.openssh.username}@127.0.0.1:{port}")
        dialog.password_row.set_text("for the target only")
        h.pump(1000)
        h.pump_until(dialog.effective_settled, timeout=15.0, label="OpenSSH answered the form")
        dialog.test_connection_button.emit("activated")
        prompts = dialog._login_check_prompts
        h.pump_until(lambda: prompts._dialogs or not prompts.typed, timeout=30.0,
                     label="the jump host's question")
        assert prompts.typed == "for the target only", "still unused"
        [question] = prompts._dialogs.values()
        assert question.get_heading() == "SSH authentication challenge"
        h.pump(1000)
        dialog.close()
        h.pump_until(lambda: dialog._login_check_running is None, timeout=30.0, label="ended")
        dialog.close()


def test_the_pre_connect_step_in_the_form_is_run(phase14_harness, tmp_path):
    h = phase14_harness
    h.stop_auth_helper()
    _trust_host_key(h)
    dialog = _open_editor(h, h.add_password_connection("CheckStep"))
    h.pump_until(dialog.password_row.get_text, timeout=15.0, label="saved password shown")
    assert _result(h, dialog, dialog.test_connection_button).startswith("Connected using ")
    ran = tmp_path / "ran"
    dialog.pre_command_command_radio.set_active(True)
    dialog.set_pre_command_text(f"touch '{ran}'")
    assert not dialog.test_connection_button.get_subtitle(), "about another form"
    assert _result(h, dialog, dialog.test_connection_button).startswith("Connected using ")
    assert ran.exists()
    dialog.close()
