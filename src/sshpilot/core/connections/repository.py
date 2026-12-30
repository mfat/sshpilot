"""Headless connection repository (GTK-free, daemon-owned).

``ConnectionRepository`` is the daemon's single owner of saved connection
state. It composes:

* :class:`~sshpilot.core.connections.SshConfigStore` — the daemon-owned SSH
  config read/mutation path (lossless, atomic, revision-checked);
* :class:`~sshpilot.core.connections.ConnectionService` — the in-memory
  connection/group domain state (multi-group membership);
* the dedicated ``connections.json`` state storage (non-SSH connections,
  groups/ordering, safe metadata) with one-time read-only legacy migration
  from ``config.json``.

The repository publishes immutable :class:`ConnectionStoreSnapshot` objects
and fires ``RepositoryChange`` callbacks after every committed change,
outside its lock. The authoritative SSH configuration is always loaded first;
invalid auxiliary state degrades to an empty decoration projection without
rewriting the sidecar.
"""

from __future__ import annotations

import copy
import logging
import os
import stat
import threading
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    Union,
    runtime_checkable,
)

from ...api.models.connection_store import (
    ConnectionMetadataSummary,
    ConnectionPlacementMode,
    ConnectionStoreSnapshot,
    AddTagToConnectionsRequest,
    GroupSummary,
    MoveConnectionsRequest,
    SetConnectionLayoutRequest,
    SshConfigUnavailableReason,
    thaw_safe_metadata,
    validate_safe_metadata,
)
from ...api.models.connections import (
    DraftTestSettings,
    ConnectionHealth,
    ConnectionId,
    ConnectionSummary,
    GroupReference,
    SaveSshConfigTextRequest,
    SshConfigText,
    MAX_DISPLAY_NAME_LENGTH,
    is_sensitive_field_name,
)
from ...api.models.common import has_control_characters, validate_ssh_host_alias
from ...api.models.pre_command import PRE_COMMAND_METADATA_KEYS
from ...api.models.secrets import (
    SecretTransferMessage,
    SecretTransferMessageCode,
)
from ..errors import CoreError, ErrorCode
from .models import ConnectionRecord, GroupRecord
from .identity_repository_adapter import (
    projections_from_records,
    reconcile_identity_state,
    state_to_service_file_state,
)
from .identity_state_v2 import (
    ConnectionReference,
    IdentityStateV2,
    ReferenceKind,
    UuidGroupState,
    migrate_v1_state,
    new_uuid4,
)
from .service import ConnectionService
from .target_summary import describe as describe_target
from .ssh_config_loader import LoadedSshConfiguration
from .ssh_config_store import (
    SshConfigStore,
    _atomic_write_text,
    _source_of,
    config_file_writable,
    resolve_config_link,
)
from .transient import TransientConnections, is_transient_connection_id
from .state_file import (
    ConnectionStateFileKind,
    ConnectionFileState,
    GroupFileState,
    probe_connection_state_file,
    read_identity_state_v2,
    read_pending_identity_transaction,
    read_state_bytes_for_salvage,
    quarantine_connection_state_file,
    recover_pending_identity_transaction,
    read_connection_state,
    read_legacy_connection_state,
    write_identity_state_v2,
    identity_transaction_intent_path,
    write_pending_identity_transaction,
    clear_pending_identity_transaction,
)
from .identity_salvage import salvage_identity_state_v2
from .identity_state_v2 import (
    IdentityRecoveryAction,
    IdentityRecoveryDecision,
    IdentityTransactionIntent,
)

# Kept as a module attribute for legacy test/integration hooks.  Production
# writes in this repository are v2-only after migration.
from .state_file import write_connection_state as write_connection_state

#: Metadata a duplicate inherits: what describes how to reach the host. The
#: rest is this connection's own state -- pinned, last used, a login-profile
#: link the profile service owns, a cleared saved password -- and stays put.
DUPLICATED_METADATA_KEYS = (
    "tags",
    "wol_mac",
    "wol_broadcast_ip",
    "wol_port",
    "wol_on_connect",
    *PRE_COMMAND_METADATA_KEYS,
)

logger = logging.getLogger(__name__)


def _display_name_for_record(
    record: ConnectionRecord, identity: Any = None
) -> str:
    """Return the safe public label for an SSH or protocol-local record."""
    if identity is not None:
        return _fit_display_name(identity.display_name)
    value = record.data.get("display_name") if isinstance(record.data, Mapping) else None
    if type(value) is str:
        normalized = value.strip()
        if normalized and len(normalized) <= MAX_DISPLAY_NAME_LENGTH:
            return normalized
    return _fit_display_name(record.nickname)


def _fit_display_name(name: str) -> str:
    """*name* shortened to the label limit.

    The label falls back to the Host alias, which has no length limit of its
    own: a 600-character alias (an imported backup can carry one) failed the
    summary's validation and kept the daemon from starting.
    """
    if len(name) <= MAX_DISPLAY_NAME_LENGTH:
        return name
    return name[: MAX_DISPLAY_NAME_LENGTH - 1] + "\u2026"


@dataclass(frozen=True)
class RepositoryChange:
    """Committed repository change: full before/after snapshots."""

    before: ConnectionStoreSnapshot
    after: ConnectionStoreSnapshot


@dataclass(frozen=True)
class LegacyMigrationResult:
    """Count-only diagnostics from one legacy connection-state migration."""

    groups_migrated: int = 0
    dangling_memberships_removed: int = 0
    dangling_root_entries_removed: int = 0
    dangling_metadata_entries_removed: int = 0
    dangling_parent_links_removed: int = 0


# Schema version for the portable ``connection_store`` backup section built by
# ``snapshot_for_backup``/consumed by ``restore_connection_store``. Bump only
# on a breaking shape change; ``restore_connection_store`` skips (with a
# warning) any section whose version it does not understand.
CONNECTION_STORE_SECTION_VERSION = 1

# Portable, non-secret launch configuration for built-in non-SSH protocols,
# beyond the generic id/nickname/hostname/username/port/display_name fields
# already captured above. Declared here (core) rather than discovered from
# ``sshpilot.plugins`` at runtime: the dependency-direction boundary
# (``tests/core/test_dependency_boundary.py``) forbids ``core`` from importing
# the plugin package, so this list is a deliberately duplicated, centralized
# allowlist for the built-in protocols only — it must be kept in sync by hand
# with each plugin's own ``connection_fields()`` declaration
# (``src/sshpilot/plugins/builtin/*/__init__.py``). A third-party/dynamically
# loaded protocol gets no portable-field backup support until it's added here;
# its connections still round-trip with the generic fields only.
_PORTABLE_PROTOCOL_FIELDS: Dict[str, Tuple[str, ...]] = {
    "serial": (
        "device", "baud", "flow", "databits", "parity", "stopbits",
        "send_newline", "send_backspace", "recv_add_cr", "local_echo", "logfile",
    ),
    "docker": (
        "container", "command", "runtime", "docker_context", "docker_host",
        "user", "workdir",
    ),
    "k8s": ("pod", "container", "namespace", "kube_context", "kubeconfig", "command"),
    "mosh": ("keyfile", "extra_ssh_opts", "predict", "mosh_port", "server_path"),
    "rdp": (
        "domain", "viewer", "display_mode", "size", "scale", "multimon", "clipboard",
        "sound", "microphone", "printer", "shared_folder", "security",
        "cert_policy", "admin", "gateway", "gateway_username",
        "gateway_domain", "client", "extra_rdp_args",
    ),
}


def _portable_plugin_data(protocol: str, data: Mapping[str, Any]) -> Dict[str, Any]:
    """The subset of ``record.data`` that is safe, portable, protocol-declared
    launch configuration — never arbitrary/unknown keys, never anything
    matching a secret-like field name.

    The secret-name check shares the one list every plugin-value filter uses
    (``PLUGIN_DATA_SENSITIVE_PARTS``): no field in
    ``_PORTABLE_PROTOCOL_FIELDS`` matches it today, but a hand-crafted backup
    file or a future plugin field must never be able to smuggle a secret into
    the logical connection_store through ``plugin_data``.
    """
    allowed = _PORTABLE_PROTOCOL_FIELDS.get(protocol, ())
    return {
        key: data[key]
        for key in allowed
        if key in data and not is_sensitive_field_name(key)
    }


@dataclass(frozen=True)
class ConnectionStoreRestoreResult:
    """Non-fatal diagnostics from one ``restore_connection_store`` call."""

    warnings: Tuple[SecretTransferMessage, ...] = ()


def _restore_warning(
    code: SecretTransferMessageCode,
    *,
    parameters: Optional[Mapping[str, object]] = None,
    diagnostic: str = "",
) -> SecretTransferMessage:
    return SecretTransferMessage(
        code=code,
        parameters=dict(parameters or {}),
        diagnostic=diagnostic,
    )


ChangeListener = Callable[[RepositoryChange], None]


@runtime_checkable
class ConnectionRepositoryProtocol(Protocol):
    """The minimal repository surface consumed by the application service.

    Keep this protocol limited to operations the service actually needs; the
    service never inspects repository private fields.
    """

    def snapshot(self) -> ConnectionStoreSnapshot: ...

    def list_records(self) -> Tuple[ConnectionRecord, ...]: ...

    def get_record(self, connection_id: str) -> Optional[ConnectionRecord]: ...

    def get_editor_record(self, connection_id: str) -> Optional[ConnectionRecord]: ...

    def discover_paths(self) -> frozenset: ...

    def reload(self) -> ConnectionStoreSnapshot: ...

    def transition_ssh_config(
        self,
        ssh_store: SshConfigStore,
        isolated: bool,
        *,
        state_path: Path,
        legacy_config_path: Optional[Path] = None,
    ) -> ConnectionStoreSnapshot: ...

    def add_listener(self, callback: ChangeListener) -> None: ...

    def remove_listener(self, callback: ChangeListener) -> None: ...

    def create_connection(self, data: Mapping[str, Any]) -> ConnectionRecord: ...

    def create_connections(
        self, items: Sequence[Mapping[str, Any]]
    ) -> Tuple[Union[ConnectionRecord, CoreError], ...]: ...

    def update_connection(
        self,
        connection_id: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int] = None,
        shared_block: bool = False,
    ) -> ConnectionRecord: ...

    def duplicate_connection(self, connection_id: str) -> ConnectionRecord: ...

    def delete_connection(self, connection_id: str) -> None: ...

    def delete_connections(self, connection_ids: Sequence[str]) -> Tuple[str, ...]: ...

    def split_connection(
        self,
        connection_id: str,
        original_host_token: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int] = None,
    ) -> ConnectionRecord: ...

    def create_group(
        self,
        name: str,
        *,
        parent_id: Optional[str] = None,
        color: str = "",
    ) -> "GroupRecord": ...

    def create_groups(
        self,
        groups: Sequence[Tuple[str, str, Optional[str]]],
        group_ids: Mapping[str, str],
    ) -> Tuple[Dict[str, str], Dict[str, CoreError]]: ...

    def rename_group(self, group_id: str, new_name: str) -> "GroupRecord": ...

    def delete_group(self, group_id: str) -> None: ...

    def set_group_color(self, group_id: str, color: str) -> "GroupRecord": ...

    def place_group(
        self,
        group_id: str,
        parent_id: Optional[str],
        index: int,
        *,
        expected_generation: Optional[int] = None,
    ) -> "GroupRecord": ...

    def move_connections(self, request: MoveConnectionsRequest) -> None: ...

    def set_connection_layout(self, request: SetConnectionLayoutRequest) -> int: ...

    def assign_connection_to_group(
        self, connection_id: str, group_id: Optional[str]
    ) -> ConnectionRecord: ...

    def copy_connection_to_group(
        self, connection_id: str, group_id: str
    ) -> ConnectionRecord: ...

    def remove_connection_from_group(
        self, connection_id: str, group_id: str
    ) -> ConnectionRecord: ...

    def reorder_connection(
        self,
        connection_id: str,
        target_connection_id: str,
        group_id: Optional[str],
        position: str,
    ) -> None: ...

    def update_connection_metadata(
        self, connection_id: str, values: Mapping[str, Any]
    ) -> Mapping[str, Any]: ...

    def set_display_name(
        self,
        connection_id: str,
        display_name: str,
        *,
        expected_generation: Optional[int] = None,
    ) -> ConnectionRecord: ...

    def ssh_alias_for(self, connection_id: str) -> str: ...

    def rename_tag(self, old_tag: str, new_tag: str) -> int: ...

    def add_tag_to_connections(self, request: AddTagToConnectionsRequest) -> int: ...

    def snapshot_for_backup(self) -> Dict[str, Any]: ...

    def restore_connection_store(
        self,
        section: Mapping[str, Any],
        *,
        mode: str = "merge",
        preexisting: Optional[Mapping[str, Any]] = None,
    ) -> "ConnectionStoreRestoreResult": ...


# Transaction captures must hold a file's exact bytes. On Windows a plain
# ``os.open`` is a text-mode descriptor whose reads turn CRLF into LF, so a
# rollback would "restore" a CRLF config with LF endings and the post-write
# check would mistake the daemon's own write for an external edit.
_RAW_READ_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
)


_RESTORE_MAX_GROUPS = 2000
_RESTORE_MAX_NON_SSH = 2000
_RESTORE_MAX_CONNECTIONS = 20000


def _repository_error(message: str) -> CoreError:
    return CoreError(ErrorCode.CONNECTION_STATE_IO_ERROR, message)


def _lacks_an_identity(state: IdentityStateV2, projections) -> bool:
    """Whether a listed host has no identity though none is undecided.

    Up to 6.6.6 a config that changed while it was read could leave that
    behind under a current revision, so nothing reconciled it: the host could
    not be named and lost its tags, also after a restart.
    """
    known = {
        identity.projection.alias
        for identity in state.identities
        if not identity.tombstone
    }
    for ambiguity in state.pending_ambiguities:
        known.update(candidate.alias for candidate in ambiguity.new_projections)
    return any(projection.alias not in known for projection in projections)


