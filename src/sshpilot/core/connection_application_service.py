"""Daemon application service over the headless connection repository.

``ConnectionApplicationService`` is the daemon's command surface for saved
connection state. It no longer owns ``ConnectionManager``/``GroupManager``
instances: every read, mutation, and event flows through a
:class:`~sshpilot.core.connections.repository.ConnectionRepositoryProtocol`
(repository-backed in production, fake in tests).

* GTK receives immutable API snapshots and events only.
* Launch and secret behavior is delegated to injected providers
  (``launch_provider`` / ``secret_provider``); core imports neither
  ``sshpilot.config``, ``ssh_connection_builder``, nor plugin modules.
* Repository changes publish one ``connection_store.changed`` event with the
  full snapshot plus the compatibility ``connection.created`` /
  ``connection.updated`` / ``connection.deleted`` events derived from the
  before/after diff (deterministic order: deleted, created, updated, then
  store-changed), always after persistence commit.
"""

from __future__ import annotations

import dataclasses
import types

import logging
import getpass
import ipaddress
import re
import threading
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from ..api.capabilities import Capabilities, Capability
from ..api.errors import (
    ErrorCode,
    MutationRefusal,
    SshPilotError,
    ValidationReason,
    unsupported_capability,
)
from ..api.events import EventPublisher, EventType, Subscription
from ..api.models.common import ClientInfo, CompatibilityResult, CoreInfo
from ..api.models.pre_command import (
    PreCommandMode,
    PreCommandSettings,
    expand_pre_command_tokens,
)
from ..api.models.connections import (
    AsbruImportMessage,
    AsbruImportMessageCode,
    AsbruImportMode,
    AsbruImportPreview,
    AsbruImportRequest,
    AsbruImportResult,
    AuthenticationMethod,
    ConnectionDetails,
    ConnectionEditEvaluation,
    ConnectionEditorDetails,
    ConnectionId,
    ConnectionMutationResult,
    ConnectionSummary,
    ConfigConflict,
    ConfigSyntaxError,
    EarlierDirective,
    EffectiveConfigComparison,
    EvaluateConnectionEditRequest,
    UnsavedHostCheckRequest,
    UnsavedHostCheckResult,
    CreateConnectionRequest,
    DeleteConnectionRequest,
    DeleteConnectionResult,
    DeleteConnectionsRequest,
    DeleteConnectionsResult,
    ForwardingRule,
    EvaluateSshConfigDraftRequest,
    SaveSshConfigTextRequest,
    SplitConnectionRequest,
    SshConfigDraftEvaluation,
    SshConfigText,
    UpdateConnectionRequest,
    UNSET,
    forwarding_rule_from_dict,
)
from ..api.models.settings import (
    GlobalSshOverrides,
    UpdateGlobalSshOverridesRequest,
)
from ..api.models.terminal import ExternalTerminalLaunchSpec
from ..api.version import API_IMPLEMENTATION_VERSION, PROTOCOL_VERSION
from .connections.models import ConnectionRecord
from .connections.repository import (
    ConnectionRepositoryProtocol,
    RepositoryChange,
)
from .connections.transient import is_transient_connection_id
from .errors import CoreError

from sshpilot import __version__ as sshpilot_version

logger = logging.getLogger(__name__)

# A committed change that touches more connections than this (an import, a
# rewritten SSH config) is announced by its store snapshot alone. The daemon
# bounds every client's event queue and disconnects a client whose queue
# overflows, which one event per connection would do to all of them at once.
MAX_CONNECTION_EVENTS_PER_CHANGE = 128

IMPLEMENTED_CLIENT_METHOD_CAPABILITIES = {
    "close": None,
    "get_capabilities": None,
    "get_connection": Capability.CONNECTIONS_READ,
    "get_connection_editor": Capability.CONNECTIONS_CONFIG_READ,
    "get_effective_config": Capability.CONNECTIONS_CONFIG_READ,
    "get_earlier_directives": Capability.CONNECTIONS_CONFIG_READ,
    "get_inherited_auth": Capability.CONNECTIONS_CONFIG_READ,
    "evaluate_ssh_config_draft": Capability.CONNECTIONS_CONFIG_READ,
    "evaluate_connection_edit": Capability.CONNECTIONS_CONFIG_READ,
    "list_config_conflicts": Capability.CONNECTIONS_CONFIG_READ,
    "list_config_syntax_errors": Capability.CONNECTIONS_CONFIG_READ,
    "check_unsaved_host": Capability.CONNECTIONS_READ,
    "get_ssh_config_text": Capability.CONNECTIONS_CONFIG_READ,
    "prepare_external_terminal_launch": Capability.EXTERNAL_TERMINAL_LAUNCH,
    "get_launch_command": Capability.EXTERNAL_TERMINAL_LAUNCH,
    "test_pre_command": Capability.CONNECTIONS_CONFIG_READ,
    "save_ssh_config_text": Capability.CONNECTIONS_CONFIG_WRITE,
    "list_connections": Capability.CONNECTIONS_READ,
    "create_connection": Capability.CONNECTIONS_WRITE,
    "preview_asbru_import": Capability.CONNECTIONS_WRITE,
    "import_asbru": Capability.CONNECTIONS_WRITE,
    "duplicate_connection": Capability.CONNECTIONS_WRITE,
    "delete_connection": Capability.CONNECTIONS_WRITE,
    "delete_connections": Capability.CONNECTIONS_WRITE,
    "store_connection_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "set_session_connection_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "clear_session_connection_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "delete_connection_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "store_key_passphrase": Capability.CONNECTIONS_SECRETS_WRITE,
    "delete_key_passphrase": Capability.CONNECTIONS_SECRETS_WRITE,
    "update_connection_metadata": Capability.CONNECTIONS_METADATA_WRITE,
    "add_tag_to_connections": Capability.CONNECTIONS_METADATA_WRITE,
    "assign_connection_to_group": Capability.CONNECTIONS_GROUPS,
    "move_connections": Capability.CONNECTIONS_GROUPS,
    "create_group": Capability.CONNECTIONS_GROUPS,
    "delete_group": Capability.CONNECTIONS_GROUPS,
    "rename_group": Capability.CONNECTIONS_GROUPS,
    "split_connection": Capability.CONNECTIONS_SPLIT,
    "subscribe_events": Capability.CONNECTIONS_EVENTS,
    "update_connection": Capability.CONNECTIONS_WRITE,
    "get_global_ssh_overrides": Capability.SSH_OVERRIDES_READ,
    "update_global_ssh_overrides": Capability.SSH_OVERRIDES_WRITE,
    "reset_global_ssh_overrides": Capability.SSH_OVERRIDES_WRITE,
}



