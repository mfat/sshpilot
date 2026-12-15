"""Daemon-backed mutable services for GTK plugins.

The connection presentation store stays read-only. This adapter supplies the
legacy synchronous plugin contract while routing every mutation and secret
operation through the daemon client that owns persistence.
"""

from __future__ import annotations

from threading import RLock

from sshpilot.api.connection_identity import connection_id_for
from sshpilot.api.models import (
    CreateConnectionRequest,
    DeleteConnectionPasswordRequest,
    DeleteConnectionRequest,
    EDITABLE_CONFIG_FIELDS,
    UNSET,
    StoreConnectionPasswordRequest,
    UpdateConnectionRequest,
)
from sshpilot.api.models.connections import extract_plugin_data


# The columns a connection carries outside its config patch.  Narrower than
# ``CONNECTION_CORE_DATA_FIELDS`` on purpose: an SSH config patch may legally
# carry ``aliases``, which is not a plugin FieldSpec value.
_CORE_FIELDS = frozenset({"nickname", "hostname", "host", "username", "port", "protocol"})


class DaemonConnectionServices:
    """Mutable daemon facade paired with a read-only presentation projection."""

    def __init__(self, projection) -> None:
        self._projection = projection
        self._client = None
        self._lock = RLock()

    def attach_client(self, client) -> None:
        with self._lock:
            self._client = client

    def detach_client(self) -> None:
        with self._lock:
            self._client = None

    def _require_client(self):
        with self._lock:
            client = self._client
        if client is None:
            raise RuntimeError("The daemon connection service is unavailable")
        return client

    @property
    def connections(self):
        return self._projection.connections

    def get_connections(self):
        return self._projection.get_connections()

    def find_connection_by_nickname(self, nickname):
        return self._projection.find_connection_by_nickname(nickname)

    def get_connection_by_id(self, connection_id):
        return self._projection.get_connection_by_id(connection_id)

    get_connection_by_uuid = get_connection_by_id

    def connect_after(self, signal_name, callback):
        return self._projection.connect_after(signal_name, callback)

    def disconnect(self, handler_id):
        return self._projection.disconnect(handler_id)

    @staticmethod
    def _plugin_data(protocol, data):
        # Delegate to the daemon's own projection filter so the write side can
        # never accept a key the read side strips (which would reopen blank
        # and then be saved back empty).
        return extract_plugin_data(protocol, data)

    @staticmethod
    def _config_patch(data, protocol="ssh"):
        """The editable SSH configuration this save carries.

        Plugin protocols carry none: sshPilot builds no ssh command line for
        them, and the daemon refuses the patch outright. What they *can* carry
        -- the pre-connection command -- travels as metadata instead, which is
        protocol-agnostic and needs no allowance here.
        """
        if protocol != "ssh":
            return {}
        return {
            key: value
            for key, value in dict(data).items()
            if key in EDITABLE_CONFIG_FIELDS and key not in _CORE_FIELDS
        }

    @classmethod
    def create_request_from_data(cls, data):
        values = dict(data)
        protocol = str(values.get("protocol", "ssh") or "ssh")
        return CreateConnectionRequest(
            nickname=str(values.get("nickname", "") or ""),
            hostname=str(values.get("hostname", values.get("host", "")) or ""),
            username=str(values.get("username", "") or ""),
            port=int(values.get("port", 22) or 22),
            protocol=protocol,
            display_name=str(values.get("display_name", "") or ""),
            config_patch=cls._config_patch(values, protocol),
            plugin_data=cls._plugin_data(protocol, values),
        )

    def open_transient_from_data(self, data):
        """Register an unsaved target with the daemon; returns its details.

        Blocking RPC: call it through the client bridge, not on the GTK thread.
        """
        client = self._require_client()
        return client.open_transient_connection(self.create_request_from_data(data))

    def add_connection_from_data(self, data):
        client = self._require_client()
        values = dict(data)
        request = self.create_request_from_data(values)
        result = client.create_connection(request)
        self._sync_password(client, result.connection_id, values)
        return client.get_connection(result.connection_id)

    create_connection = add_connection_from_data

    def delete_connection(self, connection):
        """Delete a saved connection through the daemon, as the window's own
        Delete does. Returns whether the daemon deleted it."""
        client = self._require_client()
        result = client.delete_connection(
            DeleteConnectionRequest(connection_id=connection_id_for(connection))
        )
        return bool(getattr(result, "deleted", False))

    def update_connection(self, connection, data):
        client = self._require_client()
        values = dict(data)
        protocol = str(
            values.get("protocol", getattr(connection, "protocol", "ssh")) or "ssh"
        )
        request = UpdateConnectionRequest(
            nickname=values.get("nickname", getattr(connection, "nickname", "")),
            hostname=values.get(
                "hostname",
                values.get("host", getattr(connection, "hostname", "")),
            ),
            username=values.get("username", getattr(connection, "username", "")),
            port=int(values.get("port", getattr(connection, "port", 22)) or 22),
            display_name=(values["display_name"] if "display_name" in values else UNSET),
            config_patch=self._config_patch(values, protocol),
            plugin_data=self._plugin_data(protocol, values),
        )
        connection_id = connection_id_for(connection)
        previous_port = getattr(connection, "port", None)
        result = client.update_connection(connection_id, request)
        self._sync_password(
            client,
            # A rename moves the record to a new id.
            getattr(result, "connection_id", None) or connection_id,
            values,
            previous_hostname=str(getattr(connection, "hostname", "") or ""),
            previous_port=int(previous_port or 0),
            previous_username=str(getattr(connection, "username", "") or ""),
            identity_changed=(
                str(request.hostname or "") != str(getattr(connection, "hostname", "") or "")
                or str(request.username or "") != str(getattr(connection, "username", "") or "")
                or int(request.port) != int(previous_port or 22)
            ),
        )
        return True

    @staticmethod
    def _sync_password(
        client,
        connection_id,
        values,
        *,
        previous_hostname="",
        previous_username="",
        previous_port=0,
        identity_changed=False,
    ):
        """Keep the connection's stored login password in step with a save.

        Applies to every protocol: a plugin FieldSpec keyed ``password`` goes
        to secure storage, never into ``plugin_data`` (which strips it).

        An editor that tracks edits sends ``password_changed``; a cleared
        field then deletes the saved secret, and an untouched one costs no
        backend I/O unless the host, username or port moved, since the
        secret is keyed on them.  Without the flag (plugin API callers) only a
        non-empty value is written, so an omitted password never wipes one
        already stored.
        """
        password = str(values.get("password") or "")
        changed = values.get("password_changed")
        if changed is False and not (identity_changed and password):
            return
        if password:
            client.store_connection_password(
                StoreConnectionPasswordRequest(
                    connection_id=connection_id,
                    password=password,
                    previous_hostname=previous_hostname,
                    previous_username=previous_username,
                    previous_port=previous_port,
                )
            )
        elif changed:
            client.delete_connection_password(
                DeleteConnectionPasswordRequest(
                    connection_id=connection_id,
                    previous_hostname=previous_hostname,
                    previous_username=previous_username,
                    previous_port=previous_port,
                )
            )

    def store_plugin_secret(self, plugin_id, key, value):
        return self._require_client().store_plugin_secret(plugin_id, key, value)

    def get_plugin_secret(self, plugin_id, key):
        return self._require_client().get_plugin_secret(plugin_id, key)

    def delete_plugin_secret(self, plugin_id, key):
        return self._require_client().delete_plugin_secret(plugin_id, key)
