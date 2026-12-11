"""Telnet protocol plugin: the first non-SSH protocol.

Deliberately minimal — it proves the plugin API end to end (declarative
connection fields, capability gating, non-ssh_config persistence, spawn
through the terminal seam) with nothing beyond the system ``telnet``
binary. No capabilities: SFTP, port forwarding, key deployment, and the
other SSH-only UI stay hidden for telnet connections.
"""

from __future__ import annotations

import os
import shutil  # noqa: F401  # kept: tests patch this module's `shutil.which`
from gettext import gettext as _
from typing import Any, Dict, List

from .._session_failure import BuiltinProtocolError
from .._summary import host_port
from ....api.models.sessions import PluginSessionFailureCode
from ...api import (
    FieldSpec,
    PluginContext,
    ProtocolBackend,
    SpawnSpec,
    SshPilotPlugin,
)


class TelnetProtocolBackend(ProtocolBackend):
    protocol_id = "telnet"
    display_name = "Telnet"
    default_port = 23

    def capabilities(self) -> frozenset:
        return frozenset()

    def connection_fields(self) -> List[FieldSpec]:
        return [
            FieldSpec(key="host", label=_("Host"), kind="text", required=True,
                      placeholder=_("hostname or IP address")),
            FieldSpec(key="port", label=_("Port"), kind="int",
                      default=self.default_port),
        ]

    def summary(self, data: Dict[str, Any]) -> str:
        return host_port(data.get("host") or data.get("hostname"),
                         data.get("port"), self.default_port)

    def validate(self, data: Dict[str, Any]) -> List[str]:
        errors: List[str] = []
        if not (data.get("host") or data.get("hostname")):
            errors.append(_("A host is required."))
        raw_port = data.get("port", self.default_port)
        if raw_port is None:
            raw_port = self.default_port
        try:
            if not 0 < int(raw_port) < 65536:
                errors.append(_("Port must be between 1 and 65535."))
        except (TypeError, ValueError):
            errors.append(_("Port must be a number."))
        return errors

    def build_spawn(self, connection: Any, ctx: PluginContext) -> SpawnSpec:
        from .._flatpak import resolve_host_binary  # noqa: PLC0415
        telnet_argv = resolve_host_binary("telnet")
        if telnet_argv is None:
            raise BuiltinProtocolError(
                PluginSessionFailureCode.TELNET_UNAVAILABLE,
                "The 'telnet' program is not installed. Install it to use "
                "telnet connections.",
                parameters={"program": "telnet"},
            )

        data = getattr(connection, "data", None) or {}
        host = (data.get("host") or data.get("hostname")
                or getattr(connection, "hostname", "")
                or getattr(connection, "host", ""))
        if not host:
            raise BuiltinProtocolError(
                PluginSessionFailureCode.HOST_REQUIRED,
                "No host configured for this connection.",
            )
        if str(host).strip().startswith("-"):
            # telnet would read it as an option: --trace=<file> empties that
            # file (a key, authorized_keys) on every connect.
            raise BuiltinProtocolError(
                PluginSessionFailureCode.HOST_REQUIRED,
                "The host must not start with '-'.",
            )
        # Port comes from the connection's data dict only: the Connection
        # attribute defaults to the SSH port (22), which is wrong here.
        try:
            port = int(data.get("port") or self.default_port)
        except (TypeError, ValueError):
            port = self.default_port

        argv = [*telnet_argv, str(host)]
        if port != self.default_port:
            argv.append(str(port))
        return SpawnSpec(argv=argv, env=dict(os.environ))


class Plugin(SshPilotPlugin):
    def activate(self, ctx: PluginContext) -> None:
        ctx.register_protocol(TelnetProtocolBackend())
