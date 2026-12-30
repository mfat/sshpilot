"""``sshpilot-daemon`` management CLI and server entry point."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import signal
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from sshpilot.api.daemon_client import DaemonClient
from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.daemon import RestartDaemonRequest, StopDaemonRequest
from sshpilot.logging_support import configure_daemon_console_logging, configure_daemon_logging
from sshpilot.api.transport.codec import (
    daemon_diagnostics_to_wire,
    daemon_status_to_wire,
    daemon_stop_result_to_wire,
)
from sshpilot.platform.paths import (
    get_config_dir,
    get_ssh_dir,
    known_hosts_path_for,
)

from .lifecycle import resolve_socket_path

logger = logging.getLogger(__name__)


def _resolve_ssh_root(isolated: bool) -> Path:
    """Return the daemon-selected active SSH config root file.

    Normal mode edits ``~/.ssh/config``; isolated mode owns a dedicated
    ``ssh_config`` under the app config directory. Kept as a module-level
    helper so the resolution is unit-testable; the daemon is the only caller.
    """
    if isolated:
        return get_config_dir() / "ssh_config"
    return get_ssh_dir() / "config"


def _resolve_state_path(isolated: bool) -> Path:
    """Return the identity sidecar that belongs to the selected SSH root.

    Each root owns its own sidecar so the two configuration documents stay
    independent: identities, groups, tags, per-connection metadata, root
    ordering and non-SSH connections never cross a mode switch.  The default
    root keeps the historical ``connections.json`` name, so an older build
    still finds a valid v2 sidecar in default mode.
    """
    if isolated:
        return get_config_dir() / "connections-isolated.json"
    return get_config_dir() / "connections.json"


def _resolve_legacy_config_path(isolated: bool) -> Optional[Path]:
    """Return the historical ``config.json`` state owner for this root.

    Only the default root inherits the pre-sidecar connection state.  Letting
    the isolated root adopt it would import the default root's groups and
    metadata the first time the user switches, re-creating the leak that
    per-root sidecars close.
    """
    if isolated:
        return None
    return get_config_dir() / "config.json"


def _configure_logging(verbose: bool, quiet: bool = False) -> None:
    """Configure daemon logging.

    App-launched daemons have stdout/stderr pointed at ``DEVNULL``, so the
    shared policy always attaches a rotating file under the XDG state dir and
    a managed console handler for directly started daemons.
    """

    # The level, the directory and the file handler fail independently; each
    # failure degrades only its own part and is reported once handlers exist.
    configured = "info"
    settings_error: Optional[BaseException] = None
    try:
        from .bootstrap_settings import DaemonBootstrapSettings

        configured = DaemonBootstrapSettings().get_setting("logging.level", "info")
    except Exception as exc:
        settings_error = exc
    effective = "warning" if quiet else "debug" if verbose else configured

    log = logging.getLogger(__name__)
    try:
        from sshpilot.platform_utils import get_state_dir

        configure_daemon_logging(get_state_dir(), effective)
    except Exception as exc:
        configure_daemon_console_logging(effective)
        log.warning(
            "Daemon file logging unavailable type=%s; logging to stderr only",
            type(exc).__name__,
        )
    if settings_error is not None:
        log.warning(
            "Daemon log level setting unavailable type=%s; using info",
            type(settings_error).__name__,
        )


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _management_client(socket_path: Path, *, timeout: float = 5.0) -> DaemonClient:
    return DaemonClient(
        socket_path=socket_path,
        timeout=timeout,
        client_name="sshpilot-daemon-cli",
        frontend_type="cli",
    )


def _run_status(client: DaemonClient) -> int:
    status = client.get_daemon_status()
    _print_json(daemon_status_to_wire(status))
    return 0


def _run_diagnostics(client: DaemonClient) -> int:
    diagnostics = client.get_daemon_diagnostics()
    _print_json(daemon_diagnostics_to_wire(diagnostics))
    return 0


def _run_stop(client: DaemonClient, *, force: bool) -> int:
    result = client.stop_daemon(StopDaemonRequest(force=force))
    _print_json(daemon_stop_result_to_wire(result))
    return 0 if result.accepted else 1


def _run_restart(client: DaemonClient, *, force: bool) -> int:
    result = client.restart_daemon(RestartDaemonRequest(force=force))
    _print_json(daemon_stop_result_to_wire(result))
    return 0 if result.accepted else 1


def _run_management(args: argparse.Namespace) -> int:
    socket_path = resolve_socket_path(args.socket)
    try:
        client = _management_client(socket_path)
    except Exception as error:
        print(
            json.dumps(
                {
                    "available": False,
                    "error": type(error).__name__,
                    "message": "Could not connect to the local daemon",
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2
    try:
        if args.command == "status":
            return _run_status(client)
        if args.command == "diagnostics":
            return _run_diagnostics(client)
        if args.command == "stop":
            return _run_stop(client, force=args.force)
        if args.command == "restart":
            return _run_restart(client, force=args.force)
        raise AssertionError(f"unknown command {args.command!r}")
    except SshPilotError as error:
        print(
            json.dumps(
                {
                    "available": False,
                    "error": error.code.value,
                    "message": error.message,
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        if error.code is ErrorCode.DAEMON_UNAVAILABLE:
            return 2
        return 1
    finally:
        client.close()


def run_server(
    *,
    socket_path: Optional[Path] = None,
    verbose: bool = False,
    quiet: bool = False,
    serve_forever: Callable[..., None],
    shutdown: Callable[[], None],
    get_startup_error: Callable[[], Optional[BaseException]],
    restart_requested: Optional[Callable[[], bool]] = None,
) -> int:
    _configure_logging(verbose, quiet)

    def _stop(_signum, _frame) -> None:
        shutdown()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    serve_forever()
    # Read after serve_forever returns: setup runs inside it and records its
    # failure there, so a value captured before the call is always None.
    startup_error = get_startup_error()
    if startup_error is not None:
        raise startup_error
    if restart_requested is not None and restart_requested():
        from .lifecycle_policy import RESTART_EXIT_CODE

        return RESTART_EXIT_CODE
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sshpilot-daemon",
        description="Run or manage the local sshPilot daemon",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        help="override the Unix socket path",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("--verbose", action="store_true")
    verbosity.add_argument("--quiet", action="store_true")
    # Passed by the launcher on macOS, which spawns the daemon without
    # start_new_session so CPython can use posix_spawn (see
    # launcher.daemon_detaches_itself). Hidden: nobody types it.
    parser.add_argument("--new-session", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--force",
        action="store_true",
        help="force stop/restart without confirmation (management commands only)",
    )
    subparsers = parser.add_subparsers(dest="command")
    for name in ("status", "stop", "restart", "diagnostics"):
        subparsers.add_parser(name, help=f"{name} the running daemon")
    return parser


def _start_new_session() -> None:
    """Leave the launching GUI's session, as ``start_new_session`` would.

    Keeps a terminal's Ctrl+C or hangup for the GUI from reaching the daemon.
    """

    try:
        os.setsid()
    except OSError as error:
        # Already a session leader: nothing to leave.
        logging.getLogger(__name__).debug(
            "Could not start a new session errno=%s", error.errno
        )


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Also started as ``python -m sshpilot.daemon``, bypassing run.py.
    from sshpilot.platform.windows.openssh import prefer_builtin_openssh

    prefer_builtin_openssh()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.new_session and args.command is None and hasattr(os, "setsid"):
        _start_new_session()
    if args.command is None and sys.platform == "win32":
        # The daemon launches every OpenSSH child; OpenSSH for Windows refuses
        # keys and configs under a directory Python created with mode 0o700
        # (OWNER RIGHTS). Earlier versions created both of these that way.
        from sshpilot.platform.windows.acl import repair_owner_rights

        for directory in (get_config_dir(), get_ssh_dir()):
            repair_owner_rights(directory)
    if args.command is None:
        from .server import DaemonServer

        _configure_logging(args.verbose, args.quiet)
        from .lifecycle_policy import _IDLE_SHUTDOWN_UNSET

        # Unset means "use environment default" (dev 300s / packaged 120s).
        # Explicit ``None`` from config would disable idle shutdown.
        idle_shutdown_seconds: object = _IDLE_SHUTDOWN_UNSET
        service_mode = False
        packaged = False
        try:
            from .bootstrap_settings import DaemonBootstrapSettings

            app_config = DaemonBootstrapSettings()
            raw_idle = app_config.idle_shutdown_seconds
            if raw_idle is not None:
                # From config.json, which a restored backup writes: a
                # negative or non-finite value made every start fail.
                value = float(raw_idle)
                if math.isfinite(value) and value >= 0:
                    idle_shutdown_seconds = value
                else:
                    logging.getLogger(__name__).warning(
                        "Ignoring invalid daemon.idle_shutdown_seconds %r", raw_idle
                    )
            service_mode = app_config.service_mode
            packaged = bool(os.environ.get("SSHPILOT_PACKAGED"))
        except Exception:
            logging.getLogger(__name__).debug(
                "daemon config unavailable; using idle defaults",
                exc_info=True,
            )
        server = DaemonServer(
            _production_core_services,
            socket_path=args.socket,
            idle_shutdown_seconds=idle_shutdown_seconds,
            service_mode=service_mode,
            packaged=packaged,
        )

        def _shutdown() -> None:
            server.shutdown()

        return run_server(
            socket_path=args.socket,
            verbose=args.verbose,
            quiet=args.quiet,
            serve_forever=server.serve_forever,
            shutdown=_shutdown,
            get_startup_error=lambda: server._startup_error,
            restart_requested=lambda: bool(
                server._lifecycle is not None and server._lifecycle.restart_requested
            ),
        )
    return _run_management(args)


def _split_shared_workspace_once(isolated: bool) -> None:
    """Partition a pre-split shared sidecar into one file per SSH root.

    Existing installs have a single ``connections.json`` holding both roots'
    identities, groups, metadata and ordering. Split it before anything reads
    it, so no reader ever observes a half-split pair. Runs at most once per
    install and never stops the daemon from starting.
    """
    from sshpilot.core.connections.workspace_split import ensure_workspaces_split

    ensure_workspaces_split(
        config_dir=get_config_dir(),
        shared_path=_resolve_state_path(False),
        isolated_path=_resolve_state_path(True),
        default_root=get_ssh_dir() / "config",
        isolated_root=get_config_dir() / "ssh_config",
        non_ssh_to_isolated=isolated,
    )


def _upgrade_config_file() -> None:
    """Upgrade an older config.json before any service or frontend reads it.

    The daemon owns this: the original is kept as a uniquely named backup
    first, and the GTK frontend refuses to write until the file is current. A
    file that cannot be upgraded is left as it is; the services that read it
    report that themselves, so the daemon still starts.
    """
    from sshpilot.core.settings import SettingsFileError, migrate_settings_file

    try:
        migrate_settings_file(get_config_dir() / "config.json")
    except SettingsFileError as exc:
        logging.getLogger(__name__).warning(
            "config.json left unchanged type=%s", type(exc).__name__
        )


def _production_core_services():
    """Compose the daemon's headless application services.

    The daemon is the sole owner of saved connection state: it resolves the
    active SSH config root, owns ``connections.json``, and drives the headless
    ``ConnectionRepository``. Launch and secret behavior come from the daemon
    compatibility providers (which may still use legacy helpers under
    importer-specific debt).
    """
    # Imports stay here so transport modules remain frontend-neutral and tests
    # can inject a headless core without importing PyGObject.
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    from .bootstrap_settings import DaemonBootstrapSettings
    from .config_reload import AuthoritativeConfigurationBackend
    from .plugin_settings import PluginSettingsService
    from .connection_launch_provider import DaemonConnectionLaunchProvider
    from .connection_secret_provider import DaemonConnectionSecretProvider
    from .key_service import DaemonKeyService
    from .known_hosts_service import KnownHostsService
    from .server import CoreServices
    from .operation_mode_service import OperationModeService

    def _resolve_key_root(scope):
        from sshpilot.api.models.keys import KeyStoreScope

        if scope is KeyStoreScope.DEFAULT:
            return get_ssh_dir()
        if scope is KeyStoreScope.ISOLATED:
            return get_config_dir()
        raise ValueError("unsupported key store scope")

    _upgrade_config_file()
    settings = DaemonBootstrapSettings()
    isolated = settings.use_isolated_config
    # Existing installs have one sidecar holding both roots' identities.
    # Partition it before anything reads it, so no reader ever observes a
    # half-split pair.
    _split_shared_workspace_once(isolated)
    ssh_root = _resolve_ssh_root(isolated)
    ssh_store = SshConfigStore(ssh_root, isolated=isolated)
    repository = ConnectionRepository(
        ssh_store=ssh_store,
        state_path=_resolve_state_path(isolated),
        legacy_config_path=_resolve_legacy_config_path(isolated),
        isolated=isolated,
    )
    operation_mode = OperationModeService(
        repository,
        config_path=get_config_dir() / "config.json",
        default_root=get_ssh_dir() / "config",
        isolated_root=get_config_dir() / "ssh_config",
        default_state_path=_resolve_state_path(False),
        isolated_state_path=_resolve_state_path(True),
    )
    def _build_ssh_overrides_service():
        from sshpilot.core.ssh_overrides_service import SshOverridesService
        from sshpilot.ssh_multiplex import controlmaster_args, expire_all_masters

        # The multiplex args are always injected so the daemon composes the
        # ControlMaster fragment based on the *currently loaded* value of
        # ``ssh.controlmaster`` in the settings file — toggling it in
        # Preferences takes effect without a daemon restart.
        try:
            multiplex_extra = controlmaster_args()
        except Exception:
            multiplex_extra = None
        # Likewise always injected, and composed only while
        # ``ssh.legacy_algorithms`` is on. It depends on which old algorithms
        # the installed OpenSSH still ships, so the service works it out the
        # first time the switch is on, not here: that takes eight ``ssh``
        # runs, which on a slow machine kept the daemon from answering the
        # app before the startup deadline.
        from sshpilot.daemon.legacy_algorithms import legacy_algorithm_args

        return SshOverridesService(
            get_config_dir() / "config.json",
            controlmaster_extra=multiplex_extra,
            legacy_extra=legacy_algorithm_args,
            on_mutation=expire_all_masters,
        )

    overrides_service = _build_ssh_overrides_service()

    def _build_identity_state_service():
        from sshpilot.core.identity_service import IdentityStateService

        return IdentityStateService(get_config_dir() / "config.json")

    identity_state_service = _build_identity_state_service()

    def _build_login_profile_service():
        from sshpilot.core.ssh_config_effective import newly_rejected_lines
        from sshpilot.core.login_profiles.service import (
            LoginProfileService,
            rejected_profile_option,
        )

        from .connection_secret_provider import DaemonLoginProfileSecretStore

        service = LoginProfileService(
            repository,
            get_config_dir() / "login_profiles.json",
            secret_store=DaemonLoginProfileSecretStore(),
            check_options=lambda profile: rejected_profile_option(
                profile, repository.root_config_path
            ),
            check_config=newly_rejected_lines,
            # The launch provider is made below.
            effective_username=lambda connection_id: launch_provider.remote_identity(
                connection_id)[1],
        )
        # Catch Host blocks edited while the daemon was not running.
        try:
            service.reconcile_at_startup()
        except Exception:
            logger.exception("Initial login profile reconciliation failed")
        return service

    login_profiles = _build_login_profile_service()

    from .login_profile_api import DaemonLoginProfileApi

    login_profile_api = DaemonLoginProfileApi(login_profiles)
    secret_provider = DaemonConnectionSecretProvider(
        repository.get_record,
        profile_password_lookup=login_profiles.password_for_connection,
        records=repository.list_records,
        metadata_lookup=repository.get_connection_metadata,
        metadata_update=repository.update_connection_metadata,
        # The launch provider, made below, resolves it as a launch does.
        inherited_username=lambda record: launch_provider.inherited_username(record),
    )
    launch_provider = DaemonConnectionLaunchProvider(
        repository.get_record,
        secret_provider=secret_provider,
        app_config=overrides_service,
        headless_settings=settings,
        identity_env=identity_state_service.agent_environment,
        config_root=lambda: repository.root_config_path,
    )
    # List views describe a non-SSH connection's target through its
    # protocol backend; core cannot import plugins, so it is handed this.
    from sshpilot.core.connections.target_summary import set_describer

    set_describer(launch_provider.describe_target)
    connections = ConnectionApplicationService(
        repository,
        launch_provider=launch_provider,
        secret_provider=secret_provider,
        ssh_overrides=overrides_service,
        client_name="sshpilotd",
        allow_cross_thread_commands=True,
    )

    def _build_secrets_service():
        from sshpilot.daemon.secret_backend_service import SecretBackendService

        from .login_profile_backup import (
            ConnectionStoreBackupRestore,
            ConnectionStoreBackupSnapshot,
        )

        return SecretBackendService(
            get_config_dir() / "config.json",
            # Callables so daemon export/import can read and restore
            # connection-store state without coupling the service to the
            # repository object (``_selected_views`` accepts a callable or an
            # iterable of records; backup export/import call these two
            # bound methods directly).
            connections_source=repository.list_records,
            connection_store_snapshot=ConnectionStoreBackupSnapshot(
                repository.snapshot_for_backup, login_profiles
            ),
            connection_store_restore=ConnectionStoreBackupRestore(
                repository.restore_connection_store, login_profiles
            ),
        )

    secrets_service = _build_secrets_service()

    def _build_identity_services():
        from sshpilot.daemon.identity_service import DaemonIdentityService
        from sshpilot.daemon.operation_runtime import OperationRuntime

        key_service = DaemonKeyService(_resolve_key_root)
        operation_runtime = OperationRuntime()
        identity_service = DaemonIdentityService(
            identity_state_service,
            key_service,
            operation_runtime,
            launch_provider=launch_provider,
        )
        return key_service, operation_runtime, identity_service

    key_service, operation_runtime, identity_service = _build_identity_services()

    return CoreServices(
        connections=connections,
        configuration_backend=AuthoritativeConfigurationBackend(repository),
        # Resolved per call from the *active* root, so the Known Hosts editor
        # follows a live mode switch without rebuilding the service.
        known_hosts=KnownHostsService(
            lambda: known_hosts_path_for(repository.ssh_config_isolated)
        ),
        keys=key_service,
        ssh_overrides=overrides_service,
        secrets=secrets_service,
        identity=identity_service,
        operations=operation_runtime,
        operation_mode=operation_mode,
        plugin_settings=PluginSettingsService(get_config_dir() / "config.json"),
        login_profiles=login_profile_api,
    )


if __name__ == "__main__":
    raise SystemExit(main())
