"""Synchronous Protocol v1 client for the local sshPilot daemon."""

from __future__ import annotations

import logging
import os
import queue
import secrets
import socket
import struct
import stat
import threading
import time
from collections import OrderedDict
from sshpilot.runtime_identity import new_unique_client_id, new_request_id
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    NoReturn,
    Optional,
    Tuple,
    Union,
)

from sshpilot import __version__ as sshpilot_version
from sshpilot.logging_support import log_context

from .capabilities import Capabilities, Capability
from .errors import ErrorCode, SshPilotError, unsupported_capability
from .events import (
    CoreEventCallback,
    EventPublisher,
    EventType,
    Subscription,
)
from .method_capabilities import UNSUPPORTED_CLIENT_METHOD_CAPABILITIES
from .models.common import (
    ClientId,
    ConnectionId,
    ForwardId,
    RequestId,
    SessionId,
    SftpServiceId,
    TransferId,
)
from .models.connections import (
    AsbruImportPreview,
    AsbruImportRequest,
    AsbruImportResult,
    ConnectionDetails,
    ConnectionEditorDetails,
    ConfigConflict,
    ConfigSyntaxError,
    EarlierDirective,
    ConnectionEditEvaluation,
    EvaluateConnectionEditRequest,
    EvaluateSshConfigDraftRequest,
    SshConfigDraftEvaluation,
    EffectiveConfigComparison,
    UnsavedHostCheckRequest,
    UnsavedHostCheckResult,
    ConnectionMutationResult,
    ConnectionSummary,
    CreateConnectionRequest,
    DeleteConnectionPasswordRequest,
    DeleteConnectionRequest,
    DeleteConnectionResult,
    DeleteConnectionsRequest,
    DeleteConnectionsResult,
    DeleteKeyPassphraseRequest,
    SaveSshConfigTextRequest,
    StoreConnectionPasswordRequest,
    SetSessionConnectionPasswordRequest,
    StoreKeyPassphraseRequest,
    SshConfigText,
    UpdateConnectionRequest,
)
from .models.connection_store import (
    AddTagToConnectionsRequest,
    ConnectionStoreSnapshot,
    SetGroupColorRequest,
    PlaceGroupRequest,
    CopyConnectionToGroupRequest,
    MoveConnectionsRequest,
    SetConnectionLayoutRequest,
    RemoveConnectionFromGroupRequest,
    ReorderConnectionRequest,
    RenameTagRequest,
)
from .models.daemon import (
    DaemonDiagnostics,
    DaemonStatus,
    DaemonStopResult,
    RestartDaemonRequest,
    SetDaemonLogLevelRequest,
    StopDaemonRequest,
    OperationModeResult,
    SetOperationModeRequest,
)
from .models.interactions import (
    InteractionClaim,
    InteractionDecisionRequest,
    InteractionId,
    InteractionSummary,
)
from .models.keys import (
    DeleteKeyRequest,
    DeleteKeyResult,
    GenerateKeyRequest,
    GenerateKeyResult,
    KeyList,
    ListKeysRequest,
    PublicKeyResult,
    ReadPublicKeyRequest,
    VerifyKeyPassphraseRequest,
    VerifyKeyPassphraseResult,
)
from .models.known_hosts import (
    KnownHostsMutationResult,
    KnownHostsSnapshot,
    RemoveKnownHostEntriesRequest,
)
from .models.operations import (
    AttachSftpRequest,
    ClaimForwardRequest,
    CloseForwardRequest,
    CloseSftpRequest,
    CheckTerminalForwardsRequest,
    ForwardSummary,
    SharedLogin,
    TerminalForward,
    ListDirectoryRequest,
    ListDirectoryResult,
    OpenForwardRequest,
    OpenSftpRequest,
    RemoteFileEntry,
    SftpChmodRequest,
    SftpCopyRequest,
    SftpCreateFileRequest,
    SftpCreateFileResult,
    SftpDirectorySizeRequest,
    SftpFileAccess,
    SftpFilesystemUsage,
    SftpIdNames,
    SftpPathRequest,
    SftpReadFileRequest,
    SftpReadFileResult,
    SftpRenameRequest,
    SftpResolveIdsRequest,
    SftpReplaceFileRequest,
    SftpReplaceFileResult,
    SftpServiceSummary,
    SftpSymlinkRequest,
)
from .models.sessions import (
    AttachSessionRequest,
    AttachSessionResult,
    CloseSessionRequest,
    DetachSessionRequest,
    OpenSessionRequest,
    SessionSummary,
)
from .models.terminal import (
    BroadcastTerminalInputRequest,
    ClaimTerminalInputRequest,
    ExternalTerminalLaunchSpec,
    ReleaseTerminalInputRequest,
    ReplayRequest,
    ReplayResult,
    ResizeTerminalRequest,
    TerminalInputStatus,
    TerminalInputStatusRequest,
    TerminalInput,
    TerminalOutputAck,
    TerminalOutput,
)
from .models.transfers import (
    CancelTransferRequest,
    StartScpTransferRequest,
    StartTransferBatchRequest,
    StartTransferRequest,
    TransferSummary,
)
from .terminal_events import (
    TerminalContinuityCallback,
    TerminalEofCallback,
    TerminalErrorCallback,
    TerminalOutputCallback,
    TerminalSubscription,
)
from .transport.codec import (
    assign_connection_to_group_request_to_wire,
    attach_session_request_to_wire,
    attach_session_result_from_wire,
    attach_sftp_request_to_wire,
    cancel_transfer_request_to_wire,
    capabilities_from_wire,
    claim_forward_request_to_wire,
    claim_terminal_input_request_to_wire,
    broadcast_terminal_input_request_to_wire,
    close_forward_request_to_wire,
    close_session_request_to_wire,
    close_sftp_request_to_wire,
    connection_details_from_wire,
    connection_editor_details_from_wire,
    config_conflicts_from_wire,
    config_syntax_errors_from_wire,
    earlier_directives_from_wire,
    effective_config_comparison_from_wire,
    unsaved_host_check_request_to_wire,
    unsaved_host_check_result_from_wire,
    external_terminal_launch_spec_from_wire,
    pre_command_test_result_from_wire,
    connection_summary_from_wire,
    ssh_config_text_from_wire,
    connection_store_snapshot_from_wire,
    create_connection_request_to_wire,
    asbru_import_preview_from_wire,
    asbru_import_request_to_wire,
    asbru_import_result_from_wire,
    create_group_request_to_wire,
    daemon_diagnostics_from_wire,
    daemon_status_from_wire,
    daemon_stop_result_from_wire,
    operation_mode_result_from_wire,
    set_operation_mode_request_to_wire,
    decode_envelope,
    delete_connection_password_request_to_wire,
    delete_key_passphrase_request_to_wire,
    delete_connection_request_to_wire,
    delete_connection_result_from_wire,
    delete_connections_request_to_wire,
    delete_connections_result_from_wire,
    delete_group_request_to_wire,
    detach_session_request_to_wire,
    encode_envelope,
    error_from_wire,
    check_terminal_forwards_request_to_wire,
    forward_summary_from_wire,
    shared_login_from_wire,
    terminal_forward_from_wire,
    generate_key_request_to_wire,
    generate_key_result_from_wire,
    verify_key_passphrase_request_to_wire,
    verify_key_passphrase_result_from_wire,
    handshake_request_to_wire,
    handshake_result_from_wire,
    interaction_claim_from_wire,
    interaction_decision_to_wire,
    interaction_summary_from_wire,
    key_list_from_wire,
    known_hosts_mutation_result_from_wire,
    known_hosts_snapshot_from_wire,
    list_keys_request_to_wire,
    public_key_result_from_wire,
    read_public_key_request_to_wire,
    list_directory_request_to_wire,
    list_directory_result_from_wire,
    open_forward_request_to_wire,
    open_session_request_to_wire,
    open_sftp_request_to_wire,
    public_event_from_envelope,
    release_terminal_input_request_to_wire,
    remote_file_entry_from_wire,
    remove_known_host_entries_request_to_wire,
    rename_group_request_to_wire,
    split_connection_request_to_wire,
    replay_request_to_wire,
    replay_result_from_wire,
    resize_terminal_request_to_wire,
    terminal_input_status_from_wire,
    terminal_input_status_request_to_wire,
    restart_daemon_request_to_wire,
    set_daemon_log_level_request_to_wire,
    session_summary_from_wire,
    sftp_chmod_request_to_wire,
    sftp_copy_request_to_wire,
    sftp_create_file_request_to_wire,
    sftp_create_file_result_from_wire,
    sftp_directory_size_request_to_wire,
    sftp_filesystem_usage_from_wire,
    sftp_id_names_from_wire,
    sftp_resolve_ids_request_to_wire,
    sftp_path_request_to_wire,
    sftp_read_file_request_to_wire,
    sftp_remove_result_from_wire,
    sftp_replace_file_request_to_wire,
    sftp_rename_request_to_wire,
    sftp_read_file_result_from_wire,
    sftp_replace_file_result_from_wire,
    sftp_service_summary_from_wire,
    sftp_symlink_request_to_wire,
    scp_transfer_request_to_wire,
    start_transfer_batch_request_to_wire,
    operation_summary_from_wire,
    start_transfer_request_to_wire,
    stop_daemon_request_to_wire,
    store_connection_password_request_to_wire,
    set_session_connection_password_request_to_wire,
    store_key_passphrase_request_to_wire,
    transfer_summary_from_wire,
    add_tag_to_connections_request_to_wire,
    update_connection_metadata_request_to_wire,
    update_connection_request_to_wire,
    set_group_color_request_to_wire,
    place_group_request_to_wire,
    copy_connection_to_group_request_to_wire,
    move_connections_request_to_wire,
    set_connection_layout_request_to_wire,
    remove_connection_from_group_request_to_wire,
    reorder_connection_request_to_wire,
    rename_tag_request_to_wire,
)
from .transport.envelopes import (
    ErrorResponseEnvelope,
    EventEnvelope,
    HandshakeRequest,
    RequestEnvelope,
    SuccessResponseEnvelope,
)
from .transport.framing import (
    FramingError,
    encode_binary_frame,
    encode_frame,
    receive_multiplexed_frame,
)
from .transport.terminal_frames import (
    TerminalFrame,
    TerminalFrameFlags,
    TerminalFrameKind,
    encode_terminal_payload,
)
from .transport.codec import (
    delete_key_request_to_wire,
    delete_key_result_from_wire,
)
from .transport.secret_frames import (
    SecretFrame,
    SecretFrameKind,
    encode_secret_payload,
)
from .version import PROTOCOL_VERSION

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .models.pre_command import PreCommandTestResult

logger = logging.getLogger(__name__)


