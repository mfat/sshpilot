"""The host-info request's optional ``interactive`` flag on the wire."""

from __future__ import annotations

import pytest

from sshpilot.api.models.common import ConnectionId
from sshpilot.api.models.host_info import HostInfoProbe, HostInfoRequest
from sshpilot.api.transport.codec import (
    host_info_request_from_wire,
    host_info_request_to_wire,
)

CONNECTION = ConnectionId("conn-1")


def test_a_prompting_request_is_unchanged_on_the_wire():
    # Byte-identical to what daemons before the flag accept.
    wire = host_info_request_to_wire(HostInfoRequest(CONNECTION))
    assert wire == {"connection_id": "conn-1", "probe": "full"}
    assert host_info_request_from_wire(wire).interactive is True


def test_a_non_prompting_request_round_trips():
    request = HostInfoRequest(CONNECTION, HostInfoProbe.FULL, interactive=False)
    wire = host_info_request_to_wire(request)
    assert wire["interactive"] is False
    assert host_info_request_from_wire(wire) == request


def test_interactive_must_be_a_real_boolean():
    with pytest.raises(ValueError):
        host_info_request_from_wire(
            {"connection_id": "conn-1", "probe": "full", "interactive": "no"}
        )
    with pytest.raises(TypeError):
        HostInfoRequest(CONNECTION, interactive=0)
