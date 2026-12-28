"""Unit tests for the trusted OpenSSH diagnostics parser."""

from __future__ import annotations

import pytest

from sshpilot.core.ssh_diagnostics import (
    SshDiagnosticParser,
    SshDiagnosticState,
)


def _feed(*chunks: str):
    parser = SshDiagnosticParser()
    result = None
    for chunk in chunks:
        result = parser.feed(chunk.encode("utf-8"))
        if result is not None:
            break
    if result is None:
        result = parser.close()
    return result


def test_direct_publickey_authentication_marker():
    result = _feed(
        "debug1: KEX: host key algorithm: ssh-ed25519\n"
        'debug1: Authenticated to example.test ([127.0.0.1]:22) '
        'using "publickey".\n'
        "debug1: channel 0: new [client-session]\n"
    )
    assert result is not None
    assert result.state is SshDiagnosticState.AUTHENTICATED


def test_keyboard_interactive_authentication_marker():
    result = _feed(
        "debug1: Authentications that can continue: "
        "publickey,keyboard-interactive,password\n"
        'debug1: Authenticated to gateway.example ([10.0.0.1]:2222) '
        'using "keyboard-interactive".\n'
    )
    assert result is not None
    assert result.state is SshDiagnosticState.AUTHENTICATED


def test_controlmaster_client_session_marker():
    result = _feed(
        "debug1: Connection to master at /run/user/1000/sshpilot/cm/abc "
        "running pid 1234 using control socket\n"
        "debug1: mux_client_request_session: master session id: 7\n"
        "debug1: channel 0: new [client-session]\n"
    )
    assert result is not None
    assert result.state is SshDiagnosticState.MUX_SESSION_OPENED


def test_connection_refused_is_failed():
    result = _feed("ssh: connect to host example.test port 22: Connection refused\n")
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED
    assert "Connection refused" in result.detail


def test_no_route_to_host_is_failed():
    result = _feed("ssh: connect to host 192.0.2.1 port 22: No route to host\n")
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED
    assert "No route to host" in result.detail


def test_unknown_host_is_failed():
    result = _feed(
        "ssh: Could not resolve hostname does-not-exist: "
        "Name or service not known\n"
    )
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED
    assert "could not resolve" in result.detail.lower()


def test_host_key_verification_failed_is_failed():
    result = _feed(
        "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
        "Host key verification failed.\n"
    )
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED
    assert "Host key verification failed" in result.detail


def test_connection_timed_out_is_failed():
    result = _feed("ssh: connect to host example.test port 22: Connection timed out\n")
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED
    assert "timed out" in result.detail


def test_terminal_permission_denied_is_failed():
    result = _feed(
        "debug1: Authentications that can continue: publickey,password\n"
        "debug1: No more authentication methods to try.\n"
        "alice@example.test: Permission denied (publickey,password).\n"
    )
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED
    assert "Permission denied" in result.detail


def test_retriable_permission_denied_stays_pending():
    # A wrong first password must not kill a session that may still succeed.
    result = _feed("Permission denied, please try again.\n")
    assert result is None
    result = _feed(
        "Permission denied, please try again.\n"
        'debug1: Authenticated to example.test ([127.0.0.1]:22) '
        'using "password".\n'
    )
    assert result is not None
    assert result.state is SshDiagnosticState.AUTHENTICATED


def test_debug_noise_and_prompts_stay_pending():
    result = _feed(
        "debug1: Connecting to example.test [127.0.0.1] port 22.\n"
        "debug1: kex: algorithm: curve25519-sha256\n"
        "debug1: Server host key: ssh-ed25519 SHA256:AAAA\n"
        "debug1: Next authentication method: password\n"
        "debug1: Authentications that can continue: publickey,password\n"
    )
    assert result is None
    assert _feed("") is None


def test_partial_lines_are_retained_across_chunks():
    parser = SshDiagnosticParser()
    assert parser.feed(b"debug1: Authenticated to exa") is None
    assert parser.feed(b'mple.test ([127.0.0.1]:22) using "pub') is None
    result = parser.feed(b'lickey".\n')
    assert result is not None
    assert result.state is SshDiagnosticState.AUTHENTICATED


def test_trailing_unterminated_line_is_flushed_on_close():
    parser = SshDiagnosticParser()
    assert parser.feed(b"ssh: connect to host x port 22: Connection refused") is None
    result = parser.close()
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED


def test_decisive_result_latches_and_ignores_later_input():
    parser = SshDiagnosticParser()
    first = parser.feed(
        b"ssh: connect to host x port 22: Connection refused\n"
    )
    assert first is not None
    assert first.state is SshDiagnosticState.FAILED
    assert parser.feed(b'debug1: Authenticated to example.test using "publickey".\n') is None
    assert parser.close() is None


def test_post_auth_forward_failure_after_authenticated():
    """ExitOnForwardFailure lines arrive on -E after Authenticated to."""
    parser = SshDiagnosticParser()
    first = parser.feed(
        b'debug1: Authenticated to example.test ([127.0.0.1]:22) '
        b'using "publickey".\n'
        b"bind [127.0.0.1]:53: Permission denied\n"
        b"Could not request local forwarding.\n"
    )
    assert first is not None
    assert first.state is SshDiagnosticState.AUTHENTICATED
    second = parser.feed(b"")
    assert second is not None
    assert second.state is SshDiagnosticState.FAILED
    assert "Permission denied" in second.detail or "local forwarding" in second.detail.lower()


def test_multiple_failure_markers_report_first():
    result = _feed(
        "debug1: connect to address 127.0.0.1 port 22: Connection refused\n"
        "debug1: Trying again\n"
        "ssh: connect to host example.test port 22: Connection refused\n"
    )
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED


def test_denied_with_no_accepted_method_attempted_is_flagged():
    """The server takes keyboard-interactive; the host is set to try password."""
    result = _feed(
        "debug1: Authentications that can continue: keyboard-interactive\n"
        "debug1: No more authentication methods to try.\n"
        "pilot@example.test: Permission denied (keyboard-interactive).\n"
    )
    assert result.state is SshDiagnosticState.FAILED
    assert result.no_accepted_method_tried is True


def test_denied_after_an_accepted_method_was_attempted_is_not_flagged():
    result = _feed(
        "debug1: Authentications that can continue: publickey,password\n"
        "debug1: Next authentication method: publickey\n"
        "debug1: Offering public key: /k ED25519 SHA256:x explicit\n"
        "debug1: Authentications that can continue: publickey,password\n"
        "debug1: No more authentication methods to try.\n"
        "pilot@example.test: Permission denied (publickey,password).\n"
    )
    assert result.state is SshDiagnosticState.FAILED
    assert result.no_accepted_method_tried is False


def test_other_failures_are_not_flagged():
    result = _feed("ssh: connect to host example.test port 22: Connection refused\n")
    assert result.no_accepted_method_tried is False


def test_master_that_cannot_listen_fails_after_authenticated():
    """A missing ControlPath directory: ssh authenticates, then exits 255."""
    parser = SshDiagnosticParser()
    first = parser.feed(
        b'Authenticated to example.test ([127.0.0.1]:22) using "publickey".\n'
        b"unix_listener: cannot bind to path /home/u/cm/35b51b69.hXhvnOwTeT9kHHHs: "
        b"No such file or directory\n"
    )
    assert first is not None
    assert first.state is SshDiagnosticState.AUTHENTICATED
    second = parser.feed(b"")
    assert second is not None
    assert second.state is SshDiagnosticState.FAILED
    assert second.detail.startswith("unix_listener: cannot bind to path")


def test_control_path_too_long_fails_before_connecting():
    result = _feed(
        "ControlPath too long ('/home/u/cm/35b51b69cd6b6926659231ffe7f53eb46ae9e8bd' "
        ">= 108 bytes)\n"
    )
    assert result is not None
    assert result.state is SshDiagnosticState.FAILED


#: ssh joining a shared connection while another program has the port.
_SHARED_FORWARD_REFUSED = (
    b"mux_client_forward: forwarding request failed: Port forwarding failed\r\n"
    b"muxclient: master forward request failed\r\n"
)


def test_a_forward_the_shared_connection_refused_is_not_the_end():
    """ssh goes on and logs in by itself; only that decides."""
    parser = SshDiagnosticParser()
    assert parser.feed(_SHARED_FORWARD_REFUSED) is None
    result = parser.feed(b'Authenticated to h ([192.0.2.1]:22) using "publickey".\r\n')
    assert result.state is SshDiagnosticState.AUTHENTICATED

    parser = SshDiagnosticParser()
    parser.feed(_SHARED_FORWARD_REFUSED)
    result = parser.feed(b"ssh: connect to host h port 22: Connection refused\r\n")
    assert result.state is SshDiagnosticState.FAILED
    assert "Connection refused" in result.detail