class ConnectionRepository:
    """Daemon-owned connection store: SSH config + connections.json."""

    def __init__(
        self,
        *,
        ssh_store: SshConfigStore,
        state_path: Path,
        legacy_config_path: Optional[Path],
        isolated: bool,
    ) -> None:
        self._lock = threading.RLock()
        self._ssh_store = ssh_store
        self._state_path = Path(state_path)
        # Only the root that owns the historical ``config.json`` connection
        # state may migrate from it.  ``None`` means "this root has no legacy
        # ancestor": an absent sidecar then starts empty rather than adopting
        # the other root's groups and metadata.
        self._legacy_config_path = (
            Path(legacy_config_path) if legacy_config_path is not None else None
        )
        self._isolated = bool(isolated)
        self._listeners: List[ChangeListener] = []
        self._pending_changes = []
        self._service = ConnectionService(autosave=False)
        self._identity_state: Optional[IdentityStateV2] = None
        self._identity_state_unavailable = False
        self._identity_recovery_required = False
        self._identity_unavailable_reason: Optional[str] = None
        self._pending_identity_target: Optional[IdentityStateV2] = None
        self._loaded_ssh_config: Optional[LoadedSshConfiguration] = None
        #: Set while the SSH config cannot be read: (reason, path).
        self._ssh_unavailable: Optional[Tuple[SshConfigUnavailableReason, str]] = None
        self._initial_loading = False
        self._metadata: Dict[str, Dict[str, Any]] = {}
        self._persisted_root_order: Tuple[str, ...] = ()
        self._non_ssh_generations: Dict[str, int] = {}
        self._generation = 0
        self._migrated_legacy = False
        self._legacy_migration_result = LegacyMigrationResult()
        #: Draft-test target -> the saved host it tries.
        self._draft_test_hosts: Dict[str, str] = {}
        #: Draft-test target -> what the editor's form says beside the draft.
        self._draft_test_settings: Dict[str, DraftTestSettings] = {}
        self._transient = TransientConnections(
            lambda: self._ssh_store.root_path, isolated=lambda: self._isolated
        )
        weakref.finalize(self, self._transient.close)
        self._initial_load()
        self._published_forwarding_rules = self._forwarding_rules_snapshot_locked()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def snapshot(self) -> ConnectionStoreSnapshot:
        with self._lock:
            return self._build_snapshot_locked()

    def list_records(self) -> Tuple[ConnectionRecord, ...]:
        with self._lock:
            return tuple(copy.deepcopy(r) for r in self._service.ordered_records())

    def get_record(self, connection_id: str) -> Optional[ConnectionRecord]:
        with self._lock:
            record = self._service.get(self._resolve_internal_id_locked(connection_id))
            if record is None and is_transient_connection_id(connection_id):
                return copy.deepcopy(self._transient.get(connection_id))
            return record

    def open_transient_connection(
        self, data: Mapping[str, Any], *, in_use: Tuple[str, ...] = ()
    ) -> ConnectionRecord:
        """Register an unsaved target the daemon can open but never stores.

        Reads the SSH configuration (an SSH target includes it), so it runs on
        the configuration lane like the other connection commands.
        """
        with self._lock:
            return copy.deepcopy(self._transient.create(data, in_use=in_use))

    def open_draft_test_connection(
        self, write, host: str, user: Optional[str] = None, *,
        in_use: Tuple[str, ...] = (), settings: Optional[DraftTestSettings] = None,
    ) -> Optional[ConnectionRecord]:
        """Register a target that resolves *host* through a configuration
        draft (see :meth:`TransientConnections.create_from_draft`)."""
        with self._lock:
            record = self._transient.create_from_draft(write, host, user, in_use=in_use)
            if record is None:
                return None
            # A saved host's own settings (its pre-connect step, whether it
            # may use a saved password) go for a test of it too. The form
            # says which one it edits: it may have another name there.
            saved = host if settings is None else settings.connection_id
            if saved and self._service.get(
                self._resolve_internal_id_locked(saved)
            ) is not None:
                self._draft_test_hosts[record.id] = saved
            if settings is not None:
                self._draft_test_settings[record.id] = settings
            for kept in (self._draft_test_hosts, self._draft_test_settings):
                while len(kept) > 64:
                    kept.pop(next(iter(kept)))
            return copy.deepcopy(record)

    def draft_test_host(self, connection_id: str) -> str:
        """The saved host a draft-test target stands for, else the id itself."""
        with self._lock:
            return self._draft_test_hosts.get(connection_id, connection_id)

    def draft_test_settings(self, connection_id: str) -> Optional[DraftTestSettings]:
        """What the editor's form said for a draft-test target, if it did."""
        with self._lock:
            return self._draft_test_settings.get(connection_id)

    def transient_summary(self, record: ConnectionRecord) -> ConnectionSummary:
        """The public summary of a transient record (it has no snapshot row)."""
        try:
            port = int(record.port)
        except (TypeError, ValueError):
            port = 22
        target = describe_target(record.protocol, record.data)
        display_name = (
            str(record.data.get("display_name") or "").strip()
            or target
            or record.hostname
        )
        return ConnectionSummary(
            id=ConnectionId(record.id),
            nickname=record.nickname,
            host=record.host or str(record.data.get("host") or record.hostname),
            hostname=record.hostname,
            username=record.username,
            port=port if 1 <= port <= 65535 else 22,
            protocol=record.protocol or "ssh",
            health=ConnectionHealth.UNKNOWN,
            groups=(),
            display_name=display_name,
            target_summary=target,
        )

    def discard_transient_connection(self, connection_id: str) -> bool:
        with self._lock:
            return self._transient.discard(connection_id)

    def get_editor_record(self, connection_id: str) -> Optional[ConnectionRecord]:
        with self._lock:
            record = self._service.get(self._resolve_internal_id_locked(connection_id))
            if record is None:
                return None
            record.generation = self._generation_for_locked(connection_id)
            return record

    def discover_paths(self) -> frozenset:
        with self._lock:
            paths = {self._state_path}
            if self._ssh_unavailable is not None:
                # Watch the root so restoring access reloads.
                return frozenset(paths | {Path(self._ssh_store.root_path)})
            loaded = self._ssh_store.load()
            paths.update(Path(p) for p in (loaded.watch_paths or loaded.source_paths))
            return frozenset(paths)

    @property
    def root_config_path(self) -> Path:
        """Return the daemon-selected SSH root for reload stability checks."""
        return Path(self._ssh_store.root_path)

    @property
    def ssh_config_isolated(self) -> bool:
        """Whether this daemon repository uses its isolated SSH root."""
        return self._ssh_store.isolated

    def reload(self) -> ConnectionStoreSnapshot:
        """Re-read authoritative sources; publish a change only when semantics differ."""
        with self._mutation_scope():
            before = self._build_snapshot_locked()
            self._load_state_locked()
            after = self._build_snapshot_locked()
            return self._notify(before, after)

    def transition_ssh_config(
        self,
        ssh_store: SshConfigStore,
        isolated: bool,
        *,
        state_path: Path,
        legacy_config_path: Optional[Path] = None,
    ) -> ConnectionStoreSnapshot:
        """Atomically replace the active daemon SSH config store and reload.

        Each SSH configuration root owns its own identity sidecar, so the
        state path moves with the store: the two roots are independent
        documents and must never reconcile against one another's identities,
        groups, metadata or ordering.  ``legacy_config_path`` follows the same
        rule -- only the root that owns the historical ``config.json``
        connection state may migrate from it (see ``_load_state_locked``), so
        a freshly created sidecar for the other root starts empty instead of
        inheriting the first root's groups.
        """
        if not isinstance(ssh_store, SshConfigStore):
            raise TypeError("an SshConfigStore is required")
        with self._mutation_scope():
            before = self._build_snapshot_locked()
            old_store = self._ssh_store
            old_isolated = self._isolated
            old_state_path = self._state_path
            old_legacy_config_path = self._legacy_config_path
            target_isolated = bool(isolated)
            try:
                # Load before publication so malformed or inaccessible target
                # configuration cannot leave a partially switched authority.
                ssh_store.load()
                self._ssh_store = ssh_store
                self._isolated = target_isolated
                self._state_path = Path(state_path)
                self._legacy_config_path = (
                    Path(legacy_config_path) if legacy_config_path is not None else None
                )
                # ``_migrated_legacy`` ORs forward across loads, so it has to be
                # cleared with the workspace: whether *this* root migrated from
                # the historical config.json is a property of the workspace we
                # are switching to, not a sticky fact about the process.
                self._migrated_legacy = False
                self._legacy_migration_result = LegacyMigrationResult()
                self._load_state_locked()
            except Exception:
                self._ssh_store = old_store
                self._isolated = old_isolated
                self._state_path = old_state_path
                self._legacy_config_path = old_legacy_config_path
                self._migrated_legacy = False
                self._legacy_migration_result = LegacyMigrationResult()
                self._load_state_locked()
                raise
            after = self._build_snapshot_locked()
            return self._notify(before, after)

    # ------------------------------------------------------------------
    # Raw SSH config text (daemon-selected editor document)
    # ------------------------------------------------------------------

    def get_ssh_config_text(self, file: str = "") -> SshConfigText:
        """Return the text of the daemon-selected SSH config for the editor,
        or (*file*) of a file it reads, named as the store listed it."""

        with self._lock:
            return self._ssh_store.get_text(file)

    def render_connection_edit(
        self,
        connection_id: Optional[str],
        data: Mapping[str, Any],
        *,
        shared_block: bool = False,
    ):
        """The file a save of *data* would write, without writing it.

        *connection_id* None: a new connection (a create); otherwise an
        update of that saved connection. Returns the store's
        ``RenderedSshEdit``; refuses with the error the save would raise.
        """
        with self._lock:
            payload = dict(data)
            payload.pop("uuid", None)
            if connection_id is None:
                try:
                    validate_ssh_host_alias(str(payload.get("nickname") or ""))
                except ValueError as error:
                    raise CoreError(ErrorCode.VALIDATION_ERROR, str(error)) from error
                payload.pop("display_name", None)
                return self._ssh_store.render_create(payload)
            internal = self._resolve_internal_id_locked(connection_id)
            self._assert_not_unresolved_locked(internal)
            new_nick = str(payload.get("nickname") or "").strip()
            if new_nick:
                try:
                    validate_ssh_host_alias(new_nick)
                except ValueError as error:
                    raise CoreError(ErrorCode.VALIDATION_ERROR, str(error)) from error
            return self._ssh_store.render_update(
                internal, payload, shared_block=shared_block,
            )

    def ssh_config_file_path(self, file: str) -> Path:
        """The path behind a config file name the store gave out; any other
        name is refused."""

        with self._lock:
            return self._ssh_store.config_file(file)

    def save_ssh_config_text(
        self, request: SaveSshConfigTextRequest
    ) -> SshConfigText:
        """Write raw SSH config text and reload connection state immediately.

        The write goes through the daemon-owned hardened store (revision
        check, atomic replace, backup, permissions, symlink refusal). On
        success the SSH configuration is re-read synchronously — before the
        RPC responds — so the normal connection update events fire at once
        instead of waiting for the polling watcher to notice the daemon's own
        write. A failed reload (e.g. the written document does not parse)
        rolls the file back to its previous bytes.
        """
        if type(request) is not SaveSshConfigTextRequest:
            raise TypeError(
                "request must be a SaveSshConfigTextRequest instance"
            )
        with self._mutation_scope():
            before = self._begin()
            target = self._ssh_store.config_file(request.file)
            disk_before = self._capture_transaction_files_locked(target)
            try:
                prepared = self._ssh_store.prepare_replace_text(
                    request.text, request.expected_revision, request.file
                )
                if not self._identity_state_unavailable:
                    intent = self._prepare_identity_intent_locked(
                        prepared, operation_label="raw_config_edit"
                    )
                committed_write = self._ssh_store.commit_prepared(prepared)
                result = self._ssh_store.get_text(request.file)
                self._record_post_write_locked(disk_before, target)
                ssh_config = committed_write.config
                if not self._identity_state_unavailable:
                    self._commit_identity_target_locked(
                        intent, ssh_config, disk_before
                    )
                    self._finish_identity_intent_locked()
                else:
                    # A corrupt/unsupported sidecar must not be replaced by
                    # an invented registry merely because SSH text is valid.
                    self._publish_state_locked(
                        ssh_config, ConnectionFileState(), migrated=False
                    )
            except Exception:
                self._rollback_after_failure_locked(disk_before)
                raise
            self._commit(before)
            return result

    def add_listener(self, callback: ChangeListener) -> None:
        with self._lock:
            self._listeners.append(callback)

    def remove_listener(self, callback: ChangeListener) -> None:
        with self._lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    # ------------------------------------------------------------------
    # Initial load (no partial state may become visible)
    # ------------------------------------------------------------------

    def _initial_load(self) -> None:
        with self._lock:
            self._initial_loading = True
            try:
                self._load_state_locked()
            finally:
                self._initial_loading = False

    def _read_state(self) -> Tuple[ConnectionFileState, bool]:
        """Read the dedicated file, or the legacy values when it is absent."""
        if self._state_path.exists():
            return read_connection_state(self._state_path), False
        if self._legacy_config_path is None:
            return ConnectionFileState(), False
        return read_legacy_connection_state(self._legacy_config_path), True

    def _load_state_locked(self) -> None:
        """Load SSH first, then the UUID sidecar or a one-time v1 migration."""
        access = self._ssh_store.unavailable_access()
        if access is None:
            try:
                ssh_config = self._ssh_store.load()
            except CoreError as exc:
                # At startup a config that cannot be read must not stop the
                # daemon (the window then only says the background service
                # timed out). A later reload keeps the last good state.
                if not self._initial_loading:
                    raise
                access = _unavailable_from_load_error(
                    exc, self._ssh_store.root_path
                )
        if access is not None:
            self._hold_ssh_unavailable_locked(*access)
            return
        self._ssh_unavailable = None
        self._loaded_ssh_config = ssh_config
        try:
            projections = projections_from_records(ssh_config.connections)
        except Exception as exc:
            # A host the identity model refuses must not stop the daemon:
            # list the SSH hosts and degrade identity state instead.
            self._enter_identity_degraded_locked(
                type(exc).__name__, exc, from_ssh_config=True
            )
            self._publish_state_locked(
                ssh_config, ConnectionFileState(), migrated=False
            )
            return
        try:
            kind = probe_connection_state_file(self._state_path)
            if kind is ConnectionStateFileKind.V2:
                intent_path = identity_transaction_intent_path(self._state_path)
                # ``Path.exists()`` is false for a dangling symlink.  Test
                # for one explicitly so a planted companion is classified and
                # discarded rather than silently read as "no intent".
                if intent_path.exists() or intent_path.is_symlink():
                    self._recover_or_discard_intent_locked(
                        intent_path, ssh_config
                    )
                state = read_identity_state_v2(self._state_path)
                if state is None:
                    raise _repository_error("Identity state disappeared during load")
                if (
                    state.observed_ssh_revision != ssh_config.root_revision
                    or _lacks_an_identity(state, projections)
                ):
                    state = reconcile_identity_state(
                        state,
                        projections,
                        ssh_config_revision=ssh_config.root_revision,
                    )
                    write_identity_state_v2(self._state_path, state)
                self._identity_state = state
                self._identity_state_unavailable = False
                self._identity_recovery_required = False
                self._publish_state_locked(
                    ssh_config,
                    state_to_service_file_state(state, ssh_config.connections),
                    migrated=False,
                )
                return
            if kind is ConnectionStateFileKind.V1:
                legacy = read_connection_state(self._state_path)
                state, _report = migrate_v1_state(
                    legacy,
                    projections,
                    ssh_config_revision=ssh_config.root_revision,
                )
                write_identity_state_v2(self._state_path, state)
                self._identity_state = state
                self._identity_state_unavailable = False
                self._identity_recovery_required = False
                self._publish_state_locked(
                    ssh_config,
                    state_to_service_file_state(state, ssh_config.connections),
                    migrated=True,
                )
                return

            # A missing dedicated sidecar still accepts the historical
            # config.json migration, but it goes directly to v2.  Only the
            # root that owns that legacy state may consume it: the other
            # root's first load must start from an empty registry, or a mode
            # switch would import the owning root's groups, metadata and
            # ordering wholesale and re-create the very leak that per-root
            # sidecars exist to close.
            if kind is ConnectionStateFileKind.ABSENT:
                legacy = (
                    read_legacy_connection_state(self._legacy_config_path)
                    if self._legacy_config_path is not None
                    else ConnectionFileState()
                )
                legacy = self._reconcile_legacy_state(ssh_config, legacy)
                state, _report = migrate_v1_state(
                    legacy,
                    projections,
                    ssh_config_revision=ssh_config.root_revision,
                )
                write_identity_state_v2(self._state_path, state)
                self._identity_state = state
                self._identity_state_unavailable = False
                self._identity_recovery_required = False
                self._publish_state_locked(
                    ssh_config,
                    state_to_service_file_state(state, ssh_config.connections),
                    migrated=True,
                )
                return

            # Corrupt or unsupported state is never replaced by an empty v2
            # registry, and never makes the app read-only either.  Copy the
            # damaged file aside, salvage every entry that still validates,
            # and carry on writable with what survived.
            self._salvage_state_locked(kind, ssh_config, projections)
        except Exception as exc:
            failure_reason = (
                exc.diagnostic_category
                if isinstance(exc, CoreError)
                else type(exc).__name__
            )
            self._enter_identity_degraded_locked(failure_reason, exc)
            self._publish_state_locked(
                ssh_config,
                ConnectionFileState(),
                migrated=False,
            )

    def _hold_ssh_unavailable_locked(
        self, reason: SshConfigUnavailableReason, path: str
    ) -> None:
        """Show the store without SSH connections, and touch nothing.

        An SSH config the daemon cannot see is not an empty one. Reconciling
        the sidecar against it would tombstone every SSH identity (dropping
        its groups and metadata for good), so the sidecar is only read, for
        the non-SSH connections and groups it holds, and every change is
        refused until the config can be read again.
        """
        self._ssh_unavailable = (reason, str(path))
        empty = LoadedSshConfiguration(
            connections=(),
            rules=(),
            source_paths=frozenset(),
            root_revision="",
        )
        file_state = ConnectionFileState()
        try:
            if probe_connection_state_file(self._state_path) is ConnectionStateFileKind.V2:
                state = read_identity_state_v2(self._state_path)
                if state is not None:
                    file_state = state_to_service_file_state(state, ())
        except Exception:
            logger.debug("Sidecar not shown while the SSH config is unreadable", exc_info=True)
        self._identity_state = None
        self._identity_state_unavailable = True
        self._identity_recovery_required = False
        self._loaded_ssh_config = empty
        self._publish_state_locked(empty, file_state, migrated=False)

    def _salvage_state_locked(
        self,
        kind: ConnectionStateFileKind,
        ssh_config: LoadedSshConfiguration,
        projections,
    ) -> None:
        """Recover what a damaged sidecar still supports, then stay writable.

        The strict reader is all-or-nothing: one bad entry invalidates the
        whole document.  Refusing on that basis was the second way into a
        permanent read-only state, and the costliest one -- non-SSH records
        (Docker, Kubernetes, serial, telnet, Mosh) exist *only* in this file,
        so a user with those saw them vanish from the app with no way back.

        The damaged bytes are copied aside first, so nothing salvage drops is
        actually lost, then every entry that validates strictly is kept and
        reconciled against the SSH configuration like any other load.  A file
        that cannot be read at all -- an I/O or permission failure rather
        than bad content -- is a different problem: there is nothing to
        salvage and nothing to back up, so that still degrades.
        """
        raw = read_state_bytes_for_salvage(self._state_path)
        if raw is None:
            raise _repository_error("Damaged identity state disappeared during load")
        salvaged, report = salvage_identity_state_v2(raw)
        # Quarantine before the write below replaces the original.  If this
        # fails the directory is almost certainly unwritable, in which case
        # the write fails too and the caller degrades with the original file
        # still intact -- nothing is destroyed without a copy beside it.
        quarantine = quarantine_connection_state_file(self._state_path, raw)
        state = reconcile_identity_state(
            salvaged,
            projections,
            ssh_config_revision=ssh_config.root_revision,
        )
        write_identity_state_v2(self._state_path, state)
        self._identity_state = state
        self._identity_state_unavailable = False
        self._identity_recovery_required = False
        if report.unreadable:
            logger.warning(
                "Auxiliary connection state was unreadable (reason=%s); "
                "starting a new one. The damaged file was kept as %s",
                kind.value,
                quarantine.name,
            )
        else:
            logger.warning(
                "Salvaged auxiliary connection state (reason=%s): %s. The "
                "damaged file was kept as %s",
                kind.value,
                report.summary(),
                quarantine.name,
            )
        self._publish_state_locked(
            ssh_config,
            state_to_service_file_state(state, ssh_config.connections),
            migrated=True,
        )

    def _recover_or_discard_intent_locked(
        self,
        intent_path: Path,
        ssh_config: LoadedSshConfiguration,
    ) -> None:
        """Finish an actionable pending transaction; discard an unusable one.

        A ``.pending`` note exists so a crash between the SSH write and the
        sidecar write can be resolved.  FINALIZE_TARGET and ABORT_BASE are
        that resolution.  Every other classification means the note can no
        longer be placed against what is on disk -- the config moved to an
        unrelated revision, the sidecar moved past the note's base, or the
        note itself is malformed.

        Such a note is not evidence of anything recoverable, so it is thrown
        away and the ordinary load continues.  The sidecar is still readable
        and ``reconcile_identity_state`` -- the same pass that already runs
        whenever the SSH config is edited outside the app -- carries UUIDs,
        display names, group membership and metadata across the drift.

        Refusing instead was strictly worse.  It dropped in-memory identity
        state and disabled every identity-owned mutation, and nothing could
        lift that: the note is only ever cleared at the end of a *successful*
        mutation, which is exactly what the degraded state forbids.  One
        unplaceable note therefore made saving fail, with nothing shown to
        the user, on that install forever.
        """
        # Validate the note on its own first.  A note that cannot be read or
        # parsed is as unusable as one that cannot be placed, and separating
        # the two reads keeps this from swallowing a rejection that is really
        # about the *sidecar* -- that one still belongs to the caller.
        try:
            read_pending_identity_transaction(intent_path)
        except CoreError as exc:
            decision = IdentityRecoveryDecision(
                IdentityRecoveryAction.STALE_INTENT,
                f"pending transaction is unreadable ({exc.diagnostic_category})",
            )
        else:
            decision = recover_pending_identity_transaction(
                self._state_path,
                actual_ssh_revision=ssh_config.root_revision,
                intent_path=intent_path,
            )
        if decision.action in {
            IdentityRecoveryAction.NO_PENDING,
            IdentityRecoveryAction.FINALIZE_TARGET,
            IdentityRecoveryAction.ABORT_BASE,
        }:
            return
        if decision.action is IdentityRecoveryAction.DEFERRED:
            # "Cannot be evaluated yet" is not "unusable".  Keep the note and
            # let the load continue; a later start with a complete revision
            # can still finalize or abort it.  Unreachable from here today --
            # ``root_revision`` is always a complete digest -- but discarding
            # on it would throw away a still-actionable note.
            logger.warning(
                "Deferring a pending identity transaction (reason=%s)",
                decision.reason,
            )
            return
        logger.warning(
            "Discarding an unusable pending identity transaction "
            "(reason=%s); reconciling the sidecar against the current SSH "
            "configuration instead",
            decision.reason,
        )
        try:
            clear_pending_identity_transaction(intent_path)
        except Exception:
            # Reconciliation below does not depend on the note being gone,
            # and blocking the load over a file we already decided to ignore
            # is the behaviour this path exists to remove.
            logger.warning(
                "Could not remove the unusable pending identity transaction",
                exc_info=True,
            )

    @staticmethod
    def _identity_failure_hint(reason: str, exc: Optional[BaseException]) -> str:
        """Name the likely cause so the log says what to actually go and fix."""
        detail = getattr(exc, "diagnostic_reason", "") if exc is not None else ""
        # OS errors are deliberately wrapped in a generic CoreError so no
        # path leaks into an API message; the original is still chained, and
        # it is the only thing that can tell permissions from a bad disk.
        cause = getattr(exc, "__cause__", None)
        if detail == "unsafe state-file target":
            return (
                "The path is a symbolic link. The daemon never reads or writes "
                "through one; replace it with a regular file."
            )
        if detail == "state file exceeds size limit":
            return (
                "The file is larger than the 16 MiB limit and was not read. "
                "Move it aside to start a new one."
            )
        if isinstance(exc, PermissionError) or isinstance(cause, PermissionError):
            return (
                "Permission was denied. Check that the file and its directory "
                "are owned by this user and writable."
            )
        if (
            isinstance(exc, OSError)
            or isinstance(cause, OSError)
            or reason in {"io_error", "OSError"}
        ):
            return (
                "The filesystem reported an error. Check free space, disk "
                "health, and whether the filesystem is mounted read-only."
            )
        return (
            "Move the file aside to start a new one; SSH Pilot will rebuild "
            "it from the SSH configuration."
        )

    def _enter_identity_degraded_locked(
        self,
        reason: str,
        exc: Optional[BaseException] = None,
        *,
        from_ssh_config: bool = False,
    ) -> None:
        """Drop trusted UUID state and say plainly what just stopped working.

        This is the one remaining condition that disables saving, so it is
        logged at ERROR and in full.  Reaching it quietly is what made the
        original field report so hard to act on: the user's save failed, the
        log said only that a mutation had failed, and nothing named the file
        or said that saving was off until it was fixed.
        """
        self._identity_state = None
        self._identity_state_unavailable = True
        self._identity_recovery_required = True
        self._identity_unavailable_reason = reason
        if from_ssh_config:
            logger.error(
                "A host in the SSH configuration %s could not be read for "
                "connection tracking (reason=%s). SSH connections still load "
                "and launch, but nothing can be saved until the host's "
                "configuration is corrected.",
                self._ssh_store.root_path,
                reason,
            )
            if exc is not None:
                logger.debug("SSH configuration identity failure", exc_info=exc)
            return
        logger.error(
            "Connection state file is unusable: %s (reason=%s). Damaged "
            "*content* is salvaged automatically -- this is a file the daemon "
            "cannot read or write at all, so there is nothing to salvage and "
            "nothing to copy aside. SSH connections still load and launch "
            "from the SSH configuration, but nothing can be saved: new "
            "connections, edits, groups, tags, and non-SSH connections "
            "(Docker, Kubernetes, serial, telnet, Mosh) will all fail until "
            "this file is readable and writable again. %s",
            self._state_path,
            reason,
            self._identity_failure_hint(reason, exc),
        )
        if exc is not None:
            logger.debug("Connection state file failure detail", exc_info=exc)

    def _reconcile_legacy_state(
        self,
        ssh_config: LoadedSshConfiguration,
        file_state: ConnectionFileState,
    ) -> ConnectionFileState:
        """Drop obsolete legacy references without weakening canonical state."""
        records = list(ssh_config.connections)
        for raw in file_state.non_ssh_connections:
            record = ConnectionRecord.from_dict(raw)
            if record.id and record.id not in {item.id for item in records}:
                records.append(record)
        known_ids = {record.id for record in records}
        group_ids = {group.id for group in file_state.groups}
        grouped_ids = set()
        dangling_memberships = 0
        reconciled_groups = []
        dangling_parents = 0
        for group in file_state.groups:
            members = []
            seen = set()
            for connection_id in group.connection_ids:
                if connection_id not in known_ids:
                    dangling_memberships += 1
                    continue
                if connection_id in seen:
                    continue
                seen.add(connection_id)
                members.append(connection_id)
                grouped_ids.add(connection_id)
            parent_id = group.parent_id
            if parent_id is not None and parent_id not in group_ids:
                parent_id = None
                dangling_parents += 1
            reconciled_groups.append(
                GroupFileState(
                    id=group.id,
                    name=group.name,
                    parent_id=parent_id,
                    order=group.order,
                    color=group.color,
                    connection_ids=tuple(members),
                )
            )

        roots = []
        seen_roots = set()
        dangling_roots = 0
        for connection_id in file_state.root_connections:
            if connection_id not in known_ids:
                dangling_roots += 1
                continue
            if connection_id in grouped_ids or connection_id in seen_roots:
                continue
            seen_roots.add(connection_id)
            roots.append(connection_id)
        for record in records:
            if record.id not in grouped_ids and record.id not in seen_roots:
                roots.append(record.id)
                seen_roots.add(record.id)

        metadata = {}
        dangling_metadata = 0
        for connection_id, values in file_state.metadata.items():
            if connection_id not in known_ids:
                dangling_metadata += 1
                continue
            metadata[connection_id] = values

        self._legacy_migration_result = LegacyMigrationResult(
            groups_migrated=len(reconciled_groups),
            dangling_memberships_removed=dangling_memberships,
            dangling_root_entries_removed=dangling_roots,
            dangling_metadata_entries_removed=dangling_metadata,
            dangling_parent_links_removed=dangling_parents,
        )
        logger.info(
            "Migrated legacy connection state groups=%d dangling_memberships=%d "
            "dangling_roots=%d dangling_metadata=%d dangling_parents=%d",
            len(reconciled_groups),
            dangling_memberships,
            dangling_roots,
            dangling_metadata,
            dangling_parents,
        )
        return ConnectionFileState(
            version=file_state.version,
            non_ssh_connections=file_state.non_ssh_connections,
            groups=tuple(reconciled_groups),
            root_connections=tuple(roots),
            metadata=metadata,
        )

    def _publish_state_locked(
        self,
        ssh_config: LoadedSshConfiguration,
        file_state: ConnectionFileState,
        *,
        migrated: bool = False,
    ) -> None:
        """Swap in validated in-memory state for the given sources.

        Cross-validation runs through the snapshot constructor before any
        field is reassigned, so a bad source set never publishes partial state.
        """
        connections = list(ssh_config.connections)
        for raw in file_state.non_ssh_connections:
            record = ConnectionRecord.from_dict(raw)
            if record.id and record.id not in {c.id for c in connections}:
                connections.append(record)

        groups_blob: Dict[str, Any] = {
            "groups": {
                group.id: group.to_dict() for group in file_state.groups
            },
            "connections": {},
            "root_connections": list(file_state.root_connections),
        }
        service = ConnectionService(autosave=False)
        service.replace_all(
            [record.data for record in connections],
            groups=groups_blob,
        )

        metadata: Dict[str, Dict[str, Any]] = {}
        for cid, values in file_state.metadata.items():
            # Metadata is auxiliary decoration.  Keep validated entries for
            # currently unavailable SSH aliases so a later reappearance can
            # restore the decoration without having to rewrite the sidecar.
            metadata[cid] = validate_safe_metadata(values)

        non_ssh_generations: Dict[str, int] = {}
        ssh_generations = {
            record.id: record.generation for record in ssh_config.connections
        }
        for record in service.ordered_records():
            if record.protocol != "ssh":
                non_ssh_generations[record.id] = self._non_ssh_generations.get(
                    record.id, record.generation
                )
            else:
                record.generation = ssh_generations.get(record.id, 0)

        ConnectionRepository._assemble(service, metadata, self._generation)

        self._service = service
        self._metadata = metadata
        self._persisted_root_order = tuple(file_state.root_connections)
        self._non_ssh_generations = non_ssh_generations
        self._migrated_legacy = migrated or self._migrated_legacy

    def _overlay_ssh_generations(self, config: LoadedSshConfiguration) -> None:
        """Copy the store's per-connection generations onto service records."""
        generations = {
            record.id: record.generation for record in config.connections
        }
        for record in self._service.ordered_records():
            if record.protocol == "ssh" and record.id in generations:
                record.generation = generations[record.id]

    def _generation_for_locked(self, connection_id: str) -> int:
        record = self._service.get(connection_id)
        if record is None:
            return 0
        if record.protocol != "ssh":
            return self._non_ssh_generations.get(connection_id, 0)
        return record.generation

    # ------------------------------------------------------------------
    # Snapshot assembly
    # ------------------------------------------------------------------

    @staticmethod
    def _assemble(
        service: ConnectionService,
        metadata: Mapping[str, Mapping[str, Any]],
        generation: int,
    ) -> ConnectionStoreSnapshot:
        records = service.ordered_records()
        connection_set = {record.id for record in records}
        group_names = {g.id: g.name for g in service.list_groups()}
        membership = service.group_membership_index()

        def _summary(record: ConnectionRecord) -> ConnectionSummary:
            port = int(record.port) if 1 <= int(record.port or 22) <= 65535 else 22
            groups = tuple(
                GroupReference(id=gid, name=group_names.get(gid, ""))
                for gid in membership.get(record.id, ())
            )
            return ConnectionSummary(
                id=ConnectionId(record.id),
                nickname=record.nickname,
                host=record.host or str(record.data.get("host") or record.id),
                hostname=record.hostname,
                username=record.username,
                port=port,
                protocol=record.protocol or "ssh",
                health=ConnectionHealth.UNKNOWN,
                groups=groups,
                display_name=_display_name_for_record(record),
                target_summary=describe_target(record.protocol, record.data),
            )

        connections = tuple(_summary(r) for r in records)
        groups = tuple(
            GroupSummary(
                id=group.id,
                name=group.name,
                parent_id=group.parent_id,
                order=group.order,
                color=group.color,
                connection_ids=tuple(
                    cid
                    for cid in group.connection_ids
                    if cid in connection_set
                ),
            )
            for group in service.list_groups()
        )
        grouped_ids = {
            cid
            for group in groups
            for cid in group.connection_ids
        }
        root = tuple(
            cid
            for cid in service.root_order()
            if cid in connection_set and cid not in grouped_ids
        )
        metadata_summaries = tuple(
            ConnectionMetadataSummary(
                connection_id=ConnectionId(cid),
                values=values,
            )
            for cid, values in metadata.items()
            if cid in connection_set
        )
        return ConnectionStoreSnapshot(
            generation=generation,
            connections=connections,
            groups=groups,
            root_connection_ids=root,
            metadata=metadata_summaries,
        )

    def _build_snapshot_locked(self) -> ConnectionStoreSnapshot:
        if self._identity_state is None:
            snapshot = self._assemble(self._service, self._metadata, self._generation)
        else:
            snapshot = self._assemble_uuid_snapshot_locked()
        return self._with_write_access_locked(snapshot)

    def _with_write_access_locked(
        self, snapshot: ConnectionStoreSnapshot
    ) -> ConnectionStoreSnapshot:
        """Mark what the daemon cannot write, so a frontend can say so first.

        An SSH connection is read-only when the file its Host block lives in
        cannot be replaced (a Home Manager link into /nix/store, a read-only
        mount); a new SSH connection is appended to the root config, so the
        snapshot carries the root's state too. Non-SSH connections live in
        the daemon's own state file and are never marked.
        """
        writable: Dict[str, bool] = {}

        def _writable(path: str) -> bool:
            if path not in writable:
                writable[path] = config_file_writable(Path(path))
            return writable[path]

        root_read_only = not _writable(str(self._ssh_store.root_path))
        sources = {
            record.id: _source_of(record)
            for record in self._service.ordered_records()
            if (record.protocol or "ssh") == "ssh"
        }
        connections = tuple(
            replace(summary, config_read_only=True)
            if sources.get(summary.id) and not _writable(sources[summary.id])
            else summary
            for summary in snapshot.connections
        )
        unavailable = self._ssh_unavailable
        if unavailable is not None:
            root_read_only = True
        if not root_read_only and connections == snapshot.connections:
            return snapshot
        return replace(
            snapshot,
            connections=connections,
            ssh_config_read_only=root_read_only,
            ssh_config_unavailable=unavailable[0] if unavailable else None,
            ssh_config_unavailable_path=unavailable[1] if unavailable else "",
        )

    def _assemble_uuid_snapshot_locked(self) -> ConnectionStoreSnapshot:
        """Build an alias-compatible snapshot from UUID-owned sidecar state."""
        state = self._identity_state
        assert state is not None
        active = {
            item.projection.alias: item
            for item in state.identities
            if not item.tombstone
        }
        records = tuple(self._service.ordered_records())
        aliases = {record.id for record in records}
        alias_to_id = {record.id: record.id for record in records}
        def public_id(alias: str) -> str:
            return alias_to_id.get(alias, alias)

        group_names = {group.id: group.name for group in self._service.list_groups()}
        groups = tuple(
            GroupSummary(
                id=group.id,
                name=group.name,
                parent_id=group.parent_id,
                order=group.order,
                color=group.color,
                connection_ids=tuple(
                    public_id(cid) for cid in group.connection_ids if cid in aliases
                ),
            )
            for group in self._service.list_groups()
        )
        grouped = {cid for group in groups for cid in group.connection_ids}
        root = tuple(
            public_id(cid)
            for cid in self._service.root_order()
            if cid in aliases and public_id(cid) not in grouped
        )
        summaries = []
        for record in records:
            identity = active.get(record.id) if record.protocol == "ssh" else None
            public = record.id
            try:
                record_port = int(record.port)
            except (TypeError, ValueError):
                record_port = 22
            groups_for_record = tuple(
                GroupReference(id=group.id, name=group_names.get(group.id, ""))
                for group in groups
                if public in group.connection_ids
            )
            summaries.append(
                ConnectionSummary(
                    id=ConnectionId(public),
                    nickname=record.nickname,
                    host=record.host or str(record.data.get("host") or record.id),
                    hostname=record.hostname,
                    username=record.username,
                    port=(record_port if 1 <= record_port <= 65535 else 22),
                    protocol=record.protocol or "ssh",
                    health=ConnectionHealth.UNKNOWN,
                    groups=groups_for_record,
                    display_name=_display_name_for_record(record, identity),
                    target_summary=describe_target(record.protocol, record.data),
                )
            )
        metadata = tuple(
            ConnectionMetadataSummary(
                connection_id=ConnectionId(public_id(cid)), values=values
            )
            for cid, values in self._metadata.items()
            if cid in aliases
        )
        return ConnectionStoreSnapshot(
            generation=self._generation,
            connections=tuple(summaries),
            groups=groups,
            root_connection_ids=root,
            metadata=metadata,
        )

    def _build_file_state_locked(self) -> ConnectionFileState:
        self._sync_persisted_root_order_locked()
        groups = tuple(
            GroupFileState(
                id=g.id,
                name=g.name,
                parent_id=g.parent_id,
                order=g.order,
                color=g.color,
                connection_ids=tuple(g.connection_ids),
            )
            for g in self._service.list_groups()
        )
        non_ssh = tuple(
            copy.deepcopy(record.data)
            for record in self._service.ordered_records()
            if record.protocol != "ssh"
        )
        return ConnectionFileState(
            version=1,
            non_ssh_connections=non_ssh,
            groups=groups,
            root_connections=self._persisted_root_order,
            metadata=thaw_safe_metadata(self._metadata),
        )

    def _sync_persisted_root_order_locked(self) -> None:
        """Apply current root membership while retaining dormant sidecar ids."""
        current_ids = {
            record.id for record in self._service.ordered_records()
        }
        current_root = [
            cid for cid in self._service.root_order() if cid in current_ids
        ]
        current_root_ids = set(current_root)
        merged: List[str] = []
        next_root = 0
        for cid in self._persisted_root_order:
            if cid in current_root_ids:
                merged.append(current_root[next_root])
                next_root += 1
            elif cid not in current_ids:
                merged.append(cid)
        merged.extend(current_root[next_root:])
        self._persisted_root_order = tuple(merged)

    # ------------------------------------------------------------------
    # Transactional CRUD
    # ------------------------------------------------------------------

    def _begin(self) -> ConnectionStoreSnapshot:
        if self._ssh_unavailable is not None:
            logger.warning(
                "Refusing a connection change: the SSH config cannot be read "
                "(%s: %s), so nothing is saved until it can be",
                self._ssh_unavailable[0].value,
                self._ssh_unavailable[1],
            )
            raise CoreError(
                ErrorCode.SSH_CONFIG_READ_ONLY,
                "The SSH configuration cannot be read",
                diagnostic_category="permission",
                diagnostic_reason="ssh config not readable",
            )
        return self._build_snapshot_locked()

    @contextmanager
    def _mutation_scope(self):
        with self._lock:
            yield
        self._dispatch_pending_changes()

    def _commit(self, before: ConnectionStoreSnapshot) -> None:
        self._notify(before, self._build_snapshot_locked())

    def _resync_from_files(self) -> None:
        """Restore in-memory state to match the persisted files after a failure."""
        self._load_state_locked()

    def _require_identity_state_locked(self) -> IdentityStateV2:
        if self._identity_state_unavailable or self._identity_state is None:
            # Say why on every refusal, not only once at startup.  A user who
            # hits this sees a save do nothing; the log has to connect that
            # back to the file, or the failure is unactionable.
            logger.error(
                "Refusing a connection change: %s could not be read or "
                "written at startup (reason=%s), so saving is disabled. See "
                "the earlier 'Connection state file is unusable' error.",
                self._state_path,
                self._identity_unavailable_reason or "unknown",
            )
            raise CoreError(
                ErrorCode.CONNECTION_STATE_IO_ERROR,
                "UUID identity state is unavailable",
                diagnostic_category="identity_state_unavailable",
                diagnostic_reason="identity sidecar could not be read or written",
            )
        return self._identity_state

    def _resolve_internal_id_locked(self, connection_id: str) -> str:
        """Resolve an internal UUID or current alias to the service alias."""
        if self._service.get(connection_id) is not None:
            return connection_id
        if self._identity_state is not None:
            for identity in self._identity_state.identities:
                if not identity.tombstone and identity.uuid == connection_id:
                    return identity.projection.alias
        return connection_id

    def _resolve_public_id(self, connection_id: str) -> str:
        with self._lock:
            public_id = str(connection_id)
            self._assert_not_unresolved_locked(public_id)
            return self._resolve_internal_id_locked(public_id)

    def _assert_not_unresolved_locked(self, connection_id: str) -> None:
        state = self._identity_state
        if state is None:
            return
        aliases = {
            projection.alias
            for ambiguity in state.pending_ambiguities
            for projection in ambiguity.new_projections
        }
        if connection_id in aliases:
            raise CoreError(
                ErrorCode.MUTATION_AMBIGUOUS,
                "Connection identity is unresolved for the current SSH configuration",
                details={"refusal": "identity_unresolved"},
            )

    def public_id_for(self, connection_id: str) -> str:
        with self._lock:
            internal = self._resolve_internal_id_locked(connection_id)
            return internal

    def ssh_alias_for(self, connection_id: str) -> str:
        """Resolve an app identity to the current OpenSSH selector."""
        with self._lock:
            return self._resolve_internal_id_locked(str(connection_id))

    def _reconcile_loaded_identity_locked(
        self,
        ssh_config: LoadedSshConfiguration,
        *,
        explicit_continuity: Optional[Mapping[str, str]] = None,
        persist: bool = False,
    ) -> None:
        """Run the single reconciliation path for fresh loader data."""
        state = self._require_identity_state_locked()
        next_state = reconcile_identity_state(
            state,
            projections_from_records(ssh_config.connections),
            ssh_config_revision=ssh_config.root_revision,
            explicit_continuity=explicit_continuity or {},
        )
        self._identity_state = next_state
        self._loaded_ssh_config = ssh_config
        self._publish_state_locked(
            ssh_config,
            state_to_service_file_state(next_state, ssh_config.connections),
            migrated=False,
        )
        if persist and next_state != state:
            write_identity_state_v2(self._state_path, next_state)

    def _prepare_identity_intent_locked(
        self,
        prepared: Any,
        *,
        operation_label: str,
        explicit_continuity: Optional[Mapping[str, str]] = None,
        display_names: Optional[Mapping[str, str]] = None,
        target_transform: Optional[Callable[[IdentityStateV2], IdentityStateV2]] = None,
    ) -> IdentityTransactionIntent:
        """Build and durably record a complete target snapshot before SSH commit."""
        state = self._require_identity_state_locked()
        preview = self._ssh_store.preview_prepared(prepared)
        target = reconcile_identity_state(
            state,
            projections_from_records(preview.connections),
            ssh_config_revision=prepared.target_revision,
            explicit_continuity=explicit_continuity or {},
        )
        if display_names:
            target = replace(
                target,
                identities=tuple(
                    replace(identity, display_name=display_names.get(
                        identity.projection.alias, identity.display_name
                    ).strip())
                    if not identity.tombstone
                    and identity.projection.alias in display_names
                    else identity
                    for identity in target.identities
                ),
            )
        if target_transform is not None:
            target = target_transform(target)
        # A durable managed transaction always advances the sidecar exactly
        # once.  The reconciliation adapter already advances changed states,
        # but applying display-name continuity after reconciliation can make
        # an otherwise unchanged target different without changing its
        # generation.  Normalize both cases to the intent invariant rather
        # than allowing IdentityTransactionIntent to reject the request.
        target = replace(
            target,
            sidecar_generation=state.sidecar_generation + 1,
        )
        kind = "pending_ambiguity" if target.pending_ambiguities else "normal"
        intent = IdentityTransactionIntent(
            transaction_id=new_uuid4(),
            base_ssh_revision=prepared.base_revision,
            target_ssh_revision=prepared.target_revision,
            base_sidecar_generation=state.sidecar_generation,
            operation_label=operation_label,
            operation_kind=kind,
            target_state=target,
        )
        write_pending_identity_transaction(
            identity_transaction_intent_path(self._state_path), intent
        )
        return intent

    @staticmethod
    def _projection_semantics(projection) -> tuple:
        """Return the loader evidence that must agree across a commit."""
        return (
            projection.alias,
            projection.hostname,
            projection.port,
            projection.username,
            projection.identity_files,
            projection.destination_evidence,
            projection.username_literal,
            projection.username_is_explicit,
            projection.identity_file_evidence,
        )

    def _verify_committed_target_locked(
        self,
        intent: IdentityTransactionIntent,
        committed: LoadedSshConfiguration,
    ) -> None:
        """Reject a prepared target whose committed loader view differs."""
        if committed.root_revision != intent.target_ssh_revision:
            raise CoreError(
                ErrorCode.STALE_CONNECTION_STATE,
                "The committed SSH configuration differs from the prepared target",
            )
        actual = {
            item.alias: item
            for item in projections_from_records(committed.connections)
        }
        expected = {
            item.projection.alias: item.projection
            for item in intent.target_state.identities
            if not item.tombstone
        }
        for ambiguity in intent.target_state.pending_ambiguities:
            expected.update({
                item.alias: item for item in ambiguity.new_projections
            })
        if set(actual) - set(expected):
            raise CoreError(
                ErrorCode.STALE_CONNECTION_STATE,
                "The committed SSH configuration differs from the prepared target",
            )
        for alias, projection in actual.items():
            if self._projection_semantics(projection) != self._projection_semantics(
                expected[alias]
            ):
                raise CoreError(
                    ErrorCode.STALE_CONNECTION_STATE,
                    "The committed SSH configuration differs from the prepared target",
                )

    def _commit_identity_target_locked(
        self,
        intent: IdentityTransactionIntent,
        committed: LoadedSshConfiguration,
        captured,
    ) -> None:
        """Commit and record the exact target before clearing its intent.

        The sidecar post-write token is deliberately captured here, immediately
        after the target write and before any caller can clear ``.pending``.
        That keeps rollback able to restore both durable resources if intent
        cleanup fails after unlink or during its parent-directory fsync.
        """
        self._verify_committed_target_locked(intent, committed)
        # Keep the ordinary persistence hook observable for rollback/crash
        # tests, while making its input unambiguously the complete intent
        # target rather than a service-derived reconstruction.
        self._pending_identity_target = intent.target_state
        try:
            self._persist_state_file_locked()
        finally:
            self._pending_identity_target = None
        self._record_post_write_locked(captured, self._state_path)
        self._identity_state = intent.target_state
        self._identity_state_unavailable = False
        self._loaded_ssh_config = committed
        self._publish_state_locked(
            committed,
            state_to_service_file_state(
                intent.target_state, committed.connections
            ),
            migrated=False,
        )

    def _duplicate_target_placement(
        self,
        source_alias: str,
        duplicate_alias: str,
    ) -> Callable[[IdentityStateV2], IdentityStateV2]:
        """Build the complete UUID placement for a duplicate before intent."""
        state = self._require_identity_state_locked()
        source = next(
            item for item in state.identities
            if not item.tombstone and item.projection.alias == source_alias
        )

        def transform(target: IdentityStateV2) -> IdentityStateV2:
            duplicate = next(
                item for item in target.identities
                if not item.tombstone and item.projection.alias == duplicate_alias
            )
            source_ref = ConnectionReference(ReferenceKind.SSH_UUID, source.uuid)
            duplicate_ref = ConnectionReference(ReferenceKind.SSH_UUID, duplicate.uuid)
            groups = []
            grouped = set()
            for group in target.groups:
                members = list(group.members)
                if source_ref in members and duplicate_ref not in members:
                    members.append(duplicate_ref)
                grouped.update(members)
                groups.append(replace(group, members=tuple(members)))
            roots = [
                item for item in target.root_connections
                if item != duplicate_ref
            ]
            if source_ref not in grouped and duplicate_ref not in roots:
                roots.append(duplicate_ref)
            return replace(
                target,
                groups=tuple(groups),
                root_connections=tuple(roots),
            )

        return transform

    @staticmethod
    def _created_target_placement(
        group_ids: Mapping[str, str],
    ) -> Callable[[IdentityStateV2], IdentityStateV2]:
        """Build the UUID placement of new aliases in their groups before intent.

        ``group_ids`` maps an alias to its group; an alias that is not
        listed, or that names no existing group, stays at the root where
        reconciliation put it.
        """

        def transform(target: IdentityStateV2) -> IdentityStateV2:
            known = {group.id for group in target.groups}
            members: Dict[str, List[ConnectionReference]] = {}
            for item in target.identities:
                group_id = (
                    None if item.tombstone
                    else group_ids.get(item.projection.alias)
                )
                if group_id in known:
                    members.setdefault(group_id, []).append(
                        ConnectionReference(ReferenceKind.SSH_UUID, item.uuid)
                    )
            placed = {item for added in members.values() for item in added}
            return replace(
                target,
                groups=tuple(
                    replace(
                        group,
                        members=tuple(
                            item for item in group.members if item not in placed
                        ) + tuple(members.get(group.id, ())),
                    )
                    for group in target.groups
                ),
                root_connections=tuple(
                    item for item in target.root_connections
                    if item not in placed
                ),
            )

        return transform

    def _finish_identity_intent_locked(self) -> None:
        clear_pending_identity_transaction(identity_transaction_intent_path(self._state_path))

    def _sync_identity_placements_from_service_locked(
        self,
        *,
        explicit_continuity: Optional[Mapping[str, str]] = None,
    ) -> IdentityStateV2:
        """Convert temporary alias service placement back to UUID references."""
        state = self._require_identity_state_locked()
        records = tuple(self._service.ordered_records())
        alias_to_uuid = {
            identity.projection.alias: identity.uuid
            for identity in state.identities
            if not identity.tombstone
        }
        for old_alias, new_alias in (explicit_continuity or {}).items():
            identity = next(
                (
                    item
                    for item in state.identities
                    if not item.tombstone and item.projection.alias == old_alias
                ),
                None,
            )
            if identity is not None:
                alias_to_uuid[new_alias] = identity.uuid
        non_ssh_ids = {
            record.id for record in records if record.protocol != "ssh"
        }
        def reference(cid: str) -> Optional[ConnectionReference]:
            if cid in alias_to_uuid:
                return ConnectionReference(ReferenceKind.SSH_UUID, alias_to_uuid[cid])
            if cid in non_ssh_ids:
                return ConnectionReference(ReferenceKind.NON_SSH_ID, cid)
            return None

        # Identities the service genuinely cannot resolve/render right now
        # (a pending SSH-config-edit ambiguity), as opposed to ones it has
        # simply moved elsewhere. Only these may have their old placement
        # preserved below — a resolvable identity's old placement (e.g. a
        # group it was just moved out of) must not survive the resync, or
        # every ordinary move accumulates a stale duplicate membership.
        unresolved_uuids = {
            uuid for ambiguity in state.pending_ambiguities for uuid in ambiguity.old_uuids
        }

        old_groups = {group.id: group for group in state.groups}
        groups = []
        for group in self._service.list_groups():
            members = []
            for cid in group.connection_ids:
                item = reference(cid)
                if item is not None and item not in members:
                    members.append(item)
            # Keep unresolved old UUID ownership in place until ambiguity is
            # explicitly resolved; service projection cannot render it.
            previous = old_groups.get(group.id)
            if previous is not None:
                for item in previous.members:
                    if item not in members:
                        if item.kind is ReferenceKind.SSH_UUID and item.value in unresolved_uuids:
                            members.append(item)
            groups.append(
                UuidGroupState(
                    id=group.id,
                    name=group.name,
                    members=tuple(members),
                    parent_id=group.parent_id,
                    order=group.order,
                    color=group.color,
                )
            )
        grouped = {item for group in groups for item in group.members}
        roots = []
        for cid in self._service.root_order():
            item = reference(cid)
            if item is not None and item not in grouped and item not in roots:
                roots.append(item)
        # Preserve placement of unresolved old active identities.
        for item in state.root_connections:
            if item not in grouped and item not in roots:
                if item.kind is ReferenceKind.NON_SSH_ID and item.value not in non_ssh_ids:
                    continue
                if item.kind is ReferenceKind.SSH_UUID and item.value not in unresolved_uuids:
                    continue
                roots.append(item)
        current_aliases = {
            record.id for record in records if record.protocol == "ssh"
        }
        identities_by_uuid = {identity.uuid: identity for identity in state.identities}
        metadata = {}
        # Preserve UUID-owned state that cannot currently be projected because
        # its alias is part of a pending ambiguity.  Only a visible active
        # alias whose metadata is absent is treated as an explicit removal.
        for uuid, values in state.metadata.items():
            identity = identities_by_uuid.get(uuid)
            if (
                identity is None
                or identity.tombstone
                or identity.projection.alias not in current_aliases
                or identity.projection.alias in self._metadata
            ):
                metadata[uuid] = values
        for cid, values in self._metadata.items():
            if cid in alias_to_uuid:
                metadata[alias_to_uuid[cid]] = values
            elif cid in non_ssh_ids:
                # Non-SSH metadata is stored in its own namespace below.
                continue
        # Rebuild from live working metadata only — do not carry forward
        # entries for deleted connections or explicitly cleared metadata.
        non_ssh_metadata = {
            record.id: self._metadata[record.id]
            for record in records
            if record.protocol != "ssh" and record.id in self._metadata
        }
        candidate = replace(
            state,
            groups=tuple(groups),
            root_connections=tuple(roots),
            metadata=metadata,
            non_ssh_connections=tuple(
                copy.deepcopy(record.data)
                for record in records
                if record.protocol != "ssh"
            ),
            non_ssh_metadata=non_ssh_metadata,
        )
        if candidate != state:
            candidate = replace(candidate, sidecar_generation=state.sidecar_generation + 1)
        self._identity_state = candidate
        return candidate

    def _capture_transaction_files_locked(
        self,
        ssh_target: Optional[Path] = None,
        *,
        more_ssh_targets: Iterable[Path] = (),
    ):
        """Capture pre-write state for every file the mutation will touch.

        Returns a dict mapping each ``Path`` to a tuple of:
        ``(
            pre_existed: bool,
            pre_bytes: bytes,
            pre_mode: int,
            touched_by_daemon: bool,        # True only after confirmed daemon write
            post_bytes: Optional[bytes],     # daemon-written content (filled after write)
            post_identity: Optional[tuple],  # (dev, inode) after write (filled after write)
            post_mode: Optional[int],        # mode after write (filled after write)
        )``

        ``touched_by_daemon`` starts ``False`` and becomes ``True`` only after
        a confirmed daemon write.  Recording the post-write token uses
        non-following ``open``/``fstat`` checks.

        Non-SSH mutations must not capture or restore the SSH root, so
        callers must only pass ``ssh_target`` for SSH mutations.
        ``more_ssh_targets`` adds further files for a batch that writes
        several SSH sources in one transaction.
        """
        paths = {self._state_path}
        # SSH config files are keyed by the file a link names, the same file
        # the config store writes, so a Home Manager / Stow / chezmoi link is
        # captured, verified and rolled back like a regular file.
        if ssh_target is not None:
            paths.add(resolve_config_link(Path(ssh_target)))
        paths.update(resolve_config_link(Path(t)) for t in more_ssh_targets)
        captured = {}
        for path in paths:
            path = Path(path)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                captured[path] = (False, b"", 0, False, None, None, None)
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                logger.error(
                    "Cannot save: %s is not a regular file (it is a %s). "
                    "The daemon never writes through one; replace it with a "
                    "regular file.",
                    path,
                    "symbolic link" if stat.S_ISLNK(info.st_mode) else "special file",
                )
                raise CoreError(
                    ErrorCode.CONNECTION_STATE_IO_ERROR,
                    "The mutation target is unsafe",
                )
            flags = _RAW_READ_FLAGS
            try:
                fd = os.open(path, flags)
            except OSError as exc:
                # Every mutation captures before it writes, so this is where a
                # file the daemon cannot open stops a save.  Raising the raw
                # OSError here escaped as an unexplained failure -- the exact
                # silent save this logging exists to prevent.
                logger.error(
                    "Cannot save: %s could not be opened (%s). %s",
                    path,
                    type(exc).__name__,
                    self._identity_failure_hint(type(exc).__name__, exc),
                )
                raise CoreError(
                    ErrorCode.CONNECTION_STATE_IO_ERROR,
                    "The connection state file could not be read",
                    diagnostic_category="io_error",
                    diagnostic_reason="mutation target could not be opened",
                ) from exc
            try:
                opened = os.fstat(fd)
                if opened.st_dev != info.st_dev or opened.st_ino != info.st_ino:
                    raise CoreError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "The mutation target changed during capture",
                    )
                chunks = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                captured[path] = (
                    True,
                    b"".join(chunks),
                    stat.S_IMODE(opened.st_mode),
                    False,    # touched_by_daemon starts False
                    None,     # post_bytes filled after write
                    None,     # post_identity filled after write
                    None,     # post_mode filled after write
                )
            finally:
                os.close(fd)
        return captured

    def _record_post_write_locked(self, captured, path: Path) -> None:
        """Record the daemon-written file identity, bytes, and mode for later verification.

        Uses non-following ``open``/``fstat`` checks.  If the daemon wrote the
        file but cannot securely record its post state, or if a regular file
        was replaced between the daemon write and post-write capture, raises
        ``MUTATION_AMBIGUOUS``.
        """
        if path not in captured:
            path = resolve_config_link(Path(path))
            if path not in captured:
                return
        try:
            flags = _RAW_READ_FLAGS
            fd = os.open(str(path), flags)
            try:
                st = os.fstat(fd)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    # File was replaced with a symlink or non-regular file.
                    # Do not mark as daemon-owned.
                    raise CoreError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "The mutation target became unsafe after daemon write",
                    )
                post_bytes = b""
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    post_bytes += chunk
                entry = captured[path]
                captured[path] = (
                    entry[0], entry[1], entry[2],
                    True,  # touched_by_daemon
                    post_bytes,
                    (st.st_dev, st.st_ino),
                    stat.S_IMODE(st.st_mode),  # post_mode
                )
            finally:
                os.close(fd)
        except CoreError:
            raise
        except OSError as exc:
            raise CoreError(
                ErrorCode.MUTATION_AMBIGUOUS,
                "Could not record post-write state for rollback verification",
            ) from exc

    def _restore_transaction_files_locked(self, captured) -> None:
        """Restore pre-write bytes, existence, and mode.  Rejects symlinks
        and verifies the current file is still the daemon-written version
        before overwriting.

        For ``touched_by_daemon=False``: do not restore or delete the file;
        preserve any external change and resynchronize from disk.

        A rollback is successful only when original bytes, existence, and
        mode are all restored.  If mode cannot be restored, raises
        ``MUTATION_AMBIGUOUS``.
        """
        for path, (existed, data, mode, touched, post_bytes, post_identity, post_mode) in captured.items():
            if not touched:
                # The daemon never wrote this file — preserve external changes.
                # Do not restore or delete it.
                continue
            if not existed:
                # The file did not exist before the mutation, and the daemon
                # created it.  Delete only when the current file exactly
                # matches the daemon-created post-write token.
                try:
                    st = os.lstat(path)
                except FileNotFoundError:
                    continue  # Already gone — fine.
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise CoreError(ErrorCode.MUTATION_AMBIGUOUS, "The mutation target is unsafe")
                if post_identity is not None and (st.st_dev, st.st_ino) != post_identity:
                    raise CoreError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "The mutation target was replaced externally",
                    )
                if post_bytes is not None:
                    try:
                        current_bytes = path.read_bytes()
                    except OSError as exc:
                        raise CoreError(
                            ErrorCode.MUTATION_AMBIGUOUS,
                            "Could not verify the mutation target for rollback",
                        ) from exc
                    if current_bytes != post_bytes:
                        raise CoreError(
                            ErrorCode.MUTATION_AMBIGUOUS,
                            "The mutation target was modified externally",
                        )
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            # File pre-existed and was touched by daemon.
            # Verify the file hasn't been externally modified since the daemon wrote it.
            if post_bytes is not None and post_identity is not None:
                try:
                    st = os.lstat(path)
                except FileNotFoundError:
                    # File was externally deleted — treat as ambiguity.
                    raise CoreError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "The mutation target changed during rollback",
                    ) from None
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise CoreError(ErrorCode.MUTATION_AMBIGUOUS, "The mutation target is unsafe")
                if (st.st_dev, st.st_ino) != post_identity:
                    # File identity changed — an external edit occurred.
                    raise CoreError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "The mutation target was modified externally",
                    )
                try:
                    current_bytes = path.read_bytes()
                except OSError as exc:
                    raise CoreError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "Could not verify the mutation target for rollback",
                    ) from exc
                if current_bytes != post_bytes:
                    raise CoreError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "The mutation target was modified externally",
                    )
            try:
                _atomic_write_text(path, data.decode("utf-8"))
            except OSError as exc:
                raise CoreError(
                    ErrorCode.MUTATION_AMBIGUOUS,
                    "Could not restore the mutation target",
                ) from exc
            try:
                os.chmod(path, mode, follow_symlinks=False)
            except OSError as exc:
                # Mode restoration failed — resynchronize and report ambiguity.
                try:
                    self._resync_from_files()
                except Exception:
                    pass
                raise CoreError(
                    ErrorCode.MUTATION_AMBIGUOUS,
                    "Could not restore the mutation target mode",
                ) from exc

    def _rollback_after_failure_locked(self, captured, ssh_target: Optional[Path] = None) -> None:
        try:
            self._restore_transaction_files_locked(captured)
            self._resync_from_files()
        except CoreError as rollback_error:
            if rollback_error.code is ErrorCode.MUTATION_AMBIGUOUS:
                # External edit detected — resync from disk and report ambiguity.
                try:
                    self._resync_from_files()
                except Exception:
                    pass
                raise
            try:
                self._resync_from_files()
            except Exception:
                pass
            raise CoreError(
                ErrorCode.MUTATION_AMBIGUOUS,
                "The connection mutation outcome could not be determined",
            ) from rollback_error
        except Exception as rollback_error:
            try:
                self._resync_from_files()
            except Exception:
                pass
            raise CoreError(
                ErrorCode.MUTATION_AMBIGUOUS,
                "The connection mutation outcome could not be determined",
            ) from rollback_error

    def _validate_new_nickname(self, nickname: str) -> str:
        try:
            nickname = validate_ssh_host_alias(nickname)
        except ValueError as error:
            raise CoreError(ErrorCode.VALIDATION_ERROR, str(error)) from error
        existing = {c.id for c in self._service.ordered_records()}
        if nickname in existing:
            raise CoreError(
                ErrorCode.CONNECTION_ALREADY_EXISTS,
                "A connection with this name already exists",
            )
        return nickname

    def create_connection(self, data: Mapping[str, Any]) -> ConnectionRecord:
        with self._mutation_scope():
            before = self._begin()
            disk_before = self._capture_transaction_files_locked(self._ssh_store.root_path)
            payload = dict(data)
            payload.pop("uuid", None)
            try:
                validate_ssh_host_alias(str(payload.get("nickname") or ""))
            except ValueError as error:
                raise CoreError(ErrorCode.VALIDATION_ERROR, str(error)) from error
            protocol = str(payload.get("protocol") or "ssh").strip() or "ssh"
            try:
                if protocol == "ssh":
                    self._sync_identity_placements_from_service_locked()
                    ssh_payload = dict(payload)
                    ssh_payload.pop("display_name", None)
                    prepared = self._ssh_store.prepare_create(ssh_payload)
                    requested_name = str(payload.get("display_name") or "").strip()
                    intent = self._prepare_identity_intent_locked(
                        prepared,
                        operation_label="create",
                        display_names=(
                            {str(payload.get("nickname")): requested_name}
                            if requested_name else None
                        ),
                    )
                    result = self._ssh_store.commit_prepared(prepared)
                    self._record_post_write_locked(
                        disk_before, Path(result.touched_path)
                    ) if result.touched_path else None
                    committed = result.config
                    self._commit_identity_target_locked(intent, committed, disk_before)
                    created = self._service.get(result.connection_id)
                    if created is None:
                        raise _repository_error("The committed connection was not found")
                else:
                    nickname = self._validate_new_nickname(
                        str(payload.get("nickname") or "")
                    )
                    payload["id"] = nickname
                    payload["nickname"] = nickname
                    payload["generation"] = 1
                    created = self._service.create(payload)
                    self._non_ssh_generations[created.id] = 1
                # Root order / membership / metadata always live in
                # connections.json; persist it after every committed mutation.
                if protocol != "ssh":
                    self._persist_state_file_locked()
                if protocol == "ssh":
                    self._finish_identity_intent_locked()
            except Exception:
                self._rollback_after_failure_locked(disk_before)
                raise
            self._commit(before)
            return self._service.get(created.id)

    def create_connections(
        self, items: Sequence[Mapping[str, Any]]
    ) -> Tuple[Union[ConnectionRecord, CoreError], ...]:
        """Create several SSH connections in one transaction.

        :meth:`create_connection` loads, previews and rewrites the whole SSH
        configuration and identity state, so calling it per entry of an
        import costs the square of the entries.  Here that work is done
        once for the batch.

        An item may name the group it belongs to as ``group_id``.  Returns
        one entry per item, in order: the created record, or the error that
        kept that item out of the batch.  A failure of the transaction
        itself is raised and leaves nothing created.
        """
        if not items:
            return ()
        if any(
            (str(item.get("protocol") or "ssh").strip() or "ssh") != "ssh"
            for item in items
        ):
            raise CoreError(
                ErrorCode.VALIDATION_ERROR,
                "Only SSH connections can be created together",
            )
        with self._mutation_scope():
            before = self._begin()
            disk_before = self._capture_transaction_files_locked(self._ssh_store.root_path)
            created_ids: Tuple[str, ...] = ()
            try:
                prepared, rejected = self._ssh_store.prepare_create_many(
                    [
                        {
                            key: value for key, value in item.items()
                            if key not in ("display_name", "group_id")
                        }
                        for item in items
                    ],
                    reserved_ids={
                        record.id for record in self._service.ordered_records()
                    },
                )
                if prepared is not None:
                    self._sync_identity_placements_from_service_locked()
                    created_ids = prepared.connection_ids
                    accepted = dict(zip(created_ids, (
                        item for index, item in enumerate(items)
                        if index not in rejected
                    )))
                    intent = self._prepare_identity_intent_locked(
                        prepared,
                        operation_label="create_many",
                        display_names={
                            alias: str(item["display_name"])
                            for alias, item in accepted.items()
                            if str(item.get("display_name") or "").strip()
                        },
                        target_transform=self._created_target_placement({
                            alias: str(item["group_id"])
                            for alias, item in accepted.items()
                            if item.get("group_id")
                        }),
                    )
                    result = self._ssh_store.commit_prepared(prepared)
                    if result.touched_path:
                        self._record_post_write_locked(
                            disk_before, Path(result.touched_path),
                        )
                    self._commit_identity_target_locked(
                        intent, result.config, disk_before
                    )
                    if any(self._service.get(alias) is None for alias in created_ids):
                        raise _repository_error("The committed connection was not found")
                    self._finish_identity_intent_locked()
            except Exception:
                self._rollback_after_failure_locked(disk_before)
                raise
            self._commit(before)
            created = iter(created_ids)
            return tuple(
                rejected[index] if index in rejected
                else self._service.get(next(created))
                for index in range(len(items))
            )

    def update_connection(
        self,
        connection_id: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int] = None,
        shared_block: bool = False,
    ) -> ConnectionRecord:
        with self._mutation_scope():
            before = self._begin()
            connection_id = self._resolve_internal_id_locked(connection_id)
            self._assert_not_unresolved_locked(connection_id)
            existing = self._service.get(connection_id)
            if existing is None:
                raise CoreError(
                    ErrorCode.CONNECTION_NOT_FOUND,
                    "The connection does not exist",
                )
            disk_before = self._capture_transaction_files_locked(
                Path(existing.source) if existing.protocol == "ssh" and existing.source else None
            )
            payload = dict(data)
            payload.pop("uuid", None)
            protocol = str(
                payload.get("protocol") or existing.protocol or "ssh"
            ).strip() or "ssh"
            new_nick = str(payload.get("nickname") or "").strip()
            if new_nick:
                try:
                    validate_ssh_host_alias(new_nick)
                except ValueError as error:
                    raise CoreError(ErrorCode.VALIDATION_ERROR, str(error)) from error
            if new_nick and new_nick != connection_id:
                self._validate_new_nickname(new_nick)
            try:
                if protocol == "ssh":
                    self._sync_identity_placements_from_service_locked()
                    prepared = self._ssh_store.prepare_update(
                        connection_id,
                        payload,
                        expected_generation=expected_generation,
                        shared_block=shared_block,
                    )
                    planned_name = str(payload.get("nickname") or connection_id)
                    planned_continuity = (
                        {connection_id: planned_name}
                        if planned_name != connection_id else {}
                    )
                    intent = self._prepare_identity_intent_locked(
                        prepared,
                        operation_label="update",
                        explicit_continuity=planned_continuity,
                        display_names=(
                            {planned_name: str(payload["display_name"]).strip()}
                            if payload.get("display_name")
                            else None
                        ),
                    )
                    result = self._ssh_store.commit_prepared(prepared)
                    new_id = result.connection_id
                    if result.touched_path:
                        self._record_post_write_locked(
                            disk_before, Path(result.touched_path),
                        )
                    committed = result.config
                    self._commit_identity_target_locked(intent, committed, disk_before)
                    updated = self._service.get(new_id)
                    if updated is None:
                        raise _repository_error("The committed connection was not found")
                else:
                    if (
                        expected_generation is not None
                        and expected_generation
                        != self._non_ssh_generations.get(connection_id, 0)
                    ):
                        raise CoreError(
                            ErrorCode.STALE_CONNECTION_STATE,
                            "The connection has been modified since it was last read",
                        )
                    nickname = new_nick or connection_id
                    payload["id"] = nickname
                    payload["nickname"] = nickname
                    current_generation = self._non_ssh_generations.get(
                        connection_id, existing.generation
                    )
                    next_generation = current_generation + 1
                    payload["generation"] = next_generation
                    updated = self._service.update(connection_id, payload)
                    if new_nick and new_nick != connection_id:
                        self._non_ssh_generations.pop(connection_id, None)
                        self._non_ssh_generations[new_nick] = next_generation
                    else:
                        self._non_ssh_generations[connection_id] = next_generation
                if protocol != "ssh":
                    self._migrate_metadata_on_rename(connection_id, updated.id)
                    self._persist_state_file_locked()
                if protocol == "ssh":
                    self._finish_identity_intent_locked()
            except Exception:
                self._rollback_after_failure_locked(disk_before)
                raise
            self._commit(before)
            return self._service.get(updated.id)

    def uneditable_ssh_connections(
        self, connection_ids: Sequence[str]
    ) -> Dict[str, CoreError]:
        """Those of *connection_ids* :meth:`update_ssh_connections` refuses
        for how the SSH config declares them, each with its error."""
        if not connection_ids:
            return {}
        return self._ssh_store.structured_edit_refusals(connection_ids)

    def update_ssh_connections(
        self,
        updates: Mapping[str, Mapping[str, Any]],
        metadata_for: Callable[[ConnectionRecord], Mapping[str, Any]],
        *,
        check: Optional[Callable[[str, str, str], Mapping[int, str]]] = None,
        dry_run: bool = False,
    ) -> Dict[str, CoreError]:
        """Update several SSH connections, and their metadata, together.

        :meth:`update_connection` reloads and rewrites the whole store, so
        applying one login profile to n hosts with it cost n times the store.
        Here that is done once per declaring file, committed like a batch
        delete (see :meth:`delete_connections` for what a crash between two
        files leaves).  Connections keep their names.  ``metadata_for`` is
        given each record as written and returns the metadata to merge into
        it, ``None`` removing a key.  With ``check`` (see
        ``SshConfigStore.prepare_accepted_update_many``) a host whose block
        OpenSSH would refuse is not written either.  ``dry_run`` writes
        nothing and only tells which would be refused.

        Returns the connections that were refused, each with its error; a
        failure of the transaction itself is raised and changes nothing.
        """
        if not updates:
            return {}
        with self._mutation_scope():
            before = self._begin()
            rejected: Dict[str, CoreError] = {}
            by_source: Dict[Path, Dict[str, Mapping[str, Any]]] = {}
            for connection_id, data in updates.items():
                try:
                    self._assert_not_unresolved_locked(connection_id)
                except CoreError as error:
                    rejected[connection_id] = error
                    continue
                existing = self._service.get(connection_id)
                source = _source_of(existing) if existing is not None else None
                if existing is None or existing.protocol != "ssh" or not source:
                    rejected[connection_id] = CoreError(
                        ErrorCode.CONNECTION_NOT_FOUND,
                        "The connection does not exist",
                    )
                    continue
                payload = dict(data)
                payload.pop("display_name", None)
                by_source.setdefault(Path(source), {})[connection_id] = payload
            disk_before = self._capture_transaction_files_locked(
                more_ssh_targets=list(by_source)
            )
            try:
                for items in by_source.values():
                    self._sync_identity_placements_from_service_locked()
                    prepared, refused = (
                        self._ssh_store.prepare_accepted_update_many(items, check)
                    )
                    rejected.update(refused)
                    if prepared is None or dry_run:
                        continue
                    intent = self._prepare_identity_intent_locked(
                        prepared, operation_label="update_many"
                    )
                    result = self._ssh_store.commit_prepared(prepared)
                    if result.touched_path:
                        self._record_post_write_locked(
                            disk_before, Path(result.touched_path),
                        )
                    self._commit_identity_target_locked(
                        intent, result.config, disk_before
                    )
                    self._finish_identity_intent_locked()
                    for connection_id in prepared.connection_ids:
                        written = self._service.get(connection_id)
                        if written is None:
                            raise _repository_error(
                                "The committed connection was not found"
                            )
                        self._merge_metadata_locked(
                            connection_id, metadata_for(written)
                        )
                    self._persist_state_file_locked()
                    self._record_post_write_locked(disk_before, self._state_path)
            except Exception:
                self._rollback_after_failure_locked(disk_before)
                raise
            self._commit(before)
            return rejected

    def duplicate_connection(self, connection_id: str) -> ConnectionRecord:
        with self._mutation_scope():
            before = self._begin()
            connection_id = self._resolve_internal_id_locked(connection_id)
            self._assert_not_unresolved_locked(connection_id)
            existing = self._service.get(connection_id)
            if existing is None:
                raise CoreError(
                    ErrorCode.CONNECTION_NOT_FOUND,
                    "The connection does not exist",
                )
            disk_before = self._capture_transaction_files_locked(
                Path(existing.source) if existing.protocol == "ssh" and existing.source else None
            )
            try:
                if existing.protocol == "ssh":
                    self._sync_identity_placements_from_service_locked()
                    prepared = self._ssh_store.prepare_duplicate(connection_id)
                    intent = self._prepare_identity_intent_locked(
                        prepared,
                        operation_label="duplicate",
                        target_transform=self._duplicate_target_placement(
                            connection_id, prepared.connection_id
                        ),
                    )
                    result = self._ssh_store.commit_prepared(prepared)
                    if result.touched_path:
                        self._record_post_write_locked(
                            disk_before, Path(result.touched_path),
                        )
                    committed = result.config
                    self._commit_identity_target_locked(intent, committed, disk_before)
                    created = self._service.get(result.connection_id)
                    if created is None:
                        raise _repository_error("The committed connection was not found")
                else:
                    created = self._service.duplicate(connection_id)
                    self._non_ssh_generations[created.id] = 1
                if existing.protocol != "ssh":
                    # Mirror the source's group placement on the duplicate.
                    for gid in self._service.group_ids_of(connection_id):
                        self._service.copy_connection_to_group(created.id, gid)
                    self._persist_state_file_locked()
                if existing.protocol == "ssh":
                    self._finish_identity_intent_locked()
                source_metadata = self._metadata.get(connection_id) or {}
                inherited = {
                    key: source_metadata[key]
                    for key in DUPLICATED_METADATA_KEYS
                    if key in source_metadata
                }
                if inherited:
                    self._metadata[created.id] = validate_safe_metadata(
                        thaw_safe_metadata(inherited)
                    )
                    self._persist_state_file_locked()
            except Exception:
                self._rollback_after_failure_locked(disk_before)
                raise
            self._commit(before)
            return self._service.get(created.id)

    def delete_connection(self, connection_id: str) -> None:
        self.delete_connections((connection_id,))

    def delete_connections(self, connection_ids: Sequence[str]) -> Tuple[str, ...]:
        """Delete several connections in one transaction with one store event.

        Every id is resolved and checked before anything is written, so an
        unknown id fails the whole batch with ``CONNECTION_NOT_FOUND``. SSH
        hosts go in one document replacement per declaring file (normally
        just the one SSH config), each committed with its own identity
        intent and state-file write; non-SSH connections follow with one
        more state-file write. An exception at any step restores every
        captured file, so nothing is deleted.

        Hosts declared in one file are crash-safe as a unit, like a single
        delete. Across several Include files they are not: if the process
        dies between two files' commits, the files already committed stay
        deleted and the rest stay present. Each committed file leaves the
        SSH config and identity state consistent with each other, so the
        result is a partial delete, never a corrupt one -- the same outcome
        deleting them one by one would have at that point.
        Returns the internal ids that were removed, in request order.
        """
        with self._mutation_scope():
            before = self._begin()
            resolved: List[str] = []
            for raw in connection_ids:
                connection_id = self._resolve_internal_id_locked(str(raw))
                self._assert_not_unresolved_locked(connection_id)
                if connection_id not in resolved:
                    resolved.append(connection_id)
            if not resolved:
                raise CoreError(
                    ErrorCode.VALIDATION_ERROR, "No connections to delete"
                )
            ssh_by_source: Dict[Optional[Path], List[str]] = {}
            non_ssh: List[str] = []
            for connection_id in resolved:
                existing = self._service.get(connection_id)
                if existing is None:
                    raise CoreError(
                        ErrorCode.CONNECTION_NOT_FOUND,
                        "The connection does not exist",
                    )
                if existing.protocol == "ssh":
                    # Same source rule the store uses to pick the file it writes.
                    declared = _source_of(existing)
                    source = Path(declared) if declared else None
                    ssh_by_source.setdefault(source, []).append(connection_id)
                else:
                    non_ssh.append(connection_id)
            disk_before = self._capture_transaction_files_locked(
                more_ssh_targets=[path for path in ssh_by_source if path is not None]
            )
            try:
                for ids in ssh_by_source.values():
                    self._sync_identity_placements_from_service_locked()
                    prepared = self._ssh_store.prepare_delete_many(ids)
                    intent = self._prepare_identity_intent_locked(
                        prepared, operation_label="delete"
                    )
                    result = self._ssh_store.commit_prepared(prepared)
                    if result.touched_path:
                        self._record_post_write_locked(
                            disk_before, Path(result.touched_path),
                        )
                    self._commit_identity_target_locked(
                        intent, result.config, disk_before
                    )
                    self._finish_identity_intent_locked()
                for connection_id in non_ssh:
                    self._service.delete(connection_id)
                    self._non_ssh_generations.pop(connection_id, None)
                    self._remove_persisted_root_id_locked(connection_id)
                    self._metadata.pop(connection_id, None)
                if non_ssh:
                    self._persist_state_file_locked()
            except Exception:
                self._rollback_after_failure_locked(disk_before)
                raise
            self._commit(before)
            return tuple(resolved)

    def split_connection(
        self,
        connection_id: str,
        original_host_token: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int] = None,
    ) -> ConnectionRecord:
        with self._mutation_scope():
            before = self._begin()
            connection_id = self._resolve_internal_id_locked(connection_id)
            self._assert_not_unresolved_locked(connection_id)
            existing = self._service.get(connection_id)
            if existing is None:
                raise CoreError(
                    ErrorCode.CONNECTION_NOT_FOUND,
                    "The connection does not exist",
                )
            disk_before = self._capture_transaction_files_locked(
                Path(existing.source) if existing.protocol == "ssh" and existing.source else None
            )
            try:
                prepared = self._ssh_store.prepare_split(
                    connection_id,
                    original_host_token,
                    data,
                    expected_generation=expected_generation,
                )
                preview = self._ssh_store.preview_prepared(prepared)
                continuity = (
                    {connection_id: prepared.connection_id}
                    if connection_id not in {item.id for item in preview.connections}
                    and prepared.connection_id != connection_id
                    else {}
                )
                intent = self._prepare_identity_intent_locked(
                    prepared,
                    operation_label="split",
                    explicit_continuity=continuity,
                )
                result = self._ssh_store.commit_prepared(prepared)
                if result.touched_path:
                    self._record_post_write_locked(
                        disk_before, Path(result.touched_path),
                    )
                committed = result.config
                self._commit_identity_target_locked(intent, committed, disk_before)
                result_id = result.connection_id
                self._finish_identity_intent_locked()
            except Exception:
                self._rollback_after_failure_locked(disk_before)
                raise
            self._commit(before)
            return self._service.get(result_id)

    def _persist_state_file_locked(
        self, target_state: Optional[IdentityStateV2] = None
    ) -> None:
        if target_state is None:
            target_state = self._pending_identity_target
        state = (
            target_state
            if target_state is not None
            else self._sync_identity_placements_from_service_locked()
        )
        write_identity_state_v2(self._state_path, state)

    def _remove_persisted_root_id_locked(self, connection_id: str) -> None:
        """Forget a root reference removed by an explicit managed delete."""
        self._persisted_root_order = tuple(
            cid for cid in self._persisted_root_order if cid != connection_id
        )

    def _migrate_metadata_on_rename(self, old_id: str, new_id: str) -> None:
        """Move metadata to the new id (in-memory; the caller persists once)."""
        if old_id == new_id:
            return
        if old_id in self._metadata:
            self._metadata[new_id] = self._metadata.pop(old_id)
        self._persisted_root_order = tuple(
            new_id if cid == old_id else cid
            for cid in self._persisted_root_order
        )

    # ------------------------------------------------------------------
    # Group operations
    # ------------------------------------------------------------------

    def _group_mutation(self, mutation: Callable[[], Any]):
        """Shared lock/persist/commit wrapper for group mutations.

        A failed state-file write rolls the in-memory state back to the
        persisted files so memory never diverges from disk.
        """
        with self._mutation_scope():
            before = self._begin()
            try:
                result = mutation()
                self._persist_state_file_locked()
            except Exception:
                self._resync_from_files()
                raise
            self._commit(before)
            return result

    def create_group(
        self,
        name: str,
        *,
        parent_id: Optional[str] = None,
        color: str = "",
    ) -> "GroupRecord":
        return self._group_mutation(
            lambda: self._service.create_group(
                name, parent_id=parent_id, color=color
            )
        )

    def create_groups(
        self,
        groups: Sequence[Tuple[str, str, Optional[str]]],
        group_ids: Mapping[str, str],
    ) -> Tuple[Dict[str, str], Dict[str, CoreError]]:
        """Create several groups in one commit instead of one commit each.

        Each item is ``(key, name, parent_key)``, parents first, under keys
        of the caller's choosing.  ``group_ids`` maps the keys of groups
        that exist already; it is returned with the created groups added,
        next to the error of each group that could not be created (an
        invalid name costs that group only).  A parent key that has no
        group puts the new one at the top level.
        """

        def mutation() -> Tuple[Dict[str, str], Dict[str, CoreError]]:
            mapped = dict(group_ids)
            rejected: Dict[str, CoreError] = {}
            for key, name, parent_key in groups:
                try:
                    mapped[key] = self._service.create_group(
                        name, parent_id=mapped.get(parent_key)
                    ).id
                except CoreError as error:
                    rejected[key] = error
            return mapped, rejected

        return self._group_mutation(mutation)

    def rename_group(self, group_id: str, new_name: str) -> "GroupRecord":
        return self._group_mutation(
            lambda: self._service.rename_group(group_id, new_name)
        )

    def delete_group(self, group_id: str) -> None:
        self._group_mutation(lambda: self._service.delete_group(group_id))

    def set_group_color(self, group_id: str, color: str) -> "GroupRecord":
        return self._group_mutation(
            lambda: self._service.set_group_color(group_id, color)
        )

    def place_group(
        self,
        group_id: str,
        parent_id: Optional[str],
        index: int,
        *,
        expected_generation: Optional[int] = None,
    ) -> "GroupRecord":
        with self._mutation_scope():
            before = self._begin()
            if (
                expected_generation is not None
                and expected_generation != before.generation
            ):
                raise CoreError(
                    ErrorCode.STALE_CONNECTION_STATE,
                    "The connection store changed during the group placement",
                )
            try:
                result = self._service.place_group(group_id, parent_id, index)
                self._persist_state_file_locked()
            except Exception:
                self._resync_from_files()
                raise
            self._commit(before)
            return result

    def move_connections(self, request: MoveConnectionsRequest) -> None:
        with self._mutation_scope():
            before = self._begin()
            for cid in request.connection_ids:
                self._assert_not_unresolved_locked(str(cid))
            if request.target_connection_id is not None:
                self._assert_not_unresolved_locked(
                    str(request.target_connection_id)
                )
            internal_ids = tuple(
                self._resolve_internal_id_locked(cid)
                for cid in request.connection_ids
            )
            internal_target = (
                self._resolve_internal_id_locked(request.target_connection_id)
                if request.target_connection_id is not None else None
            )
            if internal_ids != request.connection_ids or internal_target != request.target_connection_id:
                request = replace(
                    request,
                    connection_ids=internal_ids,
                    target_connection_id=internal_target,
                )
            expected = request.expected_generation
            if expected is not None and expected != before.generation:
                raise CoreError(
                    ErrorCode.STALE_CONNECTION_STATE,
                    "The connection store changed during the drag operation",
                )
            try:
                result = self._service.move_connections(request)
                self._persist_state_file_locked()
            except Exception:
                self._resync_from_files()
                raise
            self._commit(before)
            return result

    def set_connection_layout(self, request: SetConnectionLayoutRequest) -> int:
        """Replace the whole arrangement in one commit; return the new generation."""
        with self._mutation_scope():
            before = self._begin()
            expected = request.expected_generation
            if expected is not None and expected != before.generation:
                raise CoreError(
                    ErrorCode.STALE_CONNECTION_STATE,
                    "The connection store changed before the layout was saved",
                )
            resolve = self._resolve_internal_id_locked
            root = tuple(resolve(str(cid)) for cid in request.root_connection_ids)
            groups = tuple(
                (
                    str(group.group_id),
                    str(group.parent_id) if group.parent_id is not None else None,
                    tuple(resolve(str(cid)) for cid in group.connection_ids),
                )
                for group in request.groups
            )
            try:
                self._service.set_layout(root, groups)
                self._persist_state_file_locked()
            except Exception:
                self._resync_from_files()
                raise
            self._commit(before)
            return self._generation

    def assign_connection_to_group(
        self, connection_id: str, group_id: Optional[str]
    ) -> ConnectionRecord:
        connection_id = self._resolve_public_id(connection_id)
        return self._group_mutation(
            lambda: self._service.assign_group(connection_id, group_id)
        )

    def copy_connection_to_group(
        self, connection_id: str, group_id: str
    ) -> ConnectionRecord:
        connection_id = self._resolve_public_id(connection_id)
        return self._group_mutation(
            lambda: self._service.copy_connection_to_group(connection_id, group_id)
        )

    def remove_connection_from_group(
        self, connection_id: str, group_id: str
    ) -> ConnectionRecord:
        connection_id = self._resolve_public_id(connection_id)
        return self._group_mutation(
            lambda: self._service.remove_connection_from_group(
                connection_id, group_id
            )
        )

    def reorder_connection(
        self,
        connection_id: str,
        target_connection_id: str,
        group_id: Optional[str],
        position: str,
    ) -> None:
        connection_id = self._resolve_public_id(connection_id)
        target_connection_id = self._resolve_public_id(target_connection_id)
        self._group_mutation(
            lambda: self._service.reorder_connection(
                connection_id, target_connection_id, group_id, position
            )
        )

    # ------------------------------------------------------------------
    # Metadata operations
    # ------------------------------------------------------------------

    def get_connection_metadata(self, connection_id: str) -> Mapping[str, Any]:
        """The app-owned metadata for one connection, or ``{}``.

        Unlike the mutating counterpart this never raises for an unknown
        connection: callers read metadata to decide whether an optional
        feature applies, and a connection that vanished mid-flight has a real
        error of its own coming.
        """
        with self._lock:
            connection_id = self._draft_test_hosts.get(connection_id, connection_id)
            try:
                connection_id = self._resolve_internal_id_locked(connection_id)
            except Exception:
                return {}
            return thaw_safe_metadata(self._metadata.get(connection_id, {}))

    def update_connection_metadata(
        self, connection_id: str, values: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Merge safe metadata; ``None`` values remove the corresponding key."""
        with self._lock:
            connection_id = self._resolve_internal_id_locked(connection_id)
        self.update_connections_metadata({connection_id: values})
        with self._lock:
            return thaw_safe_metadata(self._metadata.get(connection_id, {}))

    def update_connections_metadata(
        self, changes: Mapping[str, Mapping[str, Any]]
    ) -> None:
        """:meth:`update_connection_metadata` for several connections, in one
        write of the state file: all of them or, on an error, none."""
        if not changes:
            return
        with self._mutation_scope():
            before = self._begin()
            resolved: List[Tuple[str, Mapping[str, Any]]] = []
            for raw_id, values in changes.items():
                connection_id = self._resolve_internal_id_locked(raw_id)
                self._assert_not_unresolved_locked(connection_id)
                resolved.append((connection_id, values))
            try:
                for connection_id, values in resolved:
                    if self._service.get(connection_id) is None:
                        raise CoreError(
                            ErrorCode.CONNECTION_NOT_FOUND,
                            "The connection does not exist",
                        )
                    self._merge_metadata_locked(connection_id, values)
                self._persist_state_file_locked()
            except Exception:
                self._resync_from_files()
                raise
            self._commit(before)

    def _merge_metadata_locked(
        self, connection_id: str, values: Mapping[str, Any]
    ) -> None:
        if not isinstance(values, Mapping):
            raise TypeError("metadata values must be a mapping")
        current = thaw_safe_metadata(self._metadata.get(connection_id, {}))
        for key, value in values.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value
        if current:
            self._metadata[connection_id] = validate_safe_metadata(current)
        else:
            self._metadata.pop(connection_id, None)

    def set_display_name(
        self,
        connection_id: str,
        display_name: str,
        *,
        expected_generation: Optional[int] = None,
    ) -> ConnectionRecord:
        """Persist an app-owned name without changing SSH configuration."""
        if (
            type(display_name) is not str
            or not display_name.strip()
            or len(display_name) > MAX_DISPLAY_NAME_LENGTH
        ):
            raise CoreError(ErrorCode.VALIDATION_ERROR, "A display name is required")
        with self._mutation_scope():
            before = self._begin()
            record = self._service.get(connection_id)
            if record is None:
                raise CoreError(
                    ErrorCode.CONNECTION_NOT_FOUND,
                    "The connection does not exist",
                )
            if record.protocol != "ssh":
                current_generation = self._non_ssh_generations.get(
                    record.id, record.generation
                )
                if (
                    expected_generation is not None
                    and expected_generation != current_generation
                ):
                    raise CoreError(
                        ErrorCode.STALE_CONNECTION_STATE,
                        "The connection changed during the display name operation",
                    )
                normalized = display_name.strip()
                if _display_name_for_record(record) == normalized:
                    return record
                next_generation = current_generation + 1
                updated = self._service.update(
                    record.id,
                    {"display_name": normalized, "generation": next_generation},
                )
                self._non_ssh_generations[updated.id] = next_generation
                try:
                    self._persist_state_file_locked()
                except Exception:
                    self._resync_from_files()
                    raise
                self._commit(before)
                return updated
            previous = self._identity_state
            internal = self._set_display_name_locked(connection_id, display_name)
            if self._identity_state == previous:
                return self._service.get(internal)
            try:
                write_identity_state_v2(self._state_path, self._identity_state)
            except Exception:
                # Keep the in-memory projection aligned with whichever durable
                # sidecar state won the write.  In particular, a post-replace
                # fsync failure means durability is unknown; re-reading is
                # safer than assuming the old bytes still won.
                try:
                    self._resync_from_files()
                except Exception:
                    self._identity_state = previous
                raise
            self._commit(before)
            return self._service.get(internal)

    def _set_display_name_locked(
        self, connection_id: str, display_name: str, *, bump: bool = True
    ) -> str:
        state = self._require_identity_state_locked()
        self._assert_not_unresolved_locked(str(connection_id))
        internal = self._resolve_internal_id_locked(connection_id)
        identities = []
        found = False
        for identity in state.identities:
            if not identity.tombstone and identity.projection.alias == internal:
                found = True
                normalized = display_name.strip()
                identities.append(
                    identity
                    if identity.display_name == normalized
                    else replace(identity, display_name=normalized)
                )
            else:
                identities.append(identity)
        if not found:
            raise CoreError(ErrorCode.CONNECTION_NOT_FOUND, "The connection does not exist")
        if tuple(identities) == state.identities:
            return internal
        self._identity_state = replace(
            state,
            identities=tuple(identities),
            sidecar_generation=(
                state.sidecar_generation + 1 if bump else state.sidecar_generation
            ),
        )
        return internal

    def add_tag_to_connections(self, request: AddTagToConnectionsRequest) -> int:
        """Add one tag to all requested connections atomically."""
        with self._mutation_scope():
            before = self._begin()
            if (
                request.expected_generation is not None
                and request.expected_generation != before.generation
            ):
                raise CoreError(
                    ErrorCode.STALE_CONNECTION_STATE,
                    "The connection store changed during the tag operation",
                )
            tag = request.tag.strip()
            requested = tuple(str(connection_id) for connection_id in request.connection_ids)
            requested = tuple(self._resolve_public_id(cid) for cid in requested)
            current_values = {}
            for connection_id in requested:
                if self._service.get(connection_id) is None:
                    raise CoreError(
                        ErrorCode.CONNECTION_NOT_FOUND,
                        "The connection does not exist",
                        {"connection_id": connection_id},
                    )
                current_values[connection_id] = thaw_safe_metadata(
                    self._metadata.get(connection_id, {})
                )
            updated_values = {}
            changed_count = 0
            for connection_id, values in current_values.items():
                tags = values.get("tags")
                normalized = [str(item).strip() for item in (tags or []) if str(item).strip()]
                if not any(item.casefold() == tag.casefold() for item in normalized):
                    normalized.append(tag)
                    changed_count += 1
                values["tags"] = normalized
                updated_values[connection_id] = values
            if changed_count == 0:
                return 0
            try:
                self._metadata.update(
                    {
                        connection_id: validate_safe_metadata(values)
                        for connection_id, values in updated_values.items()
                    }
                )
                self._persist_state_file_locked()
            except Exception:
                self._resync_from_files()
                raise
            self._commit(before)
            return changed_count

    def rename_tag(self, old_tag: str, new_tag: str) -> int:
        """Rename a tag across every connection (case-insensitive, deduped)."""
        if not isinstance(old_tag, str) or not old_tag.strip():
            raise ValueError("old tag must be a non-empty string")
        if not isinstance(new_tag, str) or not new_tag.strip():
            raise ValueError("new tag must be a non-empty string")
        with self._mutation_scope():
            before = self._begin()
            old_lower = old_tag.lower()
            changed = False
            renamed = 0
            try:
                updated_metadata = {}
                for connection_id, stored_values in self._metadata.items():
                    values = thaw_safe_metadata(stored_values)
                    tags = values.get("tags")
                    if not isinstance(tags, list):
                        updated_metadata[connection_id] = values
                        continue
                    new_tags: List[str] = []
                    seen = set()
                    for tag in tags:
                        tag_str = str(tag)
                        if tag_str.lower() == old_lower:
                            tag_str = new_tag
                            renamed += 1
                        lowered = tag_str.lower()
                        if lowered not in seen:
                            seen.add(lowered)
                            new_tags.append(tag_str)
                    if new_tags != tags:
                        values["tags"] = new_tags
                        changed = True
                    updated_metadata[connection_id] = values
                if changed:
                    self._metadata = {
                        connection_id: validate_safe_metadata(values)
                        for connection_id, values in updated_metadata.items()
                    }
                if changed:
                    self._persist_state_file_locked()
            except Exception:
                self._resync_from_files()
                raise
            if changed:
                self._commit(before)
            return renamed

    # ------------------------------------------------------------------
    # Logical backup export/restore (portable user state only — never a
    # copy of connections.json, never internal UUID/sidecar bookkeeping)
    # ------------------------------------------------------------------

    def snapshot_for_backup(self) -> Dict[str, Any]:
        """Portable ``connection_store`` backup section for the current state.

        Built entirely from :meth:`snapshot`'s public projection: SSH aliases
        and non-SSH nicknames as ids, never internal UUIDs or sidecar
        bookkeeping (``observed_ssh_revision``, ``sidecar_generation``, etc).
        """
        with self._lock:
            snap = self._build_snapshot_locked()
            records_by_id = {
                record.id: record for record in self._service.ordered_records()
            }

        def _connection_entry(c: ConnectionSummary) -> Dict[str, Any]:
            entry: Dict[str, Any] = {
                "id": str(c.id),
                "protocol": c.protocol,
                "nickname": c.nickname,
                "hostname": c.hostname,
                "username": c.username,
                "port": c.port,
                "display_name": (
                    "" if c.display_name == c.nickname else c.display_name
                ),
            }
            record = records_by_id.get(str(c.id))
            if record is not None and c.protocol != "ssh":
                plugin_data = _portable_plugin_data(c.protocol, record.data)
                if plugin_data:
                    entry["plugin_data"] = plugin_data
            return entry

        return {
            "version": CONNECTION_STORE_SECTION_VERSION,
            "connections": [_connection_entry(c) for c in snap.connections],
            "groups": [
                {
                    "id": str(g.id),
                    "name": g.name,
                    "parent_id": (str(g.parent_id) if g.parent_id is not None else None),
                    "order": g.order,
                    "color": g.color,
                    "connection_ids": [str(cid) for cid in g.connection_ids],
                }
                for g in snap.groups
            ],
            "root_connection_ids": [str(cid) for cid in snap.root_connection_ids],
            "metadata": [
                {"connection_id": str(m.connection_id), "values": dict(m.values)}
                for m in snap.metadata
            ],
        }

    def _validate_connection_store_section_locked(
        self,
        connections: List[Mapping[str, Any]],
        groups: List[Mapping[str, Any]],
        root_ids: List[Any],
        metadata: List[Mapping[str, Any]],
    ) -> None:
        """Reuse ``ConnectionStoreSnapshot``'s own cross-validation for free:
        duplicate ids, unknown group parents/members, parent cycles, orphan
        metadata, and unknown/misplaced root references are all rejected by
        its constructor — no need to hand-roll those checks here."""
        conn_summaries = tuple(
            ConnectionSummary(
                id=ConnectionId(str(c["id"])),
                nickname=str(c.get("nickname") or c["id"]),
                host=str(c.get("hostname") or c["id"]),
                hostname=str(c.get("hostname") or ""),
                username=str(c.get("username") or ""),
                port=int(c.get("port") or 22),
                protocol=str(c.get("protocol") or "ssh"),
                display_name=str(c.get("display_name") or ""),
            )
            for c in connections
        )
        group_summaries = tuple(
            GroupSummary(
                id=str(g["id"]),
                name=str(g.get("name") or g["id"]),
                parent_id=(str(g["parent_id"]) if g.get("parent_id") else None),
                order=int(g.get("order") or 0),
                color=str(g.get("color") or ""),
                connection_ids=tuple(str(cid) for cid in (g.get("connection_ids") or [])),
            )
            for g in groups
        )
        metadata_summaries = tuple(
            ConnectionMetadataSummary(
                connection_id=ConnectionId(str(m["connection_id"])),
                values=m.get("values") or {},
            )
            for m in metadata
        )
        ConnectionStoreSnapshot(
            generation=0,
            connections=conn_summaries,
            groups=group_summaries,
            root_connection_ids=tuple(str(cid) for cid in root_ids),
            metadata=metadata_summaries,
        )

    def _restore_non_ssh_connection_locked(
        self, entry: Mapping[str, Any], *, mode: str,
        warnings: List[SecretTransferMessage]
    ) -> None:
        cid = str(entry["id"])
        existing = self._service.get(cid)
        protocol = str(entry.get("protocol") or "telnet")
        payload: Dict[str, Any] = {
            "id": cid,
            "nickname": str(entry.get("nickname") or cid),
            "hostname": str(entry.get("hostname") or ""),
            "username": str(entry.get("username") or ""),
            "port": int(entry.get("port") or 22),
            "protocol": protocol,
        }
        display_name = str(entry.get("display_name") or "").strip()
        if display_name:
            payload["display_name"] = display_name
        raw_plugin_data = entry.get("plugin_data")
        if isinstance(raw_plugin_data, Mapping):
            # Re-filter on restore too: never trust a hand-crafted or
            # cross-version backup file to have applied the same allowlist/
            # security filter used on export.
            payload.update(_portable_plugin_data(protocol, raw_plugin_data))
        # The editor's fields are one line each. A line break in one becomes a
        # further line in the files some clients are started with.
        broken = next(
            (
                key
                for key, value in payload.items()
                if isinstance(value, str) and has_control_characters(value)
            ),
            None,
        )
        if broken is not None:
            warnings.append(
                _restore_warning(
                    SecretTransferMessageCode.CONNECTION_RESTORE_FAILED,
                    parameters={"connection": cid},
                    diagnostic=f"{broken} contains a line break or control character",
                )
            )
            return
        if existing is None:
            try:
                payload["generation"] = 1
                created = self._service.create(payload)
                self._non_ssh_generations[created.id] = 1
            except Exception as error:
                warnings.append(
                    _restore_warning(
                        SecretTransferMessageCode.CONNECTION_RESTORE_FAILED,
                        parameters={"connection": cid},
                        diagnostic=str(error),
                    )
                )
        elif mode == "replace":
            try:
                next_generation = (
                    self._non_ssh_generations.get(cid, existing.generation) + 1
                )
                payload["generation"] = next_generation
                self._service.update(cid, payload)
                self._non_ssh_generations[cid] = next_generation
            except Exception as error:
                warnings.append(
                    _restore_warning(
                        SecretTransferMessageCode.CONNECTION_UPDATE_FAILED,
                        parameters={"connection": cid},
                        diagnostic=str(error),
                    )
                )
        # merge mode + already-present connection: left untouched (non-destructive).

    def _restore_groups_locked(
        self, imported_groups: List[Mapping[str, Any]], *, mode: str,
        warnings: List[SecretTransferMessage]
    ) -> Dict[str, str]:
        """Map each imported group id to a local group id, creating/reusing
        groups by ``(mapped_parent_id, name)`` — imported ids are never
        treated as stable local targets, since group ids are locally
        generated (``generate_group_slug``)."""
        existing_by_key: Dict[Tuple[Optional[str], str], str] = {
            (group.parent_id, group.name): group.id
            for group in self._service.list_groups()
        }
        by_id = {str(g["id"]): g for g in imported_groups}
        id_map: Dict[str, str] = {}

        # No cycle guard needed here: restore_connection_store already ran
        # imported_groups through ConnectionStoreSnapshot's own validation
        # (_validate_connection_store_section_locked), which rejects any
        # parent cycle among these same id/parent_id pairs before this method
        # is ever called — so this recursion is guaranteed to terminate.
        def resolve(imported_id: str) -> Optional[str]:
            if imported_id in id_map:
                return id_map[imported_id]
            entry = by_id.get(imported_id)
            if entry is None:
                return None
            parent_imported_id = entry.get("parent_id")
            mapped_parent = (
                resolve(str(parent_imported_id)) if parent_imported_id else None
            )
            name = str(entry.get("name") or imported_id).strip() or imported_id
            color = str(entry.get("color") or "")
            key = (mapped_parent, name)
            local_id = existing_by_key.get(key)
            if local_id is None:
                try:
                    record = self._service.create_group(
                        name, parent_id=mapped_parent, color=color
                    )
                    local_id = record.id
                    existing_by_key[key] = local_id
                except Exception as error:
                    warnings.append(
                        _restore_warning(
                            SecretTransferMessageCode.GROUP_RESTORE_FAILED,
                            parameters={"group": name},
                            diagnostic=str(error),
                        )
                    )
                    return None
            elif mode == "replace":
                try:
                    self._service.set_group_color(local_id, color)
                except Exception as error:
                    warnings.append(
                        _restore_warning(
                            SecretTransferMessageCode.GROUP_UPDATE_FAILED,
                            parameters={"group": name},
                            diagnostic=str(error),
                        )
                    )
            id_map[imported_id] = local_id
            return local_id

        for imported_id in by_id:
            resolve(imported_id)

        if mode == "replace":
            kept = set(id_map.values())
            for group in list(self._service.list_groups()):
                if group.id not in kept:
                    try:
                        self._service.delete_group(group.id)
                    except Exception as error:
                        warnings.append(
                            _restore_warning(
                                SecretTransferMessageCode.GROUP_REMOVE_FAILED,
                                parameters={"group": group.id},
                                diagnostic=str(error),
                            )
                        )

        # Apply the backup's sibling order (user-visible state that must
        # survive the round trip) among the groups it describes. Siblings not
        # mentioned in the backup are left wherever place_group's insertion
        # puts them relative to this batch — this only guarantees the
        # relative order *among backup-described siblings*, in both modes.
        by_parent: Dict[Optional[str], List[Tuple[int, str, str]]] = {}
        for imported_id, local_id in id_map.items():
            entry = by_id[imported_id]
            parent_imported_id = entry.get("parent_id")
            mapped_parent = (
                id_map.get(str(parent_imported_id)) if parent_imported_id else None
            )
            order_value = entry.get("order")
            order_value = order_value if isinstance(order_value, int) else 0
            by_parent.setdefault(mapped_parent, []).append(
                (order_value, str(entry.get("name") or ""), local_id)
            )
        for parent_id, siblings in by_parent.items():
            siblings.sort(key=lambda item: (item[0], item[1]))
            for index, (_, _, local_id) in enumerate(siblings):
                try:
                    self._service.place_group(local_id, parent_id, index)
                except Exception as error:
                    warnings.append(
                        _restore_warning(
                            SecretTransferMessageCode.GROUP_ORDER_FAILED,
                            parameters={"group": local_id},
                            diagnostic=str(error),
                        )
                    )

        return id_map

    def _restore_membership_and_order_locked(
        self,
        imported_groups: List[Mapping[str, Any]],
        imported_root: List[Any],
        id_map: Dict[str, str],
        *,
        mode: str,
        imported_connection_ids: set,
        warnings: List[SecretTransferMessage],
        kept: frozenset = frozenset(),
    ) -> None:
        if mode == "replace":
            # Evict stale membership from groups the backup persists: a
            # connection the backup describes must end up in exactly the
            # group(s) the backup states, not additionally in whatever
            # group(s) it happened to occupy locally beforehand. Scoped to
            # connections the backup actually describes (imported_connection_
            # ids) — a local-only connection outside the backup's scope keeps
            # its existing membership untouched, since the backup takes no
            # position on it. (Multi-group membership the backup itself
            # declares survives: a connection stays "stale" for a group only
            # when that group's own backup-declared members omit it.)
            for entry in imported_groups:
                local_group_id = id_map.get(str(entry["id"]))
                if local_group_id is None:
                    continue
                desired = {str(cid) for cid in (entry.get("connection_ids") or [])}
                local_group = next(
                    (g for g in self._service.list_groups() if g.id == local_group_id),
                    None,
                )
                if local_group is None:
                    continue
                stale = (set(local_group.connection_ids) - desired) & imported_connection_ids
                for cid in stale:
                    try:
                        self._service.remove_connection_from_group(cid, local_group_id)
                    except Exception as error:
                        warnings.append(
                            _restore_warning(
                                SecretTransferMessageCode.STALE_MEMBERSHIP_REMOVE_FAILED,
                                parameters={"connection": cid},
                                diagnostic=str(error),
                            )
                        )

        for entry in imported_groups:
            local_group_id = id_map.get(str(entry["id"]))
            if local_group_id is None:
                continue
            requested = [str(cid) for cid in (entry.get("connection_ids") or [])]
            member_ids = tuple(
                cid for cid in requested
                if cid not in kept and self._service.get(cid) is not None
            )
            for cid in set(requested) - set(member_ids) - kept:
                warnings.append(
                    _restore_warning(
                        SecretTransferMessageCode.RESTORED_GROUP_CONNECTION_MISSING,
                        parameters={"connection": cid},
                    )
                )
            if member_ids:
                self._service.move_connections(
                    MoveConnectionsRequest(
                        connection_ids=member_ids,
                        target_group_id=local_group_id,
                        mode=ConnectionPlacementMode.ADDITIVE,
                    )
                )

        requested_root = [str(cid) for cid in imported_root]
        root_ids = tuple(
            cid for cid in requested_root
            if cid not in kept and self._service.get(cid) is not None
        )
        for cid in set(requested_root) - set(root_ids) - kept:
            warnings.append(
                _restore_warning(
                    SecretTransferMessageCode.BACKUP_ROOT_CONNECTION_MISSING,
                    parameters={"connection": cid},
                )
            )
        if mode == "merge":
            # Merge is non-destructive: a connection that already belongs to
            # a group (whether from pre-existing target state or from this
            # same restore's own group membership above) must keep that
            # membership. Root/group membership are mutually exclusive in
            # this domain model, so an exclusive move to root would evict it
            # — instead, the backup's root placement is a no-op for an
            # already-grouped connection under merge.
            root_ids = tuple(
                cid for cid in root_ids
                if self._service.get(cid).group_id is None
            )
        if root_ids:
            self._service.move_connections(
                MoveConnectionsRequest(connection_ids=root_ids)
            )

    def _restore_metadata_locked(
        self,
        imported_metadata: List[Mapping[str, Any]],
        imported_connection_ids: set,
        *,
        mode: str,
        warnings: List[SecretTransferMessage],
        kept: frozenset = frozenset(),
    ) -> None:
        seen: set = set()
        for entry in imported_metadata:
            cid = str(entry.get("connection_id"))
            if cid in kept:
                continue
            if self._service.get(cid) is None:
                warnings.append(
                    _restore_warning(
                        SecretTransferMessageCode.UNKNOWN_CONNECTION_METADATA_SKIPPED,
                        parameters={"connection": cid},
                    )
                )
                continue
            seen.add(cid)
            values = entry.get("values") or {}
            try:
                if mode == "replace":
                    merged = validate_safe_metadata(dict(values)) if values else {}
                else:
                    current = thaw_safe_metadata(self._metadata.get(cid, {}))
                    current.update(values)
                    merged = validate_safe_metadata(current)
                if merged:
                    self._metadata[cid] = merged
                else:
                    self._metadata.pop(cid, None)
            except Exception as error:
                warnings.append(
                    _restore_warning(
                        SecretTransferMessageCode.METADATA_RESTORE_FAILED,
                        parameters={"connection": cid},
                        diagnostic=str(error),
                    )
                )
        if mode == "replace":
            for cid in imported_connection_ids - seen:
                self._metadata.pop(cid, None)

    def restore_connection_store(
        self,
        section: Mapping[str, Any],
        *,
        mode: str = "merge",
        preexisting: Optional[Mapping[str, Any]] = None,
    ) -> ConnectionStoreRestoreResult:
        """Apply a portable ``connection_store`` backup section.

        Restores non-SSH connections, groups, group membership, root order,
        and safe metadata through the same in-memory primitives used by the
        repository's own public mutators — never by writing
        ``connections.json`` directly. Runs as one atomic transaction:
        ``mode="replace"`` additionally removes local non-SSH connections,
        groups, and metadata absent from the backup; ``mode="merge"`` never
        deletes. Returns immediately, with a warning, for a section whose
        ``version`` this repository does not understand — this keeps a
        newer-than-supported backup from hard-failing the rest of an import.

        *preexisting* is the store as it was before the import began (its
        own ``snapshot_for_backup()``, taken before the SSH config was
        written). A merge leaves every connection listed there as it is: no
        display name, group membership, placement or metadata from the
        backup, since that metadata carries pre-connection commands and
        login profile links.
        """
        if mode not in ("merge", "replace"):
            raise ValueError("mode must be 'merge' or 'replace'")
        if not isinstance(section, Mapping):
            raise TypeError("connection_store section must be a mapping")

        version = section.get("version")
        if type(version) is not int or version > CONNECTION_STORE_SECTION_VERSION:
            return ConnectionStoreRestoreResult(
                warnings=(
                    _restore_warning(
                        SecretTransferMessageCode.CONNECTION_STORE_VERSION_UNSUPPORTED
                    ),
                )
            )

        imported_connections = list(section.get("connections") or [])
        imported_groups = list(section.get("groups") or [])
        imported_root = list(section.get("root_connection_ids") or [])
        imported_metadata = list(section.get("metadata") or [])
        # Restoring places groups and creates non-SSH connections one at a
        # time under the repository lock, each step scanning the rest; a
        # backup with thousands of them stalled every client for minutes.
        non_ssh = sum(
            1 for c in imported_connections
            if isinstance(c, Mapping) and str(c.get("protocol") or "ssh") != "ssh"
        )
        if (
            len(imported_groups) > _RESTORE_MAX_GROUPS
            or non_ssh > _RESTORE_MAX_NON_SSH
            or len(imported_connections) > _RESTORE_MAX_CONNECTIONS
            or len(imported_metadata) > _RESTORE_MAX_CONNECTIONS
        ):
            raise ValueError("The backup holds more connections or groups than can be restored")
        kept: frozenset = frozenset()
        if mode == "merge" and isinstance(preexisting, Mapping):
            kept = frozenset(
                str(entry.get("id"))
                for entry in (preexisting.get("connections") or [])
                if isinstance(entry, Mapping) and entry.get("id") is not None
            )

        warnings: List[SecretTransferMessage] = []
        with self._mutation_scope():
            before = self._begin()
            try:
                # Reload from disk first: BackupManager writes the SSH config
                # tree to disk before invoking this restore, but this
                # repository's in-memory state still predates that write.
                # Resolving SSH aliases against stale state would silently
                # drop every freshly-restored SSH connection from group/
                # root-order/metadata references.
                self._load_state_locked()

                self._validate_connection_store_section_locked(
                    imported_connections, imported_groups, imported_root,
                    imported_metadata,
                )

                imported_ids = {str(c["id"]) for c in imported_connections}
                for entry in imported_connections:
                    if str(entry.get("protocol") or "ssh") == "ssh":
                        cid = str(entry["id"])
                        display_name = str(entry.get("display_name") or "").strip()
                        if (
                            display_name
                            and cid not in kept
                            and self._service.get(cid) is not None
                        ):
                            try:
                                self._set_display_name_locked(
                                    cid, display_name, bump=False
                                )
                            except CoreError as error:
                                warnings.append(
                                    _restore_warning(
                                        SecretTransferMessageCode.DISPLAY_NAME_RESTORE_FAILED,
                                        parameters={"connection": cid},
                                        diagnostic=str(error),
                                    )
                                )
                        continue
                    self._restore_non_ssh_connection_locked(
                        entry, mode=mode, warnings=warnings
                    )

                if mode == "replace":
                    for record in list(self._service.ordered_records()):
                        if record.protocol != "ssh" and record.id not in imported_ids:
                            try:
                                self._service.delete(record.id)
                                self._non_ssh_generations.pop(record.id, None)
                            except Exception as error:
                                warnings.append(
                                    _restore_warning(
                                        SecretTransferMessageCode.CONNECTION_REMOVE_FAILED,
                                        parameters={"connection": record.id},
                                        diagnostic=str(error),
                                    )
                                )

                id_map = self._restore_groups_locked(
                    imported_groups, mode=mode, warnings=warnings
                )
                self._restore_membership_and_order_locked(
                    imported_groups, imported_root, id_map,
                    mode=mode, imported_connection_ids=imported_ids,
                    warnings=warnings, kept=kept,
                )
                self._restore_metadata_locked(
                    imported_metadata, imported_ids, mode=mode, warnings=warnings,
                    kept=kept,
                )

                self._persist_state_file_locked()
            except Exception:
                self._resync_from_files()
                raise
            self._commit(before)
        return ConnectionStoreRestoreResult(warnings=tuple(warnings))

    # ------------------------------------------------------------------
    # Event dispatch (outside the lock)
    # ------------------------------------------------------------------

    def _forwarding_rules_snapshot_locked(self) -> Dict[str, Any]:
        # Forwarding rules live in editor details, outside the secret-free
        # list summary. Keep a detached comparison so forwarding-only edits
        # still invalidate clients' generation-scoped presentation caches.
        return {
            record.id: copy.deepcopy(record.data["forwarding_rules"])
            for record in self._service.ordered_records()
            if record.data.get("forwarding_rules")
        }

    def _notify(self, before: ConnectionStoreSnapshot, after: ConnectionStoreSnapshot) -> ConnectionStoreSnapshot:
        with self._lock:
            forwarding_rules = self._forwarding_rules_snapshot_locked()
            if (
                self._semantically_equal(before, after)
                and forwarding_rules == self._published_forwarding_rules
            ):
                return after
            self._published_forwarding_rules = forwarding_rules
            self._generation += 1
            after = self._build_snapshot_locked()
            listeners = list(self._listeners)
            self._pending_changes.append(
                (RepositoryChange(before=before, after=after), listeners)
            )
        return after

    def _dispatch_pending_changes(self) -> None:
        with self._lock:
            pending = list(self._pending_changes)
            self._pending_changes.clear()
        for change, listeners in pending:
            for callback in listeners:
                callback(change)

    @staticmethod
    def _semantically_equal(
        before: ConnectionStoreSnapshot, after: ConnectionStoreSnapshot
    ) -> bool:
        return (
            before.connections == after.connections
            and before.groups == after.groups
            and before.root_connection_ids == after.root_connection_ids
            and before.metadata == after.metadata
        )


def _unavailable_from_load_error(
    error: CoreError, root: Path
) -> Tuple[SshConfigUnavailableReason, Path]:
    """Name what kept the startup load from reading the SSH config."""
    logger.error(
        "SSH config could not be loaded at startup (%s); starting without "
        "SSH connections and refusing changes until it loads",
        error.message,
    )
    path = (error.details or {}).get("unreadable_path")
    # The root itself is unreadable only as text here (a refused root was
    # caught before loading): that is a config SSH Pilot cannot understand.
    if path and resolve_config_link(Path(path)) != resolve_config_link(Path(root)):
        return SshConfigUnavailableReason.UNREADABLE, Path(path)
    return SshConfigUnavailableReason.INVALID, Path(root)
