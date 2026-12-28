"""Mosh protocol plugin — roaming, persistent SSH.

Mosh bootstraps over SSH (to start ``mosh-server``) and then keeps a UDP
connection alive across roaming/suspend. This backend does NOT hand-roll an ssh
command: it reuses sshPilot's single SSH path — ``build_native_command`` for the
``ssh -F <config> [overrides]`` shape and ``resolve_native_auth`` for the auth
environment (askpass + keyring autofill, agent) — then hands that to mosh via
``--ssh=…`` and runs ``mosh --ssh="ssh …" <host>`` inside the VTE.

Auth rides the merged env: askpass answers a key passphrase or the stored
login password (the ``password`` field, kept in secure storage like every
protocol's) during the SSH bootstrap, and prompts when nothing is stored.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from gettext import gettext as _
from typing import Any, Dict, List

from .._shell import command_split_diagnostic, split_command
from .._session_failure import BuiltinProtocolError
from ....api.models.sessions import PluginSessionFailureCode
from .._summary import host_port, with_user
from ...api import (
    FieldSpec,
    PluginContext,
    ProtocolBackend,
    SpawnSpec,
    SshPilotPlugin,
)


class MoshProtocolBackend(ProtocolBackend):
    protocol_id = "mosh"
    display_name = "Mosh"
    default_port = 22

    def capabilities(self) -> frozenset:
        return frozenset()

    def connection_fields(self) -> List[FieldSpec]:
        return [
            FieldSpec(key="host", label=_("Host"), kind="text", required=True,
                      placeholder=_("hostname or IP address")),
            FieldSpec(key="username", label=_("Username"), kind="text",
                      placeholder=_("(from ~/.ssh/config)")),
            # Stored in secure storage, never in the connection data.
            FieldSpec(key="password", label=_("Password"), kind="password"),
            FieldSpec(key="port", label=_("SSH port"), kind="int", default=22),
            FieldSpec(key="keyfile", label=_("Key file"), kind="file", group="advanced"),
            FieldSpec(key="extra_ssh_opts", label=_("Extra SSH options"), kind="text",
                      placeholder="-o Compression=yes", group="advanced"),
            FieldSpec(key="predict", label=_("Local echo (predict)"), kind="choice",
                      default="adaptive", group="advanced",
                      choices=[("adaptive", _("Adaptive (default)")),
                               ("always", _("Always")),
                               ("never", _("Never")),
                               ("experimental", _("Experimental"))]),
            FieldSpec(key="mosh_port", label=_("UDP port / range"), kind="text",
                      placeholder="60000:60010", group="advanced"),
            # Where the host keeps mosh-server off the login PATH (Homebrew
            # on macOS, ~/.local): the most common reason mosh cannot start.
            FieldSpec(key="server_path", label=_("Remote mosh-server"), kind="text",
                      placeholder="mosh-server", group="advanced"),
        ]

    def summary(self, data: Dict[str, Any]) -> str:
        return with_user(
            data.get("username"),
            host_port(data.get("host") or data.get("hostname"),
                      data.get("port"), self.default_port),
        )

    def validate(self, data: Dict[str, Any]) -> List[str]:
        errors: List[str] = []
        if not (data.get("host") or data.get("hostname")):
            errors.append(_("A host is required."))
        raw_port = data.get("port", self.default_port)
        if raw_port not in (None, ""):
            try:
                if not 0 < int(raw_port) < 65536:
                    errors.append(_("Port must be between 1 and 65535."))
            except (TypeError, ValueError):
                errors.append(_("Port must be a number."))
        # The saved password is keyed on host and username; without one the
        # secret store refuses it and the password is silently gone.
        if data.get("password") and not str(data.get("username") or "").strip():
            errors.append(_("Enter a username to use the saved password."))
        diagnostic = command_split_diagnostic(data.get("extra_ssh_opts"))
        if diagnostic:
            errors.append(
                _("{field} could not be parsed: {diagnostic}.").format(
                    field=_("Extra SSH options"), diagnostic=diagnostic
                )
            )
        return errors

    def build_spawn(self, connection: Any, ctx: PluginContext) -> SpawnSpec:
        # NOTE: unlike telnet/docker/kubernetes/serial, mosh is intentionally
        # NOT routed through flatpak-spawn --host. It carries the resolved SSH
        # auth env (askpass/sshpass helpers from resolve_native_auth) whose paths
        # live inside the sandbox and can't be forwarded to a host process
        # unchanged — host-spawning mosh would break the single auth path. The
        # Flathub manifest bundles mosh (client only) and the Perl it runs on
        # for this reason (#1432).
        mosh = shutil.which("mosh")
        if not mosh:
            raise BuiltinProtocolError(
                PluginSessionFailureCode.MOSH_UNAVAILABLE,
                "The 'mosh' program is not installed. Install it (and "
                "mosh-server on the host) to use Mosh connections.",
                parameters={
                    "client_program": "mosh",
                    "server_program": "mosh-server",
                },
            )

        data = getattr(connection, "data", None) or {}
        host = (data.get("host") or data.get("hostname")
                or getattr(connection, "hostname", "")
                or getattr(connection, "host", "")).strip()
        if not host:
            raise BuiltinProtocolError(
                PluginSessionFailureCode.HOST_REQUIRED,
                "No host configured for this connection.",
            )

        # Reuse the single SSH command/auth path (docs/architecture.md): never hand-roll ssh.
        from ....core.ssh_config_effective import (  # noqa: PLC0415
            take_config_option,
            user_config_file,
            user_config_text,
        )
        from ....ssh_connection_builder import (  # noqa: PLC0415
            build_native_command,
            resolve_native_auth,
        )
        try:
            auth = resolve_native_auth(connection, ctx.connection_manager, ctx.config)
        except Exception as exc:
            diagnostic = str(exc)
            raise BuiltinProtocolError(
                PluginSessionFailureCode.MOSH_PREPARATION_FAILED,
                diagnostic,
                diagnostic=diagnostic,
            ) from exc

        extra: List[str] = []
        try:
            port = int(data.get("port") or self.default_port)
        except (TypeError, ValueError):
            port = self.default_port
        if port and port != 22:
            extra += ["-p", str(port)]
        keyfile = (data.get("keyfile") or "").strip()
        if keyfile:
            extra += ["-i", os.path.expanduser(keyfile)]
        username = (data.get("username") or "").strip()
        # A name ssh refuses on its command line goes in a file instead.
        username_in_file = bool(username) and user_config_text(host, username) is not None
        if username and not username_in_file:
            extra += ["-l", username]
        extra_opts = (data.get("extra_ssh_opts") or "").strip()
        if extra_opts:
            extra += split_command(extra_opts, "extra_ssh_opts")
        extra += list(auth.extra_opts or [])
        # Isolated Mode keeps its own host keys; ssh for a Mosh connection
        # (not a Host of the isolated config) would check ~/.ssh/known_hosts.
        if _isolated_mode(ctx) and not any(
            "userknownhostsfile" in str(arg).lower() for arg in extra
        ):
            from ....platform.paths import known_hosts_path_for  # noqa: PLC0415
            from ....ssh_config_formatter import ssh_config_token  # noqa: PLC0415

            extra += ["-o", "UserKnownHostsFile="
                      + ssh_config_token(str(known_hosts_path_for(True)))]

        try:
            ssh_argv = build_native_command(
                connection, ctx.config, command_type="ssh", extra_args=extra)
        except Exception as exc:
            diagnostic = str(exc)
            raise BuiltinProtocolError(
                PluginSessionFailureCode.MOSH_PREPARATION_FAILED,
                diagnostic,
                diagnostic=diagnostic,
            ) from exc
        # build_native_command appends the target host as the last token; mosh
        # supplies the host itself, so the --ssh value is the ssh prefix only.
        ssh_prefix = list(ssh_argv[:-1] if len(ssh_argv) > 1 else ssh_argv)
        if username_in_file:
            # The extra options may name a file too; ssh reads only the last,
            # so a second -F would drop the one that holds the username.
            options, config_file = take_config_option(ssh_prefix[1:])
            try:
                wrapper = user_config_file(host, username, config_file)
            except (OSError, ValueError) as exc:
                diagnostic = str(exc)
                raise BuiltinProtocolError(
                    PluginSessionFailureCode.MOSH_PREPARATION_FAILED,
                    diagnostic,
                    diagnostic=diagnostic,
                ) from exc
            ssh_prefix = [ssh_prefix[0], "-F", wrapper, *options]
        # mosh re-splits --ssh: with a shell before 1.4, with Perl's
        # shellwords since, which reads a backslash inside single quotes as
        # an escape. A token with a quote or backslash (a crafted key path)
        # could then end its quoting and add options such as ProxyCommand.
        # Without single quotes and backslashes, shlex.join's quoting reads
        # the same in both.
        for token in ssh_prefix:
            if any(ch in "'\\" or ord(ch) < 0x20 for ch in str(token)):
                diagnostic = "an ssh option for mosh contains a quote or backslash"
                raise BuiltinProtocolError(
                    PluginSessionFailureCode.MOSH_PREPARATION_FAILED,
                    diagnostic,
                    diagnostic=diagnostic,
                )

        env = dict(os.environ)
        env.update(auth.env or {})
        argv = [mosh]
        predict = (data.get("predict") or "adaptive").strip()
        if predict and predict != "adaptive":
            argv.append("--predict=" + predict)
        mosh_port = (data.get("mosh_port") or "").strip()
        if mosh_port:
            argv += ["--port", mosh_port]
        server_path = (data.get("server_path") or "").strip()
        if server_path:
            # mosh puts it at the head of the remote command, which the
            # server's login shell parses: a path only, no shell text.
            if not _SERVER_PATH_RE.fullmatch(server_path):
                diagnostic = "the remote mosh-server must be a plain path"
                raise BuiltinProtocolError(
                    PluginSessionFailureCode.MOSH_PREPARATION_FAILED,
                    diagnostic,
                    diagnostic=diagnostic,
                )
            argv.append("--server=" + server_path)
        argv += ["--ssh=" + shlex.join(ssh_prefix), host]
        return SpawnSpec(argv=argv, env=env)


_SERVER_PATH_RE = re.compile(r"[A-Za-z0-9_./~+@:-]+")


def _isolated_mode(ctx: PluginContext) -> bool:
    getter = getattr(getattr(ctx, "config", None), "get_setting", None)
    try:
        return bool(getter("ssh.use_isolated_config", False)) if callable(getter) else False
    except Exception:
        return False


class Plugin(SshPilotPlugin):
    def activate(self, ctx: PluginContext) -> None:
        ctx.register_protocol(MoshProtocolBackend())