_AUTHENTICATED = b'Authenticated to h ([192.0.2.1]:22) using "publickey".\r\n'
_FORWARD_FAILED = (
    b"bind [127.0.0.1]:8080: Address already in use\r\n"
    b"channel_setup_fwd_listener_tcpip: cannot listen to port: 8080\r\n"
    b"Could not request local forwarding.\r\n"
)
_SESSION_STARTS = b"debug1: channel 1: new session [client-session] (inactive timeout: 0)\r\n"


def _results(*chunks):
    parser, found = SshDiagnosticParser(), []
    for chunk in chunks:
        result = parser.feed(chunk)
        while result is not None:
            found.append((result.state, result.detail))
            result = parser.feed(b"")
    return found


def test_a_forward_ssh_goes_on_without_is_not_why_it_ends_later():
    states = [state for state, _detail in _results(
        _AUTHENTICATED, _FORWARD_FAILED, _SESSION_STARTS,
        b"Timeout, server h not responding.\r\n",
        b"client_loop: send disconnect: Broken pipe\r\n")]
    failed, ok = SshDiagnosticState.FAILED, SshDiagnosticState.AUTHENTICATED
    assert states == [ok, failed, ok, failed]
    assert "Broken pipe" in _results(
        _AUTHENTICATED + _FORWARD_FAILED + _SESSION_STARTS
        + b"client_loop: send disconnect: Broken pipe\r\n")[-1][1]


def test_a_forward_that_ends_ssh_stays_the_reason():
    state, detail = _results(_AUTHENTICATED, _FORWARD_FAILED)[-1]
    assert state is SshDiagnosticState.FAILED and "Address already in use" in detail
    state, detail = _results(
        _AUTHENTICATED, _SESSION_STARTS,
        b"Error: remote port forwarding failed for listen port 90\r\n")[-1]
    assert state is SshDiagnosticState.FAILED and "listen port 90" in detail


def test_a_refused_remote_forward_or_a_silent_target_is_no_failure():
    assert len(_results(
        _AUTHENTICATED, _SESSION_STARTS,
        b"Warning: remote port forwarding failed for listen port 90\r\n",
        b"channel 3: open failed: connect failed: Connection refused\r\n")) == 1


@pytest.mark.parametrize("line", [
    b'Load key "/k/id": Permission denied',
    b'sign_and_send_pubkey: signing failed for RSA "/k/id" from agent: Connection refused',
    b'Cannot forward agent socket path "/k/agent": Permission denied',
    b"Could not create directory '/home/u/.ssh' (Permission denied).",
    b"hostfile_replace_entries: mkstemp: Permission denied",
    b"connect to 127.0.0.1 port 80 failed: Connection refused",
    b"Warning: Could not request remote forwarding.",
])
def test_a_reason_ssh_gives_in_passing_does_not_end_the_login(line):
    parser = SshDiagnosticParser()
    assert parser.feed(line + b"\r\n") is None
    assert parser.feed(_AUTHENTICATED).state is SshDiagnosticState.AUTHENTICATED
    assert parser.feed(line + b"\r\n") is None


@pytest.mark.parametrize("line", [
    "Timeout, server 192.0.2.1 not responding.",
    "Received disconnect from 192.0.2.1 port 22:11: Idle for too long",
    "ssh: connect to host h port 22: Connection refused",
    "u@h: Permission denied (publickey).",
])
def test_the_reason_a_connection_ended_is_kept(line):
    parser = SshDiagnosticParser()
    parser.feed(_AUTHENTICATED)
    result = parser.feed(line.encode() + b"\r\n")
    assert (result.state, result.detail) == (SshDiagnosticState.FAILED, line)


@pytest.mark.parametrize("line", [
    b"channel_setup_fwd_listener_tcpip: getaddrinfo(nohost): Name or service not known",
    b"unix_listener: cannot bind to path /t/s: Address already in use",
])
def test_a_listen_address_or_file_that_failed_is_not_blamed_later(line):
    failed = line + b"\r\nCould not request local forwarding.\r\n"
    states = [state for state, _detail in _results(_AUTHENTICATED, failed, _SESSION_STARTS)]
    assert states[-1] is SshDiagnosticState.AUTHENTICATED
    assert _results(_AUTHENTICATED, failed)[-1] == (SshDiagnosticState.FAILED, line.decode())
