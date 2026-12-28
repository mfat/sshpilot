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
from sshpilot.gtk.forward_failure_messages import forwards_failed_lines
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


@pytest.mark.parametrize("line, listen, remote", [
    ("channel_setup_fwd_listener_tcpip: getaddrinfo(nohost): Name or service not known",
     "nohost", False),
    ("unix_listener: cannot bind to path /t/a b.sock: Address already in use",
     "/t/a b.sock", False),
    ('unix_listener: path "/t/long" too long for Unix domain socket', "/t/long", False),
    ("unix_listener: refusing to unlink non-socket /t/file", "/t/file", False),
    ("Local listening path too long: /t/long", "/t/long", False),
    ("Warning: remote port forwarding failed for listen path /t/s", "/t/s", True),
])
def test_failures_without_a_port_are_told_too(line, listen, remote):
    after = "" if remote else "\nCould not request local forwarding."
    reader = _read(f"{line}{after}\n".encode())
    (failure,) = reader.failures
    assert (failure.port, failure.listen, failure.remote) == (0, listen, remote)
    notice = TerminalForwardsFailed("web", "s1", reader.failures, reader.output)
    assert forwards_failed_lines(notice) == (line,)
    assert terminal_forwards_failed_from_wire(terminal_forwards_failed_to_wire(notice)) == notice


def test_the_socket_of_a_shared_connection_is_no_forward():
    assert not _read(b"unix_listener: cannot bind to path /cm/35b5.hXhvnOwTeT9kHHHs: "
                     b"No such file or directory\n").failures


def _reporter(running=True, elsewhere=False):
    sent = []
    reporter = TerminalWarningReporter(
        connection_of=lambda _session: "web" if running else None,
        is_missing=lambda _session, _failure: not elsewhere,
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


def test_the_banner_has_ssh_s_own_lines():
    reader = _read(FULL, REMOTE, BIND.replace(b"8080", b"808"))
    notice = TerminalForwardsFailed("web", "s1", reader.failures, reader.output)
    assert forwards_failed_lines(notice) == (
        "bind [127.0.0.1]:8080: Address already in use",
        "Warning: remote port forwarding failed for listen port 9090",
        "bind [127.0.0.1]:808: Address already in use",
    )
    # One that another terminal has open is not among the failures.
    notice = TerminalForwardsFailed("web", "s1", reader.failures[1:2], reader.output)
    assert forwards_failed_lines(notice) == (
        "Warning: remote port forwarding failed for listen port 9090",)
