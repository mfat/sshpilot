"""Explicit Protocol v1 daemon method dispatcher."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, FrozenSet, Hashable, Optional, Set, Union

from sshpilot.runtime_identity import new_server_instance_id

from sshpilot import __version__ as sshpilot_version
from sshpilot.api.capabilities import Capabilities, Capability
from sshpilot.core.connection_application_service import ConnectionApplicationService
from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.common import (
    ClientId,
    ClientInfo,
    CompatibilityResult,
    ConnectionId,
    CoreInfo,
    ForwardId,
    SessionId,
    SftpServiceId,
    TransferId,
    InteractionId,
    require_identifier,
)
from sshpilot.api.models.connections import (
    delete_plugin_secret_request_from_wire,
    get_plugin_secret_request_from_wire,
    store_plugin_secret_request_from_wire,
)
from sshpilot.api.models.interactions import InteractionType, PassphrasePrompt
from sshpilot.api.models.operations import OperationSummary, SftpFileAccess, SftpRemoveResult
from sshpilot.api.transport.codec import (
    assign_connection_to_group_request_from_wire,
    agent_key_list_to_wire,
    agent_key_mutation_request_from_wire,
    authorized_key_list_to_wire,
    deploy_key_request_from_wire,
    delete_key_request_from_wire,
    delete_key_result_to_wire,
    generate_key_request_from_wire,
    generate_key_result_to_wire,
    identity_provider_registry_to_wire,
    identity_state_to_wire,
    key_list_to_wire,
    known_hosts_mutation_result_to_wire,
    known_hosts_snapshot_to_wire,
    list_authorized_keys_request_from_wire,
    fetch_public_keys_request_from_wire,
    imported_public_key_list_to_wire,
    list_keys_request_from_wire,
    list_provider_agent_keys_request_from_wire,
    pin_agent_key_request_from_wire,
    pinned_agent_key_to_wire,
    operation_id_request_from_wire,
    operation_summary_to_wire,
    public_key_result_to_wire,
    read_public_key_request_from_wire,
    remove_authorized_key_request_from_wire,
    remove_known_host_entries_request_from_wire,
    update_identity_configuration_request_from_wire,
    update_identity_selection_request_from_wire,
    verify_key_passphrase_request_from_wire,
    verify_key_passphrase_result_to_wire,
    attach_session_request_from_wire,
    attach_session_result_to_wire,
    attach_sftp_request_from_wire,
    capabilities_to_wire,
    claim_forward_request_from_wire,
    claim_terminal_input_request_from_wire,
    broadcast_terminal_input_request_from_wire,
    close_forward_request_from_wire,
    close_session_request_from_wire,
    close_sftp_request_from_wire,
    connection_details_to_wire,
    connection_editor_details_to_wire,
    config_conflicts_to_wire,
    config_syntax_errors_to_wire,
    earlier_directives_to_wire,
    effective_config_comparison_to_wire,
    set_operation_mode_request_from_wire,
    operation_mode_result_to_wire,
    unsaved_host_check_request_from_wire,
    unsaved_host_check_result_to_wire,
    external_terminal_launch_spec_to_wire,
    pre_command_test_result_to_wire,
    connection_mutation_result_to_wire,
    connection_store_snapshot_to_wire,
    set_group_color_request_from_wire,
    place_group_request_from_wire,
    copy_connection_to_group_request_from_wire,
    move_connections_request_from_wire,
    set_connection_layout_request_from_wire,
    add_tag_to_connections_request_from_wire,
    remove_connection_from_group_request_from_wire,
    reorder_connection_request_from_wire,
    rename_tag_request_from_wire,
    connection_summary_to_wire,
    create_connection_request_from_wire,
    asbru_import_preview_to_wire,
    asbru_import_request_from_wire,
    asbru_import_result_to_wire,
    create_group_request_from_wire,
    delete_connection_password_request_from_wire,
    delete_connection_request_from_wire,
    delete_connection_result_to_wire,
    delete_connections_request_from_wire,
    delete_connections_result_to_wire,
    delete_group_request_from_wire,
    detach_session_request_from_wire,
    check_terminal_forwards_request_from_wire,
    forward_summary_to_wire,
    shared_login_to_wire,
    terminal_forward_to_wire,
    handshake_request_from_wire,
    handshake_result_to_wire,
    interaction_claim_to_wire,
    interaction_decision_from_wire,
    interaction_summary_to_wire,
    list_directory_request_from_wire,
    list_directory_result_to_wire,
    lookup_key_passphrase_request_from_wire,
    open_forward_request_from_wire,
    open_session_request_from_wire,
    open_sftp_request_from_wire,
    cancel_transfer_request_from_wire,
    release_terminal_input_request_from_wire,
    remote_file_entry_to_wire,
    replay_request_from_wire,
    replay_result_to_wire,
    rename_group_request_from_wire,
    save_ssh_config_text_request_from_wire,
    split_connection_request_from_wire,
    ssh_config_text_to_wire,
    resize_terminal_request_from_wire,
    terminal_input_status_request_from_wire,
    terminal_input_status_to_wire,
    session_summary_to_wire,
    sftp_chmod_request_from_wire,
    sftp_copy_request_from_wire,
    sftp_create_file_request_from_wire,
    sftp_create_file_result_to_wire,
    sftp_directory_size_request_from_wire,
    sftp_path_request_from_wire,
    sftp_filesystem_usage_to_wire,
    sftp_id_names_to_wire,
    sftp_resolve_ids_request_from_wire,
    sftp_read_file_request_from_wire,
    sftp_read_file_result_to_wire,
    sftp_remove_result_to_wire,
    sftp_replace_file_request_from_wire,
    sftp_replace_file_result_to_wire,
    sftp_rename_request_from_wire,
    sftp_service_summary_to_wire,
    sftp_symlink_request_from_wire,
    scp_transfer_request_from_wire,
    start_transfer_batch_request_from_wire,
    start_transfer_request_from_wire,
    store_connection_password_request_from_wire,
    store_key_passphrase_request_from_wire,
    delete_key_passphrase_request_from_wire,
    transfer_summary_to_wire,
    update_connection_metadata_request_from_wire,
    update_connection_request_from_wire,
)
from sshpilot.api.transport.envelopes import HandshakeRequest, HandshakeResult, RequestEnvelope
from sshpilot.api.version import API_IMPLEMENTATION_VERSION, PROTOCOL_VERSION
from sshpilot.daemon.config_reload import CONFIGURATION_COMMAND_KEY

# A secret-backend RPC that can wait on a protected interaction (master
# password / 2FA / API-key prompt — up to
# ``SecretBackendService.DEFAULT_SECRET_INTERACTION_TIMEOUT`` seconds) must
# never share a command key with ``CONFIGURATION_COMMAND_KEY``: the bounded
# command executor serializes same-key work on a single worker regardless of
# pool size, so one pending unlock would head-of-line block every unrelated
# configuration/connection RPC (daemon.get_operation_mode,
# connections.reveal_password, ssh_overrides.get, ...) for the whole wait —
# observed as those RPCs timing out and the daemon transport being declared
# dead while a user was simply still typing their master password.
SECRET_INTERACTIVE_COMMAND_KEY = "secret-backend-interactive"

# Every other secret-backend RPC. These never prompt, but they wait for the
# secret service's lock, which a backup or a vault CLI can hold for minutes.
# On ``CONFIGURATION_COMMAND_KEY`` one waiting ``secrets.state.get`` held up
# ``daemon.get_operation_mode`` past its 5s timeout, which closed the
# transport and with it every open terminal.
SECRET_STATE_COMMAND_KEY = "secret-backend-state"

# Effective-config resolution shells out to ``ssh -G``, which can block on DNS
# canonicalization or a ``Match exec`` command. For the same head-of-line
# reason it must not share ``CONFIGURATION_COMMAND_KEY``: a slow resolve would
# stall every unrelated configuration RPC queued behind it. That is exactly
# what forced the removal of the old background effective-config checker and
# its sidebar warning icon, so any UI that resolves on open or per row depends
# on this separation.
#
# Safe to run concurrently with a configuration mutation: the resolve is
# read-only, and ``ConnectionApplicationService.get_effective_config`` discards
# any result whose repository generation changed while it ran.
EFFECTIVE_CONFIG_COMMAND_KEY = "effective-ssh-config"

# Advanced Configuration asks about its draft after every edit, and each
# answer is several ``ssh -G`` runs. On the effective-config lane a slow one
# would hold up the connection editor's own lookups, so drafts get a lane of
# their own. Within it only the newest question of a client matters: an
# older one is abandoned (its ``ssh`` killed) as soon as a newer arrives.
SSH_CONFIG_DRAFT_COMMAND_KEY = "ssh-config-draft"
from sshpilot.daemon.forward_runtime import ForwardRuntime
from sshpilot.daemon.interaction_broker import InteractionBroker
from sshpilot.daemon.key_service import DaemonKeyService
from sshpilot.daemon.known_hosts_service import KnownHostsService
from sshpilot.daemon.host_info_service import HostInfoService
from sshpilot.daemon.session_runtime import SessionRuntime
from sshpilot.daemon.sftp_runtime import SftpServiceRuntime
from sshpilot.daemon.terminal_stream import ReplaySlice
from sshpilot.daemon.transfer_runtime import TransferRuntime

logger = logging.getLogger(__name__)

DAEMON_METHOD_CAPABILITIES = {
    "broadcast.start": Capability.BROADCAST_WRITE,
    "broadcast.get": Capability.BROADCAST_READ,
    "broadcast.cancel": Capability.BROADCAST_WRITE,
    "hostinfo.start": Capability.HOST_INFO_READ,
    "hostinfo.get": Capability.HOST_INFO_READ,
    "hostinfo.cancel": Capability.HOST_INFO_READ,
    "plugins.settings.get": Capability.PLUGIN_SETTINGS_READ,
    "plugins.settings.set": Capability.PLUGIN_SETTINGS_WRITE,
    "connections.get": Capability.CONNECTIONS_READ,
    "connections.list": Capability.CONNECTIONS_READ,
    "connections.snapshot": Capability.CONNECTIONS_READ,
    "connections.create": Capability.CONNECTIONS_WRITE,
    "connections.preview_asbru_import": Capability.CONNECTIONS_WRITE,
    "connections.import_asbru": Capability.CONNECTIONS_WRITE,
    "connections.duplicate": Capability.CONNECTIONS_WRITE,
    "connections.delete": Capability.CONNECTIONS_WRITE,
    "connections.delete_many": Capability.CONNECTIONS_WRITE,
    "connections.update": Capability.CONNECTIONS_WRITE,
    "connections.get_editor": Capability.CONNECTIONS_CONFIG_READ,
    "connections.get_effective_config": Capability.CONNECTIONS_CONFIG_READ,
    "connections.get_earlier_directives": Capability.CONNECTIONS_CONFIG_READ,
    "connections.get_inherited_auth": Capability.CONNECTIONS_CONFIG_READ,
    "connections.evaluate_ssh_config_draft": Capability.CONNECTIONS_CONFIG_READ,
    "connections.evaluate_connection_edit": Capability.CONNECTIONS_CONFIG_READ,
    # Registers a target that can be launched, as connections.open_transient.
    "connections.open_draft_test": Capability.SESSIONS_WRITE,
    "connections.list_config_conflicts": Capability.CONNECTIONS_CONFIG_READ,
    "connections.list_config_syntax_errors": Capability.CONNECTIONS_CONFIG_READ,
    "connections.check_unsaved_host": Capability.CONNECTIONS_READ,
    "daemon.set_operation_mode": Capability.OPERATION_MODE,
    "daemon.get_operation_mode": Capability.OPERATION_MODE,
    "connections.get_ssh_config_text": Capability.CONNECTIONS_CONFIG_READ,
    "connections.prepare_external_terminal_launch": Capability.EXTERNAL_TERMINAL_LAUNCH,
    "connections.get_launch_command": Capability.EXTERNAL_TERMINAL_LAUNCH,
    "connections.test_pre_command": Capability.CONNECTIONS_CONFIG_READ,
    "connections.run_pre_connect": Capability.SESSIONS_WRITE,
    "connections.save_ssh_config_text": Capability.CONNECTIONS_CONFIG_WRITE,
    "connections.store_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "connections.set_session_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "connections.clear_session_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "connections.has_password": Capability.CONNECTIONS_SECRETS_STATUS_READ,
    "connections.reveal_password": Capability.CONNECTIONS_SECRETS_REVEAL,
    "connections.store_plugin_secret": Capability.CONNECTIONS_SECRETS_WRITE,
    "connections.get_plugin_secret": Capability.CONNECTIONS_SECRETS_REVEAL,
    "connections.delete_plugin_secret": Capability.CONNECTIONS_SECRETS_WRITE,
    "connections.delete_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "connections.store_passphrase": Capability.CONNECTIONS_SECRETS_WRITE,
    "connections.delete_passphrase": Capability.CONNECTIONS_SECRETS_WRITE,
    "connections.has_passphrase": Capability.CONNECTIONS_SECRETS_STATUS_READ,
    "connections.reveal_passphrase": Capability.CONNECTIONS_SECRETS_REVEAL,
    "connections.update_metadata": Capability.CONNECTIONS_METADATA_WRITE,
    "connections.metadata.update": Capability.CONNECTIONS_METADATA_WRITE,
    "connections.metadata.rename_tag": Capability.CONNECTIONS_METADATA_WRITE,
    "connections.metadata.add_tag": Capability.CONNECTIONS_METADATA_WRITE,
    "connections.assign_to_group": Capability.CONNECTIONS_GROUPS,
    "connections.move": Capability.CONNECTIONS_GROUPS,
    "connections.set_layout": Capability.CONNECTIONS_GROUPS,
    "connections.create_group": Capability.CONNECTIONS_GROUPS,
    "connections.delete_group": Capability.CONNECTIONS_GROUPS,
    "connections.rename_group": Capability.CONNECTIONS_GROUPS,
    "groups.create": Capability.CONNECTIONS_GROUPS,
    "groups.delete": Capability.CONNECTIONS_GROUPS,
    "groups.rename": Capability.CONNECTIONS_GROUPS,
    "groups.set_color": Capability.CONNECTIONS_GROUPS,
    "groups.place": Capability.CONNECTIONS_GROUPS,
    "groups.copy_connection": Capability.CONNECTIONS_GROUPS,
    "groups.remove_connection": Capability.CONNECTIONS_GROUPS,
    "groups.reorder_connection": Capability.CONNECTIONS_GROUPS,
    "connections.split": Capability.CONNECTIONS_SPLIT,
    "daemon.status": Capability.DAEMON_STATUS,
    "daemon.diagnostics": Capability.DAEMON_STATUS,
    "daemon.stop": Capability.DAEMON_CONTROL,
    "daemon.restart": Capability.DAEMON_CONTROL,
    "daemon.set_log_level": Capability.DAEMON_CONTROL,
    "interactions.cancel": Capability.INTERACTIONS_RESPOND,
    "interactions.claim": Capability.INTERACTIONS_RESPOND,
    "interactions.get": Capability.INTERACTIONS_READ,
    "interactions.list": Capability.INTERACTIONS_READ,
    "interactions.release": Capability.INTERACTIONS_RESPOND,
    "interactions.respond": Capability.INTERACTIONS_RESPOND,
    "sessions.check_forwards": Capability.SESSIONS_READ,
    "sessions.shared_login": Capability.SESSIONS_READ,
    "sessions.list": Capability.SESSIONS_READ,
    "sessions.get": Capability.SESSIONS_READ,
    "sessions.open": Capability.SESSIONS_WRITE,
    "connections.open_transient": Capability.SESSIONS_WRITE,
    "sessions.attach": Capability.SESSIONS_WRITE,
    "sessions.detach": Capability.SESSIONS_WRITE,
    "sessions.close": Capability.SESSIONS_WRITE,
    "terminal.replay": Capability.TERMINAL_REPLAY,
    "terminal.resize": Capability.TERMINAL_RESIZE,
    "terminal.broadcast_input": Capability.TERMINAL_INPUT,
    "terminal.input_status": Capability.TERMINAL_INPUT,
    "terminal.claim_input": Capability.TERMINAL_INPUT,
    "terminal.release_input": Capability.TERMINAL_INPUT,
    "sftp.list_services": Capability.SFTP_READ,
    "sftp.get_service": Capability.SFTP_READ,
    "sftp.open": Capability.SFTP_WRITE,
    "sftp.attach": Capability.SFTP_WRITE,
    "sftp.detach": Capability.SFTP_WRITE,
    "sftp.close": Capability.SFTP_WRITE,
    "sftp.list": Capability.SFTP_READ,
    "sftp.stat": Capability.SFTP_METADATA,
    "sftp.directory_size": Capability.SFTP_READ,
    "sftp.lstat": Capability.SFTP_METADATA,
    "sftp.realpath": Capability.SFTP_METADATA,
    "sftp.filesystem_usage": Capability.SFTP_METADATA,
    "sftp.resolve_ids": Capability.SFTP_METADATA,
    "sftp.readlink": Capability.SFTP_METADATA,
    "sftp.read_file": Capability.SFTP_READ,
    "sftp.replace_file": Capability.SFTP_MUTATE,
    "sftp.create_file": Capability.SFTP_MUTATE,
    "sftp.mkdir": Capability.SFTP_MUTATE,
    "sftp.copy": Capability.SFTP_MUTATE,
    "sftp.rmdir": Capability.SFTP_MUTATE,
    "sftp.rename": Capability.SFTP_MUTATE,
    "sftp.remove": Capability.SFTP_MUTATE,
    "sftp.chmod": Capability.SFTP_MUTATE,
    "sftp.symlink": Capability.SFTP_MUTATE,
    "transfers.list": Capability.TRANSFERS_READ,
    "transfers.get": Capability.TRANSFERS_READ,
    "transfers.start": Capability.TRANSFERS_WRITE,
    "transfers.scp.start": Capability.TRANSFERS_SCP,
    "transfers.batch.start": Capability.TRANSFERS_BATCH,
    "transfers.cancel": Capability.TRANSFERS_WRITE,
    "forwards.list": Capability.FORWARDS_READ,
    "forwards.get": Capability.FORWARDS_READ,
    "forwards.open": Capability.FORWARDS_WRITE,
    "forwards.close": Capability.FORWARDS_WRITE,
    "forwards.claim": Capability.FORWARDS_WRITE,
    "known_hosts.list": Capability.KNOWN_HOSTS_READ,
    "known_hosts.remove": Capability.KNOWN_HOSTS_WRITE,
    "keys.list": Capability.KEYS_READ,
    "keys.get_public": Capability.KEYS_READ,
    "keys.generate": Capability.KEYS_WRITE,
    "keys.delete": Capability.KEYS_WRITE,
    "keys.verify_passphrase": Capability.KEYS_WRITE,
    "identity.providers.get": Capability.IDENTITY_READ,
    "identity.state.get": Capability.IDENTITY_READ,
    "identity.selection.update": Capability.IDENTITY_WRITE,
    "identity.configuration.update": Capability.IDENTITY_WRITE,
    "identity.agent.keys.get": Capability.IDENTITY_READ,
    "identity.provider.keys.get": Capability.IDENTITY_READ,
    "identity.agent.key.add": Capability.IDENTITY_OPERATE,
    "identity.agent.key.remove": Capability.IDENTITY_OPERATE,
    "identity.agent.key.pin": Capability.IDENTITY_OPERATE,
    "identity.deploy_key": Capability.IDENTITY_OPERATE,
    "authorized_keys.list": Capability.IDENTITY_READ,
    "authorized_keys.remove": Capability.IDENTITY_OPERATE,
    "authorized_keys.fetch": Capability.IDENTITY_READ,
    "operations.get": Capability.OPERATIONS_READ,
    "operations.cancel": Capability.OPERATIONS_CONTROL,
    "ssh_overrides.get": Capability.SSH_OVERRIDES_READ,
    "ssh_overrides.update": Capability.SSH_OVERRIDES_WRITE,
    "ssh_overrides.reset": Capability.SSH_OVERRIDES_WRITE,
    "login_profiles.get": Capability.LOGIN_PROFILES_READ,
    "login_profiles.preview_assignment": Capability.LOGIN_PROFILES_READ,
    "login_profiles.preview_update": Capability.LOGIN_PROFILES_READ,
    "login_profiles.create": Capability.LOGIN_PROFILES_WRITE,
    "login_profiles.update": Capability.LOGIN_PROFILES_WRITE,
    "login_profiles.delete": Capability.LOGIN_PROFILES_WRITE,
    "login_profiles.assign": Capability.LOGIN_PROFILES_WRITE,
    "login_profiles.set_group": Capability.LOGIN_PROFILES_WRITE,
    "login_profiles.set_secret": Capability.LOGIN_PROFILES_WRITE,
    "login_profiles.clear_secret": Capability.LOGIN_PROFILES_WRITE,
    "secrets.configuration.get": Capability.SECRETS_READ,
    "secrets.configuration.update": Capability.SECRETS_WRITE,
    "secrets.backends.get": Capability.SECRETS_READ,
    "secrets.state.get": Capability.SECRETS_READ,
    "secrets.selection.update": Capability.SECRETS_WRITE,
    "secrets.unlock": Capability.SECRETS_OPERATE,
    "secrets.lock": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.status": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.configure_server": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.login": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.api_key_login": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.sso_login": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.unlock": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.sync": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.lock": Capability.SECRETS_OPERATE,
    "secrets.bitwarden.logout": Capability.SECRETS_OPERATE,
    "secrets.rbw.status": Capability.SECRETS_OPERATE,
    "secrets.rbw.configure": Capability.SECRETS_OPERATE,
    "secrets.rbw.unlock": Capability.SECRETS_OPERATE,
    "secrets.rbw.sync": Capability.SECRETS_OPERATE,
    "secrets.rbw.lock": Capability.SECRETS_OPERATE,
    "secrets.keepassxc.create_database": Capability.SECRETS_OPERATE,
    "secrets.keepassxc.unlock": Capability.SECRETS_OPERATE,
    "secrets.keepassxc.lock": Capability.SECRETS_OPERATE,
    "secrets.remember_master_password": Capability.SECRETS_OPERATE,
    "secrets.forget_master_password": Capability.SECRETS_OPERATE,
    "secrets.transfer.export": Capability.SECRETS_TRANSFER,
    "secrets.transfer.import": Capability.SECRETS_TRANSFER,
    "secrets.transfer.preview": Capability.SECRETS_TRANSFER,
    "secrets.transfer.list_bitwarden": Capability.SECRETS_TRANSFER,
    "secrets.transfer.import_bitwarden": Capability.SECRETS_TRANSFER,
    "secrets.transfer.preview_bitwarden": Capability.SECRETS_TRANSFER,
    "secrets.transfer.list_ssh": Capability.SECRETS_TRANSFER,
    "secrets.transfer.import_ssh": Capability.SECRETS_TRANSFER,
    "secrets.transfer.preview_ssh": Capability.SECRETS_TRANSFER,
    "system.get_capabilities": None,
    "system.handshake": None,
}

# Methods rejected while draining (new work). Close/cancel/status remain.
DRAIN_REJECTED_METHODS = frozenset(
    {
        "broadcast.start",
        "hostinfo.start",
        "connections.create",
        "connections.preview_asbru_import",
        "connections.import_asbru",
        "connections.duplicate",
        "connections.update",
        "connections.delete",
        "connections.delete_many",
        "connections.split",
        "connections.save_ssh_config_text",
        "groups.create",
        "groups.delete",
        "groups.rename",
        "groups.set_color",
        "groups.place",
        "connections.set_layout",
        "groups.copy_connection",
        "groups.remove_connection",
        "groups.reorder_connection",
        "connections.metadata.update",
        "connections.metadata.rename_tag",
        "connections.update_metadata",
        "sessions.open",
        "connections.open_transient",
        "sessions.attach",
        "sftp.open",
        "sftp.attach",
        "sftp.mkdir",
        "sftp.copy",
        "sftp.rmdir",
        "sftp.rename",
        "sftp.remove",
        "sftp.chmod",
        "sftp.symlink",
        "sftp.replace_file",
        "sftp.create_file",
        "transfers.start",
        "transfers.batch.start",
        "forwards.open",
        "known_hosts.remove",
        "keys.generate",
        "keys.delete",
        "keys.verify_passphrase",
        "identity.selection.update",
        "identity.configuration.update",
        "identity.agent.key.add",
        "identity.agent.key.remove",
        "identity.agent.key.pin",
        "identity.deploy_key",
        "authorized_keys.remove",
        "ssh_overrides.update",
        "ssh_overrides.reset",
        "login_profiles.create",
        "login_profiles.update",
        "login_profiles.delete",
        "login_profiles.assign",
        "login_profiles.set_group",
        "login_profiles.set_secret",
        "login_profiles.clear_secret",
        "secrets.configuration.update",
        "secrets.selection.update",
        "secrets.unlock",
        "secrets.lock",
        "secrets.bitwarden.configure_server",
        "secrets.bitwarden.login",
        "secrets.bitwarden.api_key_login",
        "secrets.bitwarden.sso_login",
        "secrets.bitwarden.unlock",
        "secrets.bitwarden.sync",
        "secrets.bitwarden.lock",
        "secrets.bitwarden.logout",
        "secrets.rbw.configure",
        "secrets.rbw.unlock",
        "secrets.rbw.sync",
        "secrets.rbw.lock",
        "secrets.keepassxc.create_database",
        "secrets.keepassxc.unlock",
        "secrets.keepassxc.lock",
        "secrets.remember_master_password",
        "secrets.forget_master_password",
        "secrets.transfer.export",
        "secrets.transfer.import",
        "secrets.transfer.preview",
        "secrets.transfer.list_bitwarden",
        "secrets.transfer.import_bitwarden",
        "secrets.transfer.preview_bitwarden",
        "secrets.transfer.list_ssh",
        "secrets.transfer.import_ssh",
        "secrets.transfer.preview_ssh",
    }
)

DEFERRED_DAEMON_METHODS = frozenset(
    {
        "connections.create",
        "connections.preview_asbru_import",
        "connections.import_asbru",
        "connections.duplicate",
        "connections.update",
        "connections.delete",
        "connections.delete_many",
        "connections.split",
        "connections.get_editor",
        "connections.get_effective_config",
        "connections.get_earlier_directives",
        "connections.get_inherited_auth",
        "connections.evaluate_ssh_config_draft",
        "connections.evaluate_connection_edit",
        "connections.open_draft_test",
        "connections.list_config_conflicts",
        "connections.list_config_syntax_errors",
        "connections.check_unsaved_host",
        "connections.prepare_external_terminal_launch",
        "connections.get_launch_command",
        "connections.test_pre_command",
        "connections.run_pre_connect",
        "connections.get_ssh_config_text",
        "connections.save_ssh_config_text",
        "daemon.set_operation_mode",
        "daemon.get_operation_mode",
        "connections.store_password",
        "connections.set_session_password",
        "connections.clear_session_password",
        "connections.has_password",
        "sessions.check_forwards",
        "sessions.shared_login",
        "connections.reveal_password",
        "connections.move",
        "connections.store_plugin_secret",
        "connections.get_plugin_secret",
        "connections.delete_plugin_secret",
        "connections.delete_password",
        "connections.store_passphrase",
        "connections.delete_passphrase",
        "connections.has_passphrase",
        "connections.reveal_passphrase",
        "connections.update_metadata",
        "connections.assign_to_group",
        "connections.create_group",
        "connections.delete_group",
        "connections.rename_group",
        "groups.create",
        "groups.delete",
        "groups.rename",
        "groups.set_color",
        "groups.place",
        "connections.set_layout",
        "groups.copy_connection",
        "groups.remove_connection",
        "groups.reorder_connection",
        "connections.metadata.update",
        "connections.metadata.rename_tag",
        "sessions.open",
        "connections.open_transient",
        "sessions.close",
        "sftp.open",
        "sftp.close",
        "sftp.list",
        "sftp.stat",
        "sftp.directory_size",
        "sftp.lstat",
        "sftp.realpath",
        "sftp.filesystem_usage",
        "sftp.resolve_ids",
        "sftp.readlink",
        "sftp.read_file",
        "sftp.replace_file",
        "sftp.create_file",
        "sftp.mkdir",
        "sftp.copy",
        "sftp.rmdir",
        "sftp.rename",
        "sftp.remove",
        "sftp.chmod",
        "sftp.symlink",
        "transfers.start",
        "transfers.scp.start",
        "transfers.batch.start",
        "transfers.cancel",
        "forwards.open",
        "forwards.close",
        "known_hosts.list",
        "known_hosts.remove",
        "login_profiles.get",
        "login_profiles.preview_assignment",
        "login_profiles.preview_update",
        "login_profiles.create",
        "login_profiles.update",
        "login_profiles.delete",
        "login_profiles.assign",
        "login_profiles.set_group",
        "login_profiles.set_secret",
        "login_profiles.clear_secret",
        "keys.list",
        "keys.get_public",
        "keys.generate",
        "keys.delete",
        "keys.verify_passphrase",
        "identity.agent.keys.get",
        "identity.provider.keys.get",
        "identity.agent.key.add",
        "identity.agent.key.remove",
        "identity.agent.key.pin",
        "identity.deploy_key",
        "authorized_keys.list",
        "authorized_keys.fetch",
        "broadcast.start",
        "hostinfo.start",
        "authorized_keys.remove",
        "secrets.configuration.get",
        "secrets.configuration.update",
        "secrets.backends.get",
        "secrets.state.get",
        "secrets.selection.update",
        "secrets.unlock",
        "secrets.lock",
        "secrets.bitwarden.status",
        "secrets.bitwarden.configure_server",
        "secrets.bitwarden.login",
        "secrets.bitwarden.api_key_login",
        "secrets.bitwarden.sso_login",
        "secrets.bitwarden.unlock",
        "secrets.bitwarden.sync",
        "secrets.bitwarden.lock",
        "secrets.bitwarden.logout",
        "secrets.rbw.status",
        "secrets.rbw.configure",
        "secrets.rbw.unlock",
        "secrets.rbw.sync",
        "secrets.rbw.lock",
        "secrets.keepassxc.create_database",
        "secrets.keepassxc.unlock",
        "secrets.keepassxc.lock",
        "secrets.remember_master_password",
        "secrets.forget_master_password",
        "secrets.transfer.export",
        "secrets.transfer.import",
        "secrets.transfer.preview",
        "secrets.transfer.list_bitwarden",
        "secrets.transfer.import_bitwarden",
        "secrets.transfer.preview_bitwarden",
        "secrets.transfer.list_ssh",
        "secrets.transfer.import_ssh",
        "secrets.transfer.preview_ssh",
    }
)


@dataclass(frozen=True)
class SecretResponseResult:
    """A deferred secret delivered outside the JSON response envelope."""

    secret: Optional[bytearray] = field(repr=False)


@dataclass(frozen=True)
class ImmediateResult:
    """A selector-safe handler result."""

    value: Any
    terminal_replay: Optional[ReplaySlice] = None
    terminal_session_id: Optional[SessionId] = None


@dataclass(frozen=True)
class DeferredResult:
    """A daemon-owned blocking operation for the bounded command executor.

    When ``respond_on_accept`` is true, the selector acknowledges the RPC as
    soon as the executor accepts the command. Completion and background errors
    must not send a second RPC response; they report through session state.
    """

    operation: Callable[[], Any]
    command_key: Hashable
    on_rejected: Callable[[], None]
    session_id: Optional[SessionId] = None
    connection_id: Optional[ConnectionId] = None
    respond_on_accept: bool = False
    accepted_result: Any = None
    on_background_error: Optional[Callable[[BaseException], None]] = None
    on_cancel: Optional[Callable[[], None]] = None


DispatchResult = Union[ImmediateResult, DeferredResult]


@dataclass
class ClientProtocolState:
    """Per-socket handshake and correlation state."""

    handshake_completed: bool = False
    client_id: Optional[ClientId] = None
    client_info: Optional[HandshakeRequest] = None
    selected_protocol_version: Optional[str] = None
    seen_request_ids: Set[str] = field(default_factory=set)
    # Sequence is scoped to events visible to this peer. Ownership-filtered
    # interaction events must not create false continuity gaps.
    next_event_sequence: int = 0


class RequestDispatcher:
    """Route the explicit Protocol v1 request methods implemented by the daemon."""

    def __init__(
        self,
        connection_service: ConnectionApplicationService,
        session_runtime: Optional[SessionRuntime] = None,
        interaction_broker: Optional[InteractionBroker] = None,
        sftp_runtime: Optional[SftpServiceRuntime] = None,
        transfer_runtime: Optional[TransferRuntime] = None,
        forward_runtime: Optional[ForwardRuntime] = None,
        known_hosts_service: Optional[KnownHostsService] = None,
        key_service: Optional[DaemonKeyService] = None,
        *,
        lifecycle_controller: Any = None,
        diagnostics_provider: Optional[Callable[[], Any]] = None,
        pre_command_runner: Optional[Any] = None,
        ssh_overrides_service: Any = None,
        login_profiles: Any = None,
        secrets_service: Any = None,
        identity_service: Any = None,
        operation_runtime: Any = None,
        operation_mode: Any = None,
        broadcast_service: Any = None,
        plugin_settings: Any = None,
        command_input_waiter: Optional[Callable[..., Any]] = None,
        client_id_in_use: Optional[Callable[[ClientId], bool]] = None,
        terminal_forwards: Any = None,
    ) -> None:
        self._terminal_forwards = terminal_forwards
        self._client_id_in_use = client_id_in_use
        self._connections = connection_service
        self._session_runtime = session_runtime or SessionRuntime(connection_service)
        self._interaction_broker = interaction_broker
        self._sftp_runtime = sftp_runtime
        self._transfer_runtime = transfer_runtime
        self._forward_runtime = forward_runtime
        self._known_hosts_service = known_hosts_service
        self._key_service = key_service
        self._lifecycle = lifecycle_controller
        self._ssh_overrides_service = ssh_overrides_service
        self._login_profiles = login_profiles
        self._secrets_service = secrets_service
        self._identity_service = identity_service
        self._operation_runtime = operation_runtime
        self._operation_mode = operation_mode
        self._broadcast_service = broadcast_service
        # Host information is a projection over broadcast execution, so it
        # exists exactly when broadcast execution does.
        self._host_info_service = (
            HostInfoService(broadcast_service) if broadcast_service is not None else None
        )
        self._plugin_settings = plugin_settings
        self._command_input_waiter = command_input_waiter
        self._diagnostics_provider = diagnostics_provider
        # Only the external-terminal route needs this here. Every in-app
        # launch reaches the pre-connection command through SshLauncher;
        # an external terminal is handed a bare argv and spawned by the
        # frontend, so it never touches the launcher at all.
        self._pre_command_runner = pre_command_runner
        self.server_instance_id = (
            lifecycle_controller.server_instance_id
            if lifecycle_controller is not None
            and hasattr(lifecycle_controller, "server_instance_id")
            else new_server_instance_id()
        )
        if lifecycle_controller is not None and hasattr(
            lifecycle_controller, "_server_instance_id"
        ):
            self.server_instance_id = lifecycle_controller._server_instance_id
        self._daemon_started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if lifecycle_controller is not None and hasattr(lifecycle_controller, "_started_at"):
            started = lifecycle_controller._started_at
            if isinstance(started, datetime):
                self._daemon_started_at = started.astimezone(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
        # Opaque development token only — never a filesystem or git path.
        self._development_revision = os.environ.get("SSHPILOT_DEV_REVISION", "").strip()
        self._shutting_down = False
        self.HANDLERS: Dict[str, Callable[[RequestEnvelope, ClientProtocolState], Any]] = {
            "system.handshake": self._handle_handshake,
            "system.get_capabilities": self._handle_get_capabilities,
            "daemon.status": self._handle_daemon_status,
            "daemon.diagnostics": self._handle_daemon_diagnostics,
            "daemon.stop": self._handle_daemon_stop,
            "daemon.restart": self._handle_daemon_restart,
            "daemon.set_log_level": self._handle_daemon_set_log_level,
            "connections.list": self._handle_list_connections,
            "connections.snapshot": self._handle_connection_snapshot,
            "connections.get": self._handle_get_connection,
            "connections.create": self._handle_create_connection,
            "connections.preview_asbru_import": self._handle_preview_asbru_import,
            "connections.import_asbru": self._handle_import_asbru,
            "connections.duplicate": self._handle_duplicate_connection,
            "connections.update": self._handle_update_connection,
            "connections.delete": self._handle_delete_connection,
            "connections.delete_many": self._handle_delete_connections,
            "connections.get_editor": self._handle_get_connection_editor,
            "connections.get_effective_config": self._handle_get_effective_config,
            "connections.get_earlier_directives": self._handle_get_earlier_directives,
            "connections.get_inherited_auth": self._handle_get_inherited_auth,
            "connections.evaluate_connection_edit": (
                self._handle_evaluate_connection_edit
            ),
            "connections.evaluate_ssh_config_draft": (
                self._handle_evaluate_ssh_config_draft
            ),
            "connections.open_draft_test": self._handle_open_draft_test_connection,
            "connections.list_config_conflicts": self._handle_list_config_conflicts,
            "connections.list_config_syntax_errors": (
                self._handle_list_config_syntax_errors
            ),
            "connections.check_unsaved_host": self._handle_check_unsaved_host,
            "daemon.set_operation_mode": self._handle_set_operation_mode,
            "daemon.get_operation_mode": self._handle_get_operation_mode,
            "connections.get_ssh_config_text": self._handle_get_ssh_config_text,
            "connections.prepare_external_terminal_launch": self._handle_prepare_external_terminal_launch,
            "connections.get_launch_command": self._handle_get_launch_command,
            "connections.test_pre_command": self._handle_test_pre_command,
            "connections.run_pre_connect": self._handle_run_pre_connect,
            "connections.save_ssh_config_text": self._handle_save_ssh_config_text,
            "connections.store_password": self._handle_store_connection_password,
        "connections.set_session_password": self._handle_set_session_connection_password,
        "connections.clear_session_password": self._handle_clear_session_connection_password,
            "connections.has_password": self._handle_has_connection_password,
            "connections.reveal_password": self._handle_reveal_connection_password,
            "connections.store_plugin_secret": self._handle_store_plugin_secret,
            "connections.get_plugin_secret": self._handle_get_plugin_secret,
            "connections.delete_plugin_secret": self._handle_delete_plugin_secret,
            "connections.delete_password": self._handle_delete_connection_password,
            "connections.store_passphrase": self._handle_store_key_passphrase,
            "connections.delete_passphrase": self._handle_delete_key_passphrase,
            "connections.has_passphrase": self._handle_has_key_passphrase,
            "connections.reveal_passphrase": self._handle_reveal_key_passphrase,
            "connections.update_metadata": self._handle_update_connection_metadata,
            "connections.metadata.update": self._handle_update_connection_metadata,
            "connections.metadata.rename_tag": self._handle_rename_tag,
            "connections.metadata.add_tag": self._handle_add_tag_to_connections,
            "connections.assign_to_group": self._handle_assign_to_group,
            "connections.move": self._handle_move_connections,
            "connections.set_layout": self._handle_set_connection_layout,
            "connections.create_group": self._handle_create_group,
            "connections.delete_group": self._handle_delete_group,
            "connections.rename_group": self._handle_rename_group,
            "groups.create": self._handle_create_group,
            "groups.delete": self._handle_delete_group,
            "groups.rename": self._handle_rename_group,
            "groups.set_color": self._handle_set_group_color,
            "groups.place": self._handle_place_group,
            "groups.copy_connection": self._handle_copy_connection_to_group,
            "groups.remove_connection": self._handle_remove_connection_from_group,
            "groups.reorder_connection": self._handle_reorder_connection,
            "connections.split": self._handle_split_connection,
            "interactions.list": self._handle_list_interactions,
            "interactions.get": self._handle_get_interaction,
            "interactions.claim": self._handle_claim_interaction,
            "interactions.release": self._handle_release_interaction,
            "interactions.respond": self._handle_respond_to_interaction,
            "interactions.cancel": self._handle_cancel_interaction,
            "sessions.check_forwards": self._handle_check_terminal_forwards,
            "sessions.shared_login": self._handle_shared_login,
            "sessions.list": self._handle_list_sessions,
            "sessions.get": self._handle_get_session,
            "sessions.open": self._handle_open_session,
            "connections.open_transient": self._handle_open_transient_connection,
            "sessions.attach": self._handle_attach_session,
            "sessions.detach": self._handle_detach_session,
            "sessions.close": self._handle_close_session,
            "terminal.replay": self._handle_replay_terminal,
            "terminal.resize": self._handle_resize_terminal,
            "terminal.broadcast_input": self._handle_broadcast_terminal_input,
            "terminal.input_status": self._handle_terminal_input_status,
            "terminal.claim_input": self._handle_claim_terminal_input,
            "terminal.release_input": self._handle_release_terminal_input,
            "sftp.list_services": self._handle_list_sftp_services,
            "sftp.get_service": self._handle_get_sftp_service,
            "sftp.open": self._handle_open_sftp_service,
            "sftp.attach": self._handle_attach_sftp_service,
            "sftp.detach": self._handle_detach_sftp_service,
            "sftp.close": self._handle_close_sftp_service,
            "sftp.list": self._handle_sftp_list_directory,
            "sftp.stat": self._handle_sftp_stat,
            "sftp.directory_size": self._handle_sftp_directory_size,
            "sftp.lstat": self._handle_sftp_lstat,
            "sftp.realpath": self._handle_sftp_realpath,
            "sftp.filesystem_usage": self._handle_sftp_filesystem_usage,
            "sftp.resolve_ids": self._handle_sftp_resolve_ids,
            "sftp.readlink": self._handle_sftp_readlink,
            "sftp.read_file": self._handle_sftp_read_file,
            "sftp.replace_file": self._handle_sftp_replace_file,
            "sftp.create_file": self._handle_sftp_create_file,
            "sftp.mkdir": self._handle_sftp_mkdir,
            "sftp.copy": self._handle_sftp_copy,
            "sftp.rmdir": self._handle_sftp_rmdir,
            "sftp.rename": self._handle_sftp_rename,
            "sftp.remove": self._handle_sftp_remove,
            "sftp.chmod": self._handle_sftp_chmod,
            "sftp.symlink": self._handle_sftp_symlink,
            "transfers.list": self._handle_list_transfers,
            "transfers.get": self._handle_get_transfer,
            "transfers.start": self._handle_start_transfer,
            "transfers.scp.start": self._handle_start_scp_transfer,
            "transfers.batch.start": self._handle_start_transfer_batch,
            "transfers.cancel": self._handle_cancel_transfer,
            "forwards.list": self._handle_list_forwards,
            "forwards.get": self._handle_get_forward,
            "forwards.open": self._handle_open_forward,
            "forwards.close": self._handle_close_forward,
            "forwards.claim": self._handle_claim_forward,
            "known_hosts.list": self._handle_list_known_hosts,
            "known_hosts.remove": self._handle_remove_known_host_entries,
            "keys.list": self._handle_list_keys,
            "keys.get_public": self._handle_get_public_key,
            "keys.generate": self._handle_generate_key,
            "keys.delete": self._handle_delete_key,
            "keys.verify_passphrase": self._handle_verify_key_passphrase,
            "identity.providers.get": self._handle_get_identity_providers,
            "identity.state.get": self._handle_get_identity_state,
            "identity.selection.update": self._handle_update_identity_selection,
            "identity.configuration.update": self._handle_update_identity_configuration,
            "identity.agent.keys.get": self._handle_list_agent_keys,
            "identity.provider.keys.get": self._handle_list_provider_agent_keys,
            "identity.agent.key.add": self._handle_add_agent_key,
            "identity.agent.key.remove": self._handle_remove_agent_key,
            "identity.agent.key.pin": self._handle_pin_agent_key,
            "identity.deploy_key": self._handle_deploy_key,
            "authorized_keys.list": self._handle_list_authorized_keys,
            "authorized_keys.remove": self._handle_remove_authorized_key,
            "authorized_keys.fetch": self._handle_fetch_public_keys,
            "operations.get": self._handle_get_operation,
            "operations.cancel": self._handle_cancel_operation,
            "broadcast.start": self._handle_start_broadcast,
            "broadcast.get": self._handle_get_broadcast,
            "broadcast.cancel": self._handle_cancel_broadcast,
            "hostinfo.start": self._handle_start_host_info,
            "hostinfo.get": self._handle_get_host_info,
            "hostinfo.cancel": self._handle_cancel_host_info,
            "plugins.settings.get": self._handle_get_plugin_setting,
            "plugins.settings.set": self._handle_set_plugin_setting,
            "ssh_overrides.get": self._handle_get_ssh_overrides,
            "ssh_overrides.update": self._handle_update_ssh_overrides,
            "ssh_overrides.reset": self._handle_reset_ssh_overrides,
            "login_profiles.get": self._handle_get_login_profiles,
            "login_profiles.preview_assignment": self._handle_preview_login_profile_assignment,
            "login_profiles.preview_update": self._handle_preview_login_profile_update,
            "login_profiles.create": self._handle_create_login_profile,
            "login_profiles.update": self._handle_update_login_profile,
            "login_profiles.delete": self._handle_delete_login_profile,
            "login_profiles.assign": self._handle_assign_login_profile,
            "login_profiles.set_group": self._handle_set_group_login_profile,
            "login_profiles.set_secret": self._handle_set_login_profile_secret,
            "login_profiles.clear_secret": self._handle_clear_login_profile_secret,
            "secrets.configuration.get": self._handle_get_secret_configuration,
            "secrets.configuration.update": self._handle_update_secret_configuration,
            "secrets.backends.get": self._handle_get_secret_backends,
            "secrets.state.get": self._handle_get_secret_state,
            "secrets.selection.update": self._handle_update_secret_selection,
            "secrets.unlock": self._handle_unlock_secrets,
            "secrets.lock": self._handle_lock_secrets,
            "secrets.bitwarden.status": self._handle_bitwarden_status,
            "secrets.bitwarden.configure_server": self._handle_bitwarden_configure_server,
            "secrets.bitwarden.login": self._handle_bitwarden_login,
            "secrets.bitwarden.api_key_login": self._handle_bitwarden_api_key_login,
            "secrets.bitwarden.sso_login": self._handle_bitwarden_sso_login,
            "secrets.bitwarden.unlock": self._handle_bitwarden_unlock,
            "secrets.bitwarden.sync": self._handle_bitwarden_sync,
            "secrets.bitwarden.lock": self._handle_bitwarden_lock,
            "secrets.bitwarden.logout": self._handle_bitwarden_logout,
            "secrets.rbw.status": self._handle_rbw_status,
            "secrets.rbw.configure": self._handle_rbw_configure,
            "secrets.rbw.unlock": self._handle_rbw_unlock,
            "secrets.rbw.sync": self._handle_rbw_sync,
            "secrets.rbw.lock": self._handle_rbw_lock,
            "secrets.keepassxc.create_database": self._handle_keepassxc_create_database,
            "secrets.keepassxc.unlock": self._handle_keepassxc_unlock,
            "secrets.keepassxc.lock": self._handle_keepassxc_lock,
            "secrets.remember_master_password": self._handle_remember_master_password,
            "secrets.forget_master_password": self._handle_forget_master_password,
            "secrets.transfer.export": self._handle_export_secret_backup,
            "secrets.transfer.import": self._handle_import_secret_backup,
            "secrets.transfer.preview": self._handle_preview_backup,
            "secrets.transfer.list_bitwarden": self._handle_list_bitwarden_backups,
            "secrets.transfer.import_bitwarden": self._handle_import_bitwarden_backup,
            "secrets.transfer.preview_bitwarden": self._handle_preview_bitwarden_backup,
            "secrets.transfer.list_ssh": self._handle_list_ssh_backups,
            "secrets.transfer.import_ssh": self._handle_import_ssh_backup,
            "secrets.transfer.preview_ssh": self._handle_preview_ssh_backup,
        }

    def begin_shutdown(self) -> None:
        self._shutting_down = True

    def dispatch(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DispatchResult:
        if self._shutting_down and request.method in DRAIN_REJECTED_METHODS:
            raise SshPilotError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "The daemon is shutting down",
                retryable=True,
                request_id=request.request_id,
            )
        if self._shutting_down and request.method == "system.handshake":
            raise SshPilotError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "The daemon is shutting down",
                retryable=True,
                request_id=request.request_id,
            )
        if request.request_id in state.seen_request_ids:
            raise SshPilotError(
                ErrorCode.PROTOCOL_ERROR,
                "The request ID has already been used on this connection",
                request_id=request.request_id,
            )
        state.seen_request_ids.add(request.request_id)

        if request.method != "system.handshake":
            if not state.handshake_completed:
                raise SshPilotError(
                    ErrorCode.HANDSHAKE_REQUIRED,
                    "A protocol handshake is required before ordinary requests",
                    request_id=request.request_id,
                )
            if request.client_id != state.client_id:
                raise SshPilotError(
                    ErrorCode.PROTOCOL_ERROR,
                    "The request client ID does not match the handshake",
                    request_id=request.request_id,
                )
            if request.protocol_version != state.selected_protocol_version:
                raise SshPilotError(
                    ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                    "The request protocol version is not negotiated",
                    request_id=request.request_id,
                )
        handler = self.HANDLERS.get(request.method)
        if handler is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_METHOD,
                "The requested daemon method is not supported",
                request_id=request.request_id,
            )
        try:
            result = handler(request, state)
            if isinstance(result, ImmediateResult):
                return result
            if isinstance(result, DeferredResult):
                if request.method not in DEFERRED_DAEMON_METHODS:
                    raise RuntimeError("immediate daemon method returned deferred work")
                return result
            if request.method in DEFERRED_DAEMON_METHODS:
                return ImmediateResult(result)
            return ImmediateResult(result)
        except SshPilotError:
            raise
        except (TypeError, ValueError):
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "The daemon request is malformed",
                request_id=request.request_id,
            ) from None
        except Exception as error:
            logger.error(
                "Daemon method %s failed (%s)",
                request.method,
                type(error).__name__,
            )
            raise SshPilotError(
                ErrorCode.INTERNAL_ERROR,
                "The daemon could not complete the request",
                retryable=True,
                request_id=request.request_id,
            ) from None

    def _handle_handshake(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> dict:
        if state.handshake_completed:
            raise SshPilotError(
                ErrorCode.HANDSHAKE_ALREADY_COMPLETED,
                "The protocol handshake is already complete",
                request_id=request.request_id,
            )
        metadata = handshake_request_from_wire(request.params)
        if PROTOCOL_VERSION not in metadata.supported_protocol_versions:
            raise SshPilotError(
                ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                "No supported protocol version could be negotiated",
                details={"supported_protocol_versions": [PROTOCOL_VERSION]},
                request_id=request.request_id,
            )
        # Sessions, transfers and prompts belong to a client by this ID, so a
        # second holder could type into the first one's terminals, and would
        # take its attachments along when it left.
        if self._client_id_in_use is not None and self._client_id_in_use(
            ClientId(request.client_id)
        ):
            raise SshPilotError(
                ErrorCode.PROTOCOL_ERROR,
                "The client ID is already connected",
                request_id=request.request_id,
            )
        state.handshake_completed = True
        state.client_id = ClientId(request.client_id)
        state.client_info = metadata
        state.selected_protocol_version = PROTOCOL_VERSION
        core_capabilities = self._connections.get_capabilities()
        result = HandshakeResult(
            daemon_version=sshpilot_version,
            core_version=core_capabilities.core.version,
            selected_protocol_version=PROTOCOL_VERSION,
            daemon_capabilities=self._safe_capabilities(
                core_capabilities.supported,
                terminal_frames=(
                    "binary-terminal-v1" in metadata.supported_frame_types
                    and self._session_runtime.terminal_supported
                ),
                secret_frames=(
                    self._interaction_broker is not None
                    and "binary-secret-v1" in metadata.supported_frame_types
                ),
                sftp=self._sftp_runtime is not None,
                privileged_file=bool(
                    self._sftp_runtime is not None and self._sftp_runtime.privileged_file_supported
                ),
                transfers=self._transfer_runtime is not None,
                scp=self._scp_capability_available(),
                forwards=self._forward_runtime is not None,
                known_hosts=self._known_hosts_service is not None,
                keys=self._key_service is not None,
                ssh_overrides=self._ssh_overrides_service is not None,
                login_profiles=getattr(self, "_login_profiles", None) is not None,
                secrets=self._secrets_service is not None,
                identity=self._identity_service is not None,
                operations=self._operation_runtime is not None,
                operation_mode=self._operation_mode is not None,
                broadcast=self._broadcast_service is not None,
                plugin_settings=self._plugin_settings is not None,
                external_launch=bool(
                    getattr(self._connections, "supports_external_terminal_launch", False)
                ),
            ),
            compatibility_status="compatible",
            server_instance_id=self.server_instance_id,
            daemon_started_at=self._daemon_started_at,
            development_revision=self._development_revision,
            api_implementation_version=API_IMPLEMENTATION_VERSION,
        )
        return handshake_result_to_wire(result)

    def _handle_get_capabilities(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> dict:
        self._require_empty_params(request)
        return capabilities_to_wire(self._capabilities_for(state))

    def _handle_daemon_status(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        from sshpilot.api.transport.codec import daemon_status_to_wire

        self._require_empty_params(request)
        if self._lifecycle is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Daemon lifecycle status is unavailable",
            )
        return daemon_status_to_wire(self._lifecycle.status())

    def _handle_daemon_diagnostics(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        from sshpilot.api.transport.codec import daemon_diagnostics_to_wire

        self._require_empty_params(request)
        if self._diagnostics_provider is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Daemon diagnostics are unavailable",
            )
        return daemon_diagnostics_to_wire(self._diagnostics_provider())

    def _handle_daemon_stop(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        from sshpilot.api.transport.codec import (
            daemon_stop_result_to_wire,
            stop_daemon_request_from_wire,
        )

        if self._lifecycle is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Daemon control is unavailable",
            )
        result = self._lifecycle.request_stop(stop_daemon_request_from_wire(dict(request.params)))
        return daemon_stop_result_to_wire(result)

    def _handle_daemon_restart(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        from sshpilot.api.transport.codec import (
            daemon_stop_result_to_wire,
            restart_daemon_request_from_wire,
        )

        if self._lifecycle is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Daemon control is unavailable",
            )
        result = self._lifecycle.request_restart(
            restart_daemon_request_from_wire(dict(request.params))
        )
        return daemon_stop_result_to_wire(result)

    def _handle_daemon_set_log_level(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        from sshpilot.api.transport.codec import set_daemon_log_level_request_from_wire
        from sshpilot.logging_support import set_managed_handler_level

        typed = set_daemon_log_level_request_from_wire(dict(request.params))
        set_managed_handler_level(typed.level.value)
        logger.info("Daemon log level changed level=%s", typed.level.value)
        return {}

    def _handle_list_connections(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> list:
        self._require_empty_params(request)
        return [connection_summary_to_wire(item) for item in self._connections.list_connections()]

    def _handle_connection_snapshot(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        self._require_empty_params(request)
        return connection_store_snapshot_to_wire(self._connections.snapshot_connection_store())

    def _handle_get_connection(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        if set(request.params) != {"connection_id"}:
            raise ValueError("connections.get requires only connection_id")
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        return connection_details_to_wire(
            self._connections.get_connection(ConnectionId(connection_id))
        )

    def _require_capability(
        self,
        state: ClientProtocolState,
        capability: Capability,
    ) -> None:
        capabilities = self._capabilities_for(state)
        if not capabilities.supports(capability):
            raise SshPilotError(
                ErrorCode.CAPABILITY_NOT_SUPPORTED,
                f"Capability {capability.value} is required for this operation",
            )

    def _handle_open_transient_connection(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = create_connection_request_from_wire(request.params)
        # Registering a target is as expressive as saving one: same
        # capabilities as connections.create, on top of sessions.write.
        self._require_capability(state, Capability.CONNECTIONS_WRITE)
        if typed_request.config_patch:
            self._require_capability(state, Capability.CONNECTIONS_CONFIG_WRITE)
        return DeferredResult(
            operation=lambda: connection_details_to_wire(
                self._connections.open_transient_connection(typed_request)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_create_connection(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        mutation = create_connection_request_from_wire(request.params)
        if mutation.config_patch:
            self._require_capability(state, Capability.CONNECTIONS_CONFIG_WRITE)
        return DeferredResult(
            operation=lambda: connection_mutation_result_to_wire(
                self._connections.create_connection(mutation)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_preview_asbru_import(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"source"}:
            raise ValueError("connections.preview_asbru_import requires source")
        source = request.params["source"]
        if type(source) is not str or not source.strip():
            raise ValueError("source must be a non-empty string")
        return DeferredResult(
            operation=lambda: asbru_import_preview_to_wire(
                self._connections.preview_asbru_import(source)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_import_asbru(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        mutation = asbru_import_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: asbru_import_result_to_wire(
                self._connections.import_asbru(mutation)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_update_connection(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"connection_id", "update"}:
            raise ValueError("connections.update requires connection_id and update")
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        mutation = update_connection_request_from_wire(request.params["update"])
        if mutation.config_patch:
            self._require_capability(state, Capability.CONNECTIONS_CONFIG_WRITE)
        typed_id = ConnectionId(connection_id)
        return DeferredResult(
            operation=lambda: connection_mutation_result_to_wire(
                self._connections.update_connection(typed_id, mutation)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_id,
        )

    def _handle_duplicate_connection(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"connection_id"}:
            raise ValueError("connections.duplicate requires connection_id")
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        typed_id = ConnectionId(connection_id)
        return DeferredResult(
            operation=lambda: connection_mutation_result_to_wire(
                self._connections.duplicate_connection(typed_id)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_delete_connection(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        mutation = delete_connection_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: delete_connection_result_to_wire(
                self._connections.delete_connection(mutation)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=mutation.connection_id,
        )

    def _handle_delete_connections(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        mutation = delete_connections_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: delete_connections_result_to_wire(
                self._connections.delete_connections(mutation)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_get_connection_editor(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"connection_id"}:
            raise ValueError("connections.get_editor requires connection_id")
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        typed_id = ConnectionId(connection_id)
        return DeferredResult(
            operation=lambda: connection_editor_details_to_wire(
                self._connections.get_connection_editor(typed_id)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_id,
        )

    def _handle_get_effective_config(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"connection_id"}:
            raise ValueError("connections.get_effective_config requires connection_id")
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        typed_id = ConnectionId(connection_id)
        return DeferredResult(
            operation=lambda: effective_config_comparison_to_wire(
                self._connections.get_effective_config(typed_id)
            ),
            command_key=EFFECTIVE_CONFIG_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_id,
        )

    def _handle_get_earlier_directives(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"host"}:
            raise ValueError("connections.get_earlier_directives requires host")
        host = request.params["host"]
        if type(host) is not str or not host.strip():
            raise ValueError("host must be a non-empty string")
        return DeferredResult(
            operation=lambda: earlier_directives_to_wire(
                self._connections.get_earlier_directives(host)
            ),
            command_key=EFFECTIVE_CONFIG_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_get_inherited_auth(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"host"}:
            raise ValueError("connections.get_inherited_auth requires host")
        host = request.params["host"]
        if type(host) is not str or not host.strip():
            raise ValueError("host must be a non-empty string")
        return DeferredResult(
            operation=lambda: earlier_directives_to_wire(
                self._connections.get_inherited_auth(host)
            ),
            command_key=EFFECTIVE_CONFIG_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_evaluate_ssh_config_draft(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.config_draft_codec import (
            evaluate_ssh_config_draft_request_from_wire,
            ssh_config_draft_evaluation_to_wire,
        )

        draft = evaluate_ssh_config_draft_request_from_wire(request.params)
        # Each client's newest draft supersedes its earlier ones, whether
        # they are still queued or already in OpenSSH.
        generations = self.__dict__.setdefault("_draft_generations", {})
        owner = _state.client_id
        generation = generations[owner] = generations.get(owner, 0) + 1

        def superseded() -> bool:
            return generations.get(owner) != generation

        def operation():
            if superseded():
                raise SshPilotError(
                    ErrorCode.OPERATION_CANCELLED,
                    "The SSH config draft evaluation was superseded",
                )
            return ssh_config_draft_evaluation_to_wire(
                self._connections.evaluate_ssh_config_draft(draft, superseded)
            )

        return DeferredResult(
            operation=operation,
            command_key=(SSH_CONFIG_DRAFT_COMMAND_KEY, owner),
            on_rejected=lambda: None,
        )

    def _handle_evaluate_connection_edit(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.config_draft_codec import (
            connection_edit_evaluation_to_wire,
            evaluate_connection_edit_request_from_wire,
        )

        edit = evaluate_connection_edit_request_from_wire(request.params)
        # A client's newest edit supersedes its earlier ones, as drafts do;
        # counted apart from drafts, so the editor and Advanced
        # Configuration (one client) do not cancel each other.
        generations = self.__dict__.setdefault("_edit_generations", {})
        owner = _state.client_id
        generation = generations[owner] = generations.get(owner, 0) + 1

        def superseded() -> bool:
            return generations.get(owner) != generation

        def operation():
            if superseded():
                raise SshPilotError(
                    ErrorCode.OPERATION_CANCELLED,
                    "The connection edit evaluation was superseded",
                )
            return connection_edit_evaluation_to_wire(
                self._connections.evaluate_connection_edit(edit, superseded)
            )

        return DeferredResult(
            operation=operation,
            command_key=(SSH_CONFIG_DRAFT_COMMAND_KEY, owner),
            on_rejected=lambda: None,
        )

    def _handle_open_draft_test_connection(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.config_draft_codec import (
            evaluate_ssh_config_draft_request_from_wire,
        )

        draft = evaluate_ssh_config_draft_request_from_wire(request.params)
        # Reads the configuration (the draft is read as a launch reads it),
        # and registers a launchable target (sessions.write, from the table).
        self._require_capability(state, Capability.CONNECTIONS_CONFIG_READ)
        return DeferredResult(
            operation=lambda: connection_details_to_wire(
                self._connections.open_draft_test_connection(draft)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_list_config_conflicts(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if request.params:
            raise ValueError("connections.list_config_conflicts takes no parameters")
        return DeferredResult(
            operation=lambda: config_conflicts_to_wire(
                self._connections.list_config_conflicts()
            ),
            command_key=EFFECTIVE_CONFIG_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_list_config_syntax_errors(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if request.params:
            raise ValueError(
                "connections.list_config_syntax_errors takes no parameters"
            )
        return DeferredResult(
            operation=lambda: config_syntax_errors_to_wire(
                self._connections.list_config_syntax_errors()
            ),
            command_key=EFFECTIVE_CONFIG_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_check_unsaved_host(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = unsaved_host_check_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: unsaved_host_check_result_to_wire(
                self._connections.check_unsaved_host(typed_request)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_set_operation_mode(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        service = self._operation_mode
        if service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Operation mode management is unavailable",
            )
        typed_request = set_operation_mode_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: operation_mode_result_to_wire(service.apply(typed_request)),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_get_operation_mode(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if request.params:
            raise ValueError("daemon.get_operation_mode takes no parameters")
        service = self._operation_mode
        if service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Operation mode management is unavailable",
            )
        return DeferredResult(
            operation=lambda: operation_mode_result_to_wire(service.status()),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_get_ssh_config_text(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        params = request.params or {}
        if type(params) is not dict or set(params) - {"file"}:
            raise ValueError("connections.get_ssh_config_text takes only a file name")
        file = params.get("file", "")
        if type(file) is not str:
            raise ValueError("connections.get_ssh_config_text file must be text")
        return DeferredResult(
            operation=lambda: ssh_config_text_to_wire(
                self._connections.get_ssh_config_text(file)
                if file else self._connections.get_ssh_config_text()
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_save_ssh_config_text(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = save_ssh_config_text_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: ssh_config_text_to_wire(
                self._connections.save_ssh_config_text(typed_request)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_prepare_external_terminal_launch(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"connection_id"}:
            raise ValueError(
                "connections.prepare_external_terminal_launch requires connection_id"
            )
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        typed_id = ConnectionId(connection_id)

        def _prepare():
            spec = external_terminal_launch_spec_to_wire(
                self._connections.prepare_external_terminal_launch(typed_id)
            )
            # After the spec is built, mirroring the in-app ordering: the
            # knock or VPN dial-up authorises a short window, so it belongs as
            # close to the spawn as possible. ``get_launch_command`` is
            # deliberately *not* given this step -- it answers "what does this
            # connection run" for the clipboard and must not dial anything.
            self._run_pre_connection_command(typed_id)
            return spec

        return DeferredResult(
            operation=_prepare,
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_id,
        )

    def _handle_test_pre_command(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        """Run a pre-connection command once so the editor can report on it.

        Takes the command from the request rather than the stored connection:
        the user presses Test while editing, before saving, and testing the
        saved value would answer a question they did not ask.
        """
        params = dict(request.params)
        allowed = {"command", "knock", "timeout", "hostname", "port", "username"}
        if set(params) - allowed:
            raise ValueError("connections.test_pre_command received unknown fields")
        command = params.get("command")
        if type(command) is not str:
            raise ValueError("command must be a string")
        knock = params.get("knock", "")
        if type(knock) is not str:
            raise ValueError("knock must be a string")
        timeout = params.get("timeout", 0)
        if type(timeout) is not int or isinstance(timeout, bool) or timeout < 0:
            raise ValueError("timeout must be a non-negative integer")
        for name in ("hostname", "username"):
            if type(params.get(name, "")) is not str:
                raise ValueError(f"{name} must be a string")
        port = params.get("port", "")
        if type(port) not in (str, int) or isinstance(port, bool):
            raise ValueError("port must be a string or an integer")
        from sshpilot.api.models.pre_command import expand_pre_command_tokens

        # Expanded the same way a launch expands it, so Test runs the command
        # that would actually run rather than a near-miss with %h still in it.
        command = expand_pre_command_tokens(
            command,
            hostname=params.get("hostname", ""),
            port=port,
            username=params.get("username", ""),
        )
        runner = self._pre_command_runner
        if runner is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Pre-connection commands are unavailable",
            )
        # The knock needs no token expansion: its only variable is the host,
        # which it is handed directly.
        hostname = params.get("hostname", "")
        return DeferredResult(
            operation=lambda: pre_command_test_result_to_wire(
                runner.test(
                    command, timeout, knock_sequence=knock, hostname=hostname
                )
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_run_pre_connect(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        """Run a connection's pre-connection steps for a frontend-owned launch.

        For connections the daemon does not launch itself -- an embedded RDP
        tab connects from the frontend through gtk4-frdp -- so the wake, knock
        or command still runs first, exactly as for a daemon launch. Notices
        go out under *scope_id*, which the frontend surface registered for
        its status line. Answers whether the launch may proceed.

        Its own command lane per connection: waking a host can take a minute,
        and the configuration lane must not wait on it.
        """
        params = dict(request.params)
        if set(params) != {"connection_id", "scope_id"}:
            raise ValueError(
                "connections.run_pre_connect requires connection_id and scope_id"
            )
        connection_id = params["connection_id"]
        scope_id = params["scope_id"]
        for name, value in (("connection_id", connection_id), ("scope_id", scope_id)):
            if type(value) is not str or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        typed_id = ConnectionId(connection_id)
        runner = self._pre_command_runner
        from sshpilot.api.models.pre_command import PreCommandLaunchKind

        def _run():
            if runner is None:
                return {"proceed": True}
            # A tab, like a terminal: the notice belongs on it.
            proceed = runner.run(
                typed_id, scope_id=scope_id, kind=PreCommandLaunchKind.TERMINAL
            )
            return {"proceed": bool(proceed)}

        return DeferredResult(
            operation=_run,
            command_key=f"pre-connect:{typed_id}",
            on_rejected=lambda: None,
            connection_id=typed_id,
        )

    def _run_pre_connection_command(self, connection_id: ConnectionId) -> None:
        """Run the pre-connection command for an external-terminal launch."""

        runner = self._pre_command_runner
        if runner is None:
            return
        from sshpilot.api.models.pre_command import PreCommandLaunchKind

        # The external terminal runs the same ``ssh`` the in-app terminal
        # would, so it reports as a terminal launch. Its scope is the
        # connection: there is no session id, because the daemon never owns
        # the child.
        runner.run(
            connection_id,
            scope_id=str(connection_id),
            kind=PreCommandLaunchKind.TERMINAL,
        )

    def _handle_get_launch_command(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if set(request.params) != {"connection_id"}:
            raise ValueError("connections.get_launch_command requires connection_id")
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        typed_id = ConnectionId(connection_id)
        return DeferredResult(
            operation=lambda: external_terminal_launch_spec_to_wire(
                self._connections.get_launch_command(typed_id)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_id,
        )

    def _handle_store_connection_password(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if "connection_id" not in request.params:
            raise ValueError("connections.store_password requires connection_id")
        if "password" in request.params:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "Persistent passwords must use protected secret transport",
            )
        if self._command_input_waiter is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Protected password transport is unavailable",
            )
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")

        def _store() -> bool:
            secret = self._command_input_waiter(request.request_id)
            try:
                try:
                    password = bytes(secret).decode("utf-8")
                except (UnicodeDecodeError, TypeError, ValueError) as error:
                    raise SshPilotError(
                        ErrorCode.INVALID_REQUEST,
                        "The protected password is invalid",
                    ) from error
                params = dict(request.params)
                params["password"] = password
                typed_request = store_connection_password_request_from_wire(params)
                return self._connections.store_daemon_password(
                    typed_request.connection_id,
                    typed_request.password,
                    previous_hostname=typed_request.previous_hostname,
                    previous_host=typed_request.previous_host,
                    previous_username=typed_request.previous_username,
                    previous_port=typed_request.previous_port,
                )
            finally:
                if isinstance(secret, bytearray):
                    secret[:] = b"\0" * len(secret)
                    secret.clear()

        return DeferredResult(
            operation=_store,
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=ConnectionId(connection_id),
        )

    def _handle_set_session_connection_password(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import (
            set_session_connection_password_request_from_wire,
        )

        typed_request = set_session_connection_password_request_from_wire(request.params)
        if self._command_input_waiter is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Protected session credential transport is unavailable",
            )
        return DeferredResult(
            operation=lambda: self._connections.set_session_connection_password_rpc(
                typed_request,
                self._command_input_waiter(request.request_id),
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _handle_clear_session_connection_password(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import (
            set_session_connection_password_request_from_wire,
        )

        typed_request = set_session_connection_password_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.clear_session_connection_password(
                typed_request.connection_id
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _connection_id_param(self, request: RequestEnvelope, method: str) -> ConnectionId:
        if set(request.params) != {"connection_id"}:
            raise ValueError(f"{method} requires connection_id")
        connection_id = request.params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        return ConnectionId(connection_id)

    def _handle_has_connection_password(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        connection_id = self._connection_id_param(request, "connections.has_password")
        return DeferredResult(
            operation=lambda: self._connections.has_connection_password(connection_id),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=connection_id,
        )

    def _handle_reveal_connection_password(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        if (
            state.client_info is None
            or "binary-secret-v1" not in state.client_info.supported_frame_types
        ):
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY, "Binary secret transport was not negotiated"
            )
        connection_id = self._connection_id_param(request, "connections.reveal_password")
        return DeferredResult(
            operation=lambda: SecretResponseResult(
                self._connections.reveal_connection_password(connection_id)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=connection_id,
        )

    def _handle_store_plugin_secret(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        for name in ("plugin_id", "key"):
            if name not in request.params:
                raise ValueError(f"connections.store_plugin_secret requires {name}")
        if "value" in request.params:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "Plugin secrets must use protected secret transport",
            )
        if self._command_input_waiter is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Protected secret transport is unavailable",
            )

        def _store():
            secret = self._command_input_waiter(request.request_id)
            try:
                try:
                    value = bytes(secret).decode("utf-8")
                except (UnicodeDecodeError, TypeError, ValueError) as error:
                    raise SshPilotError(
                        ErrorCode.INVALID_REQUEST,
                        "The protected plugin secret is invalid",
                    ) from error
                params = dict(request.params)
                params["value"] = value
                typed_request = store_plugin_secret_request_from_wire(params)
                return self._connections.store_plugin_secret_rpc(typed_request)
            finally:
                if isinstance(secret, bytearray):
                    secret[:] = b"\0" * len(secret)
                    secret.clear()

        return DeferredResult(
            operation=_store,
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_get_plugin_secret(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        if (
            state.client_info is None
            or "binary-secret-v1" not in state.client_info.supported_frame_types
        ):
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Binary secret transport was not negotiated",
            )
        typed_request = get_plugin_secret_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: SecretResponseResult(
                self._connections.get_plugin_secret_rpc(typed_request)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_delete_plugin_secret(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = delete_plugin_secret_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.delete_plugin_secret_rpc(typed_request),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_delete_connection_password(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        if "connection_id" not in request.params:
            raise ValueError("connections.delete_password requires connection_id")
        typed_request = delete_connection_password_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.delete_daemon_password(
                typed_request.connection_id,
                previous_hostname=typed_request.previous_hostname,
                previous_host=typed_request.previous_host,
                previous_username=typed_request.previous_username,
                previous_port=typed_request.previous_port,
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _handle_store_key_passphrase(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = store_key_passphrase_request_from_wire(request.params)
        client_id = self._required_client_id(state)
        return DeferredResult(
            operation=lambda: self._store_protected_key_passphrase(
                typed_request,
                owner_client_id=client_id,
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _store_protected_key_passphrase(
        self,
        request,
        *,
        owner_client_id: ClientId,
    ) -> bool:
        broker = self._interaction_broker
        if broker is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Protected key interaction is unavailable",
            )
        secret = broker.request_client_secret(
            owner_client_id=owner_client_id,
            session_id=request.interaction_scope_id,
            connection_id=ConnectionId(
                f"key-{request.interaction_scope_id[-24:]}"
            ),
            interaction_type=InteractionType.PRIVATE_KEY_PASSPHRASE,
            prompt=PassphrasePrompt(
                key_display_name=(
                    os.path.basename(request.key_path) or "SSH private key"
                ),
                key_fingerprint=None,
                attempt=1,
                can_remember=False,
                stored_secret_available=False,
            ),
        )
        if not secret:
            return False
        try:
            try:
                return self._connections.store_daemon_passphrase(
                    request.key_path,
                    secret.decode("utf-8"),
                )
            except UnicodeError:
                return False
        finally:
            secret[:] = b"\0" * len(secret)
            secret.clear()

    def _handle_delete_key_passphrase(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = delete_key_passphrase_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.delete_daemon_passphrase(
                typed_request.key_path,
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_has_key_passphrase(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = lookup_key_passphrase_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.has_key_passphrase(typed_request.key_path),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_reveal_key_passphrase(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        if (
            state.client_info is None
            or "binary-secret-v1" not in state.client_info.supported_frame_types
        ):
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY, "Binary secret transport was not negotiated"
            )
        typed_request = lookup_key_passphrase_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: SecretResponseResult(
                self._connections.reveal_key_passphrase(typed_request.key_path)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_update_connection_metadata(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = update_connection_metadata_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.update_connection_metadata(
                typed_request.connection_id,
                dict(typed_request.meta),
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _handle_rename_tag(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = rename_tag_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.rename_tag_rpc(
                typed_request.old_tag, typed_request.new_tag
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_add_tag_to_connections(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = add_tag_to_connections_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.add_tag_to_connections_rpc(typed_request),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_assign_to_group(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = assign_connection_to_group_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.assign_connection_to_group(
                typed_request.connection_id,
                typed_request.group_id,
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _handle_move_connections(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = move_connections_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.move_connections_rpc(typed_request),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_set_connection_layout(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = set_connection_layout_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.set_connection_layout_rpc(typed_request),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_create_group(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = create_group_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.create_group_rpc(
                typed_request.name,
                parent_id=typed_request.parent_id,
                color=typed_request.color,
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_delete_group(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = delete_group_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.delete_group_rpc(typed_request.group_id),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_rename_group(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = rename_group_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.rename_group_rpc(
                typed_request.group_id, typed_request.new_name
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_set_group_color(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        typed_request = set_group_color_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.set_group_color_rpc(
                typed_request.group_id, typed_request.color
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_place_group(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        typed_request = place_group_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.place_group_rpc(
                typed_request.group_id,
                typed_request.parent_id,
                typed_request.index,
                expected_generation=typed_request.expected_generation,
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
        )

    def _handle_copy_connection_to_group(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        typed_request = copy_connection_to_group_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.copy_connection_to_group_rpc(
                typed_request.connection_id, typed_request.group_id
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _handle_remove_connection_from_group(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        typed_request = remove_connection_from_group_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.remove_connection_from_group_rpc(
                typed_request.connection_id, typed_request.group_id
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _handle_reorder_connection(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        typed_request = reorder_connection_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: self._connections.reorder_connection_rpc(
                typed_request.connection_id,
                typed_request.target_connection_id,
                typed_request.group_id,
                typed_request.position,
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _handle_split_connection(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = split_connection_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: connection_mutation_result_to_wire(
                self._connections.split_connection(typed_request)
            ),
            command_key=CONFIGURATION_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=typed_request.connection_id,
        )

    def _handle_list_sessions(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> list:
        self._require_empty_params(request)
        return [session_summary_to_wire(item) for item in self._session_runtime.list_sessions()]

    def _handle_shared_login(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        connection_id = self._connection_id_param(request, "sessions.shared_login")

        def operation() -> dict:
            from sshpilot.api.models.operations import SharedLogin

            if self._terminal_forwards is None:
                return shared_login_to_wire(SharedLogin(open=False))
            return shared_login_to_wire(self._terminal_forwards.shared_login(connection_id))

        return DeferredResult(
            operation=operation,
            command_key=EFFECTIVE_CONFIG_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=connection_id,
        )

    def _handle_check_terminal_forwards(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        """Runs ``ssh -G`` and ``ssh -O check``, so never on the selector."""

        params = check_terminal_forwards_request_from_wire(request.params)

        def operation() -> list:
            if self._terminal_forwards is None:
                return []
            return [
                terminal_forward_to_wire(item)
                for item in self._terminal_forwards.check(
                    params.connection_id, params.session_ids)
            ]

        return DeferredResult(
            operation=operation,
            command_key=EFFECTIVE_CONFIG_COMMAND_KEY,
            on_rejected=lambda: None,
            connection_id=params.connection_id,
        )

    def _handle_list_interactions(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> list:
        self._require_empty_params(request)
        broker = self._required_interaction_broker()
        return [
            interaction_summary_to_wire(item)
            for item in broker.list(self._required_client_id(state))
        ]

    def _handle_get_interaction(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> dict:
        interaction_id = self._interaction_id_param(request)
        return interaction_summary_to_wire(
            self._required_interaction_broker().get(
                interaction_id,
                self._required_client_id(state),
            )
        )

    def _handle_claim_interaction(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> dict:
        interaction_id = self._interaction_id_param(request)
        if (
            state.client_info is None
            or "binary-secret-v1" not in state.client_info.supported_frame_types
        ):
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Binary secret transport was not negotiated",
            )
        return interaction_claim_to_wire(
            self._required_interaction_broker().claim(
                interaction_id,
                self._required_client_id(state),
            )
        )

    def _handle_release_interaction(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        self._required_interaction_broker().release(
            self._interaction_id_param(request),
            self._required_client_id(state),
        )
        return None

    def _handle_respond_to_interaction(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        self._required_interaction_broker().respond(
            interaction_decision_from_wire(request.params),
            self._required_client_id(state),
        )
        return None

    def _handle_cancel_interaction(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        self._required_interaction_broker().cancel(
            self._interaction_id_param(request),
            client_id=self._required_client_id(state),
        )
        return None

    def _handle_get_session(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        if set(request.params) != {"session_id"}:
            raise ValueError("sessions.get requires only session_id")
        session_id = request.params["session_id"]
        if type(session_id) is not str or not session_id.strip():
            raise ValueError("session_id must be a non-empty string")
        return session_summary_to_wire(self._session_runtime.get_session(SessionId(session_id)))

    def _handle_open_session(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        session_request = open_session_request_from_wire(request.params)
        prepared = self._session_runtime.prepare_open_session(
            session_request,
            client_id=client_id,
        )
        prepared_wire = session_summary_to_wire(prepared)

        return DeferredResult(
            operation=lambda: self._session_runtime.start_session(prepared.id),
            command_key=prepared.id,
            session_id=prepared.id,
            on_rejected=lambda: self._session_runtime.reject_pending_start(prepared.id),
            respond_on_accept=True,
            accepted_result=prepared_wire,
            on_background_error=lambda error: self._session_runtime.fail_pending_start(
                prepared.id, error
            ),
            on_cancel=lambda: self._session_runtime.reject_pending_start(prepared.id),
        )

    def _handle_attach_session(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> ImmediateResult:
        client_id = self._required_client_id(state)
        session_request = attach_session_request_from_wire(request.params)
        if session_request.want_terminal_output and (
            state.client_info is None
            or "binary-terminal-v1" not in state.client_info.supported_frame_types
        ):
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Binary terminal transport was not negotiated",
                session_id=session_request.session_id,
            )
        result, replay = self._session_runtime.attach_replay(
            session_request,
            client_id=client_id,
        )
        return ImmediateResult(
            attach_session_result_to_wire(result),
            terminal_replay=replay if session_request.want_terminal_output else None,
            terminal_session_id=(
                session_request.session_id if session_request.want_terminal_output else None
            ),
        )

    def _handle_detach_session(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        client_id = self._required_client_id(state)
        session_request = detach_session_request_from_wire(request.params)
        self._session_runtime.detach_session(
            session_request,
            client_id=client_id,
        )
        return None

    def _handle_close_session(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> Optional[DeferredResult]:
        session_request = close_session_request_from_wire(request.params)
        if not self._session_runtime.prepare_close_session(session_request):
            return None

        def _close() -> None:
            self._session_runtime.finish_close_session(session_request.session_id)
            return None

        return DeferredResult(
            operation=_close,
            command_key=session_request.session_id,
            session_id=session_request.session_id,
            on_rejected=lambda: self._session_runtime.reject_pending_close(
                session_request.session_id
            ),
        )

    def _handle_resize_terminal(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        self._session_runtime.resize_terminal(
            resize_terminal_request_from_wire(request.params),
            client_id=self._required_client_id(state),
        )
        return None

    def _handle_terminal_input_status(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> dict:
        return terminal_input_status_to_wire(
            self._session_runtime.terminal_input_status(
                terminal_input_status_request_from_wire(request.params),
                client_id=self._required_client_id(state),
            )
        )

    def _handle_broadcast_terminal_input(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        self._session_runtime.broadcast_terminal_input(
            broadcast_terminal_input_request_from_wire(request.params),
            client_id=self._required_client_id(state),
        )
        return None

    def _handle_claim_terminal_input(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        claim_request = claim_terminal_input_request_from_wire(request.params)
        self._session_runtime.claim_input(
            session_id=claim_request.session_id,
            attachment_id=claim_request.attachment_id,
            client_id=self._required_client_id(state),
        )
        return None

    def _handle_release_terminal_input(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        release_request = release_terminal_input_request_from_wire(request.params)
        self._session_runtime.release_input(
            session_id=release_request.session_id,
            attachment_id=release_request.attachment_id,
            client_id=self._required_client_id(state),
        )
        return None

    def _handle_replay_terminal(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> ImmediateResult:
        if (
            state.client_info is None
            or "binary-terminal-v1" not in state.client_info.supported_frame_types
        ):
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Binary terminal transport was not negotiated",
            )
        result, replay = self._session_runtime.replay_terminal(
            replay_request_from_wire(request.params),
            client_id=self._required_client_id(state),
        )
        return ImmediateResult(
            replay_result_to_wire(result),
            terminal_replay=replay,
            terminal_session_id=result.session_id,
        )

    # -- SFTP services --------------------------------------------------
    def _handle_list_sftp_services(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> list:
        self._require_empty_params(request)
        return [
            sftp_service_summary_to_wire(item)
            for item in self._required_sftp_runtime().list_services()
        ]

    def _handle_get_sftp_service(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        if set(request.params) != {"service_id"}:
            raise ValueError("sftp.get_service requires only service_id")
        service_id = request.params["service_id"]
        if type(service_id) is not str or not service_id.strip():
            raise ValueError("service_id must be a non-empty string")
        return sftp_service_summary_to_wire(
            self._required_sftp_runtime().get_service(SftpServiceId(service_id))
        )

    def _handle_open_sftp_service(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        sftp_request = open_sftp_request_from_wire(request.params)
        prepared = runtime.prepare_open_service(sftp_request, client_id=client_id)
        prepared_wire = sftp_service_summary_to_wire(prepared)
        return DeferredResult(
            operation=lambda: runtime.start_service(prepared.id),
            command_key=prepared.id,
            session_id=SessionId(str(prepared.id)),
            connection_id=prepared.connection_id,
            on_rejected=lambda: runtime.reject_pending_start(prepared.id),
            respond_on_accept=True,
            accepted_result=prepared_wire,
            on_background_error=lambda error: runtime.fail_pending_start(prepared.id, error),
            on_cancel=lambda: runtime.reject_pending_start(prepared.id),
        )

    def _handle_attach_sftp_service(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> dict:
        client_id = self._required_client_id(state)
        sftp_request = attach_sftp_request_from_wire(request.params)
        return sftp_service_summary_to_wire(
            self._required_sftp_runtime().attach_service(sftp_request, client_id=client_id)
        )

    def _handle_detach_sftp_service(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> None:
        client_id = self._required_client_id(state)
        if set(request.params) != {"service_id"}:
            raise ValueError("sftp.detach requires only service_id")
        service_id = request.params["service_id"]
        if type(service_id) is not str or not service_id.strip():
            raise ValueError("service_id must be a non-empty string")
        self._required_sftp_runtime().detach_service(
            SftpServiceId(service_id),
            client_id=client_id,
        )
        return None

    def _handle_close_sftp_service(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> Optional[DeferredResult]:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        close_request = close_sftp_request_from_wire(request.params)
        if not runtime.prepare_close_service(close_request, client_id=client_id):
            return None

        def _close() -> None:
            runtime.finish_close_service(close_request.service_id)
            return None

        return DeferredResult(
            operation=_close,
            command_key=close_request.service_id,
            session_id=SessionId(str(close_request.service_id)),
            on_rejected=lambda: runtime.reject_pending_close(close_request.service_id),
        )

    def _handle_sftp_list_directory(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        list_request = list_directory_request_from_wire(request.params)
        command_key = list_request.service_id or list_request.connection_id
        return DeferredResult(
            operation=lambda: list_directory_result_to_wire(
                runtime.list_directory(list_request, client_id=client_id)
            ),
            command_key=command_key,
            connection_id=list_request.connection_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_stat(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        path_request = sftp_path_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: remote_file_entry_to_wire(
                runtime.stat_path(path_request, client_id=client_id)
            ),
            command_key=path_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_directory_size(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        size_request = sftp_directory_size_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: operation_summary_to_wire(
                runtime.start_directory_size(size_request, client_id=client_id)
            ),
            command_key=size_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_lstat(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        path_request = sftp_path_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: remote_file_entry_to_wire(
                runtime.lstat_path(path_request, client_id=client_id)
            ),
            command_key=path_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_realpath(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        path_request = sftp_path_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: {"path": runtime.realpath(path_request, client_id=client_id)},
            command_key=path_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_filesystem_usage(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        path_request = sftp_path_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: sftp_filesystem_usage_to_wire(
                runtime.filesystem_usage(path_request, client_id=client_id)
            ),
            command_key=path_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_resolve_ids(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        ids_request = sftp_resolve_ids_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: sftp_id_names_to_wire(
                runtime.resolve_ids(ids_request, client_id=client_id)
            ),
            command_key=ids_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_readlink(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        path_request = sftp_path_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: {"path": runtime.readlink(path_request, client_id=client_id)},
            command_key=path_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_read_file(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        file_request = sftp_read_file_request_from_wire(request.params)
        if file_request.access is SftpFileAccess.SUDO:
            self._require_capability(state, Capability.SFTP_PRIVILEGED_FILE)
        command_key = file_request.service_id or "local-authorized-keys"
        return DeferredResult(
            operation=lambda: sftp_read_file_result_to_wire(
                runtime.read_file(file_request, client_id=client_id)
            ),
            command_key=command_key,
            on_rejected=lambda: None,
        )

    def _handle_sftp_replace_file(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        file_request = sftp_replace_file_request_from_wire(request.params)
        if file_request.access is SftpFileAccess.SUDO:
            self._require_capability(state, Capability.SFTP_PRIVILEGED_FILE)
        command_key = file_request.service_id or "local-authorized-keys"
        return DeferredResult(
            operation=lambda: sftp_replace_file_result_to_wire(
                runtime.replace_file(file_request, client_id=client_id)
            ),
            command_key=command_key,
            on_rejected=lambda: None,
        )

    def _handle_sftp_create_file(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        create_request = sftp_create_file_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: sftp_create_file_result_to_wire(
                runtime.create_file(create_request, client_id=client_id)
            ),
            command_key=create_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_mkdir(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        path_request = sftp_path_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: runtime.mkdir(path_request, client_id=client_id),
            command_key=path_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_copy(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        copy_request = sftp_copy_request_from_wire(request.params)
        if copy_request.runs_as_operation:
            return DeferredResult(
                operation=lambda: operation_summary_to_wire(
                    runtime.start_copy(copy_request, client_id=client_id)
                ),
                command_key=copy_request.service_id,
                on_rejected=lambda: None,
            )
        return DeferredResult(
            operation=lambda: runtime.copy(copy_request, client_id=client_id),
            command_key=copy_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_rmdir(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        path_request = sftp_path_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: runtime.rmdir(path_request, client_id=client_id),
            command_key=path_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_remove(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        path_request = sftp_path_request_from_wire(request.params)
        if path_request.recursive:
            return DeferredResult(
                operation=lambda: operation_summary_to_wire(
                    runtime.start_remove(path_request, client_id=client_id)
                ),
                command_key=path_request.service_id,
                on_rejected=lambda: None,
            )
        if path_request.paths:
            # Sync multi-path remove: no operation id, so no cancel/progress
            # on the wire. Presentation callers chunk at
            # SFTP_REMOVE_CHUNK_SIZE and cancel between RPCs.
            def _multi_remove():
                result = runtime.remove(path_request, client_id=client_id)
                if type(result) is not SftpRemoveResult:
                    raise SshPilotError(
                        ErrorCode.INTERNAL_ERROR,
                        "Multi-path SFTP remove must return a result",
                    )
                return sftp_remove_result_to_wire(result)

            return DeferredResult(
                operation=_multi_remove,
                command_key=path_request.service_id,
                on_rejected=lambda: None,
            )
        return DeferredResult(
            operation=lambda: runtime.remove(path_request, client_id=client_id),
            command_key=path_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_rename(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        rename_request = sftp_rename_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: runtime.rename(rename_request, client_id=client_id),
            command_key=rename_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_chmod(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        chmod_request = sftp_chmod_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: runtime.chmod(chmod_request, client_id=client_id),
            command_key=chmod_request.service_id,
            on_rejected=lambda: None,
        )

    def _handle_sftp_symlink(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_sftp_runtime()
        symlink_request = sftp_symlink_request_from_wire(request.params)
        return DeferredResult(
            operation=lambda: runtime.symlink(symlink_request, client_id=client_id),
            command_key=symlink_request.service_id,
            on_rejected=lambda: None,
        )

    # -- transfers --------------------------------------------------------
    def _handle_list_transfers(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> list:
        self._require_empty_params(request)
        return [
            transfer_summary_to_wire(item)
            for item in self._required_transfer_runtime().list_transfers()
        ]

    def _handle_get_transfer(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        if set(request.params) != {"transfer_id"}:
            raise ValueError("transfers.get requires only transfer_id")
        transfer_id = request.params["transfer_id"]
        if type(transfer_id) is not str or not transfer_id.strip():
            raise ValueError("transfer_id must be a non-empty string")
        return transfer_summary_to_wire(
            self._required_transfer_runtime().get_transfer(TransferId(transfer_id))
        )

    def _handle_start_transfer(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_transfer_runtime()
        transfer_request = start_transfer_request_from_wire(request.params)
        prepared = runtime.prepare_start_transfer(transfer_request, client_id=client_id)
        prepared_wire = transfer_summary_to_wire(prepared)
        return DeferredResult(
            operation=lambda: runtime.run_transfer(prepared.id),
            command_key=prepared.id,
            connection_id=prepared.connection_id,
            on_rejected=lambda: runtime.reject_pending_start(prepared.id),
            respond_on_accept=True,
            accepted_result=prepared_wire,
            on_background_error=lambda error: runtime.fail_pending_start(prepared.id, error),
            on_cancel=lambda: runtime.reject_pending_start(prepared.id),
        )

    def _handle_start_transfer_batch(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_transfer_runtime()
        transfer_request = start_transfer_batch_request_from_wire(request.params)
        prepared = runtime.prepare_start_transfer_batch(
            transfer_request,
            client_id=client_id,
        )
        prepared_wire = transfer_summary_to_wire(prepared)
        return DeferredResult(
            operation=lambda: runtime.run_transfer(prepared.id),
            command_key=prepared.id,
            connection_id=prepared.connection_id,
            on_rejected=lambda: runtime.reject_pending_start(prepared.id),
            respond_on_accept=True,
            accepted_result=prepared_wire,
            on_background_error=lambda error: runtime.fail_pending_start(prepared.id, error),
            on_cancel=lambda: runtime.reject_pending_start(prepared.id),
        )

    def _handle_start_scp_transfer(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_transfer_runtime()
        transfer_request = scp_transfer_request_from_wire(request.params)
        prepared = runtime.prepare_start_scp_transfer(
            transfer_request,
            client_id=client_id,
        )
        prepared_wire = transfer_summary_to_wire(prepared)
        return DeferredResult(
            operation=lambda: runtime.run_transfer(prepared.id),
            command_key=prepared.id,
            connection_id=prepared.connection_id,
            on_rejected=lambda: runtime.reject_pending_start(prepared.id),
            respond_on_accept=True,
            accepted_result=prepared_wire,
            on_background_error=lambda error: runtime.fail_pending_start(prepared.id, error),
            on_cancel=lambda: runtime.reject_pending_start(prepared.id),
        )

    def _handle_cancel_transfer(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_transfer_runtime()
        cancel_request = cancel_transfer_request_from_wire(request.params)

        def _cancel() -> None:
            runtime.prepare_cancel_transfer(cancel_request, client_id=client_id)

        return DeferredResult(
            operation=_cancel,
            command_key=cancel_request.transfer_id,
            on_rejected=lambda: None,
        )

    # -- forwards -----------------------------------------------------
    def _handle_list_forwards(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> list:
        self._require_empty_params(request)
        return [
            forward_summary_to_wire(item)
            for item in self._required_forward_runtime().list_forwards()
        ]

    def _handle_get_forward(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        if set(request.params) != {"forward_id"}:
            raise ValueError("forwards.get requires only forward_id")
        forward_id = request.params["forward_id"]
        if type(forward_id) is not str or not forward_id.strip():
            raise ValueError("forward_id must be a non-empty string")
        return forward_summary_to_wire(
            self._required_forward_runtime().get_forward(ForwardId(forward_id))
        )

    def _handle_open_forward(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        client_id = self._required_client_id(state)
        runtime = self._required_forward_runtime()
        forward_request = open_forward_request_from_wire(request.params)
        prepared = runtime.prepare_open_forward(forward_request, client_id=client_id)
        prepared_wire = forward_summary_to_wire(prepared)
        return DeferredResult(
            operation=lambda: runtime.start_forward(prepared.id),
            command_key=prepared.id,
            session_id=SessionId(str(prepared.id)),
            connection_id=prepared.connection_id,
            on_rejected=lambda: runtime.reject_pending_start(prepared.id),
            respond_on_accept=True,
            accepted_result=prepared_wire,
            on_background_error=lambda error: runtime.fail_pending_start(prepared.id, error),
            on_cancel=lambda: runtime.reject_pending_start(prepared.id),
        )

    def _handle_close_forward(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> Optional[DeferredResult]:
        client_id = self._required_client_id(state)
        runtime = self._required_forward_runtime()
        close_request = close_forward_request_from_wire(request.params)
        if not runtime.prepare_close_forward(close_request, client_id=client_id):
            return None

        def _close() -> None:
            runtime.finish_close_forward(close_request.forward_id)
            return None

        return DeferredResult(
            operation=_close,
            command_key=close_request.forward_id,
            session_id=SessionId(str(close_request.forward_id)),
            on_rejected=lambda: runtime.reject_pending_close(close_request.forward_id),
        )

    def _handle_claim_forward(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> Any:
        client_id = self._required_client_id(state)
        runtime = self._required_forward_runtime()
        claim_request = claim_forward_request_from_wire(request.params)
        summary = runtime.claim_forward(claim_request.forward_id, client_id=client_id)
        return forward_summary_to_wire(summary)

    # -- known hosts ---------------------------------------------------
    def _handle_list_known_hosts(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        self._require_empty_params(request)
        service = self._required_known_hosts_service()
        return DeferredResult(
            operation=lambda: known_hosts_snapshot_to_wire(service.list_known_hosts()),
            command_key="known_hosts",
            on_rejected=lambda: None,
        )

    def _handle_remove_known_host_entries(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = remove_known_host_entries_request_from_wire(request.params)
        service = self._required_known_hosts_service()
        return DeferredResult(
            operation=lambda: known_hosts_mutation_result_to_wire(
                service.remove_known_host_entries(typed_request)
            ),
            command_key="known_hosts",
            on_rejected=lambda: None,
        )

    # -- keys ----------------------------------------------------------
    def _handle_generate_key(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = generate_key_request_from_wire(request.params)
        service = self._required_key_service()
        client_id = self._required_client_id(state)
        return DeferredResult(
            operation=lambda: generate_key_result_to_wire(
                service.generate_key(
                    typed_request,
                    owner_client_id=client_id,
                )
            ),
            command_key=("keys", typed_request.scope.value),
            on_rejected=lambda: None,
        )

    def _handle_verify_key_passphrase(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = verify_key_passphrase_request_from_wire(request.params)
        service = self._required_key_service()
        client_id = self._required_client_id(state)
        return DeferredResult(
            operation=lambda: verify_key_passphrase_result_to_wire(
                service.verify_key_passphrase(
                    typed_request,
                    owner_client_id=client_id,
                )
            ),
            command_key=("keys", "verify", typed_request.interaction_scope_id),
            on_rejected=lambda: None,
        )

    def _handle_delete_key(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = delete_key_request_from_wire(request.params)
        service = self._required_key_service()
        return DeferredResult(
            operation=lambda: delete_key_result_to_wire(
                service.delete_key(typed_request)
            ),
            command_key=("keys", typed_request.scope.value),
            on_rejected=lambda: None,
        )

    def _handle_get_public_key(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = read_public_key_request_from_wire(request.params)
        service = self._required_key_service()
        return DeferredResult(
            operation=lambda: public_key_result_to_wire(service.read_public_key(typed_request)),
            command_key=("keys", typed_request.scope.value),
            on_rejected=lambda: None,
        )

    def _handle_list_keys(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = list_keys_request_from_wire(request.params)
        service = self._required_key_service()
        return DeferredResult(
            operation=lambda: key_list_to_wire(service.list_keys(typed_request)),
            command_key=("keys", typed_request.scope.value),
            on_rejected=lambda: None,
        )

    # -- identity providers ------------------------------------------------

    def _required_identity_service(self):
        if not hasattr(self, "_identity_service") or self._identity_service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Identity management is unavailable",
            )
        return self._identity_service

    def _required_operation_runtime(self):
        if not hasattr(self, "_operation_runtime") or self._operation_runtime is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Operations are unavailable",
            )
        return self._operation_runtime

    def _handle_get_identity_providers(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        self._require_empty_params(request)
        service = self._required_identity_service()
        return identity_provider_registry_to_wire(service.get_providers())

    def _handle_get_identity_state(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        self._require_empty_params(request)
        service = self._required_identity_service()
        return identity_state_to_wire(service.get_state())

    def _handle_update_identity_selection(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        typed_request = update_identity_selection_request_from_wire(request.params)
        service = self._required_identity_service()
        return identity_state_to_wire(service.update_selection(typed_request))

    def _handle_update_identity_configuration(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        typed_request = update_identity_configuration_request_from_wire(request.params)
        service = self._required_identity_service()
        return identity_state_to_wire(service.update_configuration(typed_request))

    # -- agent keys --------------------------------------------------------

    def _handle_list_agent_keys(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        self._require_empty_params(request)
        service = self._required_identity_service()
        return DeferredResult(
            operation=lambda: agent_key_list_to_wire(service.list_agent_keys()),
            command_key="identity.agent",
            on_rejected=lambda: None,
        )

    def _handle_list_provider_agent_keys(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = list_provider_agent_keys_request_from_wire(request.params)
        service = self._required_identity_service()
        return DeferredResult(
            operation=lambda: agent_key_list_to_wire(
                service.list_provider_agent_keys(typed_request.provider_id)
            ),
            command_key="identity.agent",
            on_rejected=lambda: None,
        )

    def _handle_add_agent_key(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = agent_key_mutation_request_from_wire(request.params)
        service = self._required_identity_service()
        return DeferredResult(
            operation=lambda: agent_key_list_to_wire(service.add_agent_key(typed_request)),
            command_key="identity.agent",
            on_rejected=lambda: None,
        )

    def _handle_remove_agent_key(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = agent_key_mutation_request_from_wire(request.params)
        service = self._required_identity_service()
        return DeferredResult(
            operation=lambda: agent_key_list_to_wire(service.remove_agent_key(typed_request)),
            command_key="identity.agent",
            on_rejected=lambda: None,
        )

    def _handle_pin_agent_key(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = pin_agent_key_request_from_wire(request.params)
        service = self._required_identity_service()
        return DeferredResult(
            operation=lambda: pinned_agent_key_to_wire(
                service.pin_agent_key(typed_request)
            ),
            command_key="identity.agent",
            on_rejected=lambda: None,
        )

    # -- key deployment / authorized keys ----------------------------------

    def _handle_deploy_key(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = deploy_key_request_from_wire(request.params)
        service = self._required_identity_service()
        client_id = self._required_client_id(state)
        return DeferredResult(
            operation=lambda: operation_summary_to_wire(
                service.deploy_key(typed_request, owner_client_id=client_id)
            ),
            command_key="identity.operations",
            on_rejected=lambda: None,
        )

    def _handle_list_authorized_keys(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = list_authorized_keys_request_from_wire(request.params)
        service = self._required_identity_service()
        return DeferredResult(
            operation=lambda: authorized_key_list_to_wire(
                service.list_authorized_keys(typed_request)
            ),
            command_key=("identity.authorized_keys", typed_request.connection_id),
            on_rejected=lambda: None,
        )

    def _handle_remove_authorized_key(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = remove_authorized_key_request_from_wire(request.params)
        service = self._required_identity_service()
        client_id = self._required_client_id(state)
        return DeferredResult(
            operation=lambda: operation_summary_to_wire(
                service.remove_authorized_key(typed_request, owner_client_id=client_id)
            ),
            command_key=("identity.authorized_keys", typed_request.connection_id),
            on_rejected=lambda: None,
        )

    def _handle_fetch_public_keys(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        typed_request = fetch_public_keys_request_from_wire(request.params)
        service = self._required_identity_service()
        return DeferredResult(
            operation=lambda: imported_public_key_list_to_wire(
                service.fetch_public_keys(typed_request)
            ),
            # Network fetches must not queue behind remote authorized_keys work.
            command_key="identity.public_key_fetch",
            on_rejected=lambda: None,
        )

    def _handle_get_operation(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> dict:
        operation_id = operation_id_request_from_wire(request.params)
        runtime = self._required_operation_runtime()
        client_id = self._required_client_id(state)
        summary = runtime.get_operation(operation_id)
        self._require_operation_owner(summary, client_id)
        return operation_summary_to_wire(summary)

    def _required_broadcast_service(self):
        if self._broadcast_service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY, "Broadcast command execution is unavailable"
            )
        return self._broadcast_service

    def _handle_start_broadcast(self, request, state):
        from sshpilot.api.transport.codec import (
            broadcast_command_request_from_wire,
            broadcast_command_summary_to_wire,
        )

        typed = broadcast_command_request_from_wire(request.params)
        owner = self._required_client_id(state)
        if request.params.get("input_requested", False):
            if self._command_input_waiter is None:
                raise SshPilotError(
                    ErrorCode.UNSUPPORTED_CAPABILITY,
                    "Protected command input is unavailable",
                )
            return DeferredResult(
                operation=lambda: broadcast_command_summary_to_wire(
                    self._required_broadcast_service().start(
                        typed,
                        owner_client_id=owner,
                        input_data=self._command_input_waiter(request.request_id),
                    )
                ),
                command_key="plugin-command-input",
                on_rejected=lambda: None,
            )
        summary = self._required_broadcast_service().start(
            typed, owner_client_id=owner
        )
        return broadcast_command_summary_to_wire(summary)

    def _handle_get_broadcast(self, request, state):
        from sshpilot.api.transport.codec import (
            broadcast_command_summary_to_wire,
            operation_id_request_from_wire,
        )

        summary = self._required_broadcast_service().get(
            operation_id_request_from_wire(request.params),
            client_id=self._required_client_id(state),
        )
        return broadcast_command_summary_to_wire(summary)

    def _required_host_info_service(self):
        if self._host_info_service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY, "Host information is unavailable"
            )
        return self._host_info_service

    def _handle_start_host_info(self, request, state):
        from sshpilot.api.transport.codec import (
            host_info_request_from_wire,
            host_info_summary_to_wire,
        )

        summary = self._required_host_info_service().start(
            host_info_request_from_wire(request.params),
            owner_client_id=self._required_client_id(state),
        )
        return host_info_summary_to_wire(summary)

    def _handle_get_host_info(self, request, state):
        from sshpilot.api.transport.codec import (
            host_info_summary_to_wire,
            operation_id_request_from_wire,
        )

        summary = self._required_host_info_service().get(
            operation_id_request_from_wire(request.params),
            client_id=self._required_client_id(state),
        )
        return host_info_summary_to_wire(summary)

    def _handle_cancel_host_info(self, request, state):
        from sshpilot.api.transport.codec import (
            host_info_summary_to_wire,
            operation_id_request_from_wire,
        )

        summary = self._required_host_info_service().cancel(
            operation_id_request_from_wire(request.params),
            client_id=self._required_client_id(state),
        )
        return host_info_summary_to_wire(summary)

    def _handle_cancel_broadcast(self, request, state):
        from sshpilot.api.transport.codec import (
            broadcast_command_summary_to_wire,
            operation_id_request_from_wire,
        )

        summary = self._required_broadcast_service().cancel(
            operation_id_request_from_wire(request.params),
            client_id=self._required_client_id(state),
        )
        return broadcast_command_summary_to_wire(summary)

    @staticmethod
    def _plugin_setting_params(params, *, include_value: bool):
        required = {"plugin_id", "key", "value"} if include_value else {
            "plugin_id", "key", "default"
        }
        if set(params) != required:
            raise ValueError("plugin setting parameters are invalid")
        return params["plugin_id"], params["key"], params.get("value", params.get("default"))

    def _required_plugin_settings(self):
        if self._plugin_settings is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Plugin settings are unavailable",
            )
        return self._plugin_settings

    def _handle_get_plugin_setting(self, request, _state):
        plugin_id, key, default = self._plugin_setting_params(
            request.params, include_value=False
        )
        return self._required_plugin_settings().get(plugin_id, key, default)

    def _handle_set_plugin_setting(self, request, _state):
        plugin_id, key, value = self._plugin_setting_params(
            request.params, include_value=True
        )
        self._required_plugin_settings().set(plugin_id, key, value)
        return None

    def _handle_cancel_operation(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> dict:
        operation_id = operation_id_request_from_wire(request.params)
        runtime = self._required_operation_runtime()
        client_id = self._required_client_id(state)
        self._require_operation_owner(runtime.get_operation(operation_id), client_id)
        return operation_summary_to_wire(runtime.cancel_operation(operation_id))

    @staticmethod
    def _require_operation_owner(
        summary: OperationSummary,
        client_id: ClientId,
    ) -> None:
        """Only the client that started an operation may inspect or cancel it.

        Now that operations can represent a destructive recursive delete or
        move, a different daemon client must never be able to see or cancel
        another client's operation -- including one recorded with no owner at
        all, which is never treated as the requester's own.
        """
        if summary.owner_client_id != client_id:
            raise SshPilotError(
                ErrorCode.SERVICE_OWNER_REQUIRED,
                "Only the originating client may inspect or cancel this operation",
            )

    def _capabilities_for(self, state: ClientProtocolState) -> Capabilities:
        metadata = state.client_info
        if metadata is None or state.client_id is None:
            raise SshPilotError(
                ErrorCode.HANDSHAKE_REQUIRED,
                "A protocol handshake is required before capability discovery",
            )
        core = self._connections.get_capabilities()
        return Capabilities(
            protocol_version=PROTOCOL_VERSION,
            api_implementation_version=API_IMPLEMENTATION_VERSION,
            client=ClientInfo(
                name=metadata.client_name,
                version=metadata.client_version,
                client_id=state.client_id,
            ),
            core=CoreInfo(
                name=core.core.name,
                version=core.core.version,
                implementation="daemon",
            ),
            supported=self._safe_capabilities(
                core.supported,
                terminal_frames=(
                    "binary-terminal-v1" in metadata.supported_frame_types
                    and self._session_runtime.terminal_supported
                ),
                secret_frames=(
                    self._interaction_broker is not None
                    and "binary-secret-v1" in metadata.supported_frame_types
                ),
                sftp=self._sftp_runtime is not None,
                privileged_file=bool(
                    self._sftp_runtime is not None and self._sftp_runtime.privileged_file_supported
                ),
                transfers=self._transfer_runtime is not None,
                scp=self._scp_capability_available(),
                forwards=self._forward_runtime is not None,
                known_hosts=self._known_hosts_service is not None,
                keys=self._key_service is not None,
                ssh_overrides=self._ssh_overrides_service is not None,
                login_profiles=getattr(self, "_login_profiles", None) is not None,
                secrets=self._secrets_service is not None,
                identity=self._identity_service is not None,
                operations=self._operation_runtime is not None,
                operation_mode=self._operation_mode is not None,
                broadcast=self._broadcast_service is not None,
                plugin_settings=self._plugin_settings is not None,
                external_launch=bool(
                    getattr(self._connections, "supports_external_terminal_launch", False)
                ),
            ),
            compatibility=CompatibilityResult(
                compatible=True,
                protocol_version=PROTOCOL_VERSION,
            ),
        )

    def _scp_capability_available(self) -> bool:
        runtime = self._transfer_runtime
        return bool(
            runtime is not None
            and getattr(
                getattr(runtime, "_scp_backend", None),
                "supported",
                False,
            )
        )

    @staticmethod
    def _safe_capabilities(
        supported: FrozenSet[Capability],
        *,
        terminal_frames: bool = False,
        secret_frames: bool = False,
        sftp: bool = False,
        privileged_file: bool = False,
        transfers: bool = False,
        scp: bool = False,
        forwards: bool = False,
        known_hosts: bool = False,
        keys: bool = False,
        ssh_overrides: bool = False,
        login_profiles: bool = False,
        secrets: bool = False,
        identity: bool = False,
        operations: bool = False,
        operation_mode: bool = False,
        broadcast: bool = False,
        plugin_settings: bool = False,
        external_launch: bool = False,
    ) -> FrozenSet[Capability]:
        # Protocol v1 exposes connection CRUD/events and daemon session lifecycle.
        connection_capabilities = frozenset(
            item
            for item in supported
            if item
            in {
                Capability.CONNECTIONS_READ,
                Capability.CONNECTIONS_EVENTS,
                Capability.CONNECTIONS_WRITE,
                Capability.CONNECTIONS_CONFIG_READ,
                Capability.CONNECTIONS_CONFIG_WRITE,
                Capability.CONNECTIONS_SECRETS_WRITE,
                Capability.CONNECTIONS_SECRETS_STATUS_READ,
                Capability.CONNECTIONS_METADATA_WRITE,
                Capability.CONNECTIONS_GROUPS,
                Capability.CONNECTIONS_SPLIT,
            }
        )
        daemon_capabilities = connection_capabilities | frozenset(
            {
                Capability.CONNECTIONS_SECRETS_STATUS_READ,
                Capability.SESSIONS_READ,
                Capability.SESSIONS_WRITE,
                Capability.SESSIONS_EVENTS,
                Capability.DAEMON_STATUS,
                Capability.DAEMON_CONTROL,
                Capability.DAEMON_EVENTS,
            }
        )
        if terminal_frames:
            daemon_capabilities |= frozenset(
                {
                    Capability.TERMINAL_OUTPUT,
                    Capability.TERMINAL_INPUT,
                    Capability.TERMINAL_RESIZE,
                    Capability.TERMINAL_REPLAY,
                    Capability.TERMINAL_FLOW_CONTROL,
                    Capability.SESSIONS_COMMAND,
                }
            )
        if secret_frames:
            daemon_capabilities |= frozenset(
                {
                    Capability.CONNECTIONS_SECRETS_REVEAL,
                    Capability.INTERACTIONS_READ,
                    Capability.INTERACTIONS_RESPOND,
                    Capability.INTERACTIONS_EVENTS,
                    Capability.INTERACTIONS_HOST_KEY,
                    Capability.INTERACTIONS_PASSWORD,
                    Capability.INTERACTIONS_PASSPHRASE,
                    Capability.INTERACTIONS_SESSION_SECRETS,
                }
            )
        if sftp:
            daemon_capabilities |= frozenset(
                {
                    Capability.SFTP_READ,
                    Capability.SFTP_WRITE,
                    Capability.SFTP_EVENTS,
                    Capability.SFTP_METADATA,
                    Capability.SFTP_MUTATE,
                }
            )
            if privileged_file:
                daemon_capabilities |= frozenset({Capability.SFTP_PRIVILEGED_FILE})
        if transfers:
            daemon_capabilities |= frozenset(
                {
                    Capability.TRANSFERS_READ,
                    Capability.TRANSFERS_WRITE,
                    Capability.TRANSFERS_EVENTS,
                    Capability.TRANSFERS_UPLOAD,
                    Capability.TRANSFERS_DOWNLOAD,
                    Capability.TRANSFERS_BATCH,
                }
            )
        if scp:
            daemon_capabilities |= frozenset({Capability.TRANSFERS_SCP})
        if forwards:
            daemon_capabilities |= frozenset(
                {
                    Capability.FORWARDS_READ,
                    Capability.FORWARDS_WRITE,
                    Capability.FORWARDS_EVENTS,
                    Capability.FORWARDS_LOCAL,
                    Capability.FORWARDS_REMOTE,
                    Capability.FORWARDS_DYNAMIC,
                }
            )
        if known_hosts:
            daemon_capabilities |= frozenset(
                {
                    Capability.KNOWN_HOSTS_READ,
                    Capability.KNOWN_HOSTS_WRITE,
                }
            )
        if keys:
            daemon_capabilities |= frozenset(
                {
                    Capability.KEYS_READ,
                    Capability.KEYS_WRITE,
                }
            )
        if ssh_overrides:
            daemon_capabilities |= frozenset(
                {
                    Capability.SSH_OVERRIDES_READ,
                    Capability.SSH_OVERRIDES_WRITE,
                }
            )
        if login_profiles:
            daemon_capabilities |= frozenset(
                {
                    Capability.LOGIN_PROFILES_READ,
                    Capability.LOGIN_PROFILES_WRITE,
                }
            )
        if secrets:
            daemon_capabilities |= frozenset(
                {
                    Capability.SECRETS_READ,
                    Capability.SECRETS_WRITE,
                    Capability.SECRETS_OPERATE,
                    Capability.SECRETS_TRANSFER,
                }
            )
        if identity:
            daemon_capabilities |= frozenset(
                {
                    Capability.IDENTITY_READ,
                    Capability.IDENTITY_WRITE,
                    Capability.IDENTITY_OPERATE,
                }
            )
        if operations:
            # Generic operation-lifecycle capabilities: an SFTP-only daemon
            # (no identity service at all) can still create and own
            # long-running operations (directory size, recursive copy/move,
            # recursive remove), so these are gated on OperationRuntime
            # presence, never on the identity service.
            daemon_capabilities |= frozenset(
                {
                    Capability.OPERATIONS_READ,
                    Capability.OPERATIONS_CONTROL,
                }
            )
        if operation_mode:
            daemon_capabilities |= frozenset({Capability.OPERATION_MODE})
        if broadcast:
            daemon_capabilities |= frozenset(
                {
                    Capability.BROADCAST_READ,
                    Capability.BROADCAST_WRITE,
                    Capability.BROADCAST_EVENTS,
                    # Host information is served by the same execution path.
                    Capability.HOST_INFO_READ,
                }
            )
        if plugin_settings:
            daemon_capabilities |= frozenset(
                {Capability.PLUGIN_SETTINGS_READ, Capability.PLUGIN_SETTINGS_WRITE}
            )
        if external_launch:
            daemon_capabilities |= frozenset(
                {Capability.EXTERNAL_TERMINAL_LAUNCH}
            )
        return daemon_capabilities

    def _required_known_hosts_service(self) -> KnownHostsService:
        if self._known_hosts_service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Known-hosts management is unavailable",
            )
        return self._known_hosts_service

    def _required_key_service(self) -> DaemonKeyService:
        if self._key_service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "SSH-key management is unavailable",
            )
        return self._key_service

    def _required_interaction_broker(self) -> InteractionBroker:
        if self._interaction_broker is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Typed interactions are unavailable",
            )
        return self._interaction_broker

    def _required_sftp_runtime(self) -> SftpServiceRuntime:
        if self._sftp_runtime is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "SFTP services are unavailable",
            )
        return self._sftp_runtime

    def _required_transfer_runtime(self) -> TransferRuntime:
        if self._transfer_runtime is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "File transfers are unavailable",
            )
        return self._transfer_runtime

    def _required_forward_runtime(self) -> ForwardRuntime:
        if self._forward_runtime is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Port forwards are unavailable",
            )
        return self._forward_runtime

    @staticmethod
    def _interaction_id_param(request: RequestEnvelope) -> InteractionId:
        if set(request.params) != {"interaction_id"}:
            raise ValueError("interaction request requires only interaction_id")
        value = request.params["interaction_id"]
        if type(value) is not str:
            raise ValueError("interaction ID must be a string")
        interaction_id = InteractionId(value)
        require_identifier(interaction_id, "interaction id")
        return interaction_id

    @staticmethod
    def _require_empty_params(request: RequestEnvelope) -> None:
        if request.params:
            raise ValueError("method does not accept parameters")

    @staticmethod
    def _required_client_id(state: ClientProtocolState) -> ClientId:
        if state.client_id is None:
            raise SshPilotError(
                ErrorCode.HANDSHAKE_REQUIRED,
                "A protocol handshake is required before session operations",
            )
        return state.client_id

    # -- SSH overrides ---------------------------------------------------

    def _handle_get_ssh_overrides(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        from sshpilot.api.transport.codec import (
            global_ssh_overrides_to_wire,
        )

        self._require_empty_params(request)
        service = self._required_ssh_overrides_service()
        return global_ssh_overrides_to_wire(service.get())

    def _handle_update_ssh_overrides(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        from sshpilot.api.transport.codec import (
            global_ssh_overrides_to_wire,
            update_global_ssh_overrides_request_from_wire,
        )

        typed_request = update_global_ssh_overrides_request_from_wire(request.params)
        service = self._required_ssh_overrides_service()
        return global_ssh_overrides_to_wire(service.update(typed_request))

    def _handle_reset_ssh_overrides(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> dict:
        from sshpilot.api.transport.codec import (
            global_ssh_overrides_to_wire,
        )

        if set(request.params) - {"expected_revision"}:
            raise ValueError(
                f"unexpected params: {sorted(set(request.params) - {'expected_revision'})}"
            )
        expected_revision = request.params.get("expected_revision")
        if expected_revision is not None and (
            type(expected_revision) is not str or not expected_revision.strip()
        ):
            raise ValueError("expected_revision must be a non-empty string or null")
        service = self._required_ssh_overrides_service()
        return global_ssh_overrides_to_wire(service.reset(expected_revision=expected_revision))

    # -- login profiles ---------------------------------------------------

    def _required_login_profiles(self):
        service = getattr(self, "_login_profiles", None)
        if service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Login profiles are unavailable",
            )
        return service

    def _login_profile_deferred(
        self, operation, *, command_key: str = CONFIGURATION_COMMAND_KEY
    ) -> DeferredResult:
        # Profile writes re-render Host blocks through the repository, so they
        # serialize with every other authoritative configuration mutation.
        # Secret writes may wait on a backend unlock prompt and use the
        # interactive secret key instead (see SECRET_INTERACTIVE_COMMAND_KEY).
        return DeferredResult(
            operation=operation,
            command_key=command_key,
            on_rejected=lambda: None,
        )

    def _handle_get_login_profiles(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport.login_profile_codec import login_profile_snapshot_to_wire

        self._require_empty_params(request)
        service = self._required_login_profiles()
        return self._login_profile_deferred(
            lambda: login_profile_snapshot_to_wire(service.get_snapshot())
        )

    def _handle_preview_login_profile_assignment(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        typed = codec.preview_login_profile_assignment_request_from_wire(request.params)
        service = self._required_login_profiles()
        return self._login_profile_deferred(
            lambda: codec.login_profile_assignment_previews_to_wire(
                service.preview_assignment(typed)
            )
        )

    def _handle_preview_login_profile_update(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        typed = codec.preview_login_profile_update_request_from_wire(request.params)
        service = self._required_login_profiles()
        return self._login_profile_deferred(
            lambda: codec.login_profile_update_preview_to_wire(
                service.preview_update(typed)
            )
        )

    def _handle_create_login_profile(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        typed = codec.create_login_profile_request_from_wire(request.params)
        service = self._required_login_profiles()
        return self._login_profile_deferred(
            lambda: codec.login_profile_summary_to_wire(service.create(typed))
        )

    def _handle_update_login_profile(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        typed = codec.update_login_profile_request_from_wire(request.params)
        service = self._required_login_profiles()
        return self._login_profile_deferred(
            lambda: codec.login_profile_summary_to_wire(service.update(typed))
        )

    def _handle_delete_login_profile(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        typed = codec.delete_login_profile_request_from_wire(request.params)
        service = self._required_login_profiles()
        return self._login_profile_deferred(
            lambda: codec.delete_login_profile_result_to_wire(service.delete(typed))
        )

    def _handle_assign_login_profile(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        typed = codec.assign_login_profile_request_from_wire(request.params)
        service = self._required_login_profiles()
        return self._login_profile_deferred(lambda: service.assign(typed))

    def _handle_set_group_login_profile(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        typed = codec.set_group_login_profile_request_from_wire(request.params)
        service = self._required_login_profiles()
        return self._login_profile_deferred(lambda: service.set_group_profile(typed))

    def _handle_set_login_profile_secret(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        for forbidden in ("password", "secret", "value"):
            if forbidden in request.params:
                raise SshPilotError(
                    ErrorCode.INVALID_REQUEST,
                    "Profile secrets must use protected secret transport",
                )
        typed = codec.set_login_profile_secret_request_from_wire(request.params)
        if typed.clear:
            raise ValueError("login_profiles.set_secret cannot clear a secret")
        service = self._required_login_profiles()
        if self._command_input_waiter is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Protected secret transport is unavailable",
            )

        def _store() -> bool:
            secret = self._command_input_waiter(request.request_id)
            try:
                try:
                    value = bytes(secret).decode("utf-8")
                except (UnicodeDecodeError, TypeError, ValueError) as error:
                    raise SshPilotError(
                        ErrorCode.INVALID_REQUEST,
                        "The protected secret is invalid",
                    ) from error
                return service.set_secret(typed, value)
            finally:
                if isinstance(secret, bytearray):
                    secret[:] = b"\0" * len(secret)
                    secret.clear()

        return self._login_profile_deferred(
            _store, command_key=SECRET_INTERACTIVE_COMMAND_KEY
        )

    def _handle_clear_login_profile_secret(
        self, request: RequestEnvelope, _state: ClientProtocolState
    ) -> DeferredResult:
        from sshpilot.api.transport import login_profile_codec as codec

        typed = codec.set_login_profile_secret_request_from_wire(request.params)
        if not typed.clear:
            raise ValueError("login_profiles.clear_secret requires clear=true")
        service = self._required_login_profiles()
        return self._login_profile_deferred(
            lambda: service.set_secret(typed, None),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _required_ssh_overrides_service(self):
        if not hasattr(self, "_ssh_overrides_service") or self._ssh_overrides_service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "SSH overrides are unavailable",
            )
        return self._ssh_overrides_service

    # -- Secret backend management ----------------------------------------

    def _required_secrets_service(self):
        if not hasattr(self, "_secrets_service") or self._secrets_service is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Secret backend management is unavailable",
            )
        return self._secrets_service

    def _handle_get_secret_configuration(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_configuration_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: secret_configuration_to_wire(service.get_configuration()))

    def _handle_update_secret_configuration(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import (
            secret_configuration_to_wire,
            update_secret_configuration_request_from_wire,
        )

        typed_request = update_secret_configuration_request_from_wire(request.params)
        service = self._required_secrets_service()
        return self._defer(
            lambda: secret_configuration_to_wire(service.update_configuration(typed_request))
        )

    def _handle_get_secret_backends(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_backend_registry_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: secret_backend_registry_to_wire(service.get_registry()))

    def _handle_get_secret_state(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_backend_state_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: secret_backend_state_to_wire(service.get_state()))

    def _handle_update_secret_selection(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_backend_state_to_wire

        if set(request.params) - {"backend", "expected_revision"}:
            raise ValueError("secrets.selection.update has unexpected params")
        backend = request.params.get("backend")
        if type(backend) is not str or not backend.strip():
            raise ValueError("backend must be a non-empty string")
        expected_revision = request.params.get("expected_revision")
        if expected_revision is not None and type(expected_revision) is not str:
            raise ValueError("expected_revision must be a string or null")
        service = self._required_secrets_service()
        return self._defer(
            lambda: secret_backend_state_to_wire(
                service.update_selection(backend, expected_revision=expected_revision)
            )
        )

    def _handle_unlock_secrets(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_unlock_result_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        client_id = self._required_client_id(state)
        return self._defer(
            lambda: secret_unlock_result_to_wire(
                service.unlock(owner_client_id=client_id)
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_lock_secrets(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_backend_state_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: secret_backend_state_to_wire(service.lock()))

    def _handle_bitwarden_status(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        if set(request.params) - {"force_refresh"}:
            raise ValueError(
                f"unexpected params: {sorted(set(request.params) - {'force_refresh'})}"
            )
        service = self._required_secrets_service()
        force_refresh = bool(request.params.get("force_refresh", False))
        return self._defer(
            lambda: bitwarden_status_to_wire(service.bitwarden_status(force_refresh=force_refresh))
        )

    def _handle_bitwarden_configure_server(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        if set(request.params) != {"url"}:
            raise ValueError("secrets.bitwarden.configure_server requires url")
        url = request.params["url"]
        if type(url) is not str:
            raise ValueError("url must be a string")
        service = self._required_secrets_service()
        return self._defer(
            lambda: bitwarden_status_to_wire(service.bitwarden_configure_server(url))
        )

    def _handle_bitwarden_login(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        if set(request.params) - {"email", "twofa_method"}:
            raise ValueError(
                f"unexpected params: {sorted(set(request.params) - {'email', 'twofa_method'})}"
            )
        email = request.params.get("email")
        if type(email) is not str or not email.strip():
            raise ValueError("email must be a non-empty string")
        twofa_method = request.params.get("twofa_method")
        if twofa_method is not None and type(twofa_method) is not str:
            raise ValueError("twofa_method must be a string or null")
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: bitwarden_status_to_wire(
                service.bitwarden_login(
                    email, twofa_method=twofa_method, owner_client_id=owner_client_id
                )
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_bitwarden_api_key_login(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        if set(request.params) != {"client_id"}:
            raise ValueError("secrets.bitwarden.api_key_login requires client_id")
        client_id = request.params["client_id"]
        if type(client_id) is not str or not client_id.strip():
            raise ValueError("client_id must be a non-empty string")
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: bitwarden_status_to_wire(
                service.bitwarden_api_key_login(
                    client_id, owner_client_id=owner_client_id
                )
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_bitwarden_sso_login(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        params = request.params
        if set(params) not in (set(), {"identifier"}):
            raise ValueError("secrets.bitwarden.sso_login has unexpected params")
        identifier = params.get("identifier") or ""
        if type(identifier) is not str:
            raise ValueError("identifier must be a string")
        service = self._required_secrets_service()
        return self._defer(
            lambda: bitwarden_status_to_wire(
                service.bitwarden_sso_login(identifier=identifier or None)
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_bitwarden_unlock(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: bitwarden_status_to_wire(
                service.bitwarden_unlock(owner_client_id=owner_client_id)
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_bitwarden_sync(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: bitwarden_status_to_wire(service.bitwarden_sync()))

    def _handle_bitwarden_lock(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: bitwarden_status_to_wire(service.bitwarden_lock()))

    def _handle_bitwarden_logout(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import bitwarden_status_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: bitwarden_status_to_wire(service.bitwarden_logout()))

    def _handle_rbw_status(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import rbw_status_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: rbw_status_to_wire(service.rbw_status()))

    def _handle_rbw_configure(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import rbw_status_to_wire

        if set(request.params) != {"email", "base_url"}:
            raise ValueError("secrets.rbw.configure requires email and base_url")
        email = request.params["email"]
        base_url = request.params["base_url"]
        if type(email) is not str or type(base_url) is not str:
            raise ValueError("email and base_url must be strings")
        service = self._required_secrets_service()
        return self._defer(lambda: rbw_status_to_wire(service.rbw_configure(email, base_url)))

    def _handle_rbw_unlock(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import rbw_status_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(
            lambda: rbw_status_to_wire(service.rbw_unlock()),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_rbw_sync(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import rbw_status_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: rbw_status_to_wire(service.rbw_sync()))

    def _handle_rbw_lock(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import rbw_status_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: rbw_status_to_wire(service.rbw_lock()))

    def _handle_keepassxc_create_database(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_operation_result_to_wire

        if set(request.params) - {"path", "keyfile"}:
            raise ValueError("secrets.keepassxc.create_database has unexpected params")
        path = request.params.get("path")
        if type(path) is not str or not path.strip():
            raise ValueError("path must be a non-empty string")
        keyfile = request.params.get("keyfile")
        if keyfile is not None and type(keyfile) is not str:
            raise ValueError("keyfile must be a string or null")
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: secret_operation_result_to_wire(
                service.keepassxc_create_database(
                    path, keyfile=keyfile, owner_client_id=owner_client_id
                )
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_keepassxc_unlock(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_operation_result_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: secret_operation_result_to_wire(
                service.keepassxc_unlock(owner_client_id=owner_client_id)
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_keepassxc_lock(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_operation_result_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(lambda: secret_operation_result_to_wire(service.keepassxc_lock()))

    def _handle_remember_master_password(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_operation_result_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: secret_operation_result_to_wire(
                service.remember_master_password(owner_client_id=owner_client_id)
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_forget_master_password(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_operation_result_to_wire

        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(
            lambda: secret_operation_result_to_wire(service.forget_master_password())
        )

    def _handle_export_secret_backup(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_transfer_result_to_wire

        params = request.params
        if set(params) != {"destination", "connection_ids", "options", "mirror_logins"}:
            raise ValueError("secrets.transfer.export has unexpected params")
        destination = params["destination"]
        if type(destination) is not str or not destination.strip():
            raise ValueError("destination must be a non-empty string")
        connection_ids = params["connection_ids"]
        if not isinstance(connection_ids, list) or any(type(c) is not str for c in connection_ids):
            raise ValueError("connection_ids must be a list of strings")
        options = params["options"]
        if not isinstance(options, dict):
            raise ValueError("options must be an object")
        mirror_logins = bool(params["mirror_logins"])
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: secret_transfer_result_to_wire(
                service.export_backup(
                    destination=destination,
                    connection_ids=connection_ids,
                    options=options,
                    mirror_logins=mirror_logins,
                    owner_client_id=owner_client_id,
                )
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_import_secret_backup(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_transfer_result_to_wire

        params = request.params
        if set(params) != {"source", "options"}:
            raise ValueError("secrets.transfer.import has unexpected params")
        source = params["source"]
        if type(source) is not str or not source.strip():
            raise ValueError("source must be a non-empty string")
        options = params["options"]
        if not isinstance(options, dict):
            raise ValueError("options must be an object")
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: secret_transfer_result_to_wire(
                service.import_backup(
                    source=source, options=options, owner_client_id=owner_client_id
                )
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_preview_backup(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        params = request.params
        if set(params) != {"source"}:
            raise ValueError("secrets.transfer.preview has unexpected params")
        source = params["source"]
        if type(source) is not str or not source.strip():
            raise ValueError("source must be a non-empty string")
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        from sshpilot.api.transport.codec import secret_transfer_preview_to_wire

        return self._defer(
            lambda: secret_transfer_preview_to_wire(
                service.preview_backup(source=source, owner_client_id=owner_client_id)
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_preview_bitwarden_backup(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        params = request.params
        if set(params) != {"entry_id"}:
            raise ValueError("secrets.transfer.preview_bitwarden has unexpected params")
        entry_id = params["entry_id"]
        if type(entry_id) is not str or not entry_id.strip():
            raise ValueError("entry_id must be a non-empty string")
        service = self._required_secrets_service()
        from sshpilot.api.transport.codec import secret_transfer_preview_to_wire

        return self._defer(
            lambda: secret_transfer_preview_to_wire(
                service.preview_bitwarden_backup(entry_id=entry_id)
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_preview_ssh_backup(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        params = request.params
        if set(params) != {"connection_id", "remote_dir", "entry_id"}:
            raise ValueError("secrets.transfer.preview_ssh has unexpected params")
        connection_id = params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        remote_dir = params["remote_dir"]
        if type(remote_dir) is not str or not remote_dir.strip():
            raise ValueError("remote_dir must be a non-empty string")
        entry_id = params["entry_id"]
        if type(entry_id) is not str or not entry_id.strip():
            raise ValueError("entry_id must be a non-empty string")
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        from sshpilot.api.transport.codec import secret_transfer_preview_to_wire

        return self._defer(
            lambda: secret_transfer_preview_to_wire(
                service.preview_ssh_backup(
                    connection_id=connection_id,
                    remote_dir=remote_dir,
                    entry_id=entry_id,
                    owner_client_id=owner_client_id,
                )
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_list_bitwarden_backups(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        self._require_empty_params(request)
        service = self._required_secrets_service()
        return self._defer(
            lambda: service.list_bitwarden_backups(),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_import_bitwarden_backup(
        self,
        request: RequestEnvelope,
        _state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_transfer_result_to_wire

        params = request.params
        if set(params) != {"entry_id", "options"}:
            raise ValueError("secrets.transfer.import_bitwarden has unexpected params")
        entry_id = params["entry_id"]
        if type(entry_id) is not str or not entry_id.strip():
            raise ValueError("entry_id must be a non-empty string")
        options = params["options"]
        if not isinstance(options, dict):
            raise ValueError("options must be an object")
        service = self._required_secrets_service()
        return self._defer(
            lambda: secret_transfer_result_to_wire(
                service.import_bitwarden_backup(entry_id=entry_id, options=options)
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_list_ssh_backups(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        params = request.params
        if set(params) != {"connection_id", "remote_dir"}:
            raise ValueError("secrets.transfer.list_ssh has unexpected params")
        connection_id = params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        remote_dir = params["remote_dir"]
        if type(remote_dir) is not str or not remote_dir.strip():
            raise ValueError("remote_dir must be a non-empty string")
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: service.list_ssh_backups(
                connection_id=connection_id,
                remote_dir=remote_dir,
                owner_client_id=owner_client_id,
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _handle_import_ssh_backup(
        self,
        request: RequestEnvelope,
        state: ClientProtocolState,
    ) -> DeferredResult:
        from sshpilot.api.transport.codec import secret_transfer_result_to_wire

        params = request.params
        if set(params) != {"connection_id", "remote_dir", "entry_id", "options"}:
            raise ValueError("secrets.transfer.import_ssh has unexpected params")
        connection_id = params["connection_id"]
        if type(connection_id) is not str or not connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        remote_dir = params["remote_dir"]
        if type(remote_dir) is not str or not remote_dir.strip():
            raise ValueError("remote_dir must be a non-empty string")
        entry_id = params["entry_id"]
        if type(entry_id) is not str or not entry_id.strip():
            raise ValueError("entry_id must be a non-empty string")
        options = params["options"]
        if not isinstance(options, dict):
            raise ValueError("options must be an object")
        service = self._required_secrets_service()
        owner_client_id = self._required_client_id(state)
        return self._defer(
            lambda: secret_transfer_result_to_wire(
                service.import_ssh_backup(
                    connection_id=connection_id,
                    remote_dir=remote_dir,
                    entry_id=entry_id,
                    options=options,
                    owner_client_id=owner_client_id,
                )
            ),
            command_key=SECRET_INTERACTIVE_COMMAND_KEY,
        )

    def _defer(
        self,
        operation: Callable[[], Any],
        *,
        command_key: Hashable = SECRET_STATE_COMMAND_KEY,
    ) -> DeferredResult:
        return DeferredResult(
            operation=operation,
            command_key=command_key,
            on_rejected=lambda: None,
        )