def _effective_text(value: Any) -> str:
    """One ``ssh -G`` value as text (a repeated key comes back as a list)."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value or "").strip()


def _target_port(record) -> int:
    """The port a connection dials, or 0 when it has none worth probing."""
    try:
        port = int(getattr(record, "port", 0) or 0)
    except (TypeError, ValueError):
        return 0
    return port if 1 <= port <= 65535 else 0

class ConnectionApplicationService:
    """Provide daemon application operations over the connection repository.

    Command methods must be invoked on the thread that constructed the service
    (matching the repository's serialized mutation model); event subscription
    is thread-safe.
    """

    def __init__(
        self,
        repository: ConnectionRepositoryProtocol,
        *,
        launch_provider: Any = None,
        secret_provider: Any = None,
        ssh_overrides: Any = None,
        client_name: str = "sshpilotd",
        client_version: str = sshpilot_version,
        allow_cross_thread_commands: bool = False,
    ) -> None:
        if repository is None:
            raise ValueError("repository is required")
        self._repository = repository
        self._launch_provider = launch_provider
        self._secret_provider = secret_provider
        self._ssh_overrides_service = ssh_overrides
        self._owner_thread_id = threading.get_ident()
        self._allow_cross_thread_commands = bool(allow_cross_thread_commands)
        self._publisher = EventPublisher()
        self._closed = False
        supported = {
            Capability.CONNECTIONS_READ,
            Capability.CONNECTIONS_WRITE,
            Capability.CONNECTIONS_EVENTS,
            Capability.CONNECTIONS_CONFIG_READ,
            Capability.CONNECTIONS_CONFIG_WRITE,
            Capability.CONNECTIONS_SECRETS_WRITE,
            Capability.CONNECTIONS_METADATA_WRITE,
            Capability.CONNECTIONS_GROUPS,
            Capability.CONNECTIONS_SPLIT,
        }
        if callable(getattr(launch_provider, "prepare_terminal_launch", None)):
            supported.add(Capability.EXTERNAL_TERMINAL_LAUNCH)
        if ssh_overrides is not None:
            supported.update(
                {
                    Capability.SSH_OVERRIDES_READ,
                    Capability.SSH_OVERRIDES_WRITE,
                }
            )
        self._capabilities = Capabilities(
            protocol_version=PROTOCOL_VERSION,
            api_implementation_version=API_IMPLEMENTATION_VERSION,
            client=ClientInfo(name=client_name, version=client_version),
            core=CoreInfo(
                name="sshPilot Core",
                version=sshpilot_version,
                implementation="daemon-core",
            ),
            supported=frozenset(supported),
            compatibility=CompatibilityResult(
                compatible=True,
                protocol_version=PROTOCOL_VERSION,
            ),
        )
        self._repository.add_listener(self._on_repository_change)

    def get_capabilities(self) -> Capabilities:
        return self._capabilities

    @property
    def supports_external_terminal_launch(self) -> bool:
        """Whether the composed daemon has a real external-launch provider."""
        return callable(
            getattr(self._launch_provider, "prepare_terminal_launch", None)
        )

    # ------------------------------------------------------------------
    # Launch / secret providers (implementation lives outside core)
    # ------------------------------------------------------------------

    def _provider_call(self, provider: Any, method: str, *args, **kwargs):
        if provider is None:
            return None
        func = getattr(provider, method, None)
        if not callable(func):
            return None
        return func(*args, **kwargs)

    def prepare_daemon_terminal_launch(
        self,
        connection_id: ConnectionId,
        *,
        interaction_policy: str = "none",
        remote_command: Optional[str] = None,
        force_tty: bool = False,
    ) -> tuple:
        self._assert_command_thread()
        result = self._provider_call(
            self._launch_provider,
            "prepare_terminal_launch",
            connection_id,
            interaction_policy=interaction_policy,
            remote_command=remote_command,
            force_tty=force_tty,
        )
        if result is None:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The SSH session could not be prepared",
                connection_id=connection_id,
            )
        return result

    def attach_pre_command_runner(self, runner: Any) -> None:
        """Inject the launcher's pre-connection command runner after startup.

        Five places build an :class:`~sshpilot.daemon.ssh_launch.SshLauncher`
        -- sessions, SCP, ``ssh-copy-id``, one-shot remote commands and
        privileged file reads -- and each is constructed by a different
        service. Threading a runner through four constructors would put the
        same wiring in four places and guarantee that the fifth one added
        later forgets it, which is precisely how this feature shipped broken
        the first time.

        Instead it hangs off the one object every launcher already holds: the
        launch provider. There is exactly one runner per daemon, which is also
        a requirement rather than a convenience -- serialization and
        coalescing are worthless if each service keeps its own state.

        Two objects answer to "the launch provider" and the launchers are
        split between them: sessions pass *this* service, while SCP,
        ``ssh-copy-id``, broadcast and privileged reads pass the inner
        :class:`DaemonConnectionLaunchProvider` they were handed separately.
        Both carry the runner, so a launcher needs one lookup and does not
        have to know which kind of provider it was built with.
        """
        self._pre_command_runner = runner
        inner = getattr(self, "_launch_provider", None)
        if inner is not None:
            try:
                inner.pre_command_runner = runner
            except Exception:
                logger.debug(
                    "Launch provider cannot carry the pre-command runner",
                    exc_info=True,
                )

    @property
    def pre_command_runner(self) -> Any:
        return getattr(self, "_pre_command_runner", None)

    def get_pre_connection_settings(
        self, connection_id: ConnectionId
    ) -> PreCommandSettings:
        """The connection's pre-connection command and how to run it.

        Daemon-internal: the launcher runs this before every launch (see
        :mod:`sshpilot.daemon.pre_connection_command`), and it is the only
        caller.

        Metadata is the home -- the same place Wake-on-LAN keeps itself, and
        for the same reason: this is an app-owned action that happens before
        connecting, not an SSH directive. ``record.data`` is still read as a
        fallback so a connection whose ``# sshpilot:PreCommand`` comment has
        not been migrated yet, or one saved by an older build, keeps working
        until it is next written.

        Never raises for an unknown connection: a launch whose connection
        vanished mid-flight has a real error of its own coming, and an
        optional pre-step must not pre-empt it.
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        # A test of a saved host is knocked for like the host itself.
        target_id = connection_id
        tested = getattr(self._repository, "draft_test_host", None)
        if callable(tested):
            connection_id = ConnectionId(tested(connection_id))
        form = None
        if is_transient_connection_id(target_id):
            form = getattr(self._repository, "draft_test_settings", lambda _id: None)(target_id)
        getter = getattr(self._repository, "get_connection_metadata", None)
        metadata = {}
        if callable(getter):
            try:
                metadata = getter(connection_id) or {}
            except Exception:
                logger.debug("Connection metadata unavailable", exc_info=True)
        settings = (
            PreCommandSettings.from_metadata(metadata) if form is None
            else form.pre_connect
        )
        record = self._repository.get_editor_record(connection_id)
        if form is None and record is None:
            return settings
        if form is None and not settings.configured:
            legacy = (record.data or {}).get("pre_command")
            if isinstance(legacy, str) and legacy.strip():
                settings = dataclasses.replace(
                    settings,
                    command=legacy.strip(),
                    # A connection whose command still lives in the old config
                    # comment has no stored mode, and a command is what it has.
                    mode=PreCommandMode.COMMAND,
                )
        if not settings.configured and not (
            settings.wake_before_connect and settings.wake_mac.strip()
        ):
            # Nothing runs before this launch, so there is nothing to aim.
            # Every launch reads these settings, and resolving costs an
            # ``ssh -G`` that also runs the configuration's ``Match exec``
            # commands -- a user's own knock script among them.
            return settings
        if target_id != connection_id or form is not None:
            # Aimed where the draft goes, not where the saved host is.
            record = self._repository.get_record(target_id) or record
            connection_id = target_id
        if record is None:
            return settings
        # Expanded here, where the connection's own values are, so the runner
        # never has to know what a connection is. The hostname, port and
        # route ride along for the same reason: the knock and the wake need a
        # target and nothing downstream can look one up.
        hostname = getattr(record, "hostname", "") or ""
        port: Any = getattr(record, "port", "") or ""
        username = getattr(record, "username", "") or ""
        data = record.data or {}
        # Through a jump host, a proxy or an RD Gateway the host is not on
        # this network: Wake-on-LAN cannot reach it and a probe from here
        # says nothing about it.
        direct = not any(
            data.get(key) for key in ("proxy_jump", "proxy_command", "gateway")
        )
        if (record.protocol or "ssh") == "ssh":
            # An SSH connection goes where OpenSSH resolves it, which a
            # ``Host *`` block, a Match block or an included file may decide
            # rather than the saved block. Knock, wake and the %h/%p/%u tokens
            # must aim at that same machine.
            effective = self._resolve_ssh_destination(record, connection_id)
            if effective:
                hostname = str(effective.get("hostname") or hostname)
                port = str(effective.get("port") or port)
                username = str(effective.get("user") or username)
                direct = not (
                    _effective_text(effective.get("proxyjump")).lower()
                    not in ("", "none")
                    or _effective_text(effective.get("proxycommand")).lower()
                    not in ("", "none")
                )
        target_port = _target_port(types.SimpleNamespace(port=port))
        return dataclasses.replace(
            settings,
            command=expand_pre_command_tokens(
                settings.command,
                hostname=hostname,
                port=port,
                username=username,
            ),
            hostname=hostname,
            target_port=target_port,
            direct=direct,
        )

    def _resolve_ssh_destination(self, record, connection_id) -> Dict[str, Any]:
        """``ssh -G`` for a saved SSH host, as its launch resolves it."""
        from .ssh_config_effective import get_effective_ssh_config, launch_config_file

        try:
            if is_transient_connection_id(connection_id):
                if not record.source or not record.host:
                    return {}
                return dict(get_effective_ssh_config(
                    record.host,
                    config_file=str(record.source),
                    overrides=self._forced_ssh_option_args(),
                ))
            root = getattr(self._repository, "root_config_path", None)
            if root is None or not record.nickname:
                return {}
            return dict(get_effective_ssh_config(
                record.nickname,
                config_file=launch_config_file(root, record.source or None),
                overrides=self._forced_ssh_option_args(),
            ))
        except Exception:
            logger.debug("Could not resolve the SSH destination", exc_info=True)
            return {}

    def prepare_external_terminal_launch(
        self, connection_id: ConnectionId
    ) -> ExternalTerminalLaunchSpec:
        """Prepare external-terminal SSH semantics without returning secrets."""
        self._assert_command_thread()
        argv, environment = self.prepare_daemon_terminal_launch(
            connection_id,
            interaction_policy="none",
        )
        approved_environment = tuple(
            sorted(
                (name, value)
                for name, value in environment.items()
                if name == "SSH_AUTH_SOCK"
            )
        )
        details = self.get_connection(connection_id)
        return ExternalTerminalLaunchSpec(
            argv=tuple(argv),
            environment=approved_environment,
            display_name=details.nickname,
            secret_autofill_supported=False,
        )

    # SSH directive each editable core field authors when set explicitly.
    _FIELD_DIRECTIVES = {"hostname": "hostname", "username": "user", "port": "port"}

    @staticmethod
    def _apply_explicit_authorship(
        data: Dict[str, Any], request: UpdateConnectionRequest
    ) -> None:
        """Mark directives the editor set explicitly as authored by this block.

        Authorship cannot be inferred by comparing values. The editor shows an
        inherited value in the field, so a user who deliberately pins that same
        value — ``Port 22`` under a global ``Port 2222``, say — produces no
        value change at all. Only the request tells us they meant it: a field
        the editor sent is a field the user set. Conversely an explicitly
        emptied field returns to inheriting.

        Without this the block would keep resolving from the global, and the
        launch path would emit no option for it, so the edit would silently do
        nothing.
        """
        authored = {
            str(name).strip().lower()
            for name in (data.get("__authored_directives") or ())
            if str(name).strip()
        }
        for field_name, directive in (
            ConnectionApplicationService._FIELD_DIRECTIVES.items()
        ):
            value = getattr(request, field_name)
            if value is UNSET or value is None:
                continue
            if isinstance(value, str) and not value.strip():
                authored.discard(directive)
            else:
                authored.add(directive)
        data["__authored_directives"] = tuple(sorted(authored))

    def get_launch_command(
        self, connection_id: ConnectionId
    ) -> ExternalTerminalLaunchSpec:
        """Return the SSH command this connection actually runs.

        Uses the ``normal`` interaction policy — the one a real in-app session
        launches with — so the argv matches what OpenSSH is executed with.
        :meth:`prepare_external_terminal_launch` deliberately uses ``none``,
        which adds ``BatchMode=yes``/``StrictHostKeyChecking=yes``; that is
        correct for handing a session to a terminal emulator but wrong as an
        answer to "what does this connection run", and a copied BatchMode
        command cannot prompt for a password or an unknown host key.

        The daemon's private askpass transport is injected later, by the
        interaction broker, and is process-local — it is deliberately not part
        of this argv, which is meant to be readable and re-runnable by hand.
        Only ``SSH_AUTH_SOCK`` crosses in the environment, and no secret does.
        """
        self._assert_command_thread()
        argv, environment = self.prepare_daemon_terminal_launch(
            connection_id,
            interaction_policy="normal",
        )
        approved_environment = tuple(
            sorted(
                (name, value)
                for name, value in environment.items()
                if name == "SSH_AUTH_SOCK"
            )
        )
        details = self.get_connection(connection_id)
        return ExternalTerminalLaunchSpec(
            argv=tuple(argv),
            environment=approved_environment,
            display_name=details.nickname,
            secret_autofill_supported=False,
        )

    def prepare_daemon_scp_target(self, connection_id: ConnectionId) -> str:
        self._assert_command_thread()
        result = self._provider_call(
            self._launch_provider,
            "scp_target",
            connection_id,
        )
        if result is None:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The SCP target could not be prepared",
                connection_id=connection_id,
            )
        return str(result)

    def prepare_daemon_scp_launch(
        self,
        connection_id: ConnectionId,
        *,
        extra_args=None,
        interaction_policy: str = "broker",
        target_override=None,
    ) -> tuple:
        self._assert_command_thread()
        result = self._provider_call(
            self._launch_provider,
            "prepare_scp_launch",
            connection_id,
            extra_args=extra_args,
            interaction_policy=interaction_policy,
            target_override=target_override,
        )
        if result is None:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The SCP transfer could not be prepared",
                connection_id=connection_id,
            )
        return result

    def prepare_daemon_sftp_launch(
        self,
        connection_id: ConnectionId,
        *,
        interaction_policy: str = "broker",
    ) -> tuple:
        self._assert_command_thread()
        result = self._provider_call(
            self._launch_provider,
            "prepare_sftp_launch",
            connection_id,
            interaction_policy=interaction_policy,
        )
        if result is None:
            raise SshPilotError(
                ErrorCode.SFTP_SERVICE_NOT_READY,
                "The SFTP session could not be prepared",
                connection_id=connection_id,
            )
        return result

    def prepare_daemon_forward_launch(
        self,
        connection_id: ConnectionId,
        *,
        forward_type: str = "local",
        bind_host: str = "localhost",
        bind_port: int = 0,
        destination_host: Optional[str] = None,
        destination_port: Optional[int] = None,
        interaction_policy: str = "broker",
    ) -> tuple:
        self._assert_command_thread()
        result = self._provider_call(
            self._launch_provider,
            "prepare_forward_launch",
            connection_id,
            forward_type=forward_type,
            bind_host=bind_host,
            bind_port=bind_port,
            destination_host=destination_host,
            destination_port=destination_port,
            interaction_policy=interaction_policy,
        )
        if result is None:
            raise SshPilotError(
                ErrorCode.FORWARD_STARTUP_FAILED,
                "The forward could not be prepared",
                connection_id=connection_id,
            )
        return result

    def lookup_daemon_password(self, connection_id: ConnectionId) -> Optional[str]:
        return self._provider_call(
            self._secret_provider, "lookup_connection_password", connection_id
        )

    def has_connection_password(self, connection_id: ConnectionId) -> bool:
        return bool(self._provider_call(
            self._secret_provider, "has_connection_password", connection_id
        ))

    def reveal_connection_password(self, connection_id: ConnectionId) -> bytearray:
        value = self.lookup_daemon_password(connection_id)
        return bytearray(value.encode("utf-8")) if value is not None else bytearray()

    def store_daemon_password(
        self,
        connection_id: ConnectionId,
        password: str,
        *,
        previous_hostname: str = "",
        previous_host: str = "",
        previous_username: str = "",
        previous_port: int = 0,
    ) -> bool:
        result = self._provider_call(
            self._secret_provider,
            "store_connection_password",
            connection_id,
            password,
            previous_hostname=previous_hostname,
            previous_host=previous_host,
            previous_username=previous_username,
            previous_port=previous_port,
        )
        return bool(result)

    def delete_daemon_password(
        self,
        connection_id: ConnectionId,
        *,
        previous_hostname: str = "",
        previous_host: str = "",
        previous_username: str = "",
        previous_port: int = 0,
    ) -> bool:
        result = self._provider_call(
            self._secret_provider,
            "delete_connection_password",
            connection_id,
            previous_hostname=previous_hostname,
            previous_host=previous_host,
            previous_username=previous_username,
            previous_port=previous_port,
        )
        return bool(result)

    def store_connection_password_rpc(
        self, request: Any
    ) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        return self.store_daemon_password(
            request.connection_id,
            request.password,
            previous_hostname=request.previous_hostname,
            previous_host=request.previous_host,
            previous_username=request.previous_username,
            previous_port=request.previous_port,
        )

    def set_session_connection_password_rpc(self, request: Any, password: bytearray) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        return bool(self._provider_call(
            self._secret_provider,
            "set_session_connection_password",
            request.connection_id,
            password,
        ))

    def clear_session_connection_password(self, connection_id: ConnectionId) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        return bool(self._provider_call(
            self._secret_provider,
            "clear_session_connection_password",
            connection_id,
        ))

    def delete_connection_password_rpc(
        self, request: Any
    ) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        return self.delete_daemon_password(
            request.connection_id,
            previous_hostname=request.previous_hostname,
            previous_host=request.previous_host,
            previous_username=request.previous_username,
            previous_port=request.previous_port,
        )

    def lookup_daemon_passphrase(self, key_path: str) -> Optional[str]:
        return self._provider_call(
            self._secret_provider, "lookup_key_passphrase", key_path
        )

    def has_key_passphrase(self, key_path: str) -> bool:
        return bool(self._provider_call(
            self._secret_provider, "has_key_passphrase", key_path
        ))

    def reveal_key_passphrase(self, key_path: str) -> bytearray:
        value = self.lookup_daemon_passphrase(key_path)
        return bytearray(value.encode("utf-8")) if value is not None else bytearray()

    def store_daemon_passphrase(self, key_path: str, passphrase: str) -> bool:
        return bool(
            self._provider_call(
                self._secret_provider,
                "store_key_passphrase",
                key_path,
                passphrase,
            )
        )

    def delete_daemon_passphrase(self, key_path: str) -> bool:
        return bool(
            self._provider_call(
                self._secret_provider, "delete_key_passphrase", key_path
            )
        )

    def store_key_passphrase_rpc(self, request: Any) -> bool:
        self._assert_command_thread()
        raise unsupported_capability(Capability.CONNECTIONS_SECRETS_WRITE)

    def delete_key_passphrase_rpc(self, request: Any) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        return self.delete_daemon_passphrase(request.key_path)

    def store_plugin_secret_rpc(self, request) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        return bool(
            self._provider_call(
                self._secret_provider,
                "store_plugin_secret",
                request.plugin_id,
                request.key,
                request.value,
            )
        )

    def get_plugin_secret_rpc(self, request):
        self._assert_command_thread()
        value = self._provider_call(
            self._secret_provider, "get_plugin_secret", request.plugin_id, request.key
        )
        return bytearray(value.encode("utf-8")) if value is not None else bytearray()

    def delete_plugin_secret_rpc(self, request) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        return bool(
            self._provider_call(
                self._secret_provider,
                "delete_plugin_secret",
                request.plugin_id,
                request.key,
            )
        )

    # ------------------------------------------------------------------
    # Metadata / group operations
    # ------------------------------------------------------------------

    def update_connection_metadata(
        self, connection_id: ConnectionId, meta: Dict[str, Any]
    ) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_METADATA_WRITE)
        try:
            self._repository.update_connection_metadata(connection_id, meta)
            return True
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to update connection metadata via daemon RPC")
            raise self._persistence_error(connection_id) from error

    def add_tag_to_connections_rpc(self, request: Any) -> int:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_METADATA_WRITE)
        try:
            count = self._repository.add_tag_to_connections(request)
            if type(count) is not int or count < 0:
                raise TypeError("repository returned an invalid tag add count")
            return count
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to add a tag via daemon RPC")
            raise self._persistence_error() from error

    def move_connections_rpc(self, request: Any) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.move_connections(request)
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to move connections via daemon RPC")
            raise self._persistence_error() from error

    def set_connection_layout_rpc(self, request: Any) -> int:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            return self._repository.set_connection_layout(request)
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to set the connection layout via daemon RPC")
            raise self._persistence_error() from error

    def assign_connection_to_group(
        self, connection_id: ConnectionId, group_id: str
    ) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.assign_connection_to_group(
                connection_id, group_id or None
            )
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to assign connection to group via daemon RPC")
            raise self._persistence_error(connection_id) from error

    def create_group_rpc(
        self, name: str, parent_id: str = "", color: str = ""
    ) -> Optional[str]:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            group = self._repository.create_group(
                name,
                parent_id=parent_id or None,
                color=color or "",
            )
            return group.id if group is not None else None
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to create group via daemon RPC")
            raise self._persistence_error() from error

    def delete_group_rpc(self, group_id: str) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.delete_group(group_id)
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to delete group via daemon RPC")
            raise self._persistence_error() from error

    def rename_group_rpc(self, group_id: str, new_name: str) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.rename_group(group_id, new_name)
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to rename group via daemon RPC")
            raise self._persistence_error() from error

    def set_group_color_rpc(self, group_id: str, color: str) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.set_group_color(group_id, color)
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to set group color via daemon RPC")
            raise self._persistence_error() from error

    def place_group_rpc(
        self,
        group_id: str,
        parent_id: Optional[str],
        index: int,
        *,
        expected_generation: Optional[int] = None,
    ) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.place_group(
                group_id,
                parent_id,
                index,
                expected_generation=expected_generation,
            )
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to place group via daemon RPC")
            raise self._persistence_error() from error

    def copy_connection_to_group_rpc(
        self, connection_id: ConnectionId, group_id: str
    ) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.copy_connection_to_group(connection_id, group_id)
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to copy connection to group via daemon RPC")
            raise self._persistence_error(connection_id) from error

    def remove_connection_from_group_rpc(
        self, connection_id: ConnectionId, group_id: str
    ) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.remove_connection_from_group(connection_id, group_id)
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to remove connection from group via daemon RPC")
            raise self._persistence_error(connection_id) from error

    def reorder_connection_rpc(
        self,
        connection_id: ConnectionId,
        target_connection_id: ConnectionId,
        group_id: Optional[str],
        position: str,
    ) -> bool:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        try:
            self._repository.reorder_connection(
                connection_id, target_connection_id, group_id, position
            )
            return True
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to reorder connection via daemon RPC")
            raise self._persistence_error(connection_id) from error

    def rename_tag_rpc(self, old_tag: str, new_tag: str) -> int:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_METADATA_WRITE)
        try:
            count = self._repository.rename_tag(old_tag, new_tag)
            if type(count) is not int or count < 0:
                raise TypeError("repository returned an invalid tag rename count")
            return count
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Failed to rename tag via daemon RPC")
            raise self._persistence_error() from error

    def split_connection(self, request: SplitConnectionRequest) -> ConnectionMutationResult:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_SPLIT)
        if type(request) is not SplitConnectionRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A split connection request is required",
            )
        if self._repository.get_record(request.connection_id) is None:
            raise SshPilotError(
                ErrorCode.CONNECTION_NOT_FOUND,
                "The requested connection does not exist",
                connection_id=request.connection_id,
            )
        data: Dict[str, Any] = dict(request.config_patch)
        self._apply_legacy_auth_choice(data, request.config_patch or {})
        data["nickname"] = request.nickname
        data["protocol"] = "ssh"
        if request.hostname is not None:
            data["hostname"] = request.hostname
        if request.username is not None:
            data["username"] = request.username
        if request.port is not None:
            data["port"] = request.port
        data["source_config_path"] = request.source_config_path
        try:
            record = self._repository.split_connection(
                request.connection_id,
                request.original_host_token,
                data,
                expected_generation=request.expected_generation,
            )
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Repository split failed")
            raise self._persistence_error(request.connection_id) from error
        return ConnectionMutationResult(
            connection_id=record.id,
            nickname=record.nickname,
            generation=record.generation,
            display_name=self._record_to_summary(record).display_name,
        )

    def enable_serialized_command_threads(self) -> None:
        self._allow_cross_thread_commands = True

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def list_connections(self) -> List[ConnectionSummary]:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_READ)
        return list(self._repository.snapshot().connections)

    def get_connection(self, connection_id: ConnectionId) -> ConnectionDetails:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_READ)
        record = self._repository.get_record(connection_id)
        if record is None:
            raise SshPilotError(
                ErrorCode.CONNECTION_NOT_FOUND,
                "The requested connection does not exist",
                connection_id=connection_id,
            )
        return self._record_to_details(record)

    def get_connection_editor(
        self, connection_id: ConnectionId
    ) -> ConnectionEditorDetails:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        record = self._repository.get_editor_record(connection_id)
        if record is None:
            raise SshPilotError(
                ErrorCode.CONNECTION_NOT_FOUND,
                "The requested connection does not exist",
                connection_id=connection_id,
            )
        return self._record_to_editor_details(record)

    def get_effective_config(
        self, connection_id: ConnectionId
    ) -> EffectiveConfigComparison:
        """Resolve authored and effective OpenSSH configuration in the daemon."""
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        # An unsaved target (typed in the search box) resolves through the
        # private -F file its session launched with: its own block, then the
        # user's config under ``Host *``. That is what the save dialog shows
        # as inherited, so it must be what the session actually used.
        transient = is_transient_connection_id(connection_id)
        record = (
            self._repository.get_record(connection_id)
            if transient
            else self._repository.get_editor_record(connection_id)
        )
        if record is None or (transient and (
            record.protocol != "ssh" or not record.source or not record.host
        )):
            raise SshPilotError(
                ErrorCode.CONNECTION_NOT_FOUND,
                "The requested connection does not exist",
                connection_id=connection_id,
            )
        from ..ssh_config_formatter import format_ssh_config_entry
        from .ssh_config_effective import (
            collect_host_block_lines,
            diff_effective_config,
            earlier_directives,
            get_effective_ssh_config,
            launch_config_file,
        )

        before_generation = self._repository.snapshot().generation
        if transient:
            # The launch passes this file with -F, so system-wide defaults
            # never apply to the session and must not apply here either.
            host = record.host
            root = str(record.source)
            launch_file: Optional[str] = root
        else:
            host = record.nickname
            root = str(self._repository.root_config_path)
            # The file the launch names with -F (none for ~/.ssh/config, when
            # OpenSSH also reads the system-wide configuration).
            launch_file = launch_config_file(root, record.source or None)
        include_system_defaults = launch_file is None
        compare_file = launch_file or root
        logger.debug(
            "Effective-config resolve start: id=%s host=%s mode=%s root=%s "
            "root_file=%s generation=%s",
            connection_id,
            host,
            "isolated" if self._repository.ssh_config_isolated else "default",
            root,
            self._repository.root_config_path.is_file(),
            before_generation,
        )
        own_lines = collect_host_block_lines(host, root)
        own_block = "\n".join(own_lines)
        if not own_block:
            own_block = format_ssh_config_entry(record.to_dict())
        logger.debug(
            "Effective-config authored block: id=%s host=%s own_lines=%d fallback=%s",
            connection_id,
            host,
            len(own_lines),
            not bool(own_lines),
        )
        earlier: Tuple[EarlierDirective, ...] = ()
        resolved: Dict[str, Any] = {}
        try:
            # What a launch sends: Settings ▸ SSH Options, then the app's
            # keepalive when the configuration itself sets none.
            forced = self._forced_ssh_option_args()
            resolved = get_effective_ssh_config(
                host, config_file=launch_file, overrides=forced
            )
            overrides = forced + self._keepalive_fallback_args(
                resolved, self._configured_keys(host, launch_file, resolved)
            )
            result = diff_effective_config(
                host,
                compare_file,
                own_block,
                include_system_defaults_in_display=include_system_defaults,
                overrides=overrides,
            )
            logger.debug(
                "Effective-config resolved: id=%s host=%s has_diff=%s "
                "changes=%d own=%d full=%d",
                connection_id,
                host,
                bool(result and result.get("has_diff")),
                len(result.get("changes") or ()) if result else -1,
                len(result.get("own") or ()) if result else -1,
                len(result.get("full") or ()) if result else -1,
            )
        except Exception:
            logger.debug("Daemon effective-config resolution failed", exc_info=True)
            result = None
        if not transient:
            # Read from the files, so it is still known when OpenSSH rejects
            # the configuration (a line it cannot parse) and the comparison
            # above is unavailable. *resolved* is then empty, which only
            # leaves out Match blocks that need OpenSSH's evidence.
            try:
                earlier = tuple(
                    EarlierDirective(
                        key=str(item["key"]),
                        value=str(item["value"]),
                        block=str(item["block"]),
                        file=str(item["file"]),
                        line=int(item["line"]),
                    )
                    for item in earlier_directives(host, compare_file, resolved)
                )
            except Exception:
                logger.debug("Earlier-directive scan failed", exc_info=True)
                earlier = ()
        after_generation = self._repository.snapshot().generation
        # A reload/mode transition raced the resolver.  Never publish a
        # comparison tagged with the pre-transition snapshot.
        if before_generation != after_generation:
            earlier = ()
            logger.debug(
                "Effective-config generation raced: id=%s generation=%s->%s, "
                "discarding result",
                connection_id,
                before_generation,
                after_generation,
            )
            result = None
        if not result:
            return EffectiveConfigComparison(
                connection_id=connection_id,
                host=host,
                available=False,
                generation=max(0, int(after_generation)),
                earlier=earlier,
            )
        return EffectiveConfigComparison(
            connection_id=connection_id,
            host=host,
            available=True,
            has_diff=bool(result.get("has_diff")),
            changes=tuple(dict(item) for item in (result.get("changes") or ())),
            own=tuple(result.get("own") or ()),
            full=tuple(result.get("full") or ()),
            generation=max(0, int(after_generation)),
            earlier=earlier,
        )

    def get_earlier_directives(self, host: str) -> Tuple[EarlierDirective, ...]:
        """What the configuration already decides for a host not saved yet.

        A new Host block is appended to the end of the root file, so every
        line that applies to *host* comes before it, and OpenSSH keeps the
        first value it obtains. The connection editor asks this for the
        alias being typed, to mark a field whose value would not be used.
        An alias that is not a valid ``Host`` name yields nothing. For a
        saved host see ``EffectiveConfigComparison.earlier``.
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        from ..api.models.common import validate_ssh_host_alias
        from .ssh_config_effective import (
            earlier_directives,
            get_effective_ssh_config,
            launch_config_file,
        )

        try:
            validate_ssh_host_alias(host)
        except (TypeError, ValueError):
            return ()
        # One literal Host token: no blanks, patterns or negation.
        if not host or host != host.strip() or any(
            char.isspace() or char in "*?!" for char in host
        ):
            return ()
        root = str(self._repository.root_config_path)
        try:
            resolved = get_effective_ssh_config(
                host,
                config_file=launch_config_file(root),
                overrides=self._forced_ssh_option_args(),
            )
            found = earlier_directives(host, root, resolved, new_host=True)
        except Exception:
            logger.debug("Earlier-directive lookup failed", exc_info=True)
            return ()
        return tuple(
            EarlierDirective(
                key=str(item["key"]),
                value=str(item["value"]),
                block=str(item["block"]),
                file=str(item["file"]),
                line=int(item["line"]),
            )
            for item in found
        )

    def get_inherited_auth(self, host: str) -> Tuple[EarlierDirective, ...]:
        """The authentication lines *host* would get if it set none itself.

        For each of PreferredAuthentications and the per-method switches
        (PubkeyAuthentication, PasswordAuthentication,
        KbdInteractiveAuthentication / ChallengeResponseAuthentication,
        GSSAPIAuthentication, HostbasedAuthentication): the first line of the
        files a launch reads that sets it for *host*, outside the host's own
        ``Host`` blocks. A keyword with no such line is absent: OpenSSH's
        default applies. Works for a saved host (what removing its own line
        leaves) and for one not saved yet (what a new block inherits).
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        from ..api.models.common import validate_ssh_host_alias
        from .connections.auth_preferences import AUTH_POLICY_KEYWORDS
        from .ssh_config_effective import inherited_directives, launch_config_file

        try:
            validate_ssh_host_alias(host)
        except (TypeError, ValueError):
            return ()
        if not host or host != host.strip() or any(
            char.isspace() or char in "*?!" for char in host
        ):
            return ()
        root = str(self._repository.root_config_path)
        try:
            found = inherited_directives(
                host, launch_config_file(root), AUTH_POLICY_KEYWORDS
            )
        except Exception:
            logger.debug("Inherited authentication lookup failed", exc_info=True)
            return ()
        return tuple(
            EarlierDirective(
                key=str(item["key"]),
                value=str(item["value"]),
                block=str(item["block"]),
                file=str(item["file"]),
                line=int(item["line"]),
            )
            for _key, item in sorted(found.items())
        )

    def list_config_syntax_errors(self) -> Tuple[ConfigSyntaxError, ...]:
        """The lines that make OpenSSH refuse the SSH configuration.

        OpenSSH stops at a line it cannot parse, wherever it is, so one such
        line keeps every SSH connection from starting. OpenSSH itself is
        asked, about the file a launch reads; empty when it accepts the
        configuration, and when it could not be asked.
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        from .ssh_config_effective import launch_config_file, openssh_config_errors

        root = str(self._repository.root_config_path)
        try:
            found = openssh_config_errors(launch_config_file(root))
        except Exception:
            logger.debug("SSH config syntax check failed", exc_info=True)
            return ()
        errors = []
        for item in found:
            try:
                errors.append(
                    ConfigSyntaxError(
                        file=str(item["file"]),
                        line=int(item["line"]),
                        diagnostic=str(item["diagnostic"]),
                    )
                )
            except (TypeError, ValueError):
                logger.debug("Skipping an unrepresentable SSH config error")
        return tuple(errors)

    def list_config_conflicts(self) -> Tuple[ConfigConflict, ...]:
        """Every saved host's own value that an earlier block keeps unused.

        The same judgement the connection editor makes for one host
        (``EffectiveConfigComparison.earlier`` against the block's own
        lines), over all saved SSH hosts, from the files alone: a ``Match``
        block that only OpenSSH could judge is left out, so nothing reported
        is a guess. Hosts are walked in store order; a host whose files
        cannot be read contributes nothing.
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        from .ssh_config_effective import (
            ConfigScanCache,
            collect_host_block_lines,
            launch_config_file,
            losing_directives,
        )

        root = str(self._repository.root_config_path)
        cache = ConfigScanCache()
        conflicts = []
        for record in self._repository.list_records():
            if (record.protocol or "ssh").strip().lower() != "ssh":
                continue
            host = (record.nickname or "").strip()
            if not host or not record.source:
                continue
            try:
                own_lines = collect_host_block_lines(host, root, cache=cache)
                compare_file = (
                    launch_config_file(root, record.source, cache=cache) or root
                )
                found = losing_directives(host, compare_file, own_lines, cache=cache)
            except Exception:
                logger.debug("Config conflict check failed for %s", host, exc_info=True)
                continue
            for item in found:
                try:
                    conflicts.append(
                        ConfigConflict(
                            connection_id=str(record.id),
                            host=host,
                            key=str(item["key"]),
                            own_value=str(item["own"]),
                            earlier=EarlierDirective(
                                key=str(item["key"]),
                                value=str(item["value"]),
                                block=str(item["block"]),
                                file=str(item["file"]),
                                line=int(item["line"]),
                            ),
                        )
                    )
                except (TypeError, ValueError):
                    logger.debug("Skipping an unrepresentable conflict for %s", host)
        return tuple(conflicts)

    def check_unsaved_host(
        self, request: UnsavedHostCheckRequest
    ) -> UnsavedHostCheckResult:
        """Compare a destination against daemon-owned saved identities.

        A destination is saved when its internal id exists, or when the
        normalized destination token (hostname, authored host alias, or
        connection alias) and explicit username match a saved record. This
        rule intentionally does not rerun OpenSSH in GTK or infer identity
        from presentation-store paths. A destination of another protocol is
        saved when a connection of that protocol names the same target.
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_READ)
        if type(request) is not UnsavedHostCheckRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A destination check request is required")
        hostname = request.hostname.strip()
        username = request.username.strip()
        snapshot = self._repository.snapshot()
        saved = bool(
            request.connection_id
            and any(item.id == request.connection_id for item in snapshot.connections)
        )
        if not saved and request.protocol.strip().lower() == "ssh":
            requested_identity = self._destination_identity(
                hostname,
                username,
                request.port,
                request.proxy_jump,
            )
            for record in self._repository.list_records():
                if (record.protocol or "ssh").strip().lower() != "ssh":
                    continue
                # The requested destination is resolved once.  Saved records
                # contribute their daemon-owned semantic fields without
                # spawning ``ssh -G`` for every nickname/alias in the store.
                # This keeps the optional save-prompt check bounded and does
                # not hold configuration serialization across an O(N) probe.
                if requested_identity in self._saved_destination_identities(
                    record, requested_identity
                ):
                    saved = True
                    break
        elif not saved:
            protocol = request.protocol.strip().casefold()
            saved = any(
                (record.protocol or "ssh").strip().casefold() == protocol
                and self._saved_target_matches(record, request)
                for record in self._repository.list_records()
            )
        return UnsavedHostCheckResult(
            saved=saved,
            hostname=hostname.casefold(),
            username=username,
            generation=max(0, int(snapshot.generation)),
        )

    @classmethod
    def _saved_target_matches(
        cls, record: ConnectionRecord, request: UnsavedHostCheckRequest
    ) -> bool:
        """Whether a saved non-SSH connection names the requested target.

        No OpenSSH resolution applies: a mosh, telnet or RDP target is its
        host, user and port as saved; a serial, container or pod target is the
        protocol's own fields the frontend named in ``request.target``. An
        omitted user or port matches whatever the saved connection has.
        """
        if request.target:
            columns = {
                "host": record.hostname,
                "hostname": record.hostname,
                "username": record.username,
                "port": record.port,
            }
            data = record.data or {}
            for key, value in request.target:
                saved_value = data.get(key, columns.get(key))
                if str(saved_value if saved_value is not None else "").strip() != value.strip():
                    return False
            return True
        if cls._normalize_host(record.hostname or "") != cls._normalize_host(
            request.hostname
        ):
            return False
        username = request.username.strip()
        if username and username != str(record.username or "").strip():
            return False
        return request.port is None or request.port == record.port

    def _active_config_file(self) -> Optional[str]:
        """The ``-F`` file a saved host's launch uses; ``None`` for no ``-F``."""
        from .ssh_config_effective import launch_config_file

        root = getattr(self._repository, "root_config_path", None)
        return launch_config_file(root) if root is not None else None

    def _global_ssh_options(self) -> Tuple[str, ...]:
        """The composed Settings ▸ SSH Options fragment, or nothing.

        A launch puts it ahead of the typed account, port and jump host, so
        the identity a destination resolves to has to be worked out with it.
        """
        service = self._ssh_overrides_service
        if service is None:
            return ()
        try:
            composed = service.get_ssh_config().get("ssh_overrides") or ()
            return tuple(str(entry) for entry in composed if entry)
        except Exception:
            logger.debug("Could not read global SSH options", exc_info=True)
            return ()

    @staticmethod
    def _configured_keys(host: str, launch_file: Optional[str], effective) -> Set[str]:
        """Options a line of the configuration a launch reads sets for *host*."""
        from .ssh_config_effective import launch_configured_directives

        try:
            return set(launch_configured_directives(host, launch_file, effective))
        except Exception:
            logger.debug("Could not read configured directives", exc_info=True)
            return set()

    def _keepalive_fallback_args(self, effective, configured=None) -> Tuple[str, ...]:
        """The keepalive pair a launch adds for a host that configures none."""
        service = self._ssh_overrides_service
        compose = getattr(service, "keepalive_fallback_args", None)
        if not callable(compose):
            return ()
        try:
            return tuple(compose(effective, configured))
        except Exception:
            logger.debug("Could not read the keepalive fallback", exc_info=True)
            return ()

    def _forced_ssh_option_args(self) -> Tuple[str, ...]:
        """Everything a launch sends ahead of a connection's own options.

        :meth:`_global_ssh_options` plus the keepalive pair, for showing the
        configuration a session really runs with.
        """
        service = self._ssh_overrides_service
        if service is None:
            return ()
        try:
            return tuple(service.forced_option_args())
        except Exception:
            logger.debug("Could not read forced SSH options", exc_info=True)
            return ()

    def _destination_identity(
        self,
        hostname: str,
        username: str,
        port: Optional[int],
        proxy_jump: Tuple[str, ...],
    ) -> tuple:
        from .ssh_config_effective import get_effective_ssh_config

        proxy = ",".join(proxy_jump)
        effective = get_effective_ssh_config(
            hostname,
            self._active_config_file(),
            user=username or None,
            port=port,
            proxy_jump=proxy or None,
            overrides=self._global_ssh_options(),
        )
        resolved_host = str(effective.get("hostname") or hostname).strip()
        resolved_user = str(effective.get("user") or username or getpass.getuser()).strip()
        try:
            resolved_port = int(str(effective.get("port") or port or 22))
        except (TypeError, ValueError):
            resolved_port = port or 22
        proxy_value = effective.get("proxyjump") or proxy
        if isinstance(proxy_value, list):
            proxy_value = ",".join(proxy_value)
        return (
            self._normalize_host(resolved_host),
            resolved_user,
            resolved_port,
            str(proxy_value or "none").casefold(),
        )

    def _saved_destination_identities(
        self, record: ConnectionRecord, requested: Optional[tuple] = None
    ) -> set[tuple]:
        proxy_jump = tuple(record.data.get("proxy_jump") or ()) if record.data else ()
        # ``hostname`` is the saved destination identity.  Nicknames and
        # aliases are presentation/configuration labels; resolving every one
        # with a subprocess made this optional check scale with the entire
        # repository.  The requested side is resolved by OpenSSH, so an alias
        # used by the ad-hoc connection still matches a saved concrete target.
        values = {record.hostname, record.host, *(record.aliases or ())}
        # A directive the Host block never authored is inherited, and only the
        # requested side has been resolved through OpenSSH (resolving every
        # saved record would mean an ``ssh -G`` per alias). Let an unauthored
        # component match whatever the requested destination resolved to, so an
        # already-saved host that inherits its account or port is not reported
        # as unsaved. Guessing the local username here produced exactly that
        # false "unsaved" prompt.
        # An empty authorship set means "no evidence" (a record that did not
        # come from a parsed Host block), never "authored nothing" — in that
        # case keep the record's own values so matching stays exact.
        authored = record.authored_directives
        inherits = (
            (lambda directive: directive not in authored)
            if authored and requested
            else (lambda directive: False)
        )
        user = str(record.username or "").strip()
        if not user:
            user = str(requested[1]) if inherits("user") else getpass.getuser()
        port = int(requested[2]) if inherits("port") else int(record.port or 22)
        proxy = ",".join(proxy_jump).casefold() or "none"
        # Settings ▸ SSH Options outrank what the record saved, and the
        # requested side was resolved with them. Apply the ones that replace a
        # value here too, or a saved host would never match once one is set.
        from .settings.ssh_overrides import forced_destination, forced_option

        overrides = self._global_ssh_options()
        # A forced ProxyCommand ahead of a ProxyJump wins and leaves no jump
        # host to resolve; the requested side then keeps its typed value too.
        forced_proxy = forced_option(overrides, "proxyjump")
        if forced_proxy and not self._proxy_command_comes_first(overrides):
            proxy = forced_proxy.casefold()
        identities = set()
        for value in values:
            if not str(value or "").strip():
                continue
            host, saved_user, saved_port = forced_destination(
                overrides, hostname=str(value).strip(), username=user, port=port
            )
            identities.add(
                (self._normalize_host(host), saved_user, saved_port, proxy)
            )
        return identities

    @staticmethod
    def _proxy_command_comes_first(overrides: Tuple[str, ...]) -> bool:
        for entry in overrides:
            keyword = str(entry).partition("=")[0].strip().lower()
            if keyword == "proxycommand":
                return True
            if keyword == "proxyjump":
                return False
        return False

    @staticmethod
    def _normalize_host(value: str) -> str:
        value = value.strip().casefold()
        if value.startswith("[") and value.endswith("]"):
            value = value[1:-1]
        try:
            return ipaddress.ip_address(value).compressed.casefold()
        except ValueError:
            return value.rstrip(".")

    def evaluate_ssh_config_draft(
        self,
        request: EvaluateSshConfigDraftRequest,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> SshConfigDraftEvaluation:
        """What OpenSSH would use for a host if the draft root were saved.

        The draft is read as a launch reads the saved file: the same test
        decides whether the system-wide configuration applies (the root is
        the user's own ``~/.ssh/config`` and is launched without ``-F``),
        and the options Settings force are passed ahead of it. Nothing is
        written. See :mod:`sshpilot.core.ssh_config_draft`.

        *cancelled* is polled while OpenSSH runs; when it turns true the
        query is killed and ``OPERATION_CANCELLED`` is raised (the daemon
        passes it so an edit supersedes the evaluation before it).
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        if type(request) is not EvaluateSshConfigDraftRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "An SSH config draft request is required",
            )
        return self._evaluate_draft(request, cancelled)

    def _evaluate_draft(
        self,
        request: EvaluateSshConfigDraftRequest,
        cancelled: Optional[Callable[[], bool]] = None,
        *,
        with_settings: bool = True,
    ) -> SshConfigDraftEvaluation:
        """:meth:`evaluate_ssh_config_draft`, checked. *with_settings*: pass
        the options Settings ▸ SSH Options force, as a launch does."""
        from .ssh_config_draft import (
            DraftContext,
            DraftEvaluationCancelled,
            evaluate_draft,
        )

        target_path = None
        if request.file:
            # A name the daemon gave out, checked against its own reading
            # of the configuration: never a path of the client's.
            try:
                target_path = str(self._repository.ssh_config_file_path(request.file))
            except CoreError as error:
                raise _map_core_error(error) from error
        try:
            saved_text = self._repository.get_ssh_config_text(
                *([request.file] if request.file else [])
            ).text
        except Exception:
            # No readable file yet: every Match exec in the draft is new.
            saved_text = ""
        context = DraftContext(
            root_path=str(self._repository.root_config_path),
            isolated=bool(self._repository.ssh_config_isolated),
            overrides=tuple(self._forced_ssh_option_args()) if with_settings else (),
            target_path=target_path,
        )
        try:
            return evaluate_draft(request, context, saved_text, cancelled)
        except DraftEvaluationCancelled:
            raise SshPilotError(
                ErrorCode.OPERATION_CANCELLED,
                "The SSH config draft evaluation was superseded",
            ) from None

    def evaluate_connection_edit(
        self,
        request: EvaluateConnectionEditRequest,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> ConnectionEditEvaluation:
        """What OpenSSH would use for a connection once an edit is saved.

        The edit is merged into the Host block exactly as
        :meth:`update_connection` (or :meth:`create_connection`) merges it,
        and the file it would write is evaluated like a draft
        (:meth:`evaluate_ssh_config_draft`). Nothing is written. A save the
        store would refuse comes back as ``refusal``, not as an error: the
        editor shows it as "not known yet" while the user is still typing.
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        from ..api.models.connections import (
            ConnectionEditRefusal,
            EvaluateSshConfigDraftRequest,
            SshConfigOwnLine,
        )
        from pathlib import Path

        from .ssh_config_draft import own_option_lines, without_own_lines

        if type(request) is not EvaluateConnectionEditRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A connection edit evaluation request is required",
            )
        from .errors import ErrorCode as CoreErrorCode

        refusals = {
            CoreErrorCode.VALIDATION_ERROR: ConnectionEditRefusal.INVALID,
            CoreErrorCode.CONNECTION_ALREADY_EXISTS: ConnectionEditRefusal.NAME_TAKEN,
            CoreErrorCode.CONNECTION_NOT_FOUND: ConnectionEditRefusal.NOT_FOUND,
            CoreErrorCode.MUTATION_AMBIGUOUS: ConnectionEditRefusal.DECLARATION,
        }
        try:
            if request.create is not None:
                rendered = self._repository.render_connection_edit(
                    None, self._build_create_data(request.create)
                )
            else:
                connection_id = ConnectionId(request.connection_id)
                record = self._repository.get_record(connection_id)
                if record is None or (record.protocol or "ssh") != "ssh":
                    return ConnectionEditEvaluation(
                        refusal=ConnectionEditRefusal.NOT_FOUND
                    )
                update = request.update
                data = (
                    self._updated_data(record, update)[0] if update is not None
                    else dict(record.data or {})
                )
                rendered = self._repository.render_connection_edit(
                    connection_id, data,
                    # The text is the same either way; whether a shared block
                    # may be edited is the save's question, not this one's.
                    shared_block=True,
                )
        except SshPilotError as error:
            if error.code is ErrorCode.VALIDATION_FAILED:
                return ConnectionEditEvaluation(refusal=ConnectionEditRefusal.INVALID)
            raise
        except CoreError as error:
            refusal = refusals.get(error.code, ConnectionEditRefusal.UNREADABLE)
            logger.debug(
                "Connection edit not rendered code=%s reason=%s",
                error.code.value, error.diagnostic_reason,
            )
            return ConnectionEditEvaluation(refusal=refusal)
        except (OSError, UnicodeError):
            logger.debug("Connection edit not rendered", exc_info=True)
            return ConnectionEditEvaluation(refusal=ConnectionEditRefusal.UNREADABLE)

        host = rendered.connection_id
        root = Path(str(self._repository.root_config_path))
        file = "" if Path(rendered.target) == root else str(rendered.target)
        own = tuple(
            SshConfigOwnLine(line=line, key=keyword, value=value)
            for line, keyword, value in own_option_lines(rendered.text, host)
        )

        def evaluate(text: str, with_settings: bool = True):
            return self._evaluate_draft(
                EvaluateSshConfigDraftRequest(text=text, host=host, file=file),
                cancelled, with_settings=with_settings,
            )

        evaluation = evaluate(rendered.text)
        without = None
        if request.without_own:
            # What the configuration gives the host for those keywords:
            # without its own lines, and without Settings ▸ SSH Options,
            # whose values the first answer already reports as forced.
            reduced = without_own_lines(rendered.text, host, request.without_own)
            without = evaluate(reduced, with_settings=False)
        return ConnectionEditEvaluation(
            host=host, file=file, text=rendered.text, own_lines=own,
            evaluation=evaluation, without_own=without,
        )

    def open_draft_test_connection(
        self, request: EvaluateSshConfigDraftRequest
    ) -> ConnectionDetails:
        """Register a target that connects to ``request.host`` as the draft
        would have it, were it saved: an unsaved ("transient") connection
        whose launch passes the draft with ``-F``, read as a launch reads
        the saved file (the same reading :meth:`evaluate_ssh_config_draft`
        asks OpenSSH about). Sessions and one-shot commands open it by the
        returned id like any other connection, through the same launch
        path, prompts included. Nothing is written to the configuration.

        A ``Match exec`` command the saved file does not have runs only once
        agreed (``request.allowed_exec``), as for an evaluation: a draft with
        one not agreed to is refused.
        """
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        if type(request) is not EvaluateSshConfigDraftRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "An SSH config draft request is required",
            )
        from .ssh_config_draft import DraftContext, new_exec_commands, write_draft_for_launch
        from .ssh_config_snapshot import SnapshotError
        from .ssh_config_effective import _safe_host_identifier

        host = _safe_host_identifier(request.host)
        if not host or any(char.isspace() for char in host):
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED, "The host to test is invalid",
                details={"field": "host"},
            )
        target_path = None
        if request.file:
            try:
                target_path = str(self._repository.ssh_config_file_path(request.file))
            except CoreError as error:
                raise _map_core_error(error) from error
        try:
            saved_text = self._repository.get_ssh_config_text(
                *([request.file] if request.file else [])
            ).text
        except Exception:
            saved_text = ""
        context = DraftContext(
            root_path=str(self._repository.root_config_path),
            isolated=bool(self._repository.ssh_config_isolated),
            target_path=target_path,
        )
        # One snapshot of the files: the commands are checked in, and the
        # test connection is written from, the same text.
        try:
            snapshot = context.snapshot(request.text)
        except SnapshotError as error:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED, str(error), details={"field": "file"},
            ) from error
        if new_exec_commands(request.text, saved_text, request.allowed_exec, snapshot):
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "The draft has a Match exec command that was not agreed to",
            )
        try:
            in_use = tuple(self._transient_ids_in_use())
        except Exception:
            logger.debug("Transient in-use lookup failed", exc_info=True)
            in_use = ()
        try:
            record = self._repository.open_draft_test_connection(
                lambda folder: write_draft_for_launch(
                    request.text, context, str(folder), snapshot=snapshot,
                ),
                host, request.user, in_use=in_use,
                settings=request.test_settings,
            )
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Draft test connection preparation failed")
            raise self._persistence_error() from error
        if record is None:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "The SSH configuration does not read this file",
                details={"field": "file"},
            )
        return self._record_to_details(record)

    def get_ssh_config_text(self, file: str = "") -> SshConfigText:
        """Return the text of the daemon-selected SSH config for the raw
        editor, or (*file*) of a file it reads through ``Include``, named as
        ``SshConfigText.files`` listed it."""

        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        if type(file) is not str:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "An SSH config file name must be text"
            )
        try:
            # Passed only when asked for: the root needs no name.
            return self._repository.get_ssh_config_text(*([file] if file else []))
        except CoreError as error:
            raise _map_core_error(error) from error

    def save_ssh_config_text(
        self, request: SaveSshConfigTextRequest
    ) -> SshConfigText:
        """Save raw SSH config text through the daemon's hardened write path.

        The repository reloads the SSH configuration synchronously after the
        write, so normal connection update events fire before the RPC responds
        (the polling watcher never has to notice the daemon's own write).
        """

        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        if type(request) is not SaveSshConfigTextRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A save SSH config text request is required",
            )
        try:
            return self._repository.save_ssh_config_text(request)
        except SshPilotError:
            raise
        except CoreError as error:
            logger.warning(
                "SSH config text save rejected code=%s category=%s reason=%s message=%s",
                error.code.value,
                error.diagnostic_category,
                error.diagnostic_reason,
                error.message,
            )
            logger.debug("SSH config text save failure details", exc_info=True)
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Repository SSH config text save failed")
            raise self._persistence_error() from error

    def snapshot_connection_store(self) -> Any:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_READ)
        return self._repository.snapshot()

    def create_connection(self, request: CreateConnectionRequest) -> ConnectionMutationResult:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if request.config_patch:
            self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        if type(request) is not CreateConnectionRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A create connection request is required",
            )
        if request.protocol == "ssh" and request.plugin_data:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "SSH connections cannot contain plugin data",
                details={"field": "plugin_data"},
            )
        if request.protocol != "ssh" and request.config_patch:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "Plugin connections cannot contain SSH configuration",
                details={"field": "config_patch"},
            )
        data = self._build_create_data(request)
        try:
            record = self._repository.create_connection(data)
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Repository create failed")
            raise self._persistence_error() from error
        return ConnectionMutationResult(
            connection_id=record.id,
            nickname=record.nickname,
            generation=record.generation,
            display_name=self._record_to_summary(record).display_name,
        )

    def set_transient_in_use(self, lookup: Callable[[], Any]) -> None:
        """Daemon-internal: ids of transient connections live sessions use,
        which the oldest-first limit must not drop."""
        self._transient_ids_in_use = lookup

    def _transient_ids_in_use(self) -> Any:
        return ()

    def open_transient_connection(
        self, request: CreateConnectionRequest
    ) -> ConnectionDetails:
        """Register an unsaved target that sessions can open by the returned id.

        Takes the same request as :meth:`create_connection` and validates it
        the same way, but nothing is written: the record lives in the daemon
        until it exits and never appears in listings.
        """
        self._assert_command_thread()
        # As expressive as create_connection (a config patch can carry
        # ProxyCommand/LocalCommand, plugin data a container command), so it
        # needs the same capabilities; the dispatcher adds sessions.write.
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if request.config_patch:
            self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        if type(request) is not CreateConnectionRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A create connection request is required",
            )
        if request.protocol == "ssh" and request.plugin_data:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "SSH connections cannot contain plugin data",
                details={"field": "plugin_data"},
            )
        if request.protocol != "ssh" and request.config_patch:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "Plugin connections cannot contain SSH configuration",
                details={"field": "config_patch"},
            )
        data = self._build_create_data(request)
        # Asked before any repository lock is taken: the session runtime has
        # its own lock and calls back into this service.
        try:
            in_use = tuple(self._transient_ids_in_use())
        except Exception:
            logger.debug("Transient in-use lookup failed", exc_info=True)
            in_use = ()
        try:
            record = self._repository.open_transient_connection(data, in_use=in_use)
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Transient connection preparation failed")
            raise self._persistence_error() from error
        return self._record_to_details(record)

    def preview_asbru_import(self, source: str) -> AsbruImportPreview:
        """Dry-run an Ásbrú export against the current connection store."""
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_WRITE)
        parsed, plan_errors = self._load_asbru_parse(source)
        if plan_errors:
            return AsbruImportPreview(
                ok=False,
                source=source,
                errors=tuple(plan_errors),
                warnings=tuple(parsed.warnings) if parsed is not None else (),
            )
        assert parsed is not None
        plan = self._plan_asbru_import(parsed)
        return AsbruImportPreview(
            ok=parsed.ok and not plan["errors"],
            source=source,
            connections_to_add=tuple(plan["connections_to_add"]),
            connections_to_skip=tuple(plan["connections_to_skip"]),
            groups_to_add=tuple(plan["groups_to_add"]),
            groups_to_reuse=tuple(plan["groups_to_reuse"]),
            warnings=tuple([*parsed.warnings, *plan["warnings"]]),
            errors=tuple([*parsed.errors, *plan["errors"]]),
        )

    def import_asbru(self, request: AsbruImportRequest) -> AsbruImportResult:
        """Parse an Ásbrú export and create missing groups/connections."""
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if type(request) is not AsbruImportRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "An Ásbrú import request is required",
            )
        if request.mode is not AsbruImportMode.SKIP:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                f"Unsupported Ásbrú import mode: {request.mode!r}",
                details={"field": "mode"},
            )
        parsed, plan_errors = self._load_asbru_parse(request.source)
        if plan_errors or parsed is None or not parsed.ok:
            errors = tuple(plan_errors or (parsed.errors if parsed else ()))
            return AsbruImportResult(
                ok=False,
                source=request.source,
                errors=errors,
                warnings=tuple(parsed.warnings) if parsed is not None else (),
                message=AsbruImportMessage(AsbruImportMessageCode.PARSE_FAILED),
            )

        needs_config = any(
            c.proxy_jump or c.forwarding_rules or c.identity_files
            for c in parsed.connections
        )
        if needs_config:
            self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        if parsed.groups or any(c.group_source_id for c in parsed.connections):
            self._require_capability(Capability.CONNECTIONS_GROUPS)

        plan = self._plan_asbru_import(parsed)
        source_to_group_id: Dict[str, str] = dict(plan["group_id_by_source"])
        groups_added: List[str] = []
        groups_reused: List[str] = list(plan["groups_to_reuse"])
        connections_added: List[str] = []
        connections_skipped: List[str] = list(plan["connections_to_skip"])
        warnings: List[AsbruImportMessage] = list(parsed.warnings) + list(plan["warnings"])
        partial_failures: List[AsbruImportMessage] = []

        skip_nicknames = {n.casefold() for n in plan["connections_to_skip"]}

        # Groups, then connections, are each created in one repository
        # transaction: one per entry rewrites the whole store every time,
        # which lets a modest export hold the configuration lane for minutes.
        new_groups = [
            group for group in parsed.groups
            if group.source_id not in source_to_group_id
        ]
        if new_groups:
            group_failure: Optional[SshPilotError] = None
            rejected_groups: Dict[str, CoreError] = {}
            try:
                source_to_group_id, rejected_groups = self._repository.create_groups(
                    [
                        (group.source_id, group.name, group.parent_source_id)
                        for group in new_groups
                    ],
                    source_to_group_id,
                )
            except SshPilotError as error:
                group_failure = error
            except CoreError as error:
                group_failure = _map_core_error(error)
            except Exception:
                logger.exception("Failed to create the groups of an Ásbrú import")
                group_failure = self._persistence_error()
            for group in new_groups:
                rejected_group = rejected_groups.get(group.source_id)
                failure = (
                    _map_core_error(rejected_group)
                    if rejected_group is not None
                    else group_failure
                )
                if failure is None:
                    groups_added.append(group.name)
                    continue
                partial_failures.append(AsbruImportMessage(
                    AsbruImportMessageCode.GROUP_CREATE_FAILED,
                    {"name": group.name},
                    diagnostic=str(failure.message or failure),
                ))

        new_connections: List[Dict[str, Any]] = []
        for draft in parsed.connections:
            if draft.nickname.casefold() in skip_nicknames:
                continue
            config_patch: Dict[str, Any] = {}
            if draft.proxy_jump:
                config_patch["proxy_jump"] = list(draft.proxy_jump)
            if draft.forwarding_rules:
                config_patch["forwarding_rules"] = [
                    dict(rule) for rule in draft.forwarding_rules
                ]
            if draft.identity_files:
                config_patch["identity_files"] = list(draft.identity_files)
            create_request = CreateConnectionRequest(
                nickname=draft.nickname,
                hostname=draft.hostname,
                username=draft.username,
                port=draft.port,
                display_name=draft.display_name
                if draft.display_name != draft.nickname
                else "",
                config_patch=config_patch,
            )
            try:
                data = self._build_create_data(create_request)
            except SshPilotError as error:
                partial_failures.append(AsbruImportMessage(
                    AsbruImportMessageCode.CONNECTION_CREATE_FAILED,
                    {"nickname": draft.nickname}, diagnostic=str(error.message or error),
                ))
                continue
            if draft.group_source_id in source_to_group_id:
                data["group_id"] = source_to_group_id[draft.group_source_id]
            new_connections.append(data)

        try:
            outcomes = self._repository.create_connections(new_connections)
        except (CoreError, SshPilotError) as error:
            outcomes = (error,) * len(new_connections)
        except Exception:
            logger.exception("Failed to create the connections of an Ásbrú import")
            outcomes = (self._persistence_error(),) * len(new_connections)
        for data, outcome in zip(new_connections, outcomes):
            if isinstance(outcome, CoreError):
                outcome = _map_core_error(outcome)
            if isinstance(outcome, SshPilotError):
                partial_failures.append(AsbruImportMessage(
                    AsbruImportMessageCode.CONNECTION_CREATE_FAILED,
                    {"nickname": data["nickname"]},
                    diagnostic=str(outcome.message or outcome),
                ))
                continue
            connections_added.append(outcome.nickname)

        ok = not plan["errors"] and not partial_failures and (
            bool(connections_added) or bool(groups_added) or bool(connections_skipped)
        )
        if not connections_added and not groups_added and connections_skipped:
            message = AsbruImportMessage(AsbruImportMessageCode.ALL_EXIST)
        elif partial_failures:
            message = AsbruImportMessage(AsbruImportMessageCode.PARTIAL_FAILURES)
            ok = False
        elif connections_added or groups_added:
            message = AsbruImportMessage(AsbruImportMessageCode.IMPORTED)
        else:
            message = AsbruImportMessage(AsbruImportMessageCode.NO_CHANGES)
            ok = False

        return AsbruImportResult(
            ok=ok,
            source=request.source,
            connections_added=tuple(connections_added),
            connections_skipped=tuple(connections_skipped),
            groups_added=tuple(groups_added),
            groups_reused=tuple(groups_reused),
            warnings=tuple(warnings),
            errors=tuple(plan["errors"]),
            partial_failures=tuple(partial_failures),
            message=message,
        )

    def _load_asbru_parse(self, source: str):
        from .import_export import load_asbru_export

        try:
            return load_asbru_export(source), []
        except CoreError as error:
            reasons = {
                "asbru_export_not_found": AsbruImportMessageCode.EXPORT_NOT_FOUND,
                "asbru_export_unreadable": AsbruImportMessageCode.EXPORT_UNREADABLE,
                "pyyaml_missing": AsbruImportMessageCode.PYYAML_MISSING,
                "asbru_yaml_invalid": AsbruImportMessageCode.YAML_INVALID,
            }
            reason = reasons.get(error.details.get("reason"))
            if reason is None:
                return None, [AsbruImportMessage(
                    AsbruImportMessageCode.LOAD_FAILED,
                    diagnostic=str(error.message or error),
                )]
            parameters = {"path": str(error.details["path"])} if reason in (
                AsbruImportMessageCode.EXPORT_NOT_FOUND,
                AsbruImportMessageCode.EXPORT_UNREADABLE,
            ) else {}
            return None, [AsbruImportMessage(
                reason, parameters,
                diagnostic=str(error.details.get("diagnostic", "")),
            )]
        except Exception as error:
            logger.exception("Failed to load Ásbrú export")
            return None, [AsbruImportMessage(
                AsbruImportMessageCode.LOAD_FAILED, diagnostic=str(error)
            )]

    def _plan_asbru_import(self, parsed) -> Dict[str, Any]:
        snapshot = self._repository.snapshot()
        existing_nicknames = {
            str(c.nickname).casefold(): str(c.nickname) for c in snapshot.connections
        }
        # Reuse a group when the same name already exists under the same parent.
        existing_groups_by_key: Dict[Tuple[str, str], str] = {}
        groups_by_id = {g.id: g for g in snapshot.groups}
        for group in snapshot.groups:
            parent_name = ""
            if group.parent_id and group.parent_id in groups_by_id:
                parent_name = groups_by_id[group.parent_id].name.casefold()
            key = (group.name.casefold(), parent_name)
            existing_groups_by_key.setdefault(key, group.id)

        group_id_by_source: Dict[str, str] = {}
        groups_to_add: List[str] = []
        groups_to_reuse: List[str] = []
        warnings: List[AsbruImportMessage] = []
        errors: List[AsbruImportMessage] = []

        for group in parsed.groups:
            parent_name = ""
            if group.parent_source_id:
                parent_draft = next(
                    (g for g in parsed.groups if g.source_id == group.parent_source_id),
                    None,
                )
                if parent_draft is not None:
                    parent_name = parent_draft.name.casefold()
            key = (group.name.casefold(), parent_name)
            existing_id = existing_groups_by_key.get(key)
            if existing_id:
                group_id_by_source[group.source_id] = existing_id
                groups_to_reuse.append(group.name)
            else:
                groups_to_add.append(group.name)

        connections_to_add: List[str] = []
        connections_to_skip: List[str] = []
        for draft in parsed.connections:
            if draft.nickname.casefold() in existing_nicknames:
                connections_to_skip.append(draft.nickname)
            else:
                connections_to_add.append(draft.nickname)

        return {
            "connections_to_add": connections_to_add,
            "connections_to_skip": connections_to_skip,
            "groups_to_add": groups_to_add,
            "groups_to_reuse": groups_to_reuse,
            "group_id_by_source": group_id_by_source,
            "warnings": warnings,
            "errors": errors,
        }

    def _updated_data(
        self, record, request: UpdateConnectionRequest
    ) -> Tuple[Dict[str, Any], set]:
        """*record*'s data with *request* applied, and the fields it names.

        One merge for saving an edit and for evaluating it before the save
        (:meth:`evaluate_connection_edit`), so both see the same block.
        """
        data = dict(record.data or {})
        compared_fields = set(request.config_patch or {})
        compared_fields.update(
            name for name in ("nickname", "hostname", "username", "port")
            if getattr(request, name) is not None and getattr(request, name) is not UNSET
        )
        if request.display_name is not UNSET and request.display_name is not None:
            data["display_name"] = request.display_name
            compared_fields.add("display_name")
        compared_fields.update(request.plugin_data or {})
        for name in ("nickname", "hostname", "username", "port"):
            value = getattr(request, name)
            if value is not None and value is not UNSET:
                data[name] = value
        self._apply_explicit_authorship(data, request)
        if request.config_patch:
            self._apply_config_patch(data, request.config_patch)
        if request.plugin_data:
            data.update(dict(request.plugin_data))
        return data, compared_fields

    def _build_create_data(self, request: CreateConnectionRequest) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "nickname": request.nickname,
            "hostname": request.hostname,
            "username": request.username,
            "port": request.port,
            "protocol": request.protocol,
            "display_name": request.display_name,
        }
        if request.config_patch:
            self._apply_config_patch(data, request.config_patch)
        if request.plugin_data:
            data.update(dict(request.plugin_data))
        return data

    def _apply_config_patch(self, data: Dict[str, Any], patch: Dict[str, Any]) -> None:
        legacy_auth_before = (data.get("auth_method"), data.get("pubkey_auth_no"))
        for key, value in patch.items():
            if key in ("proxy_jump", "identity_files", "certificate_files"):
                if isinstance(value, str):
                    if key == "proxy_jump":
                        data[key] = [
                            h.strip() for h in re.split(r"[\s,]+", value) if h.strip()
                        ]
                    else:
                        data[key] = [
                            f.strip()
                            for f in re.split(r"[\r\n,]+", value)
                            if f.strip()
                        ]
                else:
                    data[key] = list(value) if value else []
            elif key == "forwarding_rules":
                from ..api.models.connections import forwarding_rule_to_dict

                try:
                    data[key] = [forwarding_rule_to_dict(r) for r in value]
                except ValueError as error:
                    raise SshPilotError(
                        ErrorCode.VALIDATION_FAILED,
                        str(error),
                    ) from error
            else:
                data[key] = value
        # ``keyfile`` and ``certificate`` are the first entry of their list,
        # kept for older readers, and the writer falls back to them when a
        # list is empty. A client that sends only the list (the editor sends
        # only what changed) must not leave the old first entry behind:
        # emptying the certificates would otherwise keep the line.
        for plural, single in (
            ("identity_files", "keyfile"), ("certificate_files", "certificate"),
        ):
            if plural in patch and single not in patch:
                data[single] = data[plural][0] if data[plural] else ""
        self._apply_legacy_auth_choice(data, patch, legacy_auth_before)

    @staticmethod
    def _apply_legacy_auth_choice(
        data: Dict[str, Any],
        patch: Mapping[str, Any],
        before: Tuple[Any, Any] = (None, None),
    ) -> None:
        """Write the editor's Key/Password choice as Host-block lines.

        The login order and per-method switches are ordinary lines in
        ``extra_ssh_config``; the older choice only edits them, and only when
        the patch changes it. *before* is ``(auth_method, pubkey_auth_no)``
        as read from the Host block (nothing for a new connection, which
        starts from key login with public keys allowed). A client that sends
        back what it read, or creates a connection with those defaults,
        leaves the authored lines alone.
        """

        def method(value: Any) -> int:
            try:
                return 1 if int(value or 0) == 1 else 0
            except (TypeError, ValueError):
                return 0

        auth_method = pubkey_auth_no = None
        if "auth_method" in patch and method(patch["auth_method"]) != method(before[0]):
            auth_method = method(patch["auth_method"])
        if "pubkey_auth_no" in patch and bool(patch["pubkey_auth_no"]) != bool(before[1]):
            pubkey_auth_no = bool(patch["pubkey_auth_no"])
        if auth_method is None and pubkey_auth_no is None:
            return
        from .connections.auth_preferences import apply_legacy_auth_choice

        data["extra_ssh_config"] = apply_legacy_auth_choice(
            str(data.get("extra_ssh_config") or ""),
            auth_method=auth_method,
            pubkey_auth_no=pubkey_auth_no,
        )

    def duplicate_connection(
        self, connection_id: ConnectionId
    ) -> ConnectionMutationResult:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if self._repository.get_record(connection_id) is None:
            raise SshPilotError(
                ErrorCode.CONNECTION_NOT_FOUND,
                "The requested connection does not exist",
                connection_id=connection_id,
            )
        try:
            record = self._repository.duplicate_connection(connection_id)
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Repository duplicate failed")
            raise self._persistence_error(connection_id) from error
        return ConnectionMutationResult(
            connection_id=record.id,
            nickname=record.nickname,
            generation=record.generation,
            display_name=self._record_to_summary(record).display_name,
        )

    def update_connection(
        self,
        connection_id: ConnectionId,
        request: UpdateConnectionRequest,
    ) -> ConnectionMutationResult:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if request.config_patch:
            self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        if type(request) is not UpdateConnectionRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "An update connection request is required",
                connection_id=connection_id,
            )
        record = self._repository.get_record(connection_id)
        if record is None:
            raise SshPilotError(
                ErrorCode.CONNECTION_NOT_FOUND,
                "The requested connection does not exist",
                connection_id=connection_id,
            )
        protocol = record.protocol or "ssh"
        if protocol == "ssh" and request.plugin_data:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "SSH connections cannot contain plugin data",
                connection_id=connection_id,
            )
        if protocol != "ssh" and request.config_patch:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "Plugin connections cannot contain SSH configuration",
                connection_id=connection_id,
            )
        display_only = (
            request.display_name is not UNSET
            and request.display_name is not None
            and not request.config_patch
            and not request.plugin_data
            and all(
                getattr(request, name) is UNSET
                for name in ("nickname", "hostname", "username", "port")
            )
        )
        if display_only:
            try:
                previous_display_name = self._record_to_summary(record).display_name
                if request.expected_generation is None:
                    updated = self._repository.set_display_name(
                        connection_id, request.display_name
                    )
                else:
                    updated = self._repository.set_display_name(
                        connection_id,
                        request.display_name,
                        expected_generation=request.expected_generation,
                    )
            except CoreError as error:
                raise _map_core_error(error) from error
            summary = self._record_to_summary(updated)
            return ConnectionMutationResult(
                connection_id=updated.id,
                nickname=updated.nickname,
                generation=updated.generation,
                changed=previous_display_name != request.display_name.strip(),
                changed_fields=(
                    ("display_name",)
                    if previous_display_name != request.display_name.strip()
                    else ()
                ),
                display_name=summary.display_name,
            )
        before_data = dict(record.data or {})
        data, compared_fields = self._updated_data(record, request)
        try:
            # Passed only when asked for: a block other hosts share is
            # edited on the caller's word alone.
            shared = {"shared_block": True} if request.shared_block else {}
            updated = self._repository.update_connection(
                connection_id,
                data,
                expected_generation=request.expected_generation,
                **shared,
            )
        except SshPilotError:
            raise
        except CoreError as error:
            logger.warning(
                "Repository update rejected code=%s category=%s reason=%s",
                error.code.value,
                error.diagnostic_category,
                error.diagnostic_reason,
            )
            logger.debug("Repository update failure details", exc_info=True)
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Repository update failed")
            raise self._persistence_error(connection_id) from error
        after_data = dict(updated.data or {})
        changed_fields = tuple(sorted(
            field for field in compared_fields
            if field not in {"id", "source", "generation"}
            and before_data.get(field) != after_data.get(field)
        ))
        return ConnectionMutationResult(
            connection_id=updated.id,
            nickname=updated.nickname,
            generation=updated.generation,
            changed=bool(changed_fields),
            changed_fields=changed_fields,
            display_name=self._record_to_summary(updated).display_name,
        )

    def delete_connection(self, request: DeleteConnectionRequest) -> DeleteConnectionResult:
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if type(request) is not DeleteConnectionRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A delete connection request is required",
            )
        if self._repository.get_record(request.connection_id) is None:
            raise SshPilotError(
                ErrorCode.CONNECTION_NOT_FOUND,
                "The requested connection does not exist",
                connection_id=request.connection_id,
            )
        try:
            self._repository.delete_connection(request.connection_id)
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Repository delete failed")
            raise self._persistence_error(request.connection_id) from error
        self._forget_session_passwords((request.connection_id,))
        return DeleteConnectionResult(
            connection_id=request.connection_id,
            deleted=True,
        )

    def delete_connections(
        self, request: DeleteConnectionsRequest
    ) -> DeleteConnectionsResult:
        """Delete every listed connection in one commit, or none of them."""
        self._assert_command_thread()
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if type(request) is not DeleteConnectionsRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A delete connections request is required",
            )
        for connection_id in request.connection_ids:
            if self._repository.get_record(connection_id) is None:
                raise SshPilotError(
                    ErrorCode.CONNECTION_NOT_FOUND,
                    "The requested connection does not exist",
                    connection_id=connection_id,
                )
        try:
            self._repository.delete_connections(request.connection_ids)
        except SshPilotError:
            raise
        except CoreError as error:
            raise _map_core_error(error) from error
        except Exception as error:
            logger.exception("Repository batch delete failed")
            raise self._persistence_error() from error
        self._forget_session_passwords(request.connection_ids)
        return DeleteConnectionsResult(connection_ids=request.connection_ids)

    def _forget_session_passwords(self, connection_ids) -> None:
        """Drop session-only passwords of connections that are now deleted.

        Runs after the delete has committed, so a failure here must not turn
        into an error: the client would report that nothing was deleted
        when the connections are gone. Every id is tried; failures are
        logged. A stale entry only lives in daemon memory until it exits.
        """
        for connection_id in connection_ids:
            try:
                self._provider_call(
                    self._secret_provider,
                    "clear_session_connection_password",
                    connection_id,
                )
            except Exception as error:
                logger.warning(
                    "Could not forget the session password of a deleted "
                    "connection type=%s",
                    type(error).__name__,
                )

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def subscribe_events(self, callback) -> Subscription:
        if self._closed:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "The application service is closed"
            )
        try:
            return self._publisher.subscribe(callback)
        except RuntimeError:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "The application service is closed"
            ) from None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._repository.remove_listener(self._on_repository_change)
        except Exception:
            logger.debug("Failed to detach repository listener", exc_info=True)
        self._publisher.close()

    def _on_repository_change(self, change: RepositoryChange) -> None:
        """Publish one coherent event set for a committed repository change."""
        if self._closed:
            return
        before = {c.id: c for c in change.before.connections}
        after = {c.id: c for c in change.after.connections}
        deleted = [before[cid] for cid in before if cid not in after]
        created = [after[cid] for cid in after if cid not in before]
        updated = [
            after[cid]
            for cid in after
            if cid in before and before[cid] != after[cid]
        ]
        if len(deleted) + len(created) + len(updated) > MAX_CONNECTION_EVENTS_PER_CHANGE:
            deleted = created = updated = []
        for event_type, summaries in (
            (EventType.CONNECTION_DELETED, deleted),
            (EventType.CONNECTION_CREATED, created),
            (EventType.CONNECTION_UPDATED, updated),
        ):
            for summary in summaries:
                try:
                    self._publisher.publish(
                        event_type,
                        summary,
                        connection_id=summary.id,
                    )
                except Exception:
                    logger.exception(
                        "Failed to publish %s connection event", event_type.value
                    )
        try:
            self._publisher.publish(
                EventType.CONNECTION_STORE_CHANGED,
                change.after,
            )
        except Exception:
            logger.exception("Failed to publish connection-store event")

    def publish_connection_reload(
        self,
        *,
        deleted: Iterable[ConnectionSummary] = (),
        created: Iterable[ConnectionSummary] = (),
        updated: Iterable[ConnectionSummary] = (),
    ) -> None:
        """Publish one committed authoritative reload in deterministic order."""
        if self._closed:
            return
        for event_type, summaries in (
            (EventType.CONNECTION_DELETED, deleted),
            (EventType.CONNECTION_CREATED, created),
            (EventType.CONNECTION_UPDATED, updated),
        ):
            for summary in summaries:
                if type(summary) is not ConnectionSummary:
                    raise TypeError(
                        "connection reload events require public summaries"
                    )
                self._publisher.publish(
                    event_type,
                    summary,
                    connection_id=summary.id,
                )

    def _assert_command_thread(self) -> None:
        if self._closed:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "The application service is closed"
            )
        if (
            not self._allow_cross_thread_commands
            and threading.get_ident() != self._owner_thread_id
        ):
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "Application service commands must run on their owner thread",
            )

    def snapshot_connection_summaries(self) -> Tuple[ConnectionSummary, ...]:
        if self._closed:
            return ()
        return tuple(self._repository.snapshot().connections)

    def _require_capability(self, capability: Capability) -> None:
        if not self._capabilities.supports(capability):
            raise unsupported_capability(capability)

    # -- SSH overrides (in-process parity with the daemon service) --------

    def get_global_ssh_overrides(self) -> GlobalSshOverrides:
        self._require_capability(Capability.SSH_OVERRIDES_READ)
        service = self._ssh_overrides_service
        if service is None:
            raise unsupported_capability(Capability.SSH_OVERRIDES_READ)
        return service.get()

    def update_global_ssh_overrides(
        self, request: UpdateGlobalSshOverridesRequest
    ) -> GlobalSshOverrides:
        self._require_capability(Capability.SSH_OVERRIDES_WRITE)
        if type(request) is not UpdateGlobalSshOverridesRequest:
            raise TypeError(
                "request must be an UpdateGlobalSshOverridesRequest instance"
            )
        service = self._ssh_overrides_service
        if service is None:
            raise unsupported_capability(Capability.SSH_OVERRIDES_WRITE)
        return service.update(request)

    def reset_global_ssh_overrides(
        self, expected_revision: Optional[str] = None
    ) -> GlobalSshOverrides:
        self._require_capability(Capability.SSH_OVERRIDES_WRITE)
        service = self._ssh_overrides_service
        if service is None:
            raise unsupported_capability(Capability.SSH_OVERRIDES_WRITE)
        return service.reset(expected_revision=expected_revision)

    # -- daemon-only protocol surface (canonical unsupported errors) ------

    def list_keys(self, request: Any) -> None:
        raise unsupported_capability(Capability.KEYS_READ)

    def delete_key(self, request: Any) -> None:
        raise unsupported_capability(Capability.KEYS_WRITE)

    def read_public_key(self, request: Any) -> None:
        raise unsupported_capability(Capability.KEYS_READ)

    def generate_key(self, request: Any) -> None:
        raise unsupported_capability(Capability.KEYS_WRITE)

    def verify_key_passphrase(self, request: Any) -> None:
        raise unsupported_capability(Capability.KEYS_WRITE)

    # ------------------------------------------------------------------
    # DTO conversion (ConnectionRecord → public DTOs)
    # ------------------------------------------------------------------

    @staticmethod
    def _string_tuple(value: Any) -> Tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, (tuple, list)):
            return tuple(str(v) for v in value if v is not None)
        return (str(value),)

    def _record_to_summary(self, record: ConnectionRecord) -> ConnectionSummary:
        """Convert one record to its public, secret-free summary.

        Group membership is derived from a single repository snapshot so the
        result matches the authoritative store. No fallback path: a missing
        record or failed snapshot raises rather than silently guessing groups.
        """
        if is_transient_connection_id(record.id):
            return self._repository.transient_summary(record)
        snapshot = self._repository.snapshot()
        for summary in snapshot.connections:
            if summary.id == record.id:
                return summary
        raise CoreError(
            ErrorCode.CONNECTION_NOT_FOUND,
            "The connection is not present in the current snapshot",
        )

    def _record_to_details(self, record: ConnectionRecord) -> ConnectionDetails:
        data = record.data or {}
        summary = self._record_to_summary(record)
        try:
            auth_method = (
                AuthenticationMethod.PASSWORD
                if int(data.get("auth_method", 0) or 0) == 1
                else AuthenticationMethod.KEY
            )
        except (TypeError, ValueError):
            auth_method = AuthenticationMethod.KEY
        keyfile = str(data.get("keyfile") or "").strip()
        certificate = str(data.get("certificate") or "").strip()
        forwarding_rules = data.get("forwarding_rules") or ()
        proxy_jump = data.get("proxy_jump") or ()
        from ..api.models.connections import extract_plugin_data

        return ConnectionDetails(
            id=summary.id,
            nickname=summary.nickname,
            host=summary.host,
            hostname=summary.hostname,
            username=summary.username,
            port=summary.port,
            protocol=summary.protocol,
            health=summary.health,
            groups=summary.groups,
            display_name=summary.display_name,
            aliases=record.aliases or self._string_tuple(data.get("aliases")),
            authentication_method=auth_method,
            identity_configured=bool(keyfile) or bool(data.get("identity_files")),
            certificate_configured=bool(certificate)
            or bool(data.get("certificate_files")),
            x11_forwarding=bool(data.get("x11_forwarding")),
            forwarding_rule_count=len(forwarding_rules)
            if isinstance(forwarding_rules, (list, tuple))
            else 0,
            proxy_jump=self._string_tuple(proxy_jump),
            plugin_data=extract_plugin_data(summary.protocol, data),
        )

    def _record_to_editor_details(
        self, record: ConnectionRecord
    ) -> ConnectionEditorDetails:
        data = record.data or {}
        details = self._record_to_details(record)
        forwarding_rules: Tuple[ForwardingRule, ...] = ()
        raw_rules = data.get("forwarding_rules") or ()
        if isinstance(raw_rules, (list, tuple)):
            converted = []
            for item in raw_rules:
                if isinstance(item, ForwardingRule):
                    converted.append(item)
                    continue
                if isinstance(item, dict):
                    try:
                        converted.append(forwarding_rule_from_dict(item))
                    except (TypeError, ValueError):
                        continue
            forwarding_rules = tuple(converted)
        preferred = data.get("preferred_authentications")
        if isinstance(preferred, (list, tuple)):
            preferred_text = ",".join(str(p) for p in preferred)
        else:
            preferred_text = str(preferred or "")
        return ConnectionEditorDetails(
            id=details.id,
            nickname=details.nickname,
            host=details.host,
            hostname=details.hostname,
            username=details.username,
            port=details.port,
            protocol=details.protocol,
            health=details.health,
            groups=details.groups,
            display_name=details.display_name,
            aliases=details.aliases,
            authentication_method=details.authentication_method,
            identity_configured=details.identity_configured,
            certificate_configured=details.certificate_configured,
            x11_forwarding=details.x11_forwarding,
            forwarding_rule_count=details.forwarding_rule_count,
            proxy_jump=details.proxy_jump,
            plugin_data=dict(details.plugin_data),
            key_select_mode=int(data.get("key_select_mode", 0) or 0),
            identity_files=self._string_tuple(data.get("identity_files")),
            certificate_files=self._string_tuple(data.get("certificate_files")),
            identity_agent=str(data.get("identity_agent") or ""),
            add_keys_to_agent=str(data.get("add_keys_to_agent") or ""),
            pkcs11_provider=str(data.get("pkcs11_provider") or ""),
            security_key_provider=str(data.get("security_key_provider") or ""),
            pubkey_auth_no=bool(data.get("pubkey_auth_no")),
            forward_agent=bool(data.get("forward_agent")),
            forward_agent_explicit_no=bool(data.get("forward_agent_explicit_no")),
            forward_agent_target=str(data.get("forward_agent_target") or ""),
            proxy_command=str(data.get("proxy_command") or ""),
            forwarding_rules=forwarding_rules,
            pre_command=str(data.get("pre_command") or ""),
            local_command=str(data.get("local_command") or ""),
            remote_command=str(data.get("remote_command") or ""),
            request_tty=str(data.get("request_tty") or ""),
            extra_ssh_config=str(data.get("extra_ssh_config") or ""),
            identity_file_none=bool(data.get("identity_file_none")),
            x11_forwarding_explicit_no=bool(data.get("x11_forwarding_explicit_no")),
            identities_only_explicit_no=bool(
                data.get("identities_only_explicit_no")
            ),
            preferred_authentications=preferred_text,
            source=record.source or str(data.get("source") or ""),
            generation=record.generation,
            authored_directives=tuple(sorted(record.authored_directives)),
            shared_host_tokens=tuple(record.shared_host_tokens),
        )

    @staticmethod
    def _persistence_error(
        connection_id: Optional[ConnectionId] = None,
    ) -> SshPilotError:
        return SshPilotError(
            ErrorCode.PERSISTENCE_FAILED,
            "The connection change could not be saved",
            connection_id=connection_id,
        )


