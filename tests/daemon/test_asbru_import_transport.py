"""Ásbrú notices survive the actual daemon request/response path."""

import pytest

from sshpilot.api import DaemonClient
from sshpilot.api.models.connections import AsbruImportMessageCode as Code, AsbruImportRequest


pytest.importorskip("yaml")


def test_asbru_preview_and_import_return_structured_messages(daemon_factory, tmp_path):
    server, _manager = daemon_factory()
    client = DaemonClient(socket_path=server.socket_path)

    export = tmp_path / "export.yml"
    export.write_text(
        "one:\n  _is_group: 0\n  name: new-host\n  method: SSH\n  ip: 192.0.2.12\n"
        "two:\n  _is_group: 0\n  name: desktop\n  method: VNC\n  ip: 192.0.2.13\n",
        encoding="utf-8",
    )
    preview = client.preview_asbru_import(str(export))
    assert preview.ok
    assert preview.connections_to_add == ("new-host",)
    assert preview.warnings[0].code is Code.SKIPPED_NON_SSH
    assert preview.warnings[0].parameters == {"name": "desktop", "method": "VNC"}

    result = client.import_asbru(AsbruImportRequest(source=str(export)))
    assert result.ok
    assert result.connections_added == ("new-host",)
    assert result.message.code is Code.IMPORTED
    assert result.warnings == preview.warnings
    client.close()


def test_large_import_keeps_its_clients_connected(tmp_path):
    """More connections than a client's event queue holds arrive in one commit."""
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore
    from sshpilot.daemon import DaemonServer
    from sshpilot.daemon.server import DEFAULT_CLIENT_EVENT_QUEUE_LIMIT

    count = DEFAULT_CLIENT_EVENT_QUEUE_LIMIT * 2
    repository = ConnectionRepository(
        ssh_store=SshConfigStore(tmp_path / "ssh_config"),
        state_path=tmp_path / "connections.json",
        legacy_config_path=None,
        isolated=False,
    )
    socket_path = tmp_path / "daemon" / "sshpilotd.sock"
    socket_path.parent.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: ConnectionApplicationService(repository, client_name="sshpilotd"),
        socket_path=socket_path,
    )
    server.start_in_thread()
    client = DaemonClient(socket_path=server.socket_path)
    try:
        export = tmp_path / "export.yml"
        export.write_text(
            "".join(
                f"c{n}:\n  name: h{n}\n  method: SSH\n  ip: 192.0.2.1\n"
                for n in range(count)
            ),
            encoding="utf-8",
        )
        result = client.import_asbru(AsbruImportRequest(source=str(export)))
        assert result.ok
        assert len(result.connections_added) == count
        assert len(client.list_connections()) == count
    finally:
        client.close()
        server.shutdown()
