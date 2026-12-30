"""What Test Connection reads out of OpenSSH's messages."""
from types import SimpleNamespace

import pytest

from sshpilot.api.models.broadcast import HostCommandState, LoginCheck
from sshpilot.connection_dialog_login_check import run_login_check
from sshpilot.gtk.login_check_messages import accepted_methods_text, test_result_text as result_text
from sshpilot.ssh_login_check import LoginOutcome, LoginResult, read_login

OK = 'Authenticated to web.example ([192.0.2.1]:22) using "publickey".\n'
DENIED = "bob@web.example: Permission denied (publickey,password).\n"


@pytest.mark.parametrize("code, log, outcome", [
    (0, OK, LoginOutcome.LOGGED_IN),
    (1, "Welcome\n" + OK + "% Invalid input\n", LoginOutcome.LOGGED_IN),  # a router
    (255, OK + "Connection closed\n", LoginOutcome.LOGGED_IN),
    (255, "banner\n" + DENIED, LoginOutcome.DENIED),
    (255, "Host key verification failed.\n", LoginOutcome.HOST_KEY),
    (255, "ssh: Could not resolve hostname x: Name or service not known\n",
     LoginOutcome.NAME_NOT_FOUND),
    (255, "ssh: connect to host x port 22: Connection refused\n", LoginOutcome.REFUSED),
    (255, "ssh: connect to host x port 22: No route to host\n", LoginOutcome.UNREACHABLE),
    (255, "ssh: connect to host x port 22: Connection timed out\n", LoginOutcome.NO_RESPONSE),
    (255, "Connection timed out during banner exchange\nConnection to x port 22 timed out\n",
     LoginOutcome.NO_RESPONSE),
    (255, "kex_exchange_identification: read\n", LoginOutcome.FAILED),
    (None, "", LoginOutcome.FAILED),
])
def test_outcomes(code, log, outcome):
    assert read_login(code, log).outcome is outcome


JUMP_ENDED = ("kex_exchange_identification: Connection closed by remote host\n"
              "Connection closed by UNKNOWN port 65535\n")


@pytest.mark.parametrize("stderr", [
    OK,                                             # a jump host's own login
    OK + "Killed by signal 1.\n",
    'Authenticated to web.example ([192.0.2.1]:22) using "password".\n',      # a banner
])
def test_only_the_targets_own_log_says_it_worked(stderr):
    result = read_login(255, DENIED, stderr)
    assert result.outcome is LoginOutcome.DENIED
    assert result.accepted == ("publickey", "password")
    assert read_login(255, "", stderr).outcome is LoginOutcome.FAILED


def test_a_servers_goodbye_cannot_claim_a_login():
    log = "Received disconnect from 192.0.2.1 port 22:2: bye\n" + OK
    assert read_login(255, log).outcome is LoginOutcome.FAILED
    assert read_login(255, OK + log).outcome is LoginOutcome.LOGGED_IN


def test_a_jump_hosts_failure_is_not_the_targets():
    refused = read_login(255, JUMP_ENDED, "j@jump: Permission denied (publickey).\n")
    assert refused.outcome is LoginOutcome.JUMP_HOST
    closed = read_login(255, JUMP_ENDED, "ssh: connect to host jump port 22: Connection refused\n")
    assert closed.outcome is LoginOutcome.FAILED
    assert "host jump" in result_text(closed)


def test_a_configuration_ssh_cannot_read_is_quoted():
    text = result_text(read_login(255, "", "command-line: line 0: Bad configuration option: x\n"))
    assert text.endswith("Bad configuration option: x")


def test_texts():
    assert result_text(read_login(0, OK)) == "Connected using Keys (publickey)"
    denied = read_login(255, DENIED)
    assert denied.accepted == ("publickey", "password")
    assert accepted_methods_text(denied) == "Keys (publickey), Password"
    assert result_text(denied).endswith("The server accepts: Keys (publickey), Password")
    assert result_text(read_login(255, "odd {thing}\n")) == "Could not connect: odd {thing}"
    silent = read_login(255, "Connection to x port 22 timed out\n")
    assert result_text(silent) == accepted_methods_text(silent) == "No response"
    assert result_text(read_login(-15, "", timed_out=True)) == "The connection timed out"


@pytest.mark.parametrize("peer, stderr", [
    ("127.0.0.1 port 2203", ""),
    ("UNKNOWN port 65535",
     'Authenticated to 127.0.0.1 ([127.0.0.1]:2201) using "publickey".\n'),
    ("UNKNOWN port 65535", "Warning: Permanently added 'jump' to the list of known hosts.\n"),
])
def test_too_many_keys_is_a_refused_login(peer, stderr):
    result = read_login(255, f"Received disconnect from {peer}:2: Too many authentication "
                             f"failures\nDisconnected from {peer}\n", stderr)
    assert result == LoginResult(LoginOutcome.DENIED)
    assert result_text(result) == accepted_methods_text(result) == "The login was refused"


def test_a_long_message_is_cut():
    detail = read_login(255, "x" * 5000 + "\n").detail
    assert len(detail) == 200 and detail.endswith("…")
    assert read_login(255, "x" * 200 + "\n").detail == "x" * 200


class _Client:
    def __init__(self, *states):
        self.states, self.cancelled = list(states), 0

    def open_draft_test_connection(self, request):
        self.draft = request
        return SimpleNamespace(id="adhoc-1")

    def start_broadcast_command(self, request):
        self.request = request
        return self.get_broadcast_command("op")

    def get_broadcast_command(self, _operation_id):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return SimpleNamespace(
            operation=SimpleNamespace(operation_id="op", state=SimpleNamespace(value=state)),
            targets=(SimpleNamespace(state=HostCommandState.FAILED, exit_code=255,
                                     stderr=OK, login_log=DENIED,
                                     failure=None),))

    def cancel_broadcast_command(self, _operation_id):
        self.cancelled += 1


EDIT = SimpleNamespace(refusal=None, evaluation=None, text="Host web\n", host="web", file="")


def test_the_unsaved_text_is_what_is_tried():
    client, bound = _Client("running", "failed"), []
    result = run_login_check(client, EDIT, LoginCheck.METHODS, bind=bound.append,
                             stopped=lambda: False, poll=0)
    assert result.accepted == ("publickey", "password") and bound == ["op"]
    assert (client.draft.text, client.draft.host) == ("Host web\n", "web")
    assert client.request.policy.login_check is LoginCheck.METHODS


@pytest.mark.parametrize("code, text", [
    ("pre_connect_failed", "The pre-connect step failed"),
    ("session_startup_failed", "SSH could not be started"),
    ("broadcast_launch_failed", "SSH could not be started"),
    ("validation_failed", "Could not connect"),
])
def test_the_app_words_what_the_daemon_only_names(monkeypatch, code, text):
    client = _Client("failed")
    [target] = client.get_broadcast_command("op").targets
    target.exit_code = None
    target.failure = SimpleNamespace(code=code, message="The daemon's own English")
    monkeypatch.setattr(client, "get_broadcast_command", lambda _op: SimpleNamespace(
        operation=SimpleNamespace(operation_id="op", state=SimpleNamespace(value="failed")),
        targets=(target,)))
    result = run_login_check(client, EDIT, LoginCheck.LOGIN, bind=lambda _op: None,
                             stopped=lambda: False, poll=0)
    assert result_text(result) == accepted_methods_text(result) == text


def test_a_check_nobody_waits_for_is_cancelled():
    client = _Client("running")
    assert run_login_check(client, EDIT, LoginCheck.LOGIN, bind=lambda _op: None,
                           stopped=lambda: True, poll=0) is None
    assert client.cancelled == 1
