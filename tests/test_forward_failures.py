"""Forwards ssh could not open: reading them, and who is told."""
import pytest

from sshpilot.api.events import EventType
from sshpilot.api.models.operations import TerminalForwardFailure, TerminalForwardsFailed
from sshpilot.api.transport.codec import (
    terminal_forwards_failed_from_wire,
    terminal_forwards_failed_to_wire,
)
from sshpilot.core.forward_failures import ForwardFailureReader
from sshpilot.daemon.terminal_warning_reporter import TerminalWarningReporter
from sshpilot.gtk.forward_failure_messages import forwards_failed_message
from tests.waiting import assert_never, wait_until

BIND = b"bind [127.0.0.1]:8080: Address already in use\r\n"
FULL = BIND + (
    b"channel_setup_fwd_listener_tcpip: cannot listen to port: 8080\r\n"
    b"Could not request local forwarding.\r\n")
REMOTE = b"Warning: remote port forwarding failed for listen port 9090\r\n"


def _read(*chunks):
    reader = ForwardFailureReader()
    for chunk in chunks:
        reader.feed(chunk)
    return reader


@pytest.mark.parametrize("log, failures", [
    (FULL, [TerminalForwardFailure(8080, False, "Address already in use")]),
    (BIND, [TerminalForwardFailure(8080, False, "Address already in use", partial=True)]),
    (REMOTE, [TerminalForwardFailure(9090, True)]),
    (b"debug1: bind [127.0.0.1]:8080: Address already in use\n", []),
    (b"Authenticated to h ([192.0.2.1]:22) using \"publickey\".\n", []),
])
def test_failures_are_read_from_the_log(log, failures):
    assert list(_read(log).failures) == failures
    assert list(_read(*(log[i:i + 7] for i in range(0, len(log), 7))).failures) == failures


def test_ssh_trying_again_is_not_a_second_failure():
    reader = _read(FULL)
    assert reader.feed(FULL) is False
    assert reader.output.splitlines() == FULL.decode().split("\r\n")[:-1]


def test_text_from_the_log_is_bounded():
    reader = _read(b"bind [::1]:80: \x1b[31m" + b"x" * 5000 + b"\n",
                   b"".join(b"Warning: remote port forwarding failed for listen port %d\n" % n
                            for n in range(1, 500)))
    assert "\x1b" not in reader.output
    assert len(reader.failures) == 50 and len(reader.failures[0].reason) < 300


def _reporter(running=True, elsewhere=False):
    sent = []
    reporter = TerminalWarningReporter(
        connection_of=lambda _session: "web" if running else None,
        opened_elsewhere=lambda _session, _port, _remote: elsewhere,
        publish=lambda *args, **ids: sent.append((args, ids)), gather_seconds=0.05)
    return reporter, sent


def test_failures_close_together_are_reported_once():
    reporter, sent = _reporter()
    reader = _read(FULL)
    reporter.forwards_failed("s1", reader.failures, reader.output)
    reader.feed(REMOTE)
    reporter.forwards_failed("s1", reader.failures, reader.output)
    wait_until(lambda: sent)
    assert_never(lambda: len(sent) > 1, seconds=0.2)
    (kind, notice), ids = sent[0]
    assert kind is EventType.SESSION_FORWARDS_FAILED
    assert [item.port for item in notice.failures] == [8080, 9090]
    assert ids == {"connection_id": "web", "session_id": "s1"}
    assert terminal_forwards_failed_from_wire(terminal_forwards_failed_to_wire(notice)) == notice


@pytest.mark.parametrize("state", [{"running": False}, {"elsewhere": True}])
def test_an_ended_session_or_a_forward_open_elsewhere_is_no_warning(state):
    reporter, sent = _reporter(**state)
    reader = _read(FULL)
    reporter.forwards_failed("s1", reader.failures, reader.output)
    assert_never(lambda: sent, seconds=0.2)


@pytest.mark.parametrize("failures, text", [
    ([TerminalForwardFailure(8080, False, "Address already in use")],
     "Port 8080 wasn't forwarded: Address already in use"),
    ([TerminalForwardFailure(8080, False, "Address already in use", True)],
     "Port 8080 is only partly forwarded: Address already in use"),
    ([TerminalForwardFailure(8080, False)], "Port 8080 wasn't forwarded"),
    ([TerminalForwardFailure(90, True)], "Port 90 on the server wasn't forwarded"),
    ([TerminalForwardFailure(90, True), TerminalForwardFailure(80, False, "x")],
     "Some ports weren't forwarded: 80, 90"),
])
def test_the_banner_says_which_port(failures, text):
    assert forwards_failed_message(TerminalForwardsFailed("web", "s1", tuple(failures))) == text
