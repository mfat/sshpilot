"""Which changes of a forward make the editor say that it stays on."""
from types import SimpleNamespace

import pytest

from sshpilot.api.models.operations import (
    ForwardType,
    SharedLogin,
    TerminalForward,
    TerminalForwardState,
)
from sshpilot.connection_dialog_forward_stays import ConnectionDialogForwardStaysMixin
from sshpilot.gtk.forward_stays_messages import forwards_stay_text
from sshpilot.shared_login_users import DASHBOARD, DOCKER_CONSOLE, STATUS_BAR

LOCAL = {"type": "local", "listen_addr": "localhost", "listen_port": 8080,
         "remote_host": "db", "remote_port": 80, "enabled": True}
IPV6 = {"type": "dynamic", "listen_addr": "[::1]", "listen_port": 1080, "enabled": True}
OFF = {**LOCAL, "listen_port": 9090, "enabled": False}


class _Editor(ConnectionDialogForwardStaysMixin):
    is_editing = True
    connection = SimpleNamespace(nickname="x", id="x")

    def __init__(self, login=SharedLogin(open=True, terminals=("s1",), lingers_seconds=60), on=()):
        self.asked, self.pending, self.shown = [], [], []
        client = SimpleNamespace(
            get_shared_login=lambda _id: login,
            check_terminal_forwards=lambda request: self.asked.append(request) or [
                TerminalForward(type=ForwardType(kind), bind_host=host, bind_port=port,
                                state=state, configured=True)
                for kind, host, port, state in on])
        bridge = SimpleNamespace(submit=lambda work, on_success, on_error: self.pending.append(
            lambda: on_success(work())))
        self.parent_window = SimpleNamespace(client=client, client_bridge=bridge, tab_view=None)
        self.forwarding_rules = [dict(LOCAL), dict(IPV6), dict(OFF)]
        self._remember_saved_forwards()
        self.shown.clear()

    def _show_forward_stays(self, text):
        self.shown.append(text)

    def change(self):
        self._check_dropped_forwards()
        while self.pending:
            self.pending.pop(0)()
        return self.shown[-1]


ON = [("local", "localhost", 8080, TerminalForwardState.ON),
      ("dynamic", "::1", 1080, TerminalForwardState.ON)]


def _turn_off(editor):
    editor.forwarding_rules[0]["enabled"] = False


def _delete(editor):
    del editor.forwarding_rules[1]


def _change_destination(editor):
    editor.forwarding_rules[0]["remote_host"] = "other"


def _change_port(editor):
    editor.forwarding_rules[0]["listen_port"] = 8081


@pytest.mark.parametrize("change", [_turn_off, _delete, _change_destination, _change_port])
def test_a_forward_that_is_on_is_said_to_stay(change):
    editor = _Editor(on=ON)
    change(editor)
    assert "Open now: 1 terminal." in editor.change()
    assert editor.asked[0].session_ids == ("s1",)


def _nothing(_editor):
    pass


def _add(editor):
    editor.forwarding_rules.append({**LOCAL, "listen_port": 7070})


def _turn_on_and_off_again(editor):
    editor.forwarding_rules[2]["enabled"] = True
    editor.forwarding_rules[2]["enabled"] = False


def _undo(editor):
    _turn_off(editor)
    assert editor.change()
    editor.forwarding_rules[0]["enabled"] = True


@pytest.mark.parametrize("change", [_nothing, _add, _turn_on_and_off_again, _undo])
def test_nothing_is_said_where_no_saved_forward_goes(change):
    editor = _Editor(on=ON)
    change(editor)
    assert editor.change() == ""


@pytest.mark.parametrize("login, on", [
    (SharedLogin(open=False), ON),
    (SharedLogin(open=True, lingers_seconds=60), []),
    (SharedLogin(open=True, lingers_seconds=60), ON[1:]),
    (SharedLogin(open=True), [("local", "localhost", 8080, TerminalForwardState.OFF)]),
    (SharedLogin(open=True), [("remote", "localhost", 8080, TerminalForwardState.ON)]),
    (SharedLogin(open=True), [("local", "localhost", 8080, TerminalForwardState.UNKNOWN)]),
], ids=["not shared", "none", "another", "off", "remote", "not known"])
def test_nothing_is_said_of_a_forward_that_is_not_known_to_be_on(login, on):
    editor = _Editor(login, on)
    _turn_off(editor)
    assert editor.change() == ""


def test_an_answer_that_comes_after_the_next_change_or_after_closing_is_dropped():
    editor = _Editor(on=ON)
    _turn_off(editor)
    editor._check_dropped_forwards()
    editor.forwarding_rules[0]["enabled"] = True
    editor._check_dropped_forwards()
    editor.pending.pop(0)()
    assert editor.shown == [""]

    _turn_off(editor)
    editor._check_dropped_forwards()
    editor._forget_dropped_forwards()
    editor.pending.pop(0)()
    assert editor.shown == [""]


@pytest.mark.parametrize("seconds, end", [
    (60, "until 1 minute after everything using this host is closed."),
    (600, "until 10 minutes after everything using this host is closed."),
    (45, "until 45 seconds after everything using this host is closed."),
    (0, "until everything using this host is closed."),
    (None, "until the shared connection ends."),
])
def test_it_says_when_the_forward_ends(seconds, end):
    assert forwards_stay_text(SharedLogin(open=True, lingers_seconds=seconds), ()).endswith(end)


def test_it_names_what_is_open_where_that_is_known():
    login = dict(open=True, terminals=("a", "b"), file_managers=1, commands=1, outside=1)
    everything = {DASHBOARD, STATUS_BAR, DOCKER_CONSOLE}
    assert forwards_stay_text(SharedLogin(**login), everything).splitlines()[1] == (
        "Open now: 2 terminals, file manager, dashboard, status bar, Docker Console, "
        "1 other SSH session.")
    assert "1 running command" in forwards_stay_text(SharedLogin(**login), ())
    # Not Linux: who else is there is not known.
    assert "Open now" not in forwards_stay_text(SharedLogin(**login, complete=False), ())
