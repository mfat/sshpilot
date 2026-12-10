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