def _require_private_socket_parent(path) -> None:
    """Refuse a socket in a directory another user owns or can write.

    Without XDG_RUNTIME_DIR the socket lives in /tmp/sshpilot-<uid>/, a name
    another local user can create first; the daemon refused such a directory
    but clients connected to whatever listened there and sent it secrets.
    """
    if not hasattr(os, "getuid") or not isinstance(path, (str, os.PathLike)):
        return
    parent = os.path.dirname(os.fspath(path))
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        return  # connect fails with the usual "unavailable"
    if (
        stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise OSError("daemon socket directory is not private to this user")


def _peer_may_be_this_user(sock) -> bool:
    """False only when the peer is known to run as another user (Linux)."""
    if not hasattr(socket, "SO_PEERCRED") or not hasattr(os, "getuid"):
        return True
    if getattr(sock, "family", None) != getattr(socket, "AF_UNIX", None):
        return True
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
    except (OSError, struct.error):
        return True
    return uid == os.getuid()

DEFAULT_REQUEST_TIMEOUT = 5.0
#: ``connections.run_pre_connect``: a woken host's boot (up to 90 s) plus a
#: pre-connection command's own timeout.
RUN_PRE_CONNECT_REQUEST_TIMEOUT = 240.0
# Key generation can wait for the broker's protected human interaction and
# then run native ssh-keygen.  Keep this narrower than a global timeout change
# while allowing the daemon's bounded operation to finish normally.
KEY_GENERATION_REQUEST_TIMEOUT = 185.0
# Fetching published public keys waits on a remote HTTPS service; the daemon
# bounds that request at 15s, so allow it to fail on its own terms first.
PUBLIC_KEY_FETCH_REQUEST_TIMEOUT = 30.0
# Secret-backend RPCs that can block on a protected interaction (master
# password / 2FA / API key prompt) — see
# ``SecretBackendService.DEFAULT_SECRET_INTERACTION_TIMEOUT`` (120s) on the
# daemon side. Without this, the client's 5s default kills the transport
# while the daemon is legitimately still waiting on the user, which then
# looks like a dead daemon and drives a reconnect loop that never recovers.
SECRET_INTERACTION_REQUEST_TIMEOUT = 130.0
# A backup export or import saves the user's credentials one by one, each
# through a vault CLI: 38 logins copied to a self-hosted Bitwarden took 139s,
# so the time depends on the user's data and no short limit is right. A daemon
# that dies closes the socket, which is seen at once; this only bounds one that
# hangs. It also covers the up to three passphrase prompts of an import.
SECRET_TRANSFER_REQUEST_TIMEOUT = 1800.0
# Every RPC that reaches a secret backend can drive an external vault CLI
# (``bw``, ``rbw``, ``pass``/gpg) — a process start-up plus a network round
# trip, not a local lookup. Measured against Bitwarden: ``bw edit item`` 8.3s,
# ``bw list items`` 7.4s, ``bw sync`` 4.8s. Under the 5s default the client
# declared the transport dead mid-write; because the write had in fact landed,
# the connection dialog reported that secure storage had "rejected" a password
# it had just saved. A hung-but-connected daemon is the only thing this delays
# noticing — a daemon that dies closes the socket, which is seen at once.
SECRET_BACKEND_REQUEST_TIMEOUT = 60.0
# Remote file reads and saves for the text editor run a chain of sequential
# SFTP round trips on the daemon (stat, read, backup, write, rename). Over a
# high-latency link a save measured ~5.4s against the 5s default, and the
# timeout tore down the whole daemon transport while the daemon went on to
# finish the write -- the editor reported a failed save for a file that had
# been saved, then every later request on the dead client failed with
# "transport is closed". A slow SFTP peer is not a hung daemon, so these
# methods get a longer budget and time out on their own (see
# ``ABANDON_ON_TIMEOUT_METHODS``).
SFTP_FILE_REQUEST_TIMEOUT = 60.0
SFTP_FILE_METHODS = frozenset({"sftp.read_file", "sftp.replace_file"})
# Every other request that waits on the remote SFTP server. A listing answered
# after 6s (a slow link, a busy server) timed out at the 5s default, and the
# timeout closed the whole daemon transport: every pending request for every
# host failed with "The daemon transport is closed", once per listing while
# the file manager stayed open. These time out on their own too.
SFTP_REMOTE_REQUEST_TIMEOUT = 15.0
SFTP_REMOTE_METHODS = frozenset({
    "sftp.list",
    "sftp.stat",
    "sftp.lstat",
    "sftp.realpath",
    "sftp.readlink",
    "sftp.mkdir",
    "sftp.rmdir",
    "sftp.remove",
    "sftp.rename",
    "sftp.chmod",
    "sftp.symlink",
    "sftp.create_file",
    "sftp.copy",
    "sftp.directory_size",
    "sftp.filesystem_usage",
    "sftp.resolve_ids",
})
# Read-only RPCs that ask the local OpenSSH what a configuration means
# (``ssh -G``), one to three runs each. Every run is a process start, which on
# a starved machine (one CPU, Windows) took about 2s: the connection editor's
# checks and the lookup before opening a terminal passed the 5s default, the
# timeout tore down the daemon transport, and the terminal failed with "The
# daemon transport is closed". A slow ``ssh`` is not a hung daemon. The
# daemon bounds each run at 10s.
SSH_CONFIG_QUERY_REQUEST_TIMEOUT = 60.0
SSH_CONFIG_QUERY_METHODS = frozenset({
    "connections.get_effective_config",
    "connections.get_earlier_directives",
    "connections.get_inherited_auth",
    "connections.evaluate_ssh_config_draft",
    "connections.evaluate_connection_edit",
    "connections.list_config_syntax_errors",
    "connections.check_unsaved_host",
    "connections.get_launch_command",
    "connections.prepare_external_terminal_launch",
})
# One change to many connections at once: an import, or a login profile
# written into every host that uses it. Each is one store write, but its size
# is the user's (2000 imported connections took 6s), and a timeout would
# report a failure for work the daemon goes on to finish.
BULK_CHANGE_REQUEST_TIMEOUT = 60.0
BULK_CHANGE_METHODS = frozenset({
    "connections.import_asbru",
    "connections.preview_asbru_import",
    "login_profiles.update",
    "login_profiles.assign",
    "login_profiles.delete",
    "login_profiles.set_group",
})
# Backup requests. They wait on a vault CLI or a server, and on each other.
SECRET_TRANSFER_METHODS = frozenset({
    "secrets.transfer.export",
    "secrets.transfer.import",
    "secrets.transfer.preview",
    "secrets.transfer.list_bitwarden",
    "secrets.transfer.import_bitwarden",
    "secrets.transfer.preview_bitwarden",
    "secrets.transfer.list_ssh",
    "secrets.transfer.import_ssh",
    "secrets.transfer.preview_ssh",
})
# Read-only secret RPCs, which can wait for a backup that holds the secret
# service's lock.
SECRET_STATE_METHODS = frozenset({
    "secrets.configuration.get",
    "secrets.backends.get",
    "secrets.state.get",
    "secrets.bitwarden.status",
    "secrets.rbw.status",
})
# Requests whose slowness says nothing about the daemon's health: on timeout
# only that request fails, and its late response is dropped instead of being
# treated as a protocol violation. Everything else keeps the strict behavior
# where a timeout means the daemon is unresponsive and the transport is failed.
ABANDON_ON_TIMEOUT_METHODS = (
    SFTP_FILE_METHODS
    | SFTP_REMOTE_METHODS
    | SSH_CONFIG_QUERY_METHODS
    | SECRET_TRANSFER_METHODS
    | SECRET_STATE_METHODS
)
# Bound on remembered abandoned request ids, so a daemon that never answers
# cannot grow this set without limit.
_ABANDONED_REQUEST_LIMIT = 256
# Connection/plugin secret RPCs. The ``secrets.*`` namespace is covered by
# prefix; these live under ``connections.*`` next to ordinary metadata calls
# that must keep the short default, so they are named explicitly.
SECRET_BACKEND_METHODS = frozenset({
    "connections.store_password",
    "connections.delete_password",
    "connections.has_password",
    "connections.reveal_password",
    "connections.store_passphrase",
    "connections.delete_passphrase",
    "connections.has_passphrase",
    "connections.reveal_passphrase",
    "connections.store_plugin_secret",
    "connections.get_plugin_secret",
    "connections.delete_plugin_secret",
    "login_profiles.set_secret",
    "login_profiles.clear_secret",
    "login_profiles.delete",
})
DEFAULT_CLIENT_EVENT_DISPATCH_LIMIT = 256
# The reader hands terminal frames to the dispatch thread through a queue
# bounded by bytes, not items: output arrives in PTY-read-sized frames (often
# ~4 KiB), so the 256-item event bound held under 1 MiB and dropped output
# during a burst while the frontend's own spool had room (#1426).
DEFAULT_CLIENT_TERMINAL_QUEUE_BYTES = 16 * 1024 * 1024
_CLIENT_TERMINAL_QUEUE_ITEMS = 65536
_EVENT_STOP = object()
receive_frame = receive_multiplexed_frame

DAEMON_IMPLEMENTED_CLIENT_METHOD_CAPABILITIES = {
    "attach_session": Capability.SESSIONS_WRITE,
    "open_transient_connection": Capability.SESSIONS_WRITE,
    "broadcast_terminal_input": Capability.TERMINAL_INPUT,
    "get_terminal_input_status": Capability.TERMINAL_INPUT,
    "claim_terminal_input": Capability.TERMINAL_INPUT,
    "close_session": Capability.SESSIONS_WRITE,
    "detach_session": Capability.SESSIONS_WRITE,
    "get_daemon_diagnostics": Capability.DAEMON_STATUS,
    "get_daemon_status": Capability.DAEMON_STATUS,
    "get_connection_store_snapshot": Capability.CONNECTIONS_READ,
    "get_effective_config": Capability.CONNECTIONS_CONFIG_READ,
    "get_earlier_directives": Capability.CONNECTIONS_CONFIG_READ,
    "get_inherited_auth": Capability.CONNECTIONS_CONFIG_READ,
    "evaluate_ssh_config_draft": Capability.CONNECTIONS_CONFIG_READ,
    "evaluate_connection_edit": Capability.CONNECTIONS_CONFIG_READ,
    "open_draft_test_connection": Capability.SESSIONS_WRITE,
    "list_config_conflicts": Capability.CONNECTIONS_CONFIG_READ,
    "list_config_syntax_errors": Capability.CONNECTIONS_CONFIG_READ,
    "check_unsaved_host": Capability.CONNECTIONS_READ,
    "set_operation_mode": Capability.OPERATION_MODE,
    "get_operation_mode": Capability.OPERATION_MODE,
    "get_ssh_config_text": Capability.CONNECTIONS_CONFIG_READ,
    "prepare_external_terminal_launch": Capability.EXTERNAL_TERMINAL_LAUNCH,
    "test_pre_command": Capability.CONNECTIONS_CONFIG_READ,
    "run_pre_connect": Capability.SESSIONS_WRITE,
    "get_launch_command": Capability.EXTERNAL_TERMINAL_LAUNCH,
    "clear_session_connection_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "save_ssh_config_text": Capability.CONNECTIONS_CONFIG_WRITE,
    "set_group_color": Capability.CONNECTIONS_GROUPS,
    "place_group": Capability.CONNECTIONS_GROUPS,
    "copy_connection_to_group": Capability.CONNECTIONS_GROUPS,
    "remove_connection_from_group": Capability.CONNECTIONS_GROUPS,
    "reorder_connection": Capability.CONNECTIONS_GROUPS,
    "move_connections": Capability.CONNECTIONS_GROUPS,
    "delete_connections": Capability.CONNECTIONS_WRITE,
    "set_connection_layout": Capability.CONNECTIONS_GROUPS,
    "rename_tag": Capability.CONNECTIONS_METADATA_WRITE,
    "add_tag_to_connections": Capability.CONNECTIONS_METADATA_WRITE,
    "check_terminal_forwards": Capability.SESSIONS_READ,
    "get_shared_login": Capability.SESSIONS_READ,
    "get_session": Capability.SESSIONS_READ,
    "get_interaction": Capability.INTERACTIONS_READ,
    "claim_interaction": Capability.INTERACTIONS_RESPOND,
    "cancel_interaction": Capability.INTERACTIONS_RESPOND,
    "list_interactions": Capability.INTERACTIONS_READ,
    "list_sessions": Capability.SESSIONS_READ,
    "open_session": Capability.SESSIONS_WRITE,
    "release_terminal_input": Capability.TERMINAL_INPUT,
    "restart_daemon": Capability.DAEMON_CONTROL,
    "set_daemon_log_level": Capability.DAEMON_CONTROL,
    "send_terminal_input": Capability.TERMINAL_INPUT,
    "acknowledge_terminal_output": Capability.TERMINAL_FLOW_CONTROL,
    "stop_daemon": Capability.DAEMON_CONTROL,
    "subscribe_terminal": Capability.TERMINAL_OUTPUT,
    "resize_terminal": Capability.TERMINAL_RESIZE,
    "release_interaction": Capability.INTERACTIONS_RESPOND,
    "respond_to_interaction": Capability.INTERACTIONS_RESPOND,
    "send_interaction_secret": Capability.INTERACTIONS_RESPOND,
    "has_connection_password": Capability.CONNECTIONS_SECRETS_STATUS_READ,
    "set_session_connection_password": Capability.CONNECTIONS_SECRETS_WRITE,
    "has_key_passphrase": Capability.CONNECTIONS_SECRETS_STATUS_READ,
    "reveal_connection_password": Capability.CONNECTIONS_SECRETS_REVEAL,
    "reveal_key_passphrase": Capability.CONNECTIONS_SECRETS_REVEAL,
    "get_plugin_secret": Capability.CONNECTIONS_SECRETS_REVEAL,
    "replay_terminal": Capability.TERMINAL_REPLAY,
    "get_plugin_setting": Capability.PLUGIN_SETTINGS_READ,
    "set_plugin_setting": Capability.PLUGIN_SETTINGS_WRITE,
    "subscribe_broadcast_output": Capability.BROADCAST_EVENTS,
    "start_host_info": Capability.HOST_INFO_READ,
    "get_host_info": Capability.HOST_INFO_READ,
    "cancel_host_info": Capability.HOST_INFO_READ,
    "list_sftp_services": Capability.SFTP_READ,
    "get_sftp_service": Capability.SFTP_READ,
    "open_sftp": Capability.SFTP_WRITE,
    "claim_forward": Capability.FORWARDS_WRITE,
    "attach_sftp": Capability.SFTP_WRITE,
    "detach_sftp": Capability.SFTP_WRITE,
    "close_sftp": Capability.SFTP_WRITE,
    "sftp_list_directory": Capability.SFTP_READ,
    "sftp_stat": Capability.SFTP_METADATA,
    "sftp_directory_size": Capability.SFTP_READ,
    "sftp_lstat": Capability.SFTP_METADATA,
    "sftp_realpath": Capability.SFTP_METADATA,
    "sftp_filesystem_usage": Capability.SFTP_METADATA,
    "sftp_resolve_ids": Capability.SFTP_METADATA,
    "sftp_readlink": Capability.SFTP_METADATA,
    "sftp_read_file": Capability.SFTP_READ,
    "sftp_replace_file": Capability.SFTP_MUTATE,
    "sftp_create_file": Capability.SFTP_MUTATE,
    "sftp_mkdir": Capability.SFTP_MUTATE,
    "sftp_copy": Capability.SFTP_MUTATE,
    "sftp_rmdir": Capability.SFTP_MUTATE,
    "sftp_remove": Capability.SFTP_MUTATE,
    "sftp_rename": Capability.SFTP_MUTATE,
    "sftp_chmod": Capability.SFTP_MUTATE,
    "sftp_symlink": Capability.SFTP_MUTATE,
    "list_transfers": Capability.TRANSFERS_READ,
    "get_transfer": Capability.TRANSFERS_READ,
    "start_transfer": Capability.TRANSFERS_WRITE,
    "start_scp_transfer": Capability.TRANSFERS_SCP,
    "start_transfer_batch": Capability.TRANSFERS_BATCH,
    "cancel_transfer": Capability.TRANSFERS_WRITE,
    "list_forwards": Capability.FORWARDS_READ,
    "get_forward": Capability.FORWARDS_READ,
    "open_forward": Capability.FORWARDS_WRITE,
    "close_forward": Capability.FORWARDS_WRITE,
    "list_known_hosts": Capability.KNOWN_HOSTS_READ,
    "remove_known_host_entries": Capability.KNOWN_HOSTS_WRITE,
    "list_keys": Capability.KEYS_READ,
    "delete_key": Capability.KEYS_WRITE,
    "read_public_key": Capability.KEYS_READ,
    "generate_key": Capability.KEYS_WRITE,
    "verify_key_passphrase": Capability.KEYS_WRITE,
    "get_global_ssh_overrides": Capability.SSH_OVERRIDES_READ,
    "update_global_ssh_overrides": Capability.SSH_OVERRIDES_WRITE,
    "reset_global_ssh_overrides": Capability.SSH_OVERRIDES_WRITE,
    "get_login_profiles": Capability.LOGIN_PROFILES_READ,
    "preview_login_profile_assignment": Capability.LOGIN_PROFILES_READ,
    "preview_login_profile_update": Capability.LOGIN_PROFILES_READ,
    "create_login_profile": Capability.LOGIN_PROFILES_WRITE,
    "update_login_profile": Capability.LOGIN_PROFILES_WRITE,
    "delete_login_profile": Capability.LOGIN_PROFILES_WRITE,
    "assign_login_profile": Capability.LOGIN_PROFILES_WRITE,
    "set_group_login_profile": Capability.LOGIN_PROFILES_WRITE,
    "set_login_profile_secret": Capability.LOGIN_PROFILES_WRITE,
    "get_secret_configuration": Capability.SECRETS_READ,
    "update_secret_configuration": Capability.SECRETS_WRITE,
    "get_secret_backends": Capability.SECRETS_READ,
    "get_secret_state": Capability.SECRETS_READ,
    "update_secret_selection": Capability.SECRETS_WRITE,
    "unlock_secrets": Capability.SECRETS_OPERATE,
    "lock_secrets": Capability.SECRETS_OPERATE,
    "bitwarden_status": Capability.SECRETS_OPERATE,
    "bitwarden_configure_server": Capability.SECRETS_OPERATE,
    "bitwarden_login": Capability.SECRETS_OPERATE,
    "bitwarden_api_key_login": Capability.SECRETS_OPERATE,
    "bitwarden_sso_login": Capability.SECRETS_OPERATE,
    "bitwarden_unlock": Capability.SECRETS_OPERATE,
    "bitwarden_sync": Capability.SECRETS_OPERATE,
    "bitwarden_lock": Capability.SECRETS_OPERATE,
    "bitwarden_logout": Capability.SECRETS_OPERATE,
    "rbw_status": Capability.SECRETS_OPERATE,
    "rbw_configure": Capability.SECRETS_OPERATE,
    "rbw_unlock": Capability.SECRETS_OPERATE,
    "rbw_sync": Capability.SECRETS_OPERATE,
    "rbw_lock": Capability.SECRETS_OPERATE,
    "keepassxc_create_database": Capability.SECRETS_OPERATE,
    "keepassxc_unlock": Capability.SECRETS_OPERATE,
    "keepassxc_lock": Capability.SECRETS_OPERATE,
    "remember_master_password": Capability.SECRETS_OPERATE,
    "forget_master_password": Capability.SECRETS_OPERATE,
    "export_secret_backup": Capability.SECRETS_TRANSFER,
    "import_secret_backup": Capability.SECRETS_TRANSFER,
    "preview_backup": Capability.SECRETS_TRANSFER,
    "list_bitwarden_backups": Capability.SECRETS_TRANSFER,
    "import_bitwarden_backup": Capability.SECRETS_TRANSFER,
    "preview_bitwarden_backup": Capability.SECRETS_TRANSFER,
    "list_ssh_backups": Capability.SECRETS_TRANSFER,
    "import_ssh_backup": Capability.SECRETS_TRANSFER,
    "preview_ssh_backup": Capability.SECRETS_TRANSFER,
    "get_identity_providers": Capability.IDENTITY_READ,
    "get_identity_state": Capability.IDENTITY_READ,
    "update_identity_selection": Capability.IDENTITY_WRITE,
    "update_identity_configuration": Capability.IDENTITY_WRITE,
    "list_agent_keys": Capability.IDENTITY_READ,
    "list_provider_agent_keys": Capability.IDENTITY_READ,
    "add_agent_key": Capability.IDENTITY_OPERATE,
    "remove_agent_key": Capability.IDENTITY_OPERATE,
    "pin_agent_key": Capability.IDENTITY_OPERATE,
    "deploy_key": Capability.IDENTITY_OPERATE,
    "list_authorized_keys": Capability.IDENTITY_READ,
    "remove_authorized_key": Capability.IDENTITY_OPERATE,
    "fetch_public_keys": Capability.IDENTITY_READ,
    "get_operation": Capability.OPERATIONS_READ,
    "cancel_operation": Capability.OPERATIONS_CONTROL,
}


@dataclass
class _PendingRequest:
    completed: threading.Event
    response: Optional[Union[SuccessResponseEnvelope, ErrorResponseEnvelope]] = None
    error: Optional[SshPilotError] = None
    method: Optional[str] = None
    started_at: float = field(default_factory=time.monotonic)
    sent: bool = False
    terminal_reset_session: Optional[SessionId] = None
    terminal_reset_sequence: Optional[int] = None


@dataclass
class _PendingSecretResponse:
    completed: threading.Event
    frame: Optional[SecretFrame] = None
    error: Optional[SshPilotError] = None


@dataclass(frozen=True)
class _TransportFailureNotice:
    error: SshPilotError


@dataclass(frozen=True)
class _TerminalCallbacks:
    on_output: TerminalOutputCallback
    on_continuity_lost: Optional[TerminalContinuityCallback]
    on_eof: Optional[TerminalEofCallback]
    on_error: Optional[TerminalErrorCallback]


class _ConcurrentRequestGate:
    """Compatibility context manager; pending correlation permits concurrency."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: object) -> None:
        return None


class DaemonClient:
    """Synchronous requests with one persistent socket reader and event handoff."""

    def __init__(
        self,
        *,
        socket_path: Optional[os.PathLike] = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        connect_timeout: Optional[float] = None,
        client_name: str = "daemon-client",
        client_version: str = sshpilot_version,
        client_id: Optional[str] = None,
        frontend_type: Optional[str] = None,
        event_dispatch_limit: int = DEFAULT_CLIENT_EVENT_DISPATCH_LIMIT,
        allow_api_mismatch: bool = False,
    ) -> None:
        if type(timeout) not in (int, float) or timeout <= 0:
            raise ValueError("daemon request timeout must be positive")
        if connect_timeout is None:
            connect_timeout = timeout
        elif type(connect_timeout) not in (int, float) or connect_timeout <= 0:
            raise ValueError("daemon connect timeout must be positive")
        if type(event_dispatch_limit) is not int or event_dispatch_limit < 1:
            raise ValueError("event dispatch limit must be positive")
        self._timeout = float(timeout)
        self._connect_timeout = float(connect_timeout)
        self._socket_path = (
            Path(socket_path) if socket_path is not None else self.default_socket_path()
        )
        self._client_id = ClientId(client_id) if client_id else new_unique_client_id()
        self._client_name = client_name
        self._client_version = client_version
        self._frontend_type = frontend_type
        self._request_lock = _ConcurrentRequestGate()
        self._send_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._publisher = EventPublisher()
        self._pending_requests: Dict[RequestId, _PendingRequest] = {}
        self._pending_secret_responses: Dict[RequestId, _PendingSecretResponse] = {}
        self._abandoned_requests: "OrderedDict[RequestId, None]" = OrderedDict()
        self._event_queue: queue.Queue = queue.Queue(maxsize=event_dispatch_limit)
        self._terminal_queue: queue.Queue = queue.Queue(
            maxsize=_CLIENT_TERMINAL_QUEUE_ITEMS
        )
        self._terminal_queue_bytes = 0
        self._terminal_queue_byte_limit = DEFAULT_CLIENT_TERMINAL_QUEUE_BYTES
        self._terminal_subscribers: Dict[
            SessionId,
            Dict[int, _TerminalCallbacks],
        ] = {}
        self._next_terminal_subscription = 1
        self._terminal_sequences: Dict[SessionId, int] = {}
        self._terminal_input_sequences: Dict[SessionId, int] = {}
        self._terminal_overflow: set[SessionId] = set()
        self._last_event_sequence: Optional[int] = None
        self._closed = False
        self._close_complete = False
        self._transport_failed = False
        self._on_transport_lost: Optional[Callable[[SshPilotError], None]] = None
        self._socket: Optional[socket.socket] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._event_thread: Optional[threading.Thread] = None
        self._terminal_thread: Optional[threading.Thread] = None
        self._capabilities: Optional[Capabilities] = None
        self._selected_protocol_version: Optional[str] = None
        self._server_instance_id: Optional[str] = None
        self._daemon_version: Optional[str] = None
        self._daemon_started_at: str = ""
        self._development_revision: str = ""
        self._daemon_api_implementation_version: str = ""
        self._allow_api_mismatch = bool(allow_api_mismatch)
        self._api_mismatch = False
        try:
            self._connect_and_handshake()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def default_socket_path() -> Path:
        # Lazy import avoids making socket-path policy part of envelope modules.
        from sshpilot.daemon.lifecycle import resolve_socket_path

        return resolve_socket_path()

    @property
    def server_instance_id(self) -> str:
        if self._server_instance_id is None:
            raise SshPilotError(
                ErrorCode.PROTOCOL_ERROR,
                "The daemon handshake is incomplete",
            )
        return self._server_instance_id

    @property
    def daemon_version(self) -> Optional[str]:
        return self._daemon_version

    @property
    def daemon_started_at(self) -> str:
        return self._daemon_started_at

    @property
    def development_revision(self) -> str:
        return self._development_revision

    @property
    def api_mismatch(self) -> bool:
        """True when this client only connected because of ``allow_api_mismatch``.

        Such a client speaks a compatible wire protocol but the peer is
        running a different sshPilot build (typically a daemon left over
        from a previous app version). It exists solely so an explicit,
        user-confirmed recovery action can query status and request a
        stop/restart of that stale peer; ordinary read/write RPCs are not
        guaranteed to decode correctly against its DTOs and must not be
        issued through this client.
        """
        return self._api_mismatch

    def build_mismatch(self) -> Optional[str]:
        """Return a safe reason when the daemon build looks stale, else None.

        Compares application version, API implementation version, and the
        optional opaque ``SSHPILOT_DEV_REVISION`` token. Never includes paths.
        """
        from sshpilot import __version__ as app_version
        from .version import API_IMPLEMENTATION_VERSION

        if self._daemon_version and self._daemon_version != app_version:
            return "daemon_version"
        caps = self._capabilities
        if caps is not None and caps.api_implementation_version != API_IMPLEMENTATION_VERSION:
            return "api_implementation_version"
        if (
            self._daemon_api_implementation_version
            and self._daemon_api_implementation_version != API_IMPLEMENTATION_VERSION
        ):
            return "api_implementation_version"
        local_revision = (os.environ.get("SSHPILOT_DEV_REVISION") or "").strip()
        if (
            local_revision
            and self._development_revision
            and local_revision != self._development_revision
        ):
            return "development_revision"
        return None

    def _log_daemon_identity(self) -> None:
        mismatch = self.build_mismatch()
        logger.info(
            "Daemon handshake identity version=%s api=%s instance=%s "
            "started_at=%s revision=%s mismatch=%s",
            self._daemon_version or "",
            self._daemon_api_implementation_version
            or (
                self._capabilities.api_implementation_version
                if self._capabilities is not None
                else ""
            ),
            self._server_instance_id or "",
            self._daemon_started_at or "",
            self._development_revision or "",
            mismatch or "none",
        )
        if mismatch:
            logger.warning(
                "Daemon build metadata differs from this application "
                "(%s). Restart sshpilotd before testing new daemon code.",
                mismatch,
            )

    def _require_write_compatibility(self, operation: str) -> None:
        """Reject write operations if the daemon is running an incompatible API."""
        from .version import API_IMPLEMENTATION_VERSION

        incompatible = False
        caps = self._capabilities
        if caps is not None and caps.api_implementation_version != API_IMPLEMENTATION_VERSION:
            incompatible = True
        elif (
            self._daemon_api_implementation_version
            and self._daemon_api_implementation_version != API_IMPLEMENTATION_VERSION
        ):
            incompatible = True

        if incompatible:
            from .errors import DaemonRestartRequiredError

            raise DaemonRestartRequiredError(
                f"Cannot {operation} because the background daemon is running an "
                "older or incompatible version. Please restart the application."
            )

    def threads_alive(self) -> dict:
        """Return reader/event/terminal thread liveness for watchdog assertions."""
        return {
            "reader": bool(self._reader_thread is not None and self._reader_thread.is_alive()),
            "event": bool(self._event_thread is not None and self._event_thread.is_alive()),
            "terminal": bool(
                self._terminal_thread is not None and self._terminal_thread.is_alive()
            ),
        }

    def get_capabilities(self) -> Capabilities:
        capabilities = self._capabilities
        if capabilities is None:
            raise self._closed_error()
        return capabilities

    def list_connections(self) -> List[ConnectionSummary]:
        result = self._request("connections.list", {})
        if type(result) is not list:
            self._fail_protocol("The daemon returned an invalid connection list")
        try:
            return [connection_summary_from_wire(item) for item in result]
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid connection list")

    def get_connection_store_snapshot(self) -> ConnectionStoreSnapshot:
        self._require_capability(Capability.CONNECTIONS_READ)
        result = self._request("connections.snapshot", {})
        try:
            return connection_store_snapshot_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid connection-store snapshot")

    def get_connection(self, connection_id: ConnectionId) -> ConnectionDetails:
        result = self._request(
            "connections.get",
            {"connection_id": connection_id},
        )
        try:
            return connection_details_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid connection details")

    def get_connection_editor(self, connection_id: ConnectionId) -> ConnectionEditorDetails:
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        result = self._request(
            "connections.get_editor",
            {"connection_id": connection_id},
        )
        try:
            return connection_editor_details_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid connection editor details")

    def get_effective_config(
        self, connection_id: ConnectionId
    ) -> EffectiveConfigComparison:
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        result = self._request("connections.get_effective_config", {"connection_id": connection_id})
        try:
            return effective_config_comparison_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid effective SSH configuration")

    def get_earlier_directives(self, host: str) -> Tuple[EarlierDirective, ...]:
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        if type(host) is not str or not host.strip():
            raise TypeError("host must be a non-empty string")
        result = self._request("connections.get_earlier_directives", {"host": host})
        try:
            return earlier_directives_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid earlier SSH directives")

    def get_inherited_auth(self, host: str) -> Tuple[EarlierDirective, ...]:
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        if type(host) is not str or not host.strip():
            raise TypeError("host must be a non-empty string")
        result = self._request("connections.get_inherited_auth", {"host": host})
        try:
            return earlier_directives_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid inherited authentication lines")

    def evaluate_ssh_config_draft(
        self, request: EvaluateSshConfigDraftRequest
    ) -> SshConfigDraftEvaluation:
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        from .transport.config_draft_codec import (
            evaluate_ssh_config_draft_request_to_wire,
            ssh_config_draft_evaluation_from_wire,
        )

        result = self._request(
            "connections.evaluate_ssh_config_draft",
            evaluate_ssh_config_draft_request_to_wire(request),
        )
        try:
            return ssh_config_draft_evaluation_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid SSH config draft evaluation")

    def evaluate_connection_edit(
        self, request: EvaluateConnectionEditRequest
    ) -> ConnectionEditEvaluation:
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        from .transport.config_draft_codec import (
            connection_edit_evaluation_from_wire,
            evaluate_connection_edit_request_to_wire,
        )

        result = self._request(
            "connections.evaluate_connection_edit",
            evaluate_connection_edit_request_to_wire(request),
        )
        try:
            return connection_edit_evaluation_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid connection edit evaluation")

    def open_draft_test_connection(
        self, request: EvaluateSshConfigDraftRequest
    ) -> ConnectionDetails:
        self._require_capability(Capability.SESSIONS_WRITE)
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        from .transport.config_draft_codec import evaluate_ssh_config_draft_request_to_wire

        result = self._request(
            "connections.open_draft_test",
            evaluate_ssh_config_draft_request_to_wire(request),
        )
        try:
            return connection_details_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid connection details")

    def list_config_conflicts(self) -> Tuple[ConfigConflict, ...]:
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        result = self._request("connections.list_config_conflicts", {})
        try:
            return config_conflicts_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid SSH config conflicts")

    def list_config_syntax_errors(self) -> Tuple[ConfigSyntaxError, ...]:
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        result = self._request("connections.list_config_syntax_errors", {})
        try:
            return config_syntax_errors_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid SSH config syntax errors")

    def check_unsaved_host(
        self, request: UnsavedHostCheckRequest
    ) -> UnsavedHostCheckResult:
        self._require_capability(Capability.CONNECTIONS_READ)
        if type(request) is not UnsavedHostCheckRequest:
            raise TypeError("request must be an UnsavedHostCheckRequest instance")
        result = self._request(
            "connections.check_unsaved_host",
            unsaved_host_check_request_to_wire(request),
        )
        try:
            return unsaved_host_check_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid destination check")

    def get_ssh_config_text(self, file: str = "") -> SshConfigText:
        """Load the daemon-selected active SSH config text for the raw
        editor, or (*file*) the text of a file it reads, named as
        ``SshConfigText.files`` listed it."""

        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        if type(file) is not str:
            raise TypeError("file must be a string")
        result = self._request(
            "connections.get_ssh_config_text", {"file": file} if file else {}
        )
        try:
            return ssh_config_text_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid SSH config text")

    def test_pre_command(
        self,
        command: str,
        timeout: int = 0,
        *,
        knock: str = "",
        hostname: str = "",
        port: int = 0,
        username: str = "",
    ) -> "PreCommandTestResult":
        """Run a pre-connection command once and report what happened.

        The command is sent rather than read from a saved connection: the
        editor offers Test while the user is still typing, and testing the
        stored value would answer a question they did not ask.
        """
        self._require_capability(Capability.CONNECTIONS_CONFIG_READ)
        result = self._request(
            "connections.test_pre_command",
            {
                "command": str(command),
                "knock": str(knock),
                "timeout": int(timeout),
                "hostname": str(hostname),
                "port": int(port),
                "username": str(username),
            },
        )
        return pre_command_test_result_from_wire(result)

    def run_pre_connect(self, connection_id: ConnectionId, scope_id: str) -> bool:
        """Run the connection's pre-connection steps before a frontend-owned
        launch (an embedded RDP tab): wake, knock or command. Returns whether
        the launch may proceed. Blocks while a woken host boots, so call it off
        the UI thread."""
        self._require_capability(Capability.SESSIONS_WRITE)
        result = self._request(
            "connections.run_pre_connect",
            {"connection_id": str(connection_id), "scope_id": str(scope_id)},
            # The daemon waits up to WAKE_TIMEOUT_SECONDS for a woken host,
            # then a knock or command may run with its own timeout.
            request_timeout=RUN_PRE_CONNECT_REQUEST_TIMEOUT,
        )
        if not isinstance(result, dict) or type(result.get("proceed")) is not bool:
            self._fail_protocol("The daemon returned an invalid pre-connect result")
        return result["proceed"]

    def prepare_external_terminal_launch(
        self, connection_id: ConnectionId
    ) -> ExternalTerminalLaunchSpec:
        self._require_capability(Capability.EXTERNAL_TERMINAL_LAUNCH)
        result = self._request(
            "connections.prepare_external_terminal_launch",
            {"connection_id": connection_id},
        )
        try:
            return external_terminal_launch_spec_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol(
                "The daemon returned an invalid external terminal launch spec"
            )

    def get_launch_command(
        self, connection_id: ConnectionId
    ) -> ExternalTerminalLaunchSpec:
        self._require_capability(Capability.EXTERNAL_TERMINAL_LAUNCH)
        result = self._request(
            "connections.get_launch_command",
            {"connection_id": connection_id},
        )
        try:
            return external_terminal_launch_spec_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid launch command")

    def save_ssh_config_text(self, request: SaveSshConfigTextRequest) -> SshConfigText:
        """Save raw SSH config text through the daemon's hardened write path."""

        self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        if type(request) is not SaveSshConfigTextRequest:
            raise TypeError("request must be a SaveSshConfigTextRequest instance")
        result = self._request(
            "connections.save_ssh_config_text",
            {
                "text": request.text,
                "expected_revision": request.expected_revision,
                **({"file": request.file} if request.file else {}),
            },
        )
        try:
            return ssh_config_text_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid SSH config text")

    def create_connection(self, request: CreateConnectionRequest) -> ConnectionMutationResult:
        self._require_write_compatibility("create connection")
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if request.config_patch:
            self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        result = self._request(
            "connections.create",
            create_connection_request_to_wire(request),
            mutation_connection_id=None,
        )
        try:
            from .transport.codec import connection_mutation_result_from_wire

            return connection_mutation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid connection details")

    def open_transient_connection(
        self, request: CreateConnectionRequest
    ) -> ConnectionDetails:
        self._require_capability(Capability.SESSIONS_WRITE)
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if request.config_patch:
            self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        result = self._request(
            "connections.open_transient",
            create_connection_request_to_wire(request),
        )
        try:
            return connection_details_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid connection details")

    def preview_asbru_import(self, source: str) -> AsbruImportPreview:
        self._require_capability(Capability.CONNECTIONS_WRITE)
        result = self._request(
            "connections.preview_asbru_import",
            {"source": source},
        )
        try:
            return asbru_import_preview_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid Ásbrú import preview")

    def import_asbru(self, request: AsbruImportRequest) -> AsbruImportResult:
        self._require_write_compatibility("import Ásbrú connections")
        self._require_capability(Capability.CONNECTIONS_WRITE)
        result = self._request(
            "connections.import_asbru",
            asbru_import_request_to_wire(request),
            mutation_connection_id=None,
        )
        try:
            return asbru_import_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid Ásbrú import result")

    def update_connection(
        self,
        connection_id: ConnectionId,
        request: UpdateConnectionRequest,
    ) -> ConnectionMutationResult:
        self._require_write_compatibility("update connection")
        self._require_capability(Capability.CONNECTIONS_WRITE)
        if request.config_patch:
            self._require_capability(Capability.CONNECTIONS_CONFIG_WRITE)
        result = self._request(
            "connections.update",
            {
                "connection_id": connection_id,
                "update": update_connection_request_to_wire(request),
            },
            mutation_connection_id=connection_id,
        )
        try:
            from .transport.codec import connection_mutation_result_from_wire

            return connection_mutation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid connection details")

    def duplicate_connection(self, connection_id: ConnectionId) -> ConnectionMutationResult:
        self._require_write_compatibility("duplicate connection")
        self._require_capability(Capability.CONNECTIONS_WRITE)
        result = self._request(
            "connections.duplicate",
            {"connection_id": connection_id},
            mutation_connection_id=None,
        )
        try:
            from .transport.codec import connection_mutation_result_from_wire

            return connection_mutation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid connection details")

    def delete_connection(self, request: DeleteConnectionRequest) -> DeleteConnectionResult:
        self._require_write_compatibility("delete connection")
        self._require_capability(Capability.CONNECTIONS_WRITE)
        result = self._request(
            "connections.delete",
            delete_connection_request_to_wire(request),
            mutation_connection_id=request.connection_id,
        )
        try:
            return delete_connection_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid delete result")

    def delete_connections(
        self, request: DeleteConnectionsRequest
    ) -> DeleteConnectionsResult:
        self._require_write_compatibility("delete connections")
        self._require_capability(Capability.CONNECTIONS_WRITE)
        result = self._request(
            "connections.delete_many",
            delete_connections_request_to_wire(request),
            mutation_connection_id=None,
        )
        try:
            return delete_connections_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid delete result")

    def store_connection_password(self, request: StoreConnectionPasswordRequest) -> bool:
        self._require_write_compatibility("store password")
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        payload = store_connection_password_request_to_wire(request)
        password = bytearray(request.password.encode("utf-8"))
        payload.pop("password", None)
        result = self._request(
            "connections.store_password",
            payload,
            mutation_connection_id=request.connection_id,
            mutation_description="store password",
            secret_input=password,
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid password store result")
        return result

    def set_session_connection_password(
        self,
        request: SetSessionConnectionPasswordRequest,
        password: bytearray,
    ) -> bool:
        self._require_write_compatibility("set session password")
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        if type(request) is not SetSessionConnectionPasswordRequest:
            raise TypeError("a session connection password request is required")
        if type(password) is not bytearray:
            raise TypeError("session password must be a bytearray")
        result = self._request(
            "connections.set_session_password",
            set_session_connection_password_request_to_wire(request),
            mutation_connection_id=request.connection_id,
            mutation_description="set session password",
            secret_input=password,
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid session password result")
        return result

    def clear_session_connection_password(
        self, request: SetSessionConnectionPasswordRequest
    ) -> bool:
        self._require_write_compatibility("clear session password")
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        if type(request) is not SetSessionConnectionPasswordRequest:
            raise TypeError("a session connection password request is required")
        result = self._request(
            "connections.clear_session_password",
            set_session_connection_password_request_to_wire(request),
            mutation_connection_id=request.connection_id,
            mutation_description="clear session password",
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid session password clear result")
        return result

    def has_connection_password(self, connection_id: ConnectionId) -> bool:
        self._require_capability(Capability.CONNECTIONS_SECRETS_STATUS_READ)
        result = self._request(
            "connections.has_password",
            {"connection_id": connection_id},
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid password status")
        return result

    def reveal_connection_password(self, connection_id: ConnectionId) -> bytearray:
        self._require_capability(Capability.CONNECTIONS_SECRETS_REVEAL)
        result = self._request(
            "connections.reveal_password",
            {"connection_id": connection_id},
            secret_response=True,
        )
        if type(result) is not bytearray:
            self._fail_protocol("The daemon returned an invalid password reveal")
        return result

    def delete_connection_password(self, request: DeleteConnectionPasswordRequest) -> bool:
        self._require_write_compatibility("delete password")
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        result = self._request(
            "connections.delete_password",
            delete_connection_password_request_to_wire(request),
            mutation_connection_id=request.connection_id,
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid password delete result")
        return result

    def store_key_passphrase(self, request: StoreKeyPassphraseRequest) -> bool:
        self._require_write_compatibility("store passphrase")
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        result = self._request(
            "connections.store_passphrase",
            store_key_passphrase_request_to_wire(request),
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid passphrase store result")
        return result

    def delete_key_passphrase(self, request: DeleteKeyPassphraseRequest) -> bool:
        self._require_write_compatibility("delete passphrase")
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        result = self._request(
            "connections.delete_passphrase",
            delete_key_passphrase_request_to_wire(request),
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid passphrase delete result")
        return result

    def has_key_passphrase(self, key_path: str) -> bool:
        self._require_capability(Capability.CONNECTIONS_SECRETS_STATUS_READ)
        result = self._request(
            "connections.has_passphrase",
            {"key_path": key_path},
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid passphrase status")
        return result

    def reveal_key_passphrase(self, key_path: str) -> bytearray:
        self._require_capability(Capability.CONNECTIONS_SECRETS_REVEAL)
        result = self._request(
            "connections.reveal_passphrase",
            {"key_path": key_path},
            secret_response=True,
        )
        if type(result) is not bytearray:
            self._fail_protocol("The daemon returned an invalid passphrase reveal")
        return result

    def update_connection_metadata(self, connection_id: ConnectionId, meta: Dict[str, Any]) -> bool:
        self._require_capability(Capability.CONNECTIONS_METADATA_WRITE)
        self._require_write_compatibility("update connection metadata")
        from .models.connections import UpdateConnectionMetadataRequest

        request = UpdateConnectionMetadataRequest(connection_id=connection_id, meta=meta)
        result = self._request(
            "connections.update_metadata",
            update_connection_metadata_request_to_wire(request),
            mutation_connection_id=connection_id,
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid metadata update result")
        return result

    def set_group_color(self, request: SetGroupColorRequest) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("group change")
        result = self._request(
            "groups.set_color",
            set_group_color_request_to_wire(request),
            mutation_description="group change",
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group change result")
        return result

    def place_group(self, request: PlaceGroupRequest) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("group change")
        result = self._request(
            "groups.place",
            place_group_request_to_wire(request),
            mutation_description="group change",
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group change result")
        return result

    def copy_connection_to_group(self, request: CopyConnectionToGroupRequest) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("group change")
        result = self._request(
            "groups.copy_connection",
            copy_connection_to_group_request_to_wire(request),
            mutation_description="group change",
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group change result")
        return result

    def remove_connection_from_group(self, request: RemoveConnectionFromGroupRequest) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("group change")
        result = self._request(
            "groups.remove_connection",
            remove_connection_from_group_request_to_wire(request),
            mutation_description="group change",
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group change result")
        return result

    def reorder_connection(self, request: ReorderConnectionRequest) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("group change")
        result = self._request(
            "groups.reorder_connection",
            reorder_connection_request_to_wire(request),
            mutation_description="group change",
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group change result")
        return result

    def move_connections(self, request: MoveConnectionsRequest) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("group change")
        result = self._request(
            "connections.move",
            move_connections_request_to_wire(request),
            mutation_description="group change",
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group change result")
        return result

    def set_connection_layout(self, request: SetConnectionLayoutRequest) -> int:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("group change")
        result = self._request(
            "connections.set_layout",
            set_connection_layout_request_to_wire(request),
            mutation_description="group change",
        )
        if type(result) is not int or isinstance(result, bool) or result < 0:
            self._fail_protocol("The daemon returned an invalid layout generation")
        return result

    def rename_tag(self, request: RenameTagRequest) -> int:
        self._require_capability(Capability.CONNECTIONS_METADATA_WRITE)
        self._require_write_compatibility("tag rename")
        result = self._request(
            "connections.metadata.rename_tag",
            rename_tag_request_to_wire(request),
            mutation_description="tag rename",
        )
        if type(result) is not int:
            self._fail_protocol("The daemon returned an invalid tag rename result")
        return result

    def add_tag_to_connections(self, request: AddTagToConnectionsRequest) -> int:
        self._require_capability(Capability.CONNECTIONS_METADATA_WRITE)
        self._require_write_compatibility("tag add")
        result = self._request(
            "connections.metadata.add_tag",
            add_tag_to_connections_request_to_wire(request),
            mutation_description="tag add",
        )
        if type(result) is not int:
            self._fail_protocol("The daemon returned an invalid tag add result")
        return result

    def assign_connection_to_group(self, connection_id: ConnectionId, group_id: str) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("assign connection to group")
        from .models.connections import AssignConnectionToGroupRequest

        request = AssignConnectionToGroupRequest(connection_id=connection_id, group_id=group_id)
        result = self._request(
            "connections.assign_to_group",
            assign_connection_to_group_request_to_wire(request),
            mutation_connection_id=connection_id,
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group assignment result")
        return result

    def create_group(self, name: str, parent_id: str = "", color: str = "") -> Optional[str]:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("create group")
        from .models.connections import CreateGroupRequest

        request = CreateGroupRequest(name=name, parent_id=parent_id, color=color)
        result = self._request(
            "connections.create_group",
            create_group_request_to_wire(request),
        )
        if result is not None and type(result) is not str:
            self._fail_protocol("The daemon returned an invalid group ID")
        return result

    def delete_group(self, group_id: str) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("delete group")
        from .models.connections import DeleteGroupRequest

        request = DeleteGroupRequest(group_id=group_id)
        result = self._request(
            "connections.delete_group",
            delete_group_request_to_wire(request),
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group delete result")
        return result

    def rename_group(self, group_id: str, new_name: str) -> bool:
        self._require_capability(Capability.CONNECTIONS_GROUPS)
        self._require_write_compatibility("rename group")
        from .models.connections import RenameGroupRequest

        request = RenameGroupRequest(group_id=group_id, new_name=new_name)
        result = self._request(
            "connections.rename_group",
            rename_group_request_to_wire(request),
        )
        if type(result) is not bool:
            self._fail_protocol("The daemon returned an invalid group rename result")
        return result

    def split_connection(self, request) -> ConnectionMutationResult:
        self._require_write_compatibility("split connection")
        self._require_capability(Capability.CONNECTIONS_SPLIT)
        result = self._request(
            "connections.split",
            split_connection_request_to_wire(request),
        )
        try:
            from .transport.codec import connection_mutation_result_from_wire

            return connection_mutation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid split result")

    def open_session(self, request: OpenSessionRequest) -> SessionSummary:
        self._require_capability(Capability.SESSIONS_WRITE)
        result = self._request(
            "sessions.open",
            open_session_request_to_wire(request),
            session_mutation=True,
        )
        try:
            return session_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid session summary")

    def list_sessions(self) -> List[SessionSummary]:
        self._require_capability(Capability.SESSIONS_READ)
        result = self._request("sessions.list", {})
        if type(result) is not list:
            self._fail_protocol("The daemon returned an invalid session list")
        try:
            return [session_summary_from_wire(item) for item in result]
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid session list")

    def check_terminal_forwards(
        self, request: CheckTerminalForwardsRequest
    ) -> List[TerminalForward]:
        self._require_capability(Capability.SESSIONS_READ)
        result = self._request(
            "sessions.check_forwards", check_terminal_forwards_request_to_wire(request)
        )
        try:
            if type(result) is not list:
                raise ValueError("a list is required")
            return [terminal_forward_from_wire(item) for item in result]
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid list of terminal forwards")

    def get_shared_login(self, connection_id: ConnectionId) -> SharedLogin:
        self._require_capability(Capability.SESSIONS_READ)
        result = self._request("sessions.shared_login", {"connection_id": connection_id})
        try:
            return shared_login_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid shared login")

    def get_daemon_status(self) -> DaemonStatus:
        self._require_capability(Capability.DAEMON_STATUS)
        result = self._request("daemon.status", {})
        try:
            return daemon_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid status snapshot")

    def get_daemon_diagnostics(self) -> DaemonDiagnostics:
        self._require_capability(Capability.DAEMON_STATUS)
        result = self._request("daemon.diagnostics", {})
        try:
            return daemon_diagnostics_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid diagnostics")

    def set_operation_mode(
        self, request: SetOperationModeRequest
    ) -> OperationModeResult:
        self._require_capability(Capability.OPERATION_MODE)
        result = self._request(
            "daemon.set_operation_mode",
            set_operation_mode_request_to_wire(request),
        )
        try:
            return operation_mode_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid operation mode result")

    def get_operation_mode(self) -> OperationModeResult:
        self._require_capability(Capability.OPERATION_MODE)
        result = self._request("daemon.get_operation_mode", {})
        try:
            return operation_mode_result_from_wire(result)
        except (TypeError, ValueError) as error:
            self._fail_protocol(
                "The daemon returned an invalid operation mode status: "
                f"{error}"
            )

    def set_daemon_log_level(self, request: SetDaemonLogLevelRequest) -> None:
        self._require_capability(Capability.DAEMON_CONTROL)
        self._request(
            "daemon.set_log_level",
            set_daemon_log_level_request_to_wire(request),
        )

    def stop_daemon(
        self,
        request: Optional[StopDaemonRequest] = None,
    ) -> DaemonStopResult:
        self._require_capability(Capability.DAEMON_CONTROL)
        payload = stop_daemon_request_to_wire(request or StopDaemonRequest())
        result = self._request("daemon.stop", payload)
        try:
            return daemon_stop_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid stop result")

    def restart_daemon(
        self,
        request: Optional[RestartDaemonRequest] = None,
    ) -> DaemonStopResult:
        self._require_capability(Capability.DAEMON_CONTROL)
        payload = restart_daemon_request_to_wire(request or RestartDaemonRequest())
        result = self._request("daemon.restart", payload)
        try:
            return daemon_stop_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid restart result")

    def get_session(self, session_id: SessionId) -> SessionSummary:
        self._require_capability(Capability.SESSIONS_READ)
        result = self._request("sessions.get", {"session_id": session_id})
        try:
            return session_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid session summary")

    def attach_session(self, request: AttachSessionRequest) -> AttachSessionResult:
        self._require_capability(Capability.SESSIONS_WRITE)
        result = self._request(
            "sessions.attach",
            attach_session_request_to_wire(request),
        )
        try:
            return attach_session_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid attachment")

    def detach_session(self, request: DetachSessionRequest) -> None:
        self._require_capability(Capability.SESSIONS_WRITE)
        result = self._request(
            "sessions.detach",
            detach_session_request_to_wire(request),
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid detach result")

    def close_session(self, request: CloseSessionRequest) -> None:
        self._require_capability(Capability.SESSIONS_WRITE)
        result = self._request(
            "sessions.close",
            close_session_request_to_wire(request),
            mutation_session_id=request.session_id,
            session_mutation=True,
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid close result")

    # -- SFTP services --------------------------------------------------
    def list_sftp_services(self) -> List[SftpServiceSummary]:
        self._require_capability(Capability.SFTP_READ)
        result = self._request("sftp.list_services", {})
        if type(result) is not list:
            self._fail_protocol("The daemon returned an invalid SFTP service list")
        try:
            return [sftp_service_summary_from_wire(item) for item in result]
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid SFTP service list")

    def get_sftp_service(self, service_id: SftpServiceId) -> SftpServiceSummary:
        self._require_capability(Capability.SFTP_READ)
        result = self._request("sftp.get_service", {"service_id": service_id})
        try:
            return sftp_service_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid SFTP service summary")

    def open_sftp(self, request: OpenSftpRequest) -> SftpServiceSummary:
        self._require_capability(Capability.SFTP_WRITE)
        result = self._request(
            "sftp.open",
            open_sftp_request_to_wire(request),
            session_mutation=True,
        )
        try:
            return sftp_service_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid SFTP service summary")

    def attach_sftp(self, request: AttachSftpRequest) -> SftpServiceSummary:
        self._require_capability(Capability.SFTP_WRITE)
        result = self._request("sftp.attach", attach_sftp_request_to_wire(request))
        try:
            return sftp_service_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid SFTP service summary")

    def detach_sftp(self, service_id: SftpServiceId) -> None:
        self._require_capability(Capability.SFTP_WRITE)
        result = self._request("sftp.detach", {"service_id": service_id})
        if result is not None:
            self._fail_protocol("The daemon returned an invalid SFTP detach result")

    def close_sftp(self, request: CloseSftpRequest) -> None:
        self._require_capability(Capability.SFTP_WRITE)
        result = self._request(
            "sftp.close",
            close_sftp_request_to_wire(request),
            mutation_session_id=SessionId(str(request.service_id)),
            session_mutation=True,
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid SFTP close result")

    def sftp_list_directory(self, request: ListDirectoryRequest) -> ListDirectoryResult:
        self._require_capability(Capability.SFTP_READ)
        result = self._request("sftp.list", list_directory_request_to_wire(request))
        try:
            return list_directory_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid directory listing")

    def sftp_stat(self, request: SftpPathRequest) -> RemoteFileEntry:
        self._require_capability(Capability.SFTP_METADATA)
        result = self._request("sftp.stat", sftp_path_request_to_wire(request))
        try:
            return remote_file_entry_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid file entry")

    def sftp_directory_size(
        self,
        request: SftpDirectorySizeRequest,
    ) -> Any:
        self._require_capability(Capability.SFTP_READ)
        result = self._request(
            "sftp.directory_size",
            sftp_directory_size_request_to_wire(request),
        )
        try:
            return operation_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid directory size operation")

    def sftp_lstat(self, request: SftpPathRequest) -> RemoteFileEntry:
        self._require_capability(Capability.SFTP_METADATA)
        result = self._request("sftp.lstat", sftp_path_request_to_wire(request))
        try:
            return remote_file_entry_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid file entry")

    def sftp_realpath(self, request: SftpPathRequest) -> str:
        self._require_capability(Capability.SFTP_METADATA)
        result = self._request("sftp.realpath", sftp_path_request_to_wire(request))
        if type(result) is not dict or type(result.get("path")) is not str:
            self._fail_protocol("The daemon returned an invalid realpath result")
        return result["path"]

    def sftp_filesystem_usage(self, request: SftpPathRequest) -> SftpFilesystemUsage:
        self._require_capability(Capability.SFTP_METADATA)
        result = self._request("sftp.filesystem_usage", sftp_path_request_to_wire(request))
        try:
            return sftp_filesystem_usage_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid filesystem usage result")

    def sftp_resolve_ids(self, request: SftpResolveIdsRequest) -> SftpIdNames:
        self._require_capability(Capability.SFTP_METADATA)
        result = self._request("sftp.resolve_ids", sftp_resolve_ids_request_to_wire(request))
        try:
            names = sftp_id_names_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid id names")
        if names.uids != request.uids or names.gids != request.gids:
            self._fail_protocol("The daemon returned names for other ids")
        return names

    def sftp_readlink(self, request: SftpPathRequest) -> str:
        self._require_capability(Capability.SFTP_METADATA)
        result = self._request("sftp.readlink", sftp_path_request_to_wire(request))
        if type(result) is not dict or type(result.get("path")) is not str:
            self._fail_protocol("The daemon returned an invalid readlink result")
        return result["path"]

    def sftp_read_file(self, request: SftpReadFileRequest) -> SftpReadFileResult:
        self._require_capability(Capability.SFTP_READ)
        if request.access is SftpFileAccess.SUDO:
            self._require_capability(Capability.SFTP_PRIVILEGED_FILE)
        result = self._request("sftp.read_file", sftp_read_file_request_to_wire(request))
        try:
            return sftp_read_file_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid file read result")

    def sftp_replace_file(self, request: SftpReplaceFileRequest) -> SftpReplaceFileResult:
        self._require_capability(Capability.SFTP_MUTATE)
        if request.access is SftpFileAccess.SUDO:
            self._require_capability(Capability.SFTP_PRIVILEGED_FILE)
        result = self._request(
            "sftp.replace_file",
            sftp_replace_file_request_to_wire(request),
            mutation_description="file save",
        )
        try:
            return sftp_replace_file_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid file replacement result")

    def sftp_create_file(self, request: SftpCreateFileRequest) -> SftpCreateFileResult:
        self._require_capability(Capability.SFTP_MUTATE)
        result = self._request("sftp.create_file", sftp_create_file_request_to_wire(request))
        try:
            return sftp_create_file_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid file creation result")

    def sftp_mkdir(self, request: SftpPathRequest) -> None:
        self._require_capability(Capability.SFTP_MUTATE)
        result = self._request("sftp.mkdir", sftp_path_request_to_wire(request))
        if result is not None:
            self._fail_protocol("The daemon returned an invalid mkdir result")

    def sftp_copy(self, request: SftpCopyRequest) -> Any:
        self._require_capability(Capability.SFTP_MUTATE)
        if request.runs_as_operation:
            self._require_write_compatibility(
                "recursive copy" if request.recursive else "copy"
            )
        result = self._request("sftp.copy", sftp_copy_request_to_wire(request))
        if request.runs_as_operation:
            try:
                return operation_summary_from_wire(result)
            except (TypeError, ValueError):
                self._fail_protocol("The daemon returned an invalid SFTP copy operation")
        if result is not None:
            self._fail_protocol("The daemon returned an invalid SFTP copy result")

    def sftp_rmdir(self, request: SftpPathRequest) -> None:
        self._require_capability(Capability.SFTP_MUTATE)
        result = self._request("sftp.rmdir", sftp_path_request_to_wire(request))
        if result is not None:
            self._fail_protocol("The daemon returned an invalid rmdir result")

    def sftp_remove(self, request: SftpPathRequest) -> Any:
        self._require_capability(Capability.SFTP_MUTATE)
        if request.recursive:
            self._require_write_compatibility("recursive removal")
        if request.paths:
            self._require_write_compatibility("multi-path removal")
        result = self._request("sftp.remove", sftp_path_request_to_wire(request))
        if request.recursive:
            try:
                return operation_summary_from_wire(result)
            except (TypeError, ValueError):
                self._fail_protocol("The daemon returned an invalid remove operation")
        if request.paths:
            try:
                return sftp_remove_result_from_wire(result)
            except (TypeError, ValueError):
                self._fail_protocol("The daemon returned an invalid remove result")
        if result is not None:
            self._fail_protocol("The daemon returned an invalid remove result")

    def sftp_rename(self, request: SftpRenameRequest) -> None:
        self._require_capability(Capability.SFTP_MUTATE)
        result = self._request("sftp.rename", sftp_rename_request_to_wire(request))
        if result is not None:
            self._fail_protocol("The daemon returned an invalid rename result")

    def sftp_chmod(self, request: SftpChmodRequest) -> None:
        self._require_capability(Capability.SFTP_MUTATE)
        result = self._request("sftp.chmod", sftp_chmod_request_to_wire(request))
        if result is not None:
            self._fail_protocol("The daemon returned an invalid chmod result")

    def sftp_symlink(self, request: SftpSymlinkRequest) -> None:
        self._require_capability(Capability.SFTP_MUTATE)
        result = self._request("sftp.symlink", sftp_symlink_request_to_wire(request))
        if result is not None:
            self._fail_protocol("The daemon returned an invalid symlink result")

    # -- transfers --------------------------------------------------------
    def list_transfers(self) -> List[TransferSummary]:
        self._require_capability(Capability.TRANSFERS_READ)
        result = self._request("transfers.list", {})
        if type(result) is not list:
            self._fail_protocol("The daemon returned an invalid transfer list")
        try:
            return [transfer_summary_from_wire(item) for item in result]
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid transfer list")

    def get_transfer(self, transfer_id: TransferId) -> TransferSummary:
        self._require_capability(Capability.TRANSFERS_READ)
        result = self._request("transfers.get", {"transfer_id": transfer_id})
        try:
            return transfer_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid transfer summary")

    def start_transfer(self, request: StartTransferRequest) -> TransferSummary:
        self._require_capability(Capability.TRANSFERS_WRITE)
        result = self._request(
            "transfers.start",
            start_transfer_request_to_wire(request),
            session_mutation=True,
        )
        try:
            return transfer_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid transfer summary")

    def start_scp_transfer(self, request: StartScpTransferRequest) -> TransferSummary:
        self._require_capability(Capability.TRANSFERS_SCP)
        result = self._request(
            "transfers.scp.start",
            scp_transfer_request_to_wire(request),
            session_mutation=True,
        )
        try:
            return transfer_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid SCP transfer summary")

    def start_transfer_batch(self, request: StartTransferBatchRequest) -> TransferSummary:
        self._require_capability(Capability.TRANSFERS_BATCH)
        result = self._request(
            "transfers.batch.start",
            start_transfer_batch_request_to_wire(request),
            session_mutation=True,
        )
        try:
            summary = transfer_summary_from_wire(result)
        except (TypeError, ValueError):
            summary = None
        if summary is None or summary.items_total is None:
            self._fail_protocol("The daemon returned an invalid batch transfer summary")
        return summary

    def cancel_transfer(self, request: CancelTransferRequest) -> None:
        self._require_capability(Capability.TRANSFERS_WRITE)
        result = self._request(
            "transfers.cancel",
            cancel_transfer_request_to_wire(request),
            session_mutation=True,
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid cancel result")

    # -- forwards -----------------------------------------------------
    def list_forwards(self) -> List[ForwardSummary]:
        self._require_capability(Capability.FORWARDS_READ)
        result = self._request("forwards.list", {})
        if type(result) is not list:
            self._fail_protocol("The daemon returned an invalid forward list")
        try:
            return [forward_summary_from_wire(item) for item in result]
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid forward list")

    def get_forward(self, forward_id: ForwardId) -> ForwardSummary:
        self._require_capability(Capability.FORWARDS_READ)
        result = self._request("forwards.get", {"forward_id": forward_id})
        try:
            return forward_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid forward summary")

    def open_forward(self, request: OpenForwardRequest) -> ForwardSummary:
        self._require_capability(Capability.FORWARDS_WRITE)
        result = self._request(
            "forwards.open",
            open_forward_request_to_wire(request),
            session_mutation=True,
        )
        try:
            return forward_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid forward summary")

    def close_forward(self, request: CloseForwardRequest) -> None:
        self._require_capability(Capability.FORWARDS_WRITE)
        result = self._request(
            "forwards.close",
            close_forward_request_to_wire(request),
            mutation_session_id=SessionId(str(request.forward_id)),
            session_mutation=True,
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid forward close result")

    def claim_forward(self, request: ClaimForwardRequest) -> ForwardSummary:
        """Claim ownership of an orphaned forward.

        A forward becomes orphaned when its originating client disconnects.
        Any subsequent client may call ``claim_forward`` to become the new
        owner, after which it can close or mutate the forward.
        """
        self._require_capability(Capability.FORWARDS_WRITE)
        result = self._request(
            "forwards.claim",
            claim_forward_request_to_wire(request),
        )
        try:
            return forward_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid forward claim result")

    # -- known hosts ---------------------------------------------------
    def list_known_hosts(self) -> KnownHostsSnapshot:
        self._require_capability(Capability.KNOWN_HOSTS_READ)
        result = self._request("known_hosts.list", {})
        try:
            return known_hosts_snapshot_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid known-hosts snapshot")

    def remove_known_host_entries(
        self,
        request: RemoveKnownHostEntriesRequest,
    ) -> KnownHostsMutationResult:
        self._require_capability(Capability.KNOWN_HOSTS_WRITE)
        self._require_write_compatibility("remove known hosts")
        result = self._request(
            "known_hosts.remove",
            remove_known_host_entries_request_to_wire(request),
            mutation_description="known-hosts removal",
        )
        try:
            return known_hosts_mutation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid known-hosts mutation result")

    # -- SSH keys ------------------------------------------------------
    def list_keys(self, request: ListKeysRequest) -> KeyList:
        self._require_capability(Capability.KEYS_READ)
        result = self._request("keys.list", list_keys_request_to_wire(request))
        try:
            return key_list_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid key list")

    def delete_key(self, request: DeleteKeyRequest) -> DeleteKeyResult:
        self._require_capability(Capability.KEYS_WRITE)
        self._require_write_compatibility("delete SSH key")
        result = self._request(
            "keys.delete",
            delete_key_request_to_wire(request),
            mutation_description="SSH key deletion",
        )
        try:
            return delete_key_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid key deletion result")

    def read_public_key(self, request: ReadPublicKeyRequest) -> PublicKeyResult:
        self._require_capability(Capability.KEYS_READ)
        result = self._request(
            "keys.get_public",
            read_public_key_request_to_wire(request),
        )
        try:
            return public_key_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid public key result")

    def generate_key(self, request: GenerateKeyRequest) -> GenerateKeyResult:
        self._require_capability(Capability.KEYS_WRITE)
        self._require_write_compatibility("generate SSH key")
        result = self._request(
            "keys.generate",
            generate_key_request_to_wire(request),
            mutation_description="SSH key generation",
            request_timeout=KEY_GENERATION_REQUEST_TIMEOUT,
        )
        try:
            return generate_key_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid key generation result")

    def verify_key_passphrase(
        self,
        request: VerifyKeyPassphraseRequest,
    ) -> VerifyKeyPassphraseResult:
        self._require_capability(Capability.KEYS_WRITE)
        self._require_write_compatibility("verify SSH key passphrase")
        result = self._request(
            "keys.verify_passphrase",
            verify_key_passphrase_request_to_wire(request),
        )
        try:
            return verify_key_passphrase_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol(
                "The daemon returned an invalid key passphrase verification result"
            )

    # -- SSH overrides ----------------------------------------------------

    def get_global_ssh_overrides(self):

        self._require_capability(Capability.SSH_OVERRIDES_READ)
        result = self._request("ssh_overrides.get", {})
        try:
            from sshpilot.api.transport.codec import global_ssh_overrides_from_wire

            return global_ssh_overrides_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid SSH overrides")

    def update_global_ssh_overrides(self, request):
        from sshpilot.api.models.settings import UpdateGlobalSshOverridesRequest

        self._require_capability(Capability.SSH_OVERRIDES_WRITE)
        if type(request) is not UpdateGlobalSshOverridesRequest:
            raise TypeError("an UpdateGlobalSshOverridesRequest is required")
        from sshpilot.api.transport.codec import (
            update_global_ssh_overrides_request_to_wire,
            global_ssh_overrides_from_wire,
        )

        result = self._request(
            "ssh_overrides.update",
            update_global_ssh_overrides_request_to_wire(request),
        )
        try:
            return global_ssh_overrides_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid SSH overrides")

    def reset_global_ssh_overrides(self, expected_revision=None):
        self._require_capability(Capability.SSH_OVERRIDES_WRITE)
        params = {}
        if expected_revision is not None:
            params["expected_revision"] = expected_revision
        result = self._request("ssh_overrides.reset", params)
        try:
            from sshpilot.api.transport.codec import global_ssh_overrides_from_wire

            return global_ssh_overrides_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid SSH overrides")

    # -- login profiles ------------------------------------------------------

    def _login_profile_write(self, method, payload, decode, description, *, secret_input=None):
        self._require_write_compatibility(description)
        self._require_capability(Capability.LOGIN_PROFILES_WRITE)
        kwargs = {"mutation_description": description}
        if secret_input is not None:
            kwargs["secret_input"] = secret_input
        result = self._request(method, payload, **kwargs)
        try:
            return decode(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid login profile result")

    @staticmethod
    def _decode_bool(result):
        if type(result) is not bool:
            raise ValueError("expected a boolean result")
        return result

    def get_login_profiles(self):
        from sshpilot.api.transport.login_profile_codec import (
            login_profile_snapshot_from_wire,
        )

        self._require_capability(Capability.LOGIN_PROFILES_READ)
        result = self._request("login_profiles.get", {})
        try:
            return login_profile_snapshot_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid login profile snapshot")

    def preview_login_profile_assignment(self, request):
        from sshpilot.api.transport.login_profile_codec import (
            login_profile_assignment_previews_from_wire,
            preview_login_profile_assignment_request_to_wire,
        )

        self._require_capability(Capability.LOGIN_PROFILES_READ)
        result = self._request(
            "login_profiles.preview_assignment",
            preview_login_profile_assignment_request_to_wire(request),
        )
        try:
            return login_profile_assignment_previews_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid assignment preview")

    def preview_login_profile_update(self, request):
        from sshpilot.api.transport.login_profile_codec import (
            login_profile_update_preview_from_wire,
            preview_login_profile_update_request_to_wire,
        )

        self._require_capability(Capability.LOGIN_PROFILES_READ)
        result = self._request(
            "login_profiles.preview_update",
            preview_login_profile_update_request_to_wire(request),
        )
        try:
            return login_profile_update_preview_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid profile update preview")

    def create_login_profile(self, request):
        from sshpilot.api.transport import login_profile_codec as codec

        return self._login_profile_write(
            "login_profiles.create",
            codec.create_login_profile_request_to_wire(request),
            codec.login_profile_summary_from_wire,
            "create login profile",
        )

    def update_login_profile(self, request):
        from sshpilot.api.transport import login_profile_codec as codec

        return self._login_profile_write(
            "login_profiles.update",
            codec.update_login_profile_request_to_wire(request),
            codec.login_profile_summary_from_wire,
            "update login profile",
        )

    def delete_login_profile(self, request):
        from sshpilot.api.transport import login_profile_codec as codec

        return self._login_profile_write(
            "login_profiles.delete",
            codec.delete_login_profile_request_to_wire(request),
            codec.delete_login_profile_result_from_wire,
            "delete login profile",
        )

    def assign_login_profile(self, request):
        from sshpilot.api.transport import login_profile_codec as codec

        return self._login_profile_write(
            "login_profiles.assign",
            codec.assign_login_profile_request_to_wire(request),
            self._decode_bool,
            "assign login profile",
        )

    def set_group_login_profile(self, request):
        from sshpilot.api.transport import login_profile_codec as codec

        return self._login_profile_write(
            "login_profiles.set_group",
            codec.set_group_login_profile_request_to_wire(request),
            self._decode_bool,
            "set group login profile",
        )

    def set_login_profile_secret(self, request, secret=None):
        from sshpilot.api.models.login_profiles import SetLoginProfileSecretRequest
        from sshpilot.api.transport import login_profile_codec as codec

        if type(request) is not SetLoginProfileSecretRequest:
            raise TypeError("a SetLoginProfileSecretRequest is required")
        if request.clear:
            if secret:
                raise ValueError("a cleared secret takes no secret input")
            secret_input = None
        else:
            if type(secret) is not bytearray or not secret:
                raise ValueError("a non-empty bytearray secret is required")
            secret_input = secret
        return self._login_profile_write(
            "login_profiles.clear_secret" if request.clear else "login_profiles.set_secret",
            codec.set_login_profile_secret_request_to_wire(request),
            self._decode_bool,
            "set login profile secret",
            secret_input=secret_input,
        )

    # ------------------------------------------------------------------
    # Secret backend management (daemon-owned)
    # ------------------------------------------------------------------

    def get_secret_configuration(self):
        """The current ``secrets.*`` configuration snapshot."""
        self._require_capability(Capability.SECRETS_READ)
        result = self._request("secrets.configuration.get", {})
        try:
            from sshpilot.api.transport.codec import secret_configuration_from_wire

            return secret_configuration_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret configuration")

    def update_secret_configuration(self, request):
        from sshpilot.api.models.secrets import UpdateSecretConfigurationRequest

        self._require_capability(Capability.SECRETS_WRITE)
        if type(request) is not UpdateSecretConfigurationRequest:
            raise TypeError("an UpdateSecretConfigurationRequest is required")
        from sshpilot.api.transport.codec import (
            update_secret_configuration_request_to_wire,
            secret_configuration_from_wire,
        )

        result = self._request(
            "secrets.configuration.update",
            update_secret_configuration_request_to_wire(request),
        )
        try:
            return secret_configuration_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret configuration")

    def get_secret_backends(self):
        """The backend registry (metadata only — never secret values)."""
        self._require_capability(Capability.SECRETS_READ)
        result = self._request("secrets.backends.get", {})
        try:
            from sshpilot.api.transport.codec import secret_backend_registry_from_wire

            return secret_backend_registry_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret backend registry")

    def get_secret_state(self):
        """The current backend selection / lock state (metadata only)."""
        self._require_capability(Capability.SECRETS_READ)
        result = self._request("secrets.state.get", {})
        try:
            from sshpilot.api.transport.codec import secret_backend_state_from_wire

            return secret_backend_state_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret backend state")

    def update_secret_selection(self, backend: str, *, expected_revision=None):
        self._require_capability(Capability.SECRETS_WRITE)
        params = {"backend": backend}
        if expected_revision:
            params["expected_revision"] = expected_revision
        result = self._request("secrets.selection.update", params)
        try:
            from sshpilot.api.transport.codec import secret_backend_state_from_wire

            return secret_backend_state_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret backend state")

    def unlock_secrets(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request(
            "secrets.unlock", {}, request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT
        )
        try:
            from sshpilot.api.transport.codec import secret_unlock_result_from_wire

            return secret_unlock_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret unlock result")

    def lock_secrets(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.lock", {})
        try:
            from sshpilot.api.transport.codec import secret_backend_state_from_wire

            return secret_backend_state_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret backend state")

    def bitwarden_status(self, *, force_refresh: bool = False):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.bitwarden.status", {"force_refresh": bool(force_refresh)})
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def bitwarden_configure_server(self, url: str):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.bitwarden.configure_server", {"url": url or ""})
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def bitwarden_login(self, email: str, *, twofa_method=None):
        self._require_capability(Capability.SECRETS_OPERATE)
        params = {"email": email or ""}
        if twofa_method:
            params["twofa_method"] = twofa_method
        result = self._request(
            "secrets.bitwarden.login",
            params,
            request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def bitwarden_api_key_login(self, client_id: str):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request(
            "secrets.bitwarden.api_key_login",
            {"client_id": client_id or ""},
            request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def bitwarden_sso_login(self, identifier: Optional[str] = None):
        self._require_capability(Capability.SECRETS_OPERATE)
        params = {}
        if identifier:
            params["identifier"] = identifier
        result = self._request(
            "secrets.bitwarden.sso_login",
            params,
            request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def bitwarden_unlock(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request(
            "secrets.bitwarden.unlock",
            {},
            request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def bitwarden_sync(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.bitwarden.sync", {})
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def bitwarden_lock(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.bitwarden.lock", {})
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def bitwarden_logout(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.bitwarden.logout", {})
        try:
            from sshpilot.api.transport.codec import bitwarden_status_from_wire

            return bitwarden_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid Bitwarden status")

    def rbw_status(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.rbw.status", {})
        try:
            from sshpilot.api.transport.codec import rbw_status_from_wire

            return rbw_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid rbw status")

    def rbw_configure(self, email: str, base_url: str):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request(
            "secrets.rbw.configure", {"email": email or "", "base_url": base_url or ""}
        )
        try:
            from sshpilot.api.transport.codec import rbw_status_from_wire

            return rbw_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid rbw status")

    def rbw_unlock(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request(
            "secrets.rbw.unlock", {}, request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT
        )
        try:
            from sshpilot.api.transport.codec import rbw_status_from_wire

            return rbw_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid rbw status")

    def rbw_sync(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.rbw.sync", {})
        try:
            from sshpilot.api.transport.codec import rbw_status_from_wire

            return rbw_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid rbw status")

    def rbw_lock(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.rbw.lock", {})
        try:
            from sshpilot.api.transport.codec import rbw_status_from_wire

            return rbw_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid rbw status")

    def keepassxc_create_database(self, path: str, *, keyfile=None):
        """Create a new KeePass database. The daemon prompts for the password."""
        self._require_capability(Capability.SECRETS_OPERATE)
        params = {"path": path or ""}
        if keyfile:
            params["keyfile"] = keyfile
        result = self._request(
            "secrets.keepassxc.create_database",
            params,
            request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import secret_operation_result_from_wire

            return secret_operation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid KeePass result")

    def keepassxc_unlock(self):
        """Unlock the selected KeePass database. The daemon prompts for the password."""
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request(
            "secrets.keepassxc.unlock",
            {},
            request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import secret_operation_result_from_wire

            return secret_operation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid KeePass result")

    def keepassxc_lock(self):
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.keepassxc.lock", {})
        try:
            from sshpilot.api.transport.codec import secret_operation_result_from_wire

            return secret_operation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid KeePass result")

    def remember_master_password(self):
        """Save the selected vault's master password in the OS keyring."""
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request(
            "secrets.remember_master_password",
            {},
            request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import secret_operation_result_from_wire

            return secret_operation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret operation result")

    def forget_master_password(self):
        """Remove the selected vault's master password from the OS keyring."""
        self._require_capability(Capability.SECRETS_OPERATE)
        result = self._request("secrets.forget_master_password", {})
        try:
            from sshpilot.api.transport.codec import secret_operation_result_from_wire

            return secret_operation_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret operation result")

    def export_secret_backup(
        self, *, destination: str, connection_ids=None, options=None, mirror_logins: bool = False
    ):
        """Export a secret backup. Runs inside the daemon; returns counts/warnings only."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        params = {
            "destination": destination,
            "connection_ids": list(connection_ids or []),
            "options": dict(options or {}),
            "mirror_logins": bool(mirror_logins),
        }
        result = self._request(
            "secrets.transfer.export",
            params,
            request_timeout=SECRET_TRANSFER_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import secret_transfer_result_from_wire

            return secret_transfer_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret transfer result")

    def import_secret_backup(self, *, source: str, options=None):
        """Import a secret backup. Runs inside the daemon; returns counts/warnings only."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        result = self._request(
            "secrets.transfer.import",
            {"source": source, "options": dict(options or {})},
            request_timeout=SECRET_TRANSFER_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import secret_transfer_result_from_wire

            return secret_transfer_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret transfer result")

    def preview_backup(self, *, source: str):
        """Inspect a backup file: kind, encryption flag, included categories.

        Metadata only — no decrypted value is ever returned."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        result = self._request(
            "secrets.transfer.preview",
            {"source": source},
            request_timeout=SECRET_INTERACTION_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import secret_transfer_preview_from_wire

            return secret_transfer_preview_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid backup preview")

    def preview_bitwarden_backup(self, *, entry_id: str):
        """Inspect one Bitwarden backup note: included categories (metadata only)."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        result = self._request("secrets.transfer.preview_bitwarden", {"entry_id": entry_id})
        try:
            from sshpilot.api.transport.codec import secret_transfer_preview_from_wire

            return secret_transfer_preview_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid Bitwarden preview")

    def preview_ssh_backup(self, *, connection_id: str, remote_dir: str, entry_id: str):
        """Inspect one SSH-stored backup: included categories (metadata only)."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        result = self._request(
            "secrets.transfer.preview_ssh",
            {
                "connection_id": connection_id,
                "remote_dir": remote_dir,
                "entry_id": entry_id,
            },
        )
        try:
            from sshpilot.api.transport.codec import secret_transfer_preview_from_wire

            return secret_transfer_preview_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid SSH preview")

    def list_bitwarden_backups(self):
        """List Bitwarden backup-note metadata (id/name/date only)."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        result = self._request("secrets.transfer.list_bitwarden", {})
        if not isinstance(result, list):
            self._fail_protocol("The daemon returned an invalid Bitwarden backup list")
        return result

    def import_bitwarden_backup(self, *, entry_id: str, options=None):
        """Import a Bitwarden backup note. Runs inside the daemon."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        result = self._request(
            "secrets.transfer.import_bitwarden",
            {"entry_id": entry_id, "options": dict(options or {})},
            request_timeout=SECRET_TRANSFER_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import secret_transfer_result_from_wire

            return secret_transfer_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret transfer result")

    def list_ssh_backups(self, *, connection_id: str, remote_dir: str):
        """List sshPilot backups on an SSH server. Metadata only."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        result = self._request(
            "secrets.transfer.list_ssh",
            {"connection_id": connection_id, "remote_dir": remote_dir},
        )
        if not isinstance(result, list):
            self._fail_protocol("The daemon returned an invalid SSH backup list")
        return result

    def import_ssh_backup(
        self, *, connection_id: str, remote_dir: str, entry_id: str, options=None
    ):
        """Import one SSH-stored backup. Runs inside the daemon."""
        self._require_capability(Capability.SECRETS_TRANSFER)
        result = self._request(
            "secrets.transfer.import_ssh",
            {
                "connection_id": connection_id,
                "remote_dir": remote_dir,
                "entry_id": entry_id,
                "options": dict(options or {}),
            },
            request_timeout=SECRET_TRANSFER_REQUEST_TIMEOUT,
        )
        try:
            from sshpilot.api.transport.codec import secret_transfer_result_from_wire

            return secret_transfer_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid secret transfer result")

    def send_terminal_input(self, request: TerminalInput) -> None:
        self._require_capability(Capability.TERMINAL_INPUT)
        if type(request) is not TerminalInput:
            raise TypeError("terminal input request is required")
        with self._state_lock:
            input_sequence = self._terminal_input_sequences.get(
                request.session_id,
                0,
            )
            self._terminal_input_sequences[request.session_id] = input_sequence + 1
        frame = encode_binary_frame(
            encode_terminal_payload(
                TerminalFrame(
                    kind=TerminalFrameKind.INPUT,
                    session_id=request.session_id,
                    attachment_id=request.attachment_id,
                    sequence=input_sequence,
                    data=request.data,
                )
            )
        )
        with self._send_lock:
            with self._state_lock:
                transport = self._socket
                if self._closed or transport is None:
                    raise self._closed_error()
            try:
                transport.sendall(frame)
            except OSError:
                self._fail_transport(
                    SshPilotError(
                        ErrorCode.TRANSPORT_CLOSED,
                        "The daemon transport failed",
                        retryable=True,
                        session_id=request.session_id,
                    )
                )
                raise self._closed_error() from None

    def acknowledge_terminal_output(self, request: TerminalOutputAck) -> None:
        """Tell the daemon this attachment has displayed output up to a sequence.

        Fire-and-forget binary frame; only meaningful for an attachment opened
        with ``flow_control``. The daemon ignores stale or unknown attachments.
        """
        self._require_capability(Capability.TERMINAL_FLOW_CONTROL)
        if type(request) is not TerminalOutputAck:
            raise TypeError("terminal output acknowledgement is required")
        frame = encode_binary_frame(
            encode_terminal_payload(
                TerminalFrame(
                    kind=TerminalFrameKind.ACK,
                    session_id=request.session_id,
                    attachment_id=request.attachment_id,
                    sequence=request.sequence,
                )
            )
        )
        with self._send_lock:
            with self._state_lock:
                transport = self._socket
                if self._closed or transport is None:
                    raise self._closed_error()
            try:
                transport.sendall(frame)
            except OSError:
                self._fail_transport(
                    SshPilotError(
                        ErrorCode.TRANSPORT_CLOSED,
                        "The daemon transport failed",
                        retryable=True,
                        session_id=request.session_id,
                    )
                )
                raise self._closed_error() from None

    def get_terminal_input_status(
        self,
        request: TerminalInputStatusRequest,
    ) -> TerminalInputStatus:
        self._require_capability(Capability.TERMINAL_INPUT)
        result = self._request(
            "terminal.input_status",
            terminal_input_status_request_to_wire(request),
        )
        try:
            return terminal_input_status_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid terminal input status")

    def broadcast_terminal_input(self, request: BroadcastTerminalInputRequest) -> None:
        self._require_capability(Capability.TERMINAL_INPUT)
        if type(request) is not BroadcastTerminalInputRequest:
            raise TypeError("a BroadcastTerminalInputRequest is required")
        result = self._request(
            "terminal.broadcast_input",
            broadcast_terminal_input_request_to_wire(request),
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid terminal broadcast result")

    def resize_terminal(self, request: ResizeTerminalRequest) -> None:
        self._require_capability(Capability.TERMINAL_RESIZE)
        result = self._request(
            "terminal.resize",
            resize_terminal_request_to_wire(request),
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid resize result")

    def claim_terminal_input(self, request: ClaimTerminalInputRequest) -> None:
        self._require_capability(Capability.TERMINAL_INPUT)
        result = self._request(
            "terminal.claim_input",
            claim_terminal_input_request_to_wire(request),
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid claim input result")

    def release_terminal_input(self, request: ReleaseTerminalInputRequest) -> None:
        self._require_capability(Capability.TERMINAL_INPUT)
        result = self._request(
            "terminal.release_input",
            release_terminal_input_request_to_wire(request),
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid release input result")

    def replay_terminal(self, request: ReplayRequest) -> ReplayResult:
        self._require_capability(Capability.TERMINAL_REPLAY)
        result = self._request(
            "terminal.replay",
            replay_request_to_wire(request),
        )
        try:
            return replay_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid replay result")

    def subscribe_terminal(
        self,
        session_id: SessionId,
        on_output: TerminalOutputCallback,
        *,
        on_continuity_lost: Optional[TerminalContinuityCallback] = None,
        on_eof: Optional[TerminalEofCallback] = None,
        on_error: Optional[TerminalErrorCallback] = None,
    ) -> TerminalSubscription:
        if not callable(on_output):
            raise TypeError("terminal output callback must be callable")
        with self._state_lock:
            if self._closed:
                raise self._closed_error()
            token = self._next_terminal_subscription
            self._next_terminal_subscription += 1
            self._terminal_subscribers.setdefault(session_id, {})[token] = _TerminalCallbacks(
                on_output,
                on_continuity_lost,
                on_eof,
                on_error,
            )

        def _cancel() -> None:
            with self._state_lock:
                subscribers = self._terminal_subscribers.get(session_id)
                if subscribers is None:
                    return
                subscribers.pop(token, None)
                if not subscribers:
                    self._terminal_subscribers.pop(session_id, None)

        return TerminalSubscription(_cancel)

    def list_interactions(self) -> List[InteractionSummary]:
        self._require_capability(Capability.INTERACTIONS_READ)
        values = self._request("interactions.list", {})
        if type(values) is not list:
            self._fail_protocol("The daemon returned an invalid interaction list")
        try:
            return [interaction_summary_from_wire(item) for item in values]
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid interaction data")

    def get_interaction(self, interaction_id: InteractionId) -> InteractionSummary:
        self._require_capability(Capability.INTERACTIONS_READ)
        value = self._request(
            "interactions.get",
            {"interaction_id": interaction_id},
        )
        try:
            return interaction_summary_from_wire(value)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid interaction data")

    def claim_interaction(self, interaction_id: InteractionId) -> InteractionClaim:
        self._require_capability(Capability.INTERACTIONS_RESPOND)
        value = self._request(
            "interactions.claim",
            {"interaction_id": interaction_id},
        )
        try:
            return interaction_claim_from_wire(value)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid interaction claim")

    def release_interaction(self, interaction_id: InteractionId) -> None:
        self._require_capability(Capability.INTERACTIONS_RESPOND)
        self._request(
            "interactions.release",
            {"interaction_id": interaction_id},
        )

    def respond_to_interaction(
        self,
        response: InteractionDecisionRequest,
    ) -> None:
        self._require_capability(Capability.INTERACTIONS_RESPOND)
        self._request(
            "interactions.respond",
            interaction_decision_to_wire(response),
        )

    def cancel_interaction(self, interaction_id: InteractionId) -> None:
        self._require_capability(Capability.INTERACTIONS_RESPOND)
        self._request(
            "interactions.cancel",
            {"interaction_id": interaction_id},
        )

    def send_interaction_secret(
        self,
        interaction_id: InteractionId,
        nonce: str,
        secret: bytearray,
    ) -> None:
        self._require_capability(Capability.INTERACTIONS_RESPOND)
        if type(secret) is not bytearray:
            raise TypeError("interaction secret must be a bytearray")
        try:
            nonce_bytes = bytes.fromhex(nonce)
            frame = encode_binary_frame(
                encode_secret_payload(
                    SecretFrame(
                        kind=SecretFrameKind.RESPONSE,
                        interaction_id=interaction_id,
                        nonce=nonce_bytes,
                        secret=secret,
                    )
                )
            )
            with self._send_lock:
                with self._state_lock:
                    transport = self._socket
                    if self._closed or transport is None:
                        raise self._closed_error()
                transport.sendall(frame)
        except ValueError:
            raise ValueError("interaction claim nonce is malformed") from None
        except OSError:
            self._fail_transport(
                SshPilotError(
                    ErrorCode.TRANSPORT_CLOSED,
                    "The daemon transport failed during secret submission",
                    retryable=False,
                )
            )
            raise self._closed_error() from None
        finally:
            secret[:] = b"\0" * len(secret)
            secret.clear()

    # ------------------------------------------------------------------
    # Identity providers, agent keys, deployment, authorized keys
    # ------------------------------------------------------------------

    def get_identity_providers(self):
        """The identity provider registry (safe metadata only)."""
        self._require_capability(Capability.IDENTITY_READ)
        result = self._request("identity.providers.get", {})
        try:
            from sshpilot.api.transport.codec import (
                identity_provider_registry_from_wire,
            )

            return identity_provider_registry_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid identity registry")

    def get_identity_state(self):
        """The current identity selection state (metadata only)."""
        self._require_capability(Capability.IDENTITY_READ)
        result = self._request("identity.state.get", {})
        try:
            from sshpilot.api.transport.codec import identity_state_from_wire

            return identity_state_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid identity state")

    def update_identity_selection(self, request):
        from sshpilot.api.models.identity import UpdateIdentitySelectionRequest

        self._require_capability(Capability.IDENTITY_WRITE)
        if type(request) is not UpdateIdentitySelectionRequest:
            raise TypeError("an UpdateIdentitySelectionRequest is required")
        from sshpilot.api.transport.codec import (
            identity_state_from_wire,
            update_identity_selection_request_to_wire,
        )

        result = self._request(
            "identity.selection.update",
            update_identity_selection_request_to_wire(request),
        )
        try:
            return identity_state_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid identity state")

    def update_identity_configuration(self, request):
        from sshpilot.api.models.identity import UpdateIdentityConfigurationRequest

        self._require_capability(Capability.IDENTITY_WRITE)
        if type(request) is not UpdateIdentityConfigurationRequest:
            raise TypeError("an UpdateIdentityConfigurationRequest is required")
        from sshpilot.api.transport.codec import (
            identity_state_from_wire,
            update_identity_configuration_request_to_wire,
        )

        result = self._request(
            "identity.configuration.update",
            update_identity_configuration_request_to_wire(request),
        )
        try:
            return identity_state_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid identity state")

    def list_agent_keys(self):
        """Keys currently loaded in the selected agent (via native ssh-add)."""
        self._require_capability(Capability.IDENTITY_READ)
        result = self._request("identity.agent.keys.get", {})
        try:
            from sshpilot.api.transport.codec import agent_key_list_from_wire

            return agent_key_list_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid agent key list")

    def list_provider_agent_keys(self, request):
        """Keys loaded in one named provider's agent (via native ssh-add).

        ``request.provider_id`` is a registry provider id (``'auto'`` = the
        system ssh-agent), so a caller can observe that provider regardless of
        which provider is currently selected.
        """
        from sshpilot.api.models.identity import ListProviderAgentKeysRequest

        self._require_capability(Capability.IDENTITY_READ)
        if type(request) is not ListProviderAgentKeysRequest:
            raise TypeError("a ListProviderAgentKeysRequest is required")
        from sshpilot.api.transport.codec import (
            agent_key_list_from_wire,
            list_provider_agent_keys_request_to_wire,
        )

        result = self._request(
            "identity.provider.keys.get",
            list_provider_agent_keys_request_to_wire(request),
        )
        try:
            return agent_key_list_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid agent key list")

    def pin_agent_key(self, request):
        """Write an agent key's public half and return it as an IdentityFile."""
        from sshpilot.api.models.identity import PinAgentKeyRequest

        self._require_capability(Capability.IDENTITY_OPERATE)
        if type(request) is not PinAgentKeyRequest:
            raise TypeError("a PinAgentKeyRequest is required")
        from sshpilot.api.transport.codec import (
            pin_agent_key_request_to_wire,
            pinned_agent_key_from_wire,
        )

        result = self._request(
            "identity.agent.key.pin",
            pin_agent_key_request_to_wire(request),
        )
        try:
            return pinned_agent_key_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid pinned agent key")

    def add_agent_key(self, request):
        from sshpilot.api.models.identity import AgentKeyMutationRequest

        self._require_capability(Capability.IDENTITY_OPERATE)
        if type(request) is not AgentKeyMutationRequest:
            raise TypeError("an AgentKeyMutationRequest is required")
        from sshpilot.api.transport.codec import (
            agent_key_list_from_wire,
            agent_key_mutation_request_to_wire,
        )

        result = self._request(
            "identity.agent.key.add",
            agent_key_mutation_request_to_wire(request),
        )
        try:
            return agent_key_list_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid agent key list")

    def remove_agent_key(self, request):
        from sshpilot.api.models.identity import AgentKeyMutationRequest

        self._require_capability(Capability.IDENTITY_OPERATE)
        if type(request) is not AgentKeyMutationRequest:
            raise TypeError("an AgentKeyMutationRequest is required")
        from sshpilot.api.transport.codec import (
            agent_key_list_from_wire,
            agent_key_mutation_request_to_wire,
        )

        result = self._request(
            "identity.agent.key.remove",
            agent_key_mutation_request_to_wire(request),
        )
        try:
            return agent_key_list_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid agent key list")

    def deploy_key(self, request):
        """Start a native ssh-copy-id deployment; returns the operation."""
        from sshpilot.api.models.identity import DeployKeyRequest

        self._require_capability(Capability.IDENTITY_OPERATE)
        if type(request) is not DeployKeyRequest:
            raise TypeError("a DeployKeyRequest is required")
        from sshpilot.api.transport.codec import (
            deploy_key_request_to_wire,
            operation_summary_from_wire,
        )

        result = self._request(
            "identity.deploy_key",
            deploy_key_request_to_wire(request),
            mutation_description="SSH key deployment",
        )
        try:
            return operation_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid operation")

    def list_authorized_keys(self, request):
        from sshpilot.api.models.identity import ListAuthorizedKeysRequest

        self._require_capability(Capability.IDENTITY_READ)
        if type(request) is not ListAuthorizedKeysRequest:
            raise TypeError("a ListAuthorizedKeysRequest is required")
        from sshpilot.api.transport.codec import (
            authorized_key_list_from_wire,
            list_authorized_keys_request_to_wire,
        )

        result = self._request(
            "authorized_keys.list",
            list_authorized_keys_request_to_wire(request),
        )
        try:
            return authorized_key_list_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid authorized key list")

    def remove_authorized_key(self, request):
        from sshpilot.api.models.identity import RemoveAuthorizedKeyRequest

        self._require_capability(Capability.IDENTITY_OPERATE)
        if type(request) is not RemoveAuthorizedKeyRequest:
            raise TypeError("a RemoveAuthorizedKeyRequest is required")
        from sshpilot.api.transport.codec import (
            operation_summary_from_wire,
            remove_authorized_key_request_to_wire,
        )

        result = self._request(
            "authorized_keys.remove",
            remove_authorized_key_request_to_wire(request),
            mutation_description="authorized key removal",
        )
        try:
            return operation_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid operation")

    def fetch_public_keys(self, request):
        from sshpilot.api.models.identity import FetchPublicKeysRequest

        self._require_capability(Capability.IDENTITY_READ)
        if type(request) is not FetchPublicKeysRequest:
            raise TypeError("a FetchPublicKeysRequest is required")
        from sshpilot.api.transport.codec import (
            fetch_public_keys_request_to_wire,
            imported_public_key_list_from_wire,
        )

        result = self._request(
            "authorized_keys.fetch",
            fetch_public_keys_request_to_wire(request),
            request_timeout=max(self._timeout, PUBLIC_KEY_FETCH_REQUEST_TIMEOUT),
        )
        try:
            return imported_public_key_list_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid public key list")

    def get_operation(self, operation_id):
        from sshpilot.api.models.operations import OperationId

        self._require_capability(Capability.OPERATIONS_READ)
        from sshpilot.api.transport.codec import (
            operation_id_request_to_wire,
            operation_summary_from_wire,
        )

        result = self._request(
            "operations.get",
            operation_id_request_to_wire(OperationId(str(operation_id))),
        )
        try:
            return operation_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid operation")

    def start_broadcast_command(self, request, *, input=None):
        from sshpilot.api.models.broadcast import BroadcastCommandRequest
        from sshpilot.api.transport.codec import (
            broadcast_command_request_to_wire,
            broadcast_command_summary_from_wire,
        )

        self._require_capability(Capability.BROADCAST_WRITE)
        if type(request) is not BroadcastCommandRequest:
            raise TypeError("a BroadcastCommandRequest is required")
        payload = broadcast_command_request_to_wire(request)
        payload["input_requested"] = input is not None
        result = self._request(
            "broadcast.start",
            payload,
            mutation_description="broadcast command start",
            secret_input=(
                bytearray(input.encode("utf-8")) if input is not None else None
            ),
        )
        return broadcast_command_summary_from_wire(result)

    def get_broadcast_command(self, operation_id):
        from sshpilot.api.transport.codec import (
            broadcast_command_summary_from_wire,
            operation_id_request_to_wire,
        )

        self._require_capability(Capability.BROADCAST_READ)
        return broadcast_command_summary_from_wire(
            self._request("broadcast.get", operation_id_request_to_wire(operation_id))
        )

    def cancel_broadcast_command(self, operation_id):
        from sshpilot.api.transport.codec import (
            broadcast_command_summary_from_wire,
            operation_id_request_to_wire,
        )

        self._require_capability(Capability.BROADCAST_WRITE)
        return broadcast_command_summary_from_wire(
            self._request(
                "broadcast.cancel",
                operation_id_request_to_wire(operation_id),
                mutation_description="broadcast command cancellation",
            )
        )

    def start_host_info(self, request):
        from sshpilot.api.models.host_info import HostInfoRequest
        from sshpilot.api.transport.codec import (
            host_info_request_to_wire,
            host_info_summary_from_wire,
        )

        self._require_capability(Capability.HOST_INFO_READ)
        if type(request) is not HostInfoRequest:
            raise TypeError("a HostInfoRequest is required")
        return host_info_summary_from_wire(
            self._request(
                "hostinfo.start",
                host_info_request_to_wire(request),
                mutation_description="host information probe",
            )
        )

    def get_host_info(self, operation_id):
        from sshpilot.api.transport.codec import (
            host_info_summary_from_wire,
            operation_id_request_to_wire,
        )

        self._require_capability(Capability.HOST_INFO_READ)
        return host_info_summary_from_wire(
            self._request("hostinfo.get", operation_id_request_to_wire(operation_id))
        )

    def cancel_host_info(self, operation_id):
        from sshpilot.api.transport.codec import (
            host_info_summary_from_wire,
            operation_id_request_to_wire,
        )

        self._require_capability(Capability.HOST_INFO_READ)
        return host_info_summary_from_wire(
            self._request(
                "hostinfo.cancel",
                operation_id_request_to_wire(operation_id),
                mutation_description="host information cancellation",
            )
        )

    def get_plugin_setting(self, plugin_id: str, key: str, default=None):
        self._require_capability(Capability.PLUGIN_SETTINGS_READ)
        return self._request(
            "plugins.settings.get",
            {"plugin_id": plugin_id, "key": key, "default": default},
        )

    def set_plugin_setting(self, plugin_id: str, key: str, value) -> None:
        self._require_capability(Capability.PLUGIN_SETTINGS_WRITE)
        self._require_write_compatibility("set plugin setting")
        result = self._request(
            "plugins.settings.set",
            {"plugin_id": plugin_id, "key": key, "value": value},
            mutation_description="plugin setting update",
        )
        if result is not None:
            self._fail_protocol("The daemon returned an invalid plugin setting result")

    def subscribe_broadcast_output(self, operation_id, on_output, on_done=None):
        self._require_capability(Capability.BROADCAST_EVENTS)
        if not callable(on_output):
            raise TypeError("broadcast output callback must be callable")
        finished = threading.Event()
        finish_lock = threading.Lock()

        def complete(exit_code):
            with finish_lock:
                if finished.is_set():
                    return
                finished.set()
            if on_done is not None:
                on_done(exit_code)

        def receive(event):
            if finished.is_set():
                return
            if event.type is EventType.BROADCAST_OUTPUT:
                payload = event.payload
                if str(payload.operation_id) == str(operation_id):
                    on_output(payload.stream, payload.text)
                return
            if event.type is EventType.OPERATION_STATE_CHANGED:
                summary = event.payload
                # ``operation_id``, not ``id``: OperationSummary has no ``id``,
                # so this raised AttributeError inside the subscriber for every
                # operation event. The failure was invisible -- the event bus
                # logs and continues -- but it meant a streamed command never
                # reported completion, and each one left a subscriber that
                # threw again on every later operation event. Short commands
                # still worked because the snapshot check below caught them.
                if str(summary.operation_id) != str(operation_id) or (
                    summary.state.value
                    not in {"succeeded", "failed", "cancelled"}
                ):
                    return
                try:
                    result = self.get_broadcast_command(operation_id)
                    code = (
                        result.targets[0].exit_code
                        if result.targets and result.targets[0].exit_code is not None
                        else (-1 if summary.state.value != "succeeded" else 0)
                    )
                except Exception:
                    code = -1
                complete(code)

        subscription = self.subscribe_events(receive)
        # The command can finish before the caller installs its callback. Do
        # one authoritative snapshot check so completion remains observable.
        try:
            current = self.get_broadcast_command(operation_id)
            if current.operation.state.value in {"succeeded", "failed", "cancelled"}:
                code = (
                    current.targets[0].exit_code
                    if current.targets and current.targets[0].exit_code is not None
                    else (-1 if current.operation.state.value != "succeeded" else 0)
                )
                complete(code)
        except Exception:
            pass
        return subscription

    def cancel_operation(self, operation_id):
        from sshpilot.api.models.operations import OperationId

        self._require_capability(Capability.OPERATIONS_CONTROL)
        from sshpilot.api.transport.codec import (
            operation_id_request_to_wire,
            operation_summary_from_wire,
        )

        result = self._request(
            "operations.cancel",
            operation_id_request_to_wire(OperationId(str(operation_id))),
        )
        try:
            return operation_summary_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid operation")

    def subscribe_events(self, callback: CoreEventCallback) -> Subscription:
        with self._state_lock:
            if self._closed:
                raise self._closed_error()
        try:
            return self._publisher.subscribe(callback)
        except RuntimeError:
            raise self._closed_error() from None

    @property
    def is_closed(self) -> bool:
        """True after intentional close or transport failure."""

        with self._state_lock:
            return self._closed

    @property
    def transport_failed(self) -> bool:
        """True when the Unix transport failed unexpectedly."""

        with self._state_lock:
            return self._transport_failed

    def set_on_transport_lost(self, callback: Optional[Callable[[SshPilotError], None]]) -> None:
        """Register a best-effort callback for unexpected transport failure.

        The callback must not block and must not call back into this client
        synchronously. Intentional :meth:`close` does not invoke it.
        """

        with self._state_lock:
            self._on_transport_lost = callback

    def close(self) -> None:
        with self._state_lock:
            if self._close_complete:
                return
            self._closed = True
            transport = self._socket
            self._socket = None
            pending = tuple(self._pending_requests.items())
            self._pending_requests.clear()
            secret_pending = tuple(self._pending_secret_responses.items())
            self._pending_secret_responses.clear()
        self._close_transport(transport)
        for request_id, request in pending:
            request.error = SshPilotError(
                ErrorCode.TRANSPORT_CLOSED,
                "The daemon client was closed",
                request_id=request_id,
            )
            request.completed.set()
        for request_id, request in secret_pending:
            if request.frame is not None:
                request.frame.clear()
            request.error = SshPilotError(
                ErrorCode.TRANSPORT_CLOSED,
                "The daemon client was closed",
                request_id=request_id,
            )
            request.completed.set()
        self._stop_event_dispatch()
        self._stop_terminal_dispatch()
        self._publisher.close()
        self._join_thread(self._reader_thread)
        self._join_thread(self._event_thread)
        self._join_thread(self._terminal_thread)
        with self._state_lock:
            self._terminal_subscribers.clear()
            self._close_complete = True

    def _connect_and_handshake(self) -> None:
        from .transport import endpoint as transport_endpoint

        try:
            _require_private_socket_parent(self._socket_path)
            transport = transport_endpoint.connect(
                self._socket_path, timeout=self._connect_timeout
            )
        except (OSError, socket.timeout):
            raise SshPilotError(
                ErrorCode.DAEMON_UNAVAILABLE,
                "The local sshPilot daemon is unavailable",
                retryable=True,
            ) from None
        if not _peer_may_be_this_user(transport):
            transport.close()
            raise SshPilotError(
                ErrorCode.DAEMON_UNAVAILABLE,
                "The daemon socket belongs to another user",
                retryable=False,
            )
        transport.settimeout(None)
        self._socket = transport
        self._start_background_threads()
        request = HandshakeRequest(
            client_name=self._client_name,
            client_version=self._client_version,
            supported_protocol_versions=(PROTOCOL_VERSION,),
            client_capabilities=frozenset(
                {
                    Capability.TERMINAL_OUTPUT.value,
                    Capability.TERMINAL_INPUT.value,
                    Capability.TERMINAL_RESIZE.value,
                    Capability.TERMINAL_REPLAY.value,
                    Capability.INTERACTIONS_READ.value,
                    Capability.INTERACTIONS_RESPOND.value,
                    Capability.INTERACTIONS_EVENTS.value,
                    Capability.INTERACTIONS_HOST_KEY.value,
                    Capability.INTERACTIONS_PASSWORD.value,
                    Capability.INTERACTIONS_PASSPHRASE.value,
                    Capability.INTERACTIONS_SESSION_SECRETS.value,
                }
            ),
            frontend_type=self._frontend_type,
            supported_frame_types=frozenset({"binary-secret-v1", "binary-terminal-v1"}),
        )
        result = self._request(
            "system.handshake",
            handshake_request_to_wire(request),
            protocol_version=PROTOCOL_VERSION,
        )
        try:
            handshake = handshake_result_from_wire(result)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned an invalid handshake")
        if (
            handshake.selected_protocol_version != PROTOCOL_VERSION
            or handshake.compatibility_status != "compatible"
        ):
            self._fail_protocol("The daemon selected an incompatible protocol")
        self._selected_protocol_version = handshake.selected_protocol_version
        self._server_instance_id = handshake.server_instance_id
        self._daemon_version = handshake.daemon_version
        self._daemon_started_at = handshake.daemon_started_at
        self._development_revision = handshake.development_revision
        self._daemon_api_implementation_version = handshake.api_implementation_version
        from .errors import DaemonRestartRequiredError
        from .version import API_IMPLEMENTATION_VERSION
        if handshake.api_implementation_version != API_IMPLEMENTATION_VERSION:
            # A resident daemon from the previous implementation can speak
            # Protocol v1 while disagreeing about protected-input and DTO
            # contracts. Reject it before normal RPCs; never downgrade a
            # secret operation or select a frontend backend.
            if not self._allow_api_mismatch:
                error = DaemonRestartRequiredError(
                    "The background daemon uses an incompatible API implementation. "
                    "Restart the daemon/application before continuing."
                )
                self._fail_transport(error)
                raise error
            # Explicit, caller-confirmed recovery mode: keep the connection
            # open so administrative status/stop/restart calls can reach and
            # replace a stale peer. Capabilities are still fetched below (the
            # capability list itself is part of the stable protocol surface)
            # so ``_require_capability`` keeps working for those calls, but
            # callers must never issue ordinary data RPCs through this
            # client — its other DTOs are not guaranteed compatible.
            self._api_mismatch = True
        capabilities = self._request("system.get_capabilities", {})
        try:
            self._capabilities = capabilities_from_wire(capabilities)
        except (TypeError, ValueError):
            self._fail_protocol("The daemon returned invalid capabilities")
        self._log_daemon_identity()

    def _default_timeout_for(self, method: str) -> float:
        """The timeout for *method* when the caller named none.

        Anything that reaches a secret backend gets
        :data:`SECRET_BACKEND_REQUEST_TIMEOUT` instead of the generic default:
        the daemon is waiting on an external vault CLI whose normal round trip
        is several seconds. A caller that passes ``request_timeout`` explicitly
        (the interactive secret RPCs, which wait on a human) always wins, and a
        client configured with a longer timeout keeps it.
        """
        if method.startswith("secrets.") or method in SECRET_BACKEND_METHODS:
            return max(self._timeout, SECRET_BACKEND_REQUEST_TIMEOUT)
        if method in SFTP_FILE_METHODS:
            return max(self._timeout, SFTP_FILE_REQUEST_TIMEOUT)
        if method in SFTP_REMOTE_METHODS:
            return max(self._timeout, SFTP_REMOTE_REQUEST_TIMEOUT)
        if method in BULK_CHANGE_METHODS:
            return max(self._timeout, BULK_CHANGE_REQUEST_TIMEOUT)
        if method in SSH_CONFIG_QUERY_METHODS:
            return max(self._timeout, SSH_CONFIG_QUERY_REQUEST_TIMEOUT)
        return self._timeout

    def _request(
        self,
        method: str,
        params: dict,
        *,
        protocol_version: Optional[str] = None,
        secret_response: bool = False,
        secret_input: Optional[bytearray] = None,
        mutation_connection_id: Optional[ConnectionId] = None,
        mutation_session_id: Optional[SessionId] = None,
        session_mutation: bool = False,
        mutation_description: Optional[str] = None,
        request_timeout: Optional[float] = None,
    ):
        effective_timeout = (
            self._default_timeout_for(method)
            if request_timeout is None
            else float(request_timeout)
        )
        if effective_timeout <= 0:
            raise ValueError("daemon request timeout must be positive")
        with self._request_lock:
            with self._state_lock:
                if self._closed:
                    raise self._closed_error()
                transport = self._socket
                if transport is None:
                    raise self._closed_error()
                request_id = new_request_id()
            request = RequestEnvelope(
                protocol_version=(
                    protocol_version or self._selected_protocol_version or PROTOCOL_VERSION
                ),
                request_id=request_id,
                method=method,
                params=params,
                client_id=self._client_id,
            )
            with log_context(
                request=request_id,
                client=self._client_id,
                method=method,
            ):
                logger.debug("daemon request started")
            pending = _PendingRequest(
                completed=threading.Event(),
                method=method,
            )
            if method == "terminal.replay":
                pending.terminal_reset_session = SessionId(str(params["session_id"]))
                pending.terminal_reset_sequence = int(params["after_sequence"])
            elif method == "sessions.attach" and params.get("want_terminal_output"):
                pending.terminal_reset_session = SessionId(str(params["session_id"]))
                pending.terminal_reset_sequence = int(params.get("from_sequence", 0))
            mutation_may_have_been_sent = False
            sent = False
            secret_pending = None
            with self._state_lock:
                if self._closed or self._socket is not transport:
                    raise self._closed_error()
                self._pending_requests[request_id] = pending
                if secret_response:
                    secret_pending = _PendingSecretResponse(completed=threading.Event())
                    self._pending_secret_responses[request_id] = secret_pending
            try:
                frame = encode_frame(encode_envelope(request))
                with self._send_lock:
                    mutation_may_have_been_sent = (
                        mutation_connection_id is not None
                        or method == "connections.create"
                        or session_mutation
                        or mutation_description is not None
                    )
                    transport.sendall(frame)
                    if secret_input is not None:
                        transport.sendall(
                            encode_binary_frame(
                                encode_secret_payload(
                                    SecretFrame(
                                        kind=SecretFrameKind.COMMAND_INPUT,
                                        interaction_id=InteractionId(str(request_id)),
                                        nonce=secrets.token_bytes(16),
                                        secret=secret_input,
                                    )
                                )
                            )
                        )
                    sent = True
                    pending.sent = True
            except (FramingError, TypeError, ValueError):
                self._fail_transport(
                    SshPilotError(
                        ErrorCode.PROTOCOL_ERROR,
                        "The daemon request could not be encoded",
                        request_id=request_id,
                    )
                )
            except OSError:
                self._fail_transport(
                    SshPilotError(
                        ErrorCode.TRANSPORT_CLOSED,
                        "The daemon transport failed",
                        retryable=True,
                        request_id=request_id,
                    )
                )
            finally:
                if secret_input is not None:
                    secret_input[:] = b"\0" * len(secret_input)
                    secret_input.clear()

            if not pending.completed.wait(effective_timeout):
                with self._state_lock:
                    response_arrived = pending.response is not None or pending.error is not None
                if not response_arrived and not self._abandon_timed_out_request(
                    request_id, pending
                ):
                    elapsed = time.monotonic() - pending.started_at
                    diagnostics = self._transport_diagnostics(
                        request_id=request_id,
                        method=method,
                        elapsed=elapsed,
                        sent=sent,
                    )
                    logger.warning(
                        "Daemon request timed out: %s",
                        diagnostics,
                    )
                    self._fail_transport(
                        SshPilotError(
                            ErrorCode.TRANSPORT_TIMEOUT,
                            "The daemon request timed out",
                            retryable=True,
                            request_id=request_id,
                        )
                    )
                    pending.completed.wait()

            if pending.error is not None:
                if mutation_may_have_been_sent and pending.error.code in {
                    ErrorCode.TRANSPORT_CLOSED,
                    ErrorCode.TRANSPORT_TIMEOUT,
                }:
                    if mutation_description is not None:
                        raise SshPilotError(
                            ErrorCode.MUTATION_AMBIGUOUS,
                            f"The {mutation_description} may have completed",
                            retryable=False,
                            request_id=request_id,
                        )
                    if session_mutation:
                        raise SshPilotError(
                            ErrorCode.MUTATION_AMBIGUOUS,
                            "The session change may have completed",
                            retryable=False,
                            request_id=request_id,
                            session_id=mutation_session_id,
                        )
                    raise SshPilotError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "The connection change may have been saved",
                        retryable=False,
                        request_id=request_id,
                        connection_id=mutation_connection_id,
                    )
                raise pending.error
            response = pending.response
            if response is None:
                raise SshPilotError(
                    ErrorCode.TRANSPORT_CLOSED,
                    "The daemon transport closed unexpectedly",
                    retryable=True,
                    request_id=request_id,
                )
            if isinstance(response, ErrorResponseEnvelope):
                if secret_pending is not None:
                    with self._state_lock:
                        stale = self._pending_secret_responses.pop(request_id, None)
                    if stale is not None and stale.frame is not None:
                        stale.frame.clear()
                raise error_from_wire(response.error)
            if secret_pending is not None:
                if response.result is not True:
                    with self._state_lock:
                        stale = self._pending_secret_responses.pop(request_id, None)
                    if stale is not None and stale.frame is not None:
                        stale.frame.clear()
                    return bytearray()
                if not secret_pending.completed.wait(effective_timeout):
                    self._fail_transport(
                        SshPilotError(
                            ErrorCode.TRANSPORT_TIMEOUT,
                            "The daemon reveal response timed out",
                            retryable=True,
                            request_id=request_id,
                        )
                    )
                    raise self._closed_error()
                if secret_pending.error is not None:
                    with self._state_lock:
                        self._pending_secret_responses.pop(request_id, None)
                    raise secret_pending.error
                frame = secret_pending.frame
                secret_pending.frame = None
                if frame is None or frame.kind is not SecretFrameKind.REVEAL_RESPONSE:
                    if frame is not None:
                        frame.clear()
                    with self._state_lock:
                        self._pending_secret_responses.pop(request_id, None)
                    raise SshPilotError(
                        ErrorCode.PROTOCOL_ERROR,
                        "The daemon reveal response was missing",
                        request_id=request_id,
                    )
                try:
                    return bytearray(frame.secret)
                finally:
                    frame.clear()
                    with self._state_lock:
                        self._pending_secret_responses.pop(request_id, None)
            with log_context(
                request=request_id,
                client=self._client_id,
                method=method,
            ):
                logger.debug("daemon request completed")
            return response.result

    def _reader_main(self) -> None:
        while True:
            with self._state_lock:
                if self._closed:
                    return
                transport = self._socket
            if transport is None:
                return
            try:
                incoming = receive_frame(transport)
            except EOFError:
                with self._state_lock:
                    closing = self._closed and not self._transport_failed
                if not closing:
                    self._fail_transport(
                        SshPilotError(
                            ErrorCode.TRANSPORT_CLOSED,
                            "The daemon transport closed unexpectedly",
                            retryable=True,
                        )
                    )
                return
            except FramingError:
                self._fail_transport(
                    SshPilotError(
                        ErrorCode.PROTOCOL_ERROR,
                        "The daemon sent an invalid transport frame",
                    )
                )
                return
            except (TypeError, ValueError):
                self._fail_transport(
                    SshPilotError(
                        ErrorCode.PROTOCOL_ERROR,
                        "The daemon sent an invalid protocol envelope",
                    )
                )
                return
            except OSError:
                with self._state_lock:
                    closing = self._closed and not self._transport_failed
                if not closing:
                    self._fail_transport(
                        SshPilotError(
                            ErrorCode.TRANSPORT_CLOSED,
                            "The daemon transport failed",
                            retryable=True,
                        )
                    )
                return

            if isinstance(incoming, TerminalFrame):
                if not self._receive_terminal(incoming):
                    return
                continue
            if isinstance(incoming, SecretFrame):
                if not self._receive_secret(incoming):
                    return
                continue
            try:
                envelope = decode_envelope(incoming)
            except (TypeError, ValueError):
                self._fail_protocol_from_reader("The daemon sent an invalid protocol envelope")
                return
            if isinstance(envelope, EventEnvelope):
                if not self._receive_event(envelope):
                    return
                continue
            if not isinstance(
                envelope,
                (SuccessResponseEnvelope, ErrorResponseEnvelope),
            ):
                self._fail_protocol_from_reader("The daemon sent an unexpected envelope type")
                return
            expected_version = self._selected_protocol_version or PROTOCOL_VERSION
            if envelope.protocol_version != expected_version:
                self._fail_protocol_from_reader("The daemon response uses an unexpected protocol")
                return
            if (
                isinstance(envelope, ErrorResponseEnvelope)
                and str(envelope.request_id) == "protocol"
            ):
                # The daemon uses the reserved request id for an unsolicited
                # protocol rejection. Surface its sanitized explanation
                # instead of treating it as an unrelated unknown response.
                self._fail_protocol_from_reader(
                    f"{envelope.error.code.value}: {envelope.error.message}"
                )
                return
            with self._state_lock:
                pending = self._pending_requests.pop(
                    envelope.request_id,
                    None,
                )
                if (
                    pending is not None
                    and isinstance(envelope, SuccessResponseEnvelope)
                    and pending.terminal_reset_session is not None
                    and pending.terminal_reset_sequence is not None
                ):
                    self._terminal_sequences[
                        pending.terminal_reset_session
                    ] = pending.terminal_reset_sequence
                    self._terminal_overflow.discard(
                        pending.terminal_reset_session
                    )
                abandoned = (
                    pending is None
                    and envelope.request_id in self._abandoned_requests
                )
                if abandoned:
                    del self._abandoned_requests[envelope.request_id]
            if abandoned:
                logger.info(
                    "Dropped late daemon response for abandoned request %s",
                    envelope.request_id,
                )
                continue
            if pending is None:
                logger.debug(
                    "Late or unknown daemon response for cleared request id %s",
                    envelope.request_id,
                )
                self._fail_protocol_from_reader("The daemon response has an unknown request ID")
                return
            pending.response = envelope
            pending.completed.set()

    def _receive_secret(self, frame: SecretFrame) -> bool:
        try:
            if frame.kind is not SecretFrameKind.REVEAL_RESPONSE:
                self._fail_protocol_from_reader("The daemon sent an unexpected secret frame")
                return False
            request_id = RequestId(str(frame.interaction_id))
            with self._state_lock:
                pending = self._pending_secret_responses.get(request_id)
                if pending is None or pending.frame is not None:
                    self._fail_protocol_from_reader("The daemon sent an unknown reveal response")
                    return False
                pending.frame = frame
                pending.completed.set()
            return True
        except Exception:
            frame.clear()
            self._fail_protocol_from_reader("The daemon sent an invalid reveal response")
            return False

    def _receive_event(self, envelope: EventEnvelope) -> bool:
        expected_version = self._selected_protocol_version or PROTOCOL_VERSION
        if envelope.protocol_version != expected_version:
            self._fail_protocol_from_reader("The daemon event uses an unexpected protocol")
            return False
        try:
            event = public_event_from_envelope(envelope)
        except (TypeError, ValueError):
            self._fail_protocol_from_reader("The daemon sent an invalid lifecycle event")
            return False
        with self._state_lock:
            previous = self._last_event_sequence
            if previous is not None and event.sequence != previous + 1:
                invalid_sequence = True
            else:
                invalid_sequence = False
                self._last_event_sequence = event.sequence
        if invalid_sequence:
            self._fail_protocol_from_reader("The daemon event sequence lost continuity")
            return False
        try:
            self._event_queue.put_nowait(event)
        except queue.Full:
            self._fail_protocol_from_reader("The daemon client event queue lost continuity")
            return False
        return True

    def _receive_terminal(self, frame: TerminalFrame) -> bool:
        if frame.kind is TerminalFrameKind.CONTINUITY_LOST:
            with self._state_lock:
                expected = self._terminal_sequences.get(
                    frame.session_id,
                    frame.sequence,
                )
            self._queue_terminal_item(("continuity", frame.session_id, expected, frame.sequence))
            return True
        if frame.kind is TerminalFrameKind.INPUT_ERROR:
            try:
                code = ErrorCode(frame.data.decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                self._fail_protocol_from_reader("The daemon sent an invalid terminal input error")
                return False
            self._queue_terminal_item(
                SshPilotError(
                    code,
                    "The terminal input was rejected",
                    details={"input_sequence": frame.sequence},
                    retryable=code is ErrorCode.TERMINAL_INPUT_BACKPRESSURE,
                    session_id=frame.session_id,
                )
            )
            return True
        if frame.kind is not TerminalFrameKind.OUTPUT:
            self._fail_protocol_from_reader("The daemon sent an unexpected terminal frame")
            return False
        with self._state_lock:
            expected = self._terminal_sequences.get(
                frame.session_id,
                frame.sequence,
            )
        data = frame.data
        sequence = frame.sequence
        if sequence > expected:
            self._queue_terminal_item(("continuity", frame.session_id, expected, sequence))
            expected = sequence
        elif sequence < expected:
            overlap = expected - sequence
            if overlap >= len(data):
                data = b""
            else:
                data = data[overlap:]
                sequence = expected
        next_sequence = sequence + len(data)
        with self._state_lock:
            previous = self._terminal_sequences.get(frame.session_id, 0)
            self._terminal_sequences[frame.session_id] = max(
                previous,
                next_sequence,
            )
        if data or frame.flags & TerminalFrameFlags.EOF:
            self._queue_terminal_item(
                TerminalOutput(
                    session_id=frame.session_id,
                    sequence=sequence,
                    data=data,
                    replay=bool(frame.flags & TerminalFrameFlags.REPLAY),
                    eof=bool(frame.flags & TerminalFrameFlags.EOF),
                )
            )
        if frame.flags & TerminalFrameFlags.TRUNCATED:
            self._queue_terminal_item(("continuity", frame.session_id, frame.sequence, sequence))
        return True

    def _queue_terminal_item(self, item: object) -> None:
        size = len(item.data) if isinstance(item, TerminalOutput) else 0
        try:
            with self._state_lock:
                if (
                    size
                    and self._terminal_queue_bytes + size
                    > self._terminal_queue_byte_limit
                ):
                    raise queue.Full
                self._terminal_queue.put_nowait(item)
                self._terminal_queue_bytes += size
        except queue.Full:
            if isinstance(item, TerminalOutput):
                session_id = item.session_id
            elif isinstance(item, tuple) and len(item) > 1:
                session_id = SessionId(str(item[1]))
            else:
                return
            with self._state_lock:
                self._terminal_overflow.add(session_id)

    def _terminal_dispatch_main(self) -> None:
        while True:
            item = self._terminal_queue.get()
            if item is _EVENT_STOP:
                return
            if isinstance(item, TerminalOutput):
                with self._state_lock:
                    self._terminal_queue_bytes -= len(item.data)
            with self._state_lock:
                overflow = tuple(self._terminal_overflow)
                self._terminal_overflow.clear()
            for session_id in overflow:
                self._deliver_terminal_continuity(session_id, 0, 0)
            if isinstance(item, TerminalOutput):
                with self._state_lock:
                    callbacks = tuple(
                        self._terminal_subscribers.get(
                            item.session_id,
                            {},
                        ).values()
                    )
                for callback in callbacks:
                    try:
                        callback.on_output(item)
                    except Exception:
                        continue
                    if item.eof and callback.on_eof is not None:
                        try:
                            callback.on_eof(item.session_id, item.next_sequence)
                        except Exception:
                            continue
                continue
            if isinstance(item, SshPilotError):
                with self._state_lock:
                    callbacks = tuple(
                        self._terminal_subscribers.get(
                            item.session_id,
                            {},
                        ).values()
                    )
                for callback in callbacks:
                    if callback.on_error is None:
                        continue
                    try:
                        callback.on_error(item)
                    except Exception:
                        continue
                continue
            if isinstance(item, tuple) and item and item[0] == "continuity":
                self._deliver_terminal_continuity(item[1], item[2], item[3])

    def _deliver_terminal_continuity(
        self,
        session_id: SessionId,
        expected: int,
        available: int,
    ) -> None:
        with self._state_lock:
            callbacks = tuple(self._terminal_subscribers.get(session_id, {}).values())
        for callback in callbacks:
            if callback.on_continuity_lost is None:
                continue
            try:
                callback.on_continuity_lost(
                    session_id,
                    expected,
                    available,
                )
            except Exception:
                continue

    def _event_dispatch_main(self) -> None:
        while True:
            item = self._event_queue.get()
            if item is _EVENT_STOP:
                return
            if isinstance(item, _TransportFailureNotice):
                try:
                    self._publisher.publish(
                        EventType.ERROR_OCCURRED,
                        item.error.to_dict(),
                    )
                except RuntimeError:
                    pass
                self._publisher.close()
                return
            try:
                self._publisher.publish_existing(item)
            except RuntimeError:
                return

    def _fail_protocol_from_reader(self, message: str) -> None:
        self._fail_transport(SshPilotError(ErrorCode.PROTOCOL_ERROR, message))

    def _transport_diagnostics(
        self,
        *,
        request_id: Optional[RequestId] = None,
        method: Optional[str] = None,
        elapsed: Optional[float] = None,
        sent: Optional[bool] = None,
    ) -> dict:
        """Return safe fields for transport timeout / failure diagnostics."""
        with self._state_lock:
            transport = self._socket
            pending_count = len(self._pending_requests)
            server_instance_id = self._server_instance_id
            client_id = self._client_id
        if transport is None:
            socket_state = "none"
        else:
            try:
                socket_state = "closed" if transport.fileno() < 0 else "open"
            except OSError:
                socket_state = "closed"
        try:
            event_queue_depth = self._event_queue.qsize()
        except NotImplementedError:
            event_queue_depth = -1
        try:
            terminal_queue_depth = self._terminal_queue.qsize()
        except NotImplementedError:
            terminal_queue_depth = -1
        threads = self.threads_alive()
        return {
            "request_id": request_id,
            "method": method,
            "elapsed": elapsed,
            "client_id": client_id,
            "server_instance_id": server_instance_id,
            "socket_state": socket_state,
            "pending_request_count": pending_count,
            "event_queue_depth": event_queue_depth,
            "terminal_queue_depth": terminal_queue_depth,
            "sent": sent,
            "reader_thread_alive": threads["reader"],
            "event_thread_alive": threads["event"],
            "terminal_thread_alive": threads["terminal"],
            "transport_open": socket_state == "open",
        }

    def _abandon_timed_out_request(
        self, request_id: RequestId, pending: _PendingRequest
    ) -> bool:
        """Fail only *pending* on timeout when its method allows it.

        Returns False when the method is not abandonable and the transport
        must be failed instead. A response or transport failure that races
        the timeout wins, and the normal completion path handles it.
        """
        if pending.method not in ABANDON_ON_TIMEOUT_METHODS:
            return False
        with self._state_lock:
            claimed = self._pending_requests.pop(request_id, None) is not None
            if claimed:
                self._abandoned_requests[request_id] = None
                while len(self._abandoned_requests) > _ABANDONED_REQUEST_LIMIT:
                    self._abandoned_requests.popitem(last=False)
                pending.error = SshPilotError(
                    ErrorCode.TRANSPORT_TIMEOUT,
                    "The daemon request timed out",
                    retryable=True,
                    request_id=request_id,
                )
                pending.completed.set()
        if not claimed:
            # The reader (or a transport failure) already took this request
            # and is about to complete it.
            pending.completed.wait()
            return True
        logger.warning(
            "Daemon %s request %s timed out after %.1fs; keeping the transport open",
            pending.method,
            request_id,
            time.monotonic() - pending.started_at,
        )
        return True

    def _fail_transport(self, error: SshPilotError) -> None:
        timeout_diagnostics: Optional[dict] = None
        with self._state_lock:
            if self._transport_failed or self._close_complete:
                return
            if error.code is ErrorCode.TRANSPORT_TIMEOUT:
                timed_out: Optional[_PendingRequest] = None
                for request_id, request in self._pending_requests.items():
                    if error.request_id is not None and request_id == error.request_id:
                        timed_out = request
                        break
                elapsed = None
                method = None
                sent = None
                if timed_out is not None:
                    elapsed = time.monotonic() - timed_out.started_at
                    method = timed_out.method
                    sent = timed_out.sent
                timeout_diagnostics = self._transport_diagnostics(
                    request_id=error.request_id,
                    method=method,
                    elapsed=elapsed,
                    sent=sent,
                )
            self._transport_failed = True
            self._closed = True
            transport = self._socket
            self._socket = None
            pending = tuple(self._pending_requests.items())
            self._pending_requests.clear()
            secret_pending = tuple(self._pending_secret_responses.items())
            self._pending_secret_responses.clear()
            lost_handler = self._on_transport_lost
            self._on_transport_lost = None
        if timeout_diagnostics is not None:
            logger.debug(
                "Failing daemon transport on timeout: %s",
                timeout_diagnostics,
            )
        self._close_transport(transport)
        for request_id, request in pending:
            request.error = SshPilotError(
                error.code,
                error.message,
                details=error.details,
                retryable=error.retryable,
                request_id=request_id,
            )
            request.completed.set()
        for request_id, request in secret_pending:
            if request.frame is not None:
                request.frame.clear()
            request.error = SshPilotError(
                error.code,
                error.message,
                details=error.details,
                retryable=error.retryable,
                request_id=request_id,
            )
            request.completed.set()
        self._replace_event_queue_with_failure(error)
        self._stop_terminal_dispatch()
        if lost_handler is not None:
            try:
                lost_handler(error)
            except Exception:
                logger.debug(
                    "daemon transport-lost handler failed",
                    exc_info=True,
                )

    def _replace_event_queue_with_failure(self, error: SshPilotError) -> None:
        while True:
            try:
                self._event_queue.get_nowait()
            except queue.Empty:
                break
        try:
            self._event_queue.put_nowait(_TransportFailureNotice(error))
        except queue.Full:
            pass

    def _start_background_threads(self) -> None:
        self._event_thread = threading.Thread(
            target=self._event_dispatch_main,
            name="sshpilot-daemon-events",
            daemon=True,
        )
        self._reader_thread = threading.Thread(
            target=self._reader_main,
            name="sshpilot-daemon-reader",
            daemon=True,
        )
        self._terminal_thread = threading.Thread(
            target=self._terminal_dispatch_main,
            name="sshpilot-daemon-terminal",
            daemon=True,
        )
        self._event_thread.start()
        self._terminal_thread.start()
        self._reader_thread.start()

    def _stop_event_dispatch(self) -> None:
        while True:
            try:
                self._event_queue.get_nowait()
            except queue.Empty:
                break
        try:
            self._event_queue.put_nowait(_EVENT_STOP)
        except queue.Full:
            pass

    def _stop_terminal_dispatch(self) -> None:
        while True:
            try:
                self._terminal_queue.get_nowait()
            except queue.Empty:
                break
        with self._state_lock:
            self._terminal_queue_bytes = 0
        try:
            self._terminal_queue.put_nowait(_EVENT_STOP)
        except queue.Full:
            pass

    @staticmethod
    def _join_thread(thread: Optional[threading.Thread]) -> None:
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    @staticmethod
    def _close_transport(transport: Optional[socket.socket]) -> None:
        if transport is not None:
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            transport.close()

    def _fail_protocol(self, message: str) -> NoReturn:
        """Fail one request whose reply did not decode.

        The reply was framed and matched its request, so the stream is in
        step: only this request fails. Closing the transport here let one
        value the decoder refuses (a blank IdentityFile, a file named " ")
        drop the connection on every reconnect, dozens of times a second.
        """
        logger.warning("Daemon reply did not decode: %s", message)
        raise SshPilotError(ErrorCode.PROTOCOL_ERROR, message)

    def _closed_error(self) -> SshPilotError:
        if self._transport_failed:
            return SshPilotError(
                ErrorCode.TRANSPORT_CLOSED,
                "The daemon transport is closed",
                retryable=True,
            )
        return SshPilotError(ErrorCode.INVALID_REQUEST, "The client is closed")

    def _require_capability(self, capability: Capability) -> None:
        if not self.get_capabilities().supports(capability):
            raise unsupported_capability(capability)

    @staticmethod
    def _unsupported(method_name: str) -> SshPilotError:
        return unsupported_capability(UNSUPPORTED_CLIENT_METHOD_CAPABILITIES[method_name])

    def store_plugin_secret(self, plugin_id: str, key: str, value: str) -> bool:
        from .models.connections import (
            store_plugin_secret_request_to_wire,
            StorePluginSecretRequest,
        )

        self._require_write_compatibility("store plugin secret")
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        from .transport.secret_frames import MAX_SECRET_PAYLOAD_SIZE

        req = StorePluginSecretRequest(plugin_id=plugin_id, key=key, value=value)
        secret = bytearray(str(value).encode("utf-8"))
        # Secret bytes travel only in a protected frame, never in the JSON
        # request. A frame the transport cannot encode would end the client
        # connection, so refuse such a value here.
        if len(secret) > MAX_SECRET_PAYLOAD_SIZE or 0 in secret:
            secret[:] = b"\0" * len(secret)
            raise ValueError("plugin secret is too large or contains NUL")
        payload = store_plugin_secret_request_to_wire(req)
        payload.pop("value", None)
        result = self._request(
            "connections.store_plugin_secret",
            payload,
            secret_input=secret,
        )
        return bool(result)

    def get_plugin_secret(self, plugin_id: str, key: str):
        from .models.connections import (
            GetPluginSecretRequest,
            get_plugin_secret_request_to_wire,
        )

        self._require_capability(Capability.CONNECTIONS_SECRETS_REVEAL)
        req = GetPluginSecretRequest(plugin_id=plugin_id, key=key)
        secret = self._request(
            "connections.get_plugin_secret",
            get_plugin_secret_request_to_wire(req),
            secret_response=True,
        )
        if type(secret) is not bytearray:
            self._fail_protocol("The daemon returned an invalid plugin secret")
        try:
            return secret.decode("utf-8") if secret else None
        finally:
            secret[:] = b"\0" * len(secret)
            secret.clear()

    def delete_plugin_secret(self, plugin_id: str, key: str) -> bool:
        from .models.connections import (
            delete_plugin_secret_request_to_wire,
            DeletePluginSecretRequest,
        )

        self._require_write_compatibility("delete plugin secret")
        self._require_capability(Capability.CONNECTIONS_SECRETS_WRITE)
        req = DeletePluginSecretRequest(plugin_id=plugin_id, key=key)
        result = self._request(
            "connections.delete_plugin_secret",
            delete_plugin_secret_request_to_wire(req),
        )
        return bool(result)
