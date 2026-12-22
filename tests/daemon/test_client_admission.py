"""Who the daemon lets in: one holder per client ID, no silent strangers."""

from __future__ import annotations

import socket

import pytest

from sshpilot.api import DaemonClient
from sshpilot.api.errors import SshPilotError
from sshpilot.api.transport import endpoint
from sshpilot.daemon import lifecycle, server as server_module
from sshpilot.daemon.interaction_broker import InteractionBroker


def test_a_connected_client_id_cannot_be_taken_by_another(daemon_factory):
    server, _manager = daemon_factory(idle_shutdown_seconds=20.0)
    first = DaemonClient(socket_path=server.socket_path, client_id="client-a")
    first.list_connections()

    with pytest.raises(SshPilotError):
        DaemonClient(
            socket_path=server.socket_path, client_id="client-a"
        ).list_connections()
    assert first.list_connections()

    first.close()
    again = DaemonClient(socket_path=server.socket_path, client_id="client-a")
    assert again.list_connections()
    again.close()


@pytest.fixture
def tcp_server(daemon_factory, monkeypatch):
    monkeypatch.setattr(endpoint, "USES_TCP_ENDPOINT", True)
    monkeypatch.setattr(lifecycle, "_TCP", True)
    # Needs a Windows executable; nothing here asks for a password.
    monkeypatch.setattr(InteractionBroker, "_write_windows_helper_launcher", lambda self: None)
    server, _manager = daemon_factory(idle_shutdown_seconds=60.0)
    return server, endpoint.read_tcp_endpoint(server.socket_path)


def _dial(published):
    return socket.create_connection(("127.0.0.1", published.port), timeout=30)


def test_a_client_without_its_token_is_dropped(tcp_server, monkeypatch):
    monkeypatch.setattr(server_module, "AUTH_TIMEOUT_SECONDS", 0.2)
    server, published = tcp_server
    with _dial(published) as silent:
        silent.sendall(endpoint.auth_preamble(published.token)[:-1])
        assert silent.recv(1) == b""  # closed by the daemon
    client = DaemonClient(socket_path=server.socket_path)
    assert client.list_connections()
    client.close()


def test_waiting_strangers_are_limited_and_do_not_block_the_app(tcp_server, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_UNAUTHENTICATED_CLIENTS", 2)
    monkeypatch.setattr(server_module, "AUTH_TIMEOUT_SECONDS", 3600.0)
    server, published = tcp_server
    strangers = [_dial(published) for _ in range(4)]
    try:
        assert strangers[0].recv(1) == b""
        assert strangers[1].recv(1) == b""
        client = DaemonClient(socket_path=server.socket_path)
        assert client.list_connections()
        client.close()
    finally:
        for sock in strangers:
            sock.close()
