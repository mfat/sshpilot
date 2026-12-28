"""ssh's warnings for a terminal that works: which, and when they are told."""
import pytest

from sshpilot.api.events import EventType
from sshpilot.api.transport.codec import (
    terminal_ssh_warnings_from_wire,
    terminal_ssh_warnings_to_wire,
)
from sshpilot.core.ssh_warnings import SshWarningReader
from sshpilot.daemon.terminal_warning_reporter import TerminalWarningReporter
from tests.waiting import assert_never, wait_until

AT = "@" * 59
KEY = [
    AT, "@         WARNING: UNPROTECTED PRIVATE KEY FILE!          @", AT,
    "Permissions 0644 for '/k/id' are too open.",
    "It is required that your private key files are NOT accessible by others.",
    "This private key will be ignored.",
    'Load key "/k/id": bad permissions',
]
HOST = [
    AT, "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @", AT,
    "IT IS POSSIBLE THAT SOMEONE IS DOING SOMETHING NASTY!",
    "Offending ED25519 key in /k/known_hosts:1",
    "Agent forwarding is disabled to avoid man-in-the-middle attacks.",
]
DNS = [
    AT, "@       WARNING: POSSIBLE DNS SPOOFING DETECTED!          @", AT,
    "The ED25519 host key for h has changed,",
    "and its host key have changed at the same time.",
]
SERVER = [
    "Warning: ssh server tried agent forwarding.",
    "Warning: this is probably a break-in attempt by a malicious server.",
]


def _read(lines, size=None):
    reader = SshWarningReader()
    data = ("\r\n".join(["debug1: before", *lines, "debug1: after", "not a warning"]) + "\r\n").encode()
    for at in range(0, len(data), size or len(data)):
        reader.feed(data[at:at + (size or len(data))])
    return reader


@pytest.mark.parametrize("lines, message", [
    (KEY, KEY[3]),
    (HOST, "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"),
    (DNS, "WARNING: POSSIBLE DNS SPOOFING DETECTED!"),
    (SERVER, SERVER[0]),
    (['sign_and_send_pubkey: signing failed for ED25519 "/k/id" from agent: agent refused operation'],
     None),
    (["sign_and_send_pubkey: no mutual signature supported"], None),
    (["identity_sign: private key /k/id contents do not match public"], None),
    (['Cannot forward agent socket path "/k/agent": No such file or directory'], None),
    (['DISPLAY "bad;x" invalid; disabling X11 forwarding'], None),
    (["Tunnel device open failed.", "Could not request tunnel forwarding."],
     "Could not request tunnel forwarding."),
    (["Failed to add the host to the list of known hosts (/k/known_hosts)."], None),
    (["no such identity: /k/none: No such file or directory"], None),
    (['Load key "/k/id": error in libcrypto'], None),
    (['Load key "/k/id": invalid format'], None),
    (["X11 forwarding request failed on channel 0"], None),
    (["Warning: untrusted X11 forwarding setup failed: xauth key data not generated"], None),
    (["ControlSocket /k/cm already exists, disabling multiplexing"], None),
])
@pytest.mark.parametrize("size", [None, 7])
def test_a_warning_is_shown_in_ssh_s_words(lines, message, size):
    reader = _read(lines, size)
    assert reader.messages == (message or lines[0],)
    assert reader.output.splitlines() == lines


@pytest.mark.parametrize("line", [
    "Warning: Permanently added '[127.0.0.1]:22' (ED25519) to the list of known hosts.",
    "** WARNING: connection is not using a post-quantum key exchange algorithm.",
    "Warning: No xauth data; using fake authentication data for X11 forwarding.",
    'Authenticated to h ([192.0.2.1]:22) using "publickey".',
])
def test_what_comes_with_ordinary_servers_is_not_shown(line):
    assert _read([line]).messages == ()


def test_two_framed_warnings_in_a_row_are_both_shown():
    reader = _read([*DNS, *HOST])
    assert [message.split()[1] for message in reader.messages] == ["POSSIBLE", "REMOTE"]
    assert reader.output.splitlines() == [*DNS, *HOST]


def test_the_amount_is_bounded():
    reader = _read([f"no such identity: /k/{n}{'x' * 1000}: No" for n in range(100)])
    assert len(reader.messages) <= 10 and len(reader.output) < 60 * 301


def test_a_warning_before_the_login_waits_for_the_terminal():
    sent, running = [], []
    reporter = TerminalWarningReporter(
        connection_of=lambda session: "web" if session in running else None,
        opened_elsewhere=lambda *_args: False,
        publish=lambda *args, **_ids: sent.append(args), gather_seconds=0.05)
    reader = _read(KEY)
    reporter.warned("s1", reader.messages, lambda: reader.output)
    reporter.warned("s2", reader.messages, lambda: reader.output)
    assert_never(lambda: sent, seconds=0.2)

    reporter.closed("s2")
    running += ["s1", "s2"]
    reporter.running("s1")
    reporter.running("s2")
    wait_until(lambda: sent)
    assert_never(lambda: len(sent) > 1, seconds=0.2)
    kind, notice = sent[0]
    assert kind is EventType.SESSION_SSH_WARNINGS and notice.session_id == "s1"
    assert terminal_ssh_warnings_from_wire(terminal_ssh_warnings_to_wire(notice)) == notice