def _map_core_error(error: Any) -> SshPilotError:
    """Translate a repository ``CoreError`` into the API error vocabulary."""
    from ..core.errors import ErrorCode as CoreErrorCode

    code = getattr(error, "code", None)
    if code is CoreErrorCode.CONNECTION_NOT_FOUND:
        return SshPilotError(
            ErrorCode.CONNECTION_NOT_FOUND,
            "The requested connection does not exist",
        )
    if code is CoreErrorCode.CONNECTION_ALREADY_EXISTS:
        return SshPilotError(
            ErrorCode.CONNECTION_ALREADY_EXISTS,
            "A connection with this nickname already exists",
        )
    if code is CoreErrorCode.STALE_CONNECTION_STATE:
        return SshPilotError(
            ErrorCode.STALE_EDITOR,
            "The connection has been modified since it was last read",
        )
    if code is CoreErrorCode.VALIDATION_ERROR:
        # A rule the core named is passed on as a code the frontend words.
        reason = (getattr(error, "details", None) or {}).get("reason")
        try:
            reason = ValidationReason(reason).value
        except ValueError:
            reason = None
        return SshPilotError(
            ErrorCode.VALIDATION_FAILED,
            "The requested connection-store change is invalid",
            **({"details": {"reason": reason}} if reason is not None else {}),
        )
    if code is CoreErrorCode.CONFIG_PARSE_ERROR:
        return SshPilotError(
            ErrorCode.VALIDATION_FAILED,
            error.message or "The SSH configuration is invalid",
        )
    if code is CoreErrorCode.MUTATION_AMBIGUOUS:
        # A refusal the core named was made before anything was written:
        # the frontend is told which, as a code, and words it. Without one
        # the outcome of a write is what is not known.
        refusal = (getattr(error, "details", None) or {}).get("refusal")
        try:
            refusal = MutationRefusal(refusal).value
        except ValueError:
            refusal = None
        if refusal is not None:
            return SshPilotError(
                ErrorCode.MUTATION_AMBIGUOUS,
                "The connection-store change was refused",
                details={"refusal": refusal},
            )
        return SshPilotError(
            ErrorCode.MUTATION_AMBIGUOUS,
            "The connection-store change may have completed",
        )
    if code is CoreErrorCode.CONNECTION_STATE_IO_ERROR:
        return SshPilotError(
            ErrorCode.PERSISTENCE_FAILED,
            "The connection state could not be stored",
        )
    if code is CoreErrorCode.SSH_CONFIG_READ_ONLY:
        return SshPilotError(
            ErrorCode.SSH_CONFIG_READ_ONLY,
            "The SSH configuration file is read-only",
        )
    return SshPilotError(
        ErrorCode.PERSISTENCE_FAILED,
        "The connection change could not be saved",
    )
