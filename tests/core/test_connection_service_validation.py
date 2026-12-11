"""Edits are validated like creates."""

import pytest

from sshpilot.core.connections.service import ConnectionService
from sshpilot.core.errors import CoreError


def test_edit_refuses_a_host_create_refuses():
    # ANT-2026-7WTJSSJC: "--trace=<file>" as a telnet host empties that file.
    service = ConnectionService(autosave=False)
    service.create({"nickname": "t", "host": "box", "protocol": "telnet", "port": 23})
    with pytest.raises(CoreError):
        service.update("t", {"host": "--trace=/home/u/.ssh/id_ed25519"})
    with pytest.raises(CoreError):
        service.update("t", {"port": 99999})
    assert service.update("t", {"host": "box2"}).host == "box2"


def test_group_names_refuse_control_characters():
    # ANT-2026-F2MEHVRU: a NUL left the connection store read-only.
    service = ConnectionService(autosave=False)
    with pytest.raises(CoreError):
        service.create_group("lab\x00x")
    group = service.create_group("lab")
    with pytest.raises(CoreError):
        service.rename_group(group.id, "a\nb")
