"""A reply that does not decode fails its request, not the transport."""

import pytest

from sshpilot.api.daemon_client import DaemonClient
from sshpilot.api.errors import ErrorCode, SshPilotError


def test_undecodable_reply_fails_only_its_request():
    # ANT-2026-WZTZBREF: closing the transport here looped: every reconnect
    # asked again for the same host and lost the connection again.
    client = DaemonClient.__new__(DaemonClient)
    failed = []
    client._fail_transport = failed.append
    with pytest.raises(SshPilotError) as raised:
        client._fail_protocol("The daemon returned invalid connection editor details")
    assert raised.value.code is ErrorCode.PROTOCOL_ERROR
    assert failed == []


def test_client_refuses_a_socket_directory_another_user_could_own(tmp_path):
    # ANT-2026-QGM5KQR6: the /tmp/sshpilot-<uid> fallback can be created
    # first by another user; the client connected to whatever listened there.
    import os

    from sshpilot.api.daemon_client import _require_private_socket_parent

    if not hasattr(os, "getuid"):
        return
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    with pytest.raises(OSError):
        _require_private_socket_parent(shared / "sshpilotd.sock")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    os.chmod(private, 0o700)
    _require_private_socket_parent(private / "sshpilotd.sock")


def test_transport_copy_of_a_long_key_and_long_list_is_linear():
    # ANT-2026-2NEE4OBR: a path string per item cost key length x items.
    import time

    from sshpilot.api._safe_values import copy_transport_value

    started = time.process_time()
    copy_transport_value({"k" * 1_000_000: [0] * 500_000})
    assert time.process_time() - started < 5
