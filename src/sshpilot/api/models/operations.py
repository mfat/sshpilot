"""SFTP service, remote filesystem, and port-forward models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from math import isfinite
from types import MappingProxyType
from typing import Dict, Mapping, NewType, Optional, Tuple, Union

from ..errors import ErrorCode

from .common import (
    ClientId,
    ConnectionId,
    ForwardId,
    RequestId,
    SessionId,
    SftpServiceId,
    require_identifier,
    utc_now,
)


@dataclass(frozen=True)
class ServiceFailure:
    """Frontend-safe failure payload for extended SSH services."""

    code: str
    message: str

    def __post_init__(self) -> None:
        require_identifier(self.code, "service failure code")
        require_identifier(self.message, "service failure message")


class SftpFailureCode(str, Enum):
    """Stable presentation reasons for SFTP summary failures."""

    SESSION_ESTABLISHMENT_FAILED = "session_establishment_failed"
    CONNECTION_LOST = "connection_lost"
    # The server sent nothing while requests waited, so the client closed
    # the connection (inactivity timeout).
    CONNECTION_TIMED_OUT = "connection_timed_out"
    COMMAND_QUEUE_FULL = "command_queue_full"
    PROCESS_TERMINATION_FAILED = "process_termination_failed"
    SERVICE_NOT_FOUND = "service_not_found"
    SERVICE_NOT_READY = "service_not_ready"
    SERVICE_OWNER_REQUIRED = "service_owner_required"
    PATH_NOT_FOUND = "path_not_found"
    PERMISSION_DENIED = "permission_denied"
    UNSUPPORTED_OPERATION = "unsupported_operation"
    COMMAND_FAILED = "command_failed"
    DIRECTORY_SIZE_REQUIRES_REAL_DIRECTORY = (
        "directory_size_requires_real_directory"
    )
    DIRECTORY_CANNOT_BE_COPIED_INTO_ITSELF = (
        "directory_cannot_be_copied_into_itself"
    )
    RECURSIVE_COPY_SYMLINK_UNSUPPORTED = "recursive_copy_symlink_unsupported"
    DESTINATION_ALREADY_EXISTS = "destination_already_exists"
    RECURSIVE_COPY_REQUIRED = "recursive_copy_required"
    RECURSIVE_COPY_REQUIRES_DIRECTORY_SOURCE = (
        "recursive_copy_requires_directory_source"
    )
    OPERATION_FAILED_UNEXPECTEDLY = "operation_failed_unexpectedly"
    TRANSFER_START_FAILED = "transfer_start_failed"
    TRANSFER_QUEUE_FULL = "transfer_queue_full"
    TRANSFER_FAILED = "transfer_failed"
    LOCAL_SOURCE_FILE_NOT_FOUND = "local_source_file_not_found"
    LOCAL_SOURCE_DIRECTORY_NOT_FOUND = "local_source_directory_not_found"
    RECURSIVE_UPLOAD_SYMLINK_UNSUPPORTED = (
        "recursive_upload_symlink_unsupported"
    )
    LOCAL_SOURCE_NOT_DIRECTORY = "local_source_not_directory"
    REMOTE_SOURCE_DIRECTORY_UNREADABLE = "remote_source_directory_unreadable"
    RECURSIVE_DOWNLOAD_SYMLINK_UNSUPPORTED = (
        "recursive_download_symlink_unsupported"
    )
    REMOTE_SOURCE_NOT_DIRECTORY = "remote_source_not_directory"
    LOCAL_DESTINATION_DIRECTORY_CREATION_FAILED = (
        "local_destination_directory_creation_failed"
    )
    REMOTE_FILE_BLOCKS_DIRECTORY = "remote_file_blocks_directory"
    REMOTE_DIRECTORY_CREATION_FAILED = "remote_directory_creation_failed"
    LOCAL_DESTINATION_EXISTS = "local_destination_exists"
    REMOTE_DESTINATION_EXISTS = "remote_destination_exists"
    NO_FREE_LOCAL_FILENAME = "no_free_local_filename"
    NO_FREE_REMOTE_FILENAME = "no_free_remote_filename"
    DAEMON_SHUTTING_DOWN = "daemon_shutting_down"
    RECURSIVE_DELETE_PROTECTED_PATH = "recursive_delete_protected_path"


# Error-details key naming the ``SftpFailureCode`` behind a direct (non
# operation) SFTP RPC error, so frontends can translate reasons that the
# generic ``ErrorCode`` alone cannot distinguish.
SFTP_FAILURE_CODE_DETAIL = "sftp_failure_code"

_SFTP_FAILURE_PARAMETER_KEYS = {
    code: frozenset() for code in SftpFailureCode
}
_SFTP_FAILURE_PARAMETER_KEYS.update(
    {
        SftpFailureCode.REMOTE_FILE_BLOCKS_DIRECTORY: frozenset({"remote_dir"}),
        SftpFailureCode.REMOTE_DIRECTORY_CREATION_FAILED: frozenset(
            {"remote_dir"}
        ),
        SftpFailureCode.LOCAL_DESTINATION_EXISTS: frozenset({"path"}),
        SftpFailureCode.REMOTE_DESTINATION_EXISTS: frozenset({"path"}),
    }
)


@dataclass(frozen=True)
class SftpFailure:
    """One localizable SFTP failure plus an optional opaque diagnostic."""

    code: SftpFailureCode
    error_code: ErrorCode
    parameters: Mapping[str, str] = field(default_factory=dict)
    diagnostic: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.code, SftpFailureCode):
            raise TypeError("SFTP failure code is invalid")
        if not isinstance(self.error_code, ErrorCode):
            raise TypeError("SFTP failure error code is invalid")
        if not isinstance(self.parameters, Mapping):
            raise TypeError("SFTP failure parameters must be a mapping")
        parameters = dict(self.parameters)
        if set(parameters) != _SFTP_FAILURE_PARAMETER_KEYS[self.code]:
            raise ValueError("SFTP failure parameters do not match the failure code")
        if any(
            type(value) is not str or not value or "\x00" in value
            for value in parameters.values()
        ):
            raise ValueError("SFTP failure parameters must be non-empty strings")
        if type(self.diagnostic) is not str or "\x00" in self.diagnostic:
            raise ValueError("SFTP failure diagnostic must be a string without NUL")
        object.__setattr__(self, "parameters", MappingProxyType(parameters))


class ScpFailureCode(str, Enum):
    """Stable presentation reasons for native SCP transfer failures."""

    UNAVAILABLE = "unavailable"
    COMMAND_QUEUE_FULL = "command_queue_full"
    CONNECTION_NOT_FOUND = "connection_not_found"
    SSH_CONNECTION_REQUIRED = "ssh_connection_required"
    HOST_IDENTIFIER_MISSING = "host_identifier_missing"
    TARGET_PREPARATION_FAILED = "target_preparation_failed"
    TRANSFER_PREPARATION_FAILED = "transfer_preparation_failed"
    PROCESS_START_FAILED = "process_start_failed"
    REMOTE_SFTP_UNAVAILABLE = "remote_sftp_unavailable"
    TRANSFER_START_FAILED = "transfer_start_failed"
    TRANSFER_FAILED = "transfer_failed"
    DAEMON_SHUTTING_DOWN = "daemon_shutting_down"
    UNEXPECTED_FAILURE = "unexpected_failure"


@dataclass(frozen=True)
class ScpFailure:
    """One localizable native SCP failure plus an opaque diagnostic."""

    code: ScpFailureCode
    error_code: ErrorCode
    parameters: Mapping[str, str] = field(default_factory=dict)
    diagnostic: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.code, ScpFailureCode):
            raise TypeError("SCP failure code is invalid")
        if not isinstance(self.error_code, ErrorCode):
            raise TypeError("SCP failure error code is invalid")
        if not isinstance(self.parameters, Mapping):
            raise TypeError("SCP failure parameters must be a mapping")
        parameters = dict(self.parameters)
        if parameters:
            raise ValueError("SCP failure parameters do not match the failure code")
        if type(self.diagnostic) is not str or "\x00" in self.diagnostic:
            raise ValueError("SCP failure diagnostic must be a string without NUL")
        object.__setattr__(self, "parameters", MappingProxyType(parameters))


class IdentityFailureCode(str, Enum):
    """Stable presentation reasons for public-key deployment failures."""

    LAUNCH_PREPARATION_UNAVAILABLE = "launch_preparation_unavailable"
    CONNECTION_NOT_FOUND = "connection_not_found"
    SSH_CONNECTION_REQUIRED = "ssh_connection_required"
    HOST_IDENTIFIER_MISSING = "host_identifier_missing"
    SSH_COPY_ID_UNAVAILABLE = "ssh_copy_id_unavailable"
    PROCESS_START_FAILED = "process_start_failed"
    AUTHENTICATION_FAILED = "authentication_failed"
    CONNECTION_REFUSED = "connection_refused"
    SERVER_UNREACHABLE = "server_unreachable"
    CONNECTION_TIMED_OUT = "connection_timed_out"
    INSTALLATION_FAILED = "installation_failed"
    OPERATION_FAILED_UNEXPECTEDLY = "operation_failed_unexpectedly"


@dataclass(frozen=True)
class IdentityFailure:
    """One localizable identity-operation failure plus an opaque diagnostic."""

    code: IdentityFailureCode
    error_code: ErrorCode
    parameters: Mapping[str, str] = field(default_factory=dict)
    diagnostic: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.code, IdentityFailureCode):
            raise TypeError("identity failure code is invalid")
        if not isinstance(self.error_code, ErrorCode):
            raise TypeError("identity failure error code is invalid")
        if not isinstance(self.parameters, Mapping):
            raise TypeError("identity failure parameters must be a mapping")
        parameters = dict(self.parameters)
        if parameters:
            raise ValueError("identity failure parameters do not match the failure code")
        if type(self.diagnostic) is not str or "\x00" in self.diagnostic:
            raise ValueError(
                "identity failure diagnostic must be a string without NUL"
            )
        object.__setattr__(self, "parameters", MappingProxyType(parameters))


class SftpServiceState(str, Enum):
    CREATED = "created"
    STARTING = "starting"
    READY = "ready"
    CLOSING = "closing"
    CLOSED = "closed"
    FAILED = "failed"


class RemoteFileType(str, Enum):
    REGULAR = "regular"
    DIRECTORY = "directory"
    SYMLINK = "symlink"
    SOCKET = "socket"
    FIFO = "fifo"
    BLOCK = "block"
    CHARACTER = "character"
    UNKNOWN = "unknown"


# Backward-compatible schema alias used by older tests/docs.
class FileEntryKind(str, Enum):
    FILE = "file"
    DIRECTORY = "directory"
    SYMLINK = "symlink"
    OTHER = "other"


@dataclass(frozen=True)
class RemoteFileEntry:
    name: str
    path: str
    file_type: RemoteFileType
    size: Optional[int] = None
    mode: Optional[int] = None
    uid: Optional[int] = None
    gid: Optional[int] = None
    modified_at: Optional[datetime] = None
    link_target: Optional[str] = None
    #: What a symbolic link leads to, filled in by directory listings. None for
    #: other entries and for a link whose target is missing or unreadable.
    target_type: Optional[RemoteFileType] = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("remote file entry name must not be empty")
        if not self.path:
            raise ValueError("remote file entry path must not be empty")
        if "\x00" in self.name or "\x00" in self.path:
            raise ValueError("remote file entry must not contain NUL")
        if not isinstance(self.file_type, RemoteFileType):
            raise TypeError("remote file type must be a RemoteFileType")
        if self.size is not None and (type(self.size) is not int or self.size < 0):
            raise ValueError("remote file size must be a non-negative integer or None")
        if self.mode is not None and (type(self.mode) is not int or self.mode < 0):
            raise ValueError("remote file mode must be a non-negative integer or None")
        if self.uid is not None and type(self.uid) is not int:
            raise TypeError("remote file uid must be an integer or None")
        if self.gid is not None and type(self.gid) is not int:
            raise TypeError("remote file gid must be an integer or None")
        if self.modified_at is not None and (
            type(self.modified_at) is not datetime or self.modified_at.tzinfo is None
        ):
            raise ValueError("remote file modified_at must be timezone-aware or None")
        if self.link_target is not None and type(self.link_target) is not str:
            raise TypeError("remote link target must be a string or None")
        if self.link_target is not None and "\x00" in self.link_target:
            raise ValueError("remote link target must not contain NUL")
        if self.target_type is not None and not isinstance(self.target_type, RemoteFileType):
            raise TypeError("remote link target type must be a RemoteFileType or None")


@dataclass(frozen=True)
class SftpEntry:
    """Legacy schema-compatible SFTP entry; prefer :class:`RemoteFileEntry`."""

    name: str
    path: str
    kind: FileEntryKind
    size: Optional[int] = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("SFTP entry name must not be empty")
        if not self.path:
            raise ValueError("SFTP entry path must not be empty")
        if self.size is not None and self.size < 0:
            raise ValueError("SFTP entry size must not be negative")


@dataclass(frozen=True)
class SftpServiceSummary:
    id: SftpServiceId
    connection_id: ConnectionId
    state: SftpServiceState
    created_at: datetime = field(default_factory=utc_now)
    started_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    attachment_count: int = 0
    owner_client_id: Optional[ClientId] = None
    failure: Optional[SftpFailure] = None

    def __post_init__(self) -> None:
        require_identifier(self.id, "SFTP service id")
        require_identifier(self.connection_id, "connection id")
        if not isinstance(self.state, SftpServiceState):
            raise TypeError("SFTP service state must be a SftpServiceState")
        if type(self.created_at) is not datetime or self.created_at.tzinfo is None:
            raise ValueError("SFTP service creation time must be timezone-aware")
        if self.started_at is not None and (
            type(self.started_at) is not datetime or self.started_at.tzinfo is None
        ):
            raise ValueError("SFTP service started_at must be timezone-aware or None")
        if self.closed_at is not None and (
            type(self.closed_at) is not datetime or self.closed_at.tzinfo is None
        ):
            raise ValueError("SFTP service closed_at must be timezone-aware or None")
        if type(self.attachment_count) is not int or self.attachment_count < 0:
            raise ValueError("SFTP attachment count must not be negative")
        if self.owner_client_id is not None:
            require_identifier(self.owner_client_id, "SFTP owner client id")
        if self.failure is not None and type(self.failure) is not SftpFailure:
            raise TypeError("SFTP failure must be SftpFailure or None")


@dataclass(frozen=True)
class OpenSftpRequest:
    connection_id: ConnectionId

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")


@dataclass(frozen=True)
class CloseSftpRequest:
    service_id: SftpServiceId

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")


@dataclass(frozen=True)
class AttachSftpRequest:
    service_id: SftpServiceId

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")


@dataclass(frozen=True)
class ListDirectoryRequest:
    connection_id: ConnectionId
    path: str
    service_id: Optional[SftpServiceId] = None
    cursor: Optional[str] = None
    limit: Optional[int] = None

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        if not self.path:
            raise ValueError("SFTP path must not be empty")
        if "\x00" in self.path:
            raise ValueError("SFTP path must not contain NUL")
        if self.service_id is not None:
            require_identifier(self.service_id, "SFTP service id")
        if self.limit is not None and (type(self.limit) is not int or self.limit <= 0):
            raise ValueError("SFTP list limit must be a positive integer or None")
        if self.cursor is not None and type(self.cursor) is not str:
            raise TypeError("SFTP list cursor must be a string or None")


@dataclass(frozen=True)
class ListDirectoryResult:
    path: str
    entries: Tuple[RemoteFileEntry, ...]
    truncated: bool = False
    next_cursor: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.path:
            raise ValueError("list directory path must not be empty")
        if type(self.entries) is not tuple:
            raise TypeError("list directory entries must be a tuple")
        for entry in self.entries:
            if type(entry) is not RemoteFileEntry:
                raise TypeError("list directory entries must be RemoteFileEntry")
        if type(self.truncated) is not bool:
            raise TypeError("truncated must be a boolean")


@dataclass(frozen=True)
class SftpPathRequest:
    service_id: SftpServiceId
    path: str
    recursive: bool = False
    paths: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")
        if not self.path:
            raise ValueError("SFTP path must not be empty")
        if "\x00" in self.path:
            raise ValueError("SFTP path must not contain NUL")
        if type(self.recursive) is not bool:
            raise ValueError("SFTP path recursive flag must be a bool")
        if type(self.paths) is not tuple:
            raise ValueError("SFTP extra paths must be a tuple")
        for extra in self.paths:
            if type(extra) is not str or not extra:
                raise ValueError("SFTP extra path must be a non-empty string")
            if "\x00" in extra:
                raise ValueError("SFTP path must not contain NUL")

    def all_paths(self) -> Tuple[str, ...]:
        """Primary path plus any additive extra paths for multi-target remove."""
        if not self.paths:
            return (self.path,)
        return (self.path,) + self.paths


@dataclass(frozen=True)
class SftpRemoveFailure:
    """One path that failed inside a multi-path ``sftp.remove``."""

    path: str
    message: str

    def __post_init__(self) -> None:
        if type(self.path) is not str or not self.path:
            raise ValueError("SFTP remove failure path must be a non-empty string")
        if type(self.message) is not str:
            raise TypeError("SFTP remove failure message must be a string")


@dataclass(frozen=True)
class SftpRemoveResult:
    """Result of a non-recursive multi-path ``sftp.remove``.

    Single-path non-recursive remove still returns ``null`` on the wire.
    Multi-path remove returns this so callers can keep going after a per-path
    failure without N round trips.
    """

    failures: Tuple[SftpRemoveFailure, ...] = ()

    def __post_init__(self) -> None:
        if type(self.failures) is not tuple:
            raise TypeError("SFTP remove failures must be a tuple")
        for item in self.failures:
            if type(item) is not SftpRemoveFailure:
                raise TypeError("SFTP remove failures must be SftpRemoveFailure")


# Non-directory removes per cancellation/progress checkpoint. Shared by the
# daemon chunker and the presentation layer's multi-path RPC window so UI
# cancel checks land between the same batches the daemon uses internally.
SFTP_REMOVE_CHUNK_SIZE = 256


class SftpFileTarget(str, Enum):
    REMOTE = "remote"
    LOCAL_AUTHORIZED_KEYS = "local_authorized_keys"


class SftpFileAccess(str, Enum):
    NORMAL = "normal"
    SUDO = "sudo"


@dataclass(frozen=True)
class SftpReadFileRequest:
    target: SftpFileTarget
    path: str
    service_id: Optional[SftpServiceId] = None
    access: SftpFileAccess = SftpFileAccess.NORMAL

    def __post_init__(self) -> None:
        if not isinstance(self.target, SftpFileTarget):
            raise TypeError("SFTP file target must be a SftpFileTarget")
        if not self.path or "\x00" in self.path:
            raise ValueError("SFTP file path must be a non-empty safe string")
        if not isinstance(self.access, SftpFileAccess):
            raise TypeError("SFTP file access must be a SftpFileAccess")
        if self.access is SftpFileAccess.SUDO and self.target is not SftpFileTarget.REMOTE:
            raise ValueError("privileged file access requires the remote file target")
        if self.target is SftpFileTarget.REMOTE and self.service_id is None:
            raise ValueError("remote file reads require an SFTP service")
        if self.target is SftpFileTarget.LOCAL_AUTHORIZED_KEYS:
            if self.service_id is not None:
                raise ValueError("local authorized_keys reads must not include an SFTP service")
            if self.path != "~/.ssh/authorized_keys":
                raise ValueError("only the local authorized_keys target is supported")


@dataclass(frozen=True)
class SftpReadFileResult:
    target: SftpFileTarget
    path: str
    content: str = field(repr=False)
    exists: bool
    # A plain SHA-256 of the content: redacted with it, or a reader allowed
    # metadata only could confirm guesses (a PIN, a short password).
    revision: str = field(repr=False)
    size: int
    mode: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.target, SftpFileTarget):
            raise TypeError("SFTP file target must be a SftpFileTarget")
        if not self.path or "\x00" in self.path:
            raise ValueError("SFTP file result path must be safe")
        if type(self.content) is not str:
            raise TypeError("SFTP file content must be text")
        if type(self.exists) is not bool:
            raise TypeError("SFTP file exists must be a boolean")
        require_identifier(self.revision, "file revision")
        if type(self.size) is not int or self.size < 0:
            raise ValueError("SFTP file size must be non-negative")
        if self.mode is not None and (type(self.mode) is not int or self.mode < 0):
            raise ValueError("SFTP file mode must be non-negative or None")
        if not self.exists and (self.content or self.size or self.mode is not None):
            raise ValueError("missing files must not carry content or metadata")


@dataclass(frozen=True)
class SftpReplaceFileRequest:
    target: SftpFileTarget
    path: str
    content: str = field(repr=False)
    expected_revision: str
    backup: bool = True
    service_id: Optional[SftpServiceId] = None
    access: SftpFileAccess = SftpFileAccess.NORMAL

    def __post_init__(self) -> None:
        if not isinstance(self.target, SftpFileTarget):
            raise TypeError("SFTP file target must be a SftpFileTarget")
        if not self.path or "\x00" in self.path:
            raise ValueError("SFTP file path must be a non-empty safe string")
        if type(self.content) is not str or "\x00" in self.content:
            raise ValueError("SFTP file content must be safe text")
        require_identifier(self.expected_revision, "expected file revision")
        if type(self.backup) is not bool:
            raise TypeError("SFTP file backup must be a boolean")
        if not isinstance(self.access, SftpFileAccess):
            raise TypeError("SFTP file access must be a SftpFileAccess")
        if self.access is SftpFileAccess.SUDO and self.target is not SftpFileTarget.REMOTE:
            raise ValueError("privileged file access requires the remote file target")
        if self.target is SftpFileTarget.REMOTE and self.service_id is None:
            raise ValueError("remote file replacements require an SFTP service")
        if self.target is SftpFileTarget.LOCAL_AUTHORIZED_KEYS:
            if self.service_id is not None:
                raise ValueError("local authorized_keys replacements must not include an SFTP service")
            if self.path != "~/.ssh/authorized_keys":
                raise ValueError("only the local authorized_keys target is supported")


@dataclass(frozen=True)
class SftpReplaceFileResult:
    target: SftpFileTarget
    path: str
    revision: str
    size: int
    backup_path: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.target, SftpFileTarget):
            raise TypeError("SFTP file target must be a SftpFileTarget")
        if not self.path:
            raise ValueError("SFTP replacement path must not be empty")
        require_identifier(self.revision, "new file revision")
        if type(self.size) is not int or self.size < 0:
            raise ValueError("SFTP replacement size must be non-negative")
        if self.backup_path is not None and "\x00" in self.backup_path:
            raise ValueError("SFTP backup path must not contain NUL")


@dataclass(frozen=True)
class SftpCreateFileRequest:
    """Create an empty remote file within one SFTP service.

    The daemon owns the create: no frontend temporary file or fake upload is
    involved, and already-exists / permission / path failures surface as
    structured errors.
    """

    service_id: SftpServiceId
    path: str

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")
        if not self.path or "\x00" in self.path:
            raise ValueError("SFTP create path must be a non-empty safe string")


@dataclass(frozen=True)
class SftpCreateFileResult:
    path: str
    mode: int = 0o644

    def __post_init__(self) -> None:
        if not self.path or "\x00" in self.path:
            raise ValueError("SFTP create result path must be safe")
        if type(self.mode) is not int or self.mode < 0:
            raise ValueError("SFTP create result mode must be non-negative")


@dataclass(frozen=True)
class SftpDirectorySizeRequest:
    """Summarise a remote directory tree within one SFTP service."""

    service_id: SftpServiceId
    path: str

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")
        if not self.path or "\x00" in self.path:
            raise ValueError("SFTP size path must be a non-empty safe string")


@dataclass(frozen=True)
class SftpDirectorySizeResult:
    path: str
    size_bytes: int
    file_count: int
    directory_count: int

    def __post_init__(self) -> None:
        if not self.path or "\x00" in self.path:
            raise ValueError("SFTP size result path must be safe")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise ValueError("SFTP size result size must be a non-negative integer")
        if type(self.file_count) is not int or self.file_count < 0:
            raise ValueError("SFTP size result file count must be non-negative")
        if type(self.directory_count) is not int or self.directory_count < 0:
            raise ValueError("SFTP size result directory count must be non-negative")


@dataclass(frozen=True)
class SftpFilesystemUsage:
    """Size of the remote filesystem holding ``path``.

    ``available_bytes`` is what an unprivileged user can still write;
    ``free_bytes`` also counts blocks reserved for root.
    """

    path: str
    total_bytes: int
    free_bytes: int
    available_bytes: int

    def __post_init__(self) -> None:
        if not self.path or "\x00" in self.path:
            raise ValueError("SFTP filesystem usage path must be safe")
        for name in ("total_bytes", "free_bytes", "available_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"SFTP filesystem usage {name} must be a non-negative integer")


# Upper bound on ids per sftp.resolve_ids call, so one request stays one packet.
_MAX_SFTP_RESOLVE_IDS = 1024


def _require_id_tuple(values: Tuple[int, ...], label: str) -> None:
    if type(values) is not tuple:
        raise ValueError(f"{label} must be a tuple")
    if len(values) > _MAX_SFTP_RESOLVE_IDS:
        raise ValueError(f"{label} must hold at most {_MAX_SFTP_RESOLVE_IDS} ids")
    for value in values:
        if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
            raise ValueError(f"{label} must hold 32-bit unsigned integers")


@dataclass(frozen=True)
class SftpResolveIdsRequest:
    """Ask the SFTP server for the names of remote user and group ids."""

    service_id: SftpServiceId
    uids: Tuple[int, ...] = ()
    gids: Tuple[int, ...] = ()

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")
        _require_id_tuple(self.uids, "uids")
        _require_id_tuple(self.gids, "gids")
        if not self.uids and not self.gids:
            raise ValueError("At least one uid or gid is required")


@dataclass(frozen=True)
class SftpIdNames:
    """Server-side names for remote ids, in request order.

    ``user_names[i]`` names ``uids[i]`` and ``group_names[i]`` names
    ``gids[i]``; ``None`` where the server has no name for the id.
    """

    uids: Tuple[int, ...]
    gids: Tuple[int, ...]
    user_names: Tuple[Optional[str], ...]
    group_names: Tuple[Optional[str], ...]

    def __post_init__(self) -> None:
        _require_id_tuple(self.uids, "uids")
        _require_id_tuple(self.gids, "gids")
        for ids, names, label in (
            (self.uids, self.user_names, "user_names"),
            (self.gids, self.group_names, "group_names"),
        ):
            if type(names) is not tuple or len(names) != len(ids):
                raise ValueError(f"{label} must be a tuple matching its ids")
            for name in names:
                if name is not None and (type(name) is not str or not name or "\x00" in name):
                    raise ValueError(f"{label} must hold non-empty names or None")


@dataclass(frozen=True)
class SftpRenameRequest:
    service_id: SftpServiceId
    source_path: str
    destination_path: str
    overwrite: bool = False

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")
        if not self.source_path or not self.destination_path:
            raise ValueError("SFTP rename paths must not be empty")
        if "\x00" in self.source_path or "\x00" in self.destination_path:
            raise ValueError("SFTP rename paths must not contain NUL")
        if type(self.overwrite) is not bool:
            raise TypeError("overwrite must be a boolean")


@dataclass(frozen=True)
class SftpCopyRequest:
    """Copy or move a remote SFTP path within one service, or to another.

    ``destination_service_id`` names a second SFTP service (another server,
    or another session on the same one) that receives the copy; the source
    paths stay on ``service_id``. Such a copy always runs as an operation.

    ``overwrite`` replaces what is already at the destination: a file is
    swapped in whole by one rename once its copy is complete, and a folder is
    merged, replacing the files it shares with the source. A file is never
    replaced by itself, nor a folder by one of another kind.
    """

    service_id: SftpServiceId
    source_path: str
    destination_path: str
    recursive: bool = False
    move: bool = False
    # Run a single-file copy as a cancellable daemon operation (the reply is
    # an OperationSummary), as recursive copies always do. The plain request
    # waits for the whole copy, which a large file can outlast.
    as_operation: bool = False
    destination_service_id: Optional[SftpServiceId] = None
    overwrite: bool = False

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")
        if self.destination_service_id is not None:
            require_identifier(self.destination_service_id, "SFTP destination service id")
        if not self.source_path or not self.destination_path:
            raise ValueError("SFTP copy paths must not be empty")
        if "\x00" in self.source_path or "\x00" in self.destination_path:
            raise ValueError("SFTP copy paths must not contain NUL")
        if self.source_path == self.destination_path and not self.crosses_services:
            raise ValueError("SFTP copy source and destination must differ")
        if (
            type(self.recursive) is not bool
            or type(self.move) is not bool
            or type(self.as_operation) is not bool
            or type(self.overwrite) is not bool
        ):
            raise TypeError("SFTP copy flags must be booleans")

    @property
    def crosses_services(self) -> bool:
        """True when the copy lands on a service other than its source."""
        return (
            self.destination_service_id is not None
            and self.destination_service_id != self.service_id
        )

    @property
    def runs_as_operation(self) -> bool:
        return self.recursive or self.as_operation or self.crosses_services


@dataclass(frozen=True)
class SftpChmodRequest:
    service_id: SftpServiceId
    path: str
    mode: int

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")
        if not self.path:
            raise ValueError("SFTP path must not be empty")
        if "\x00" in self.path:
            raise ValueError("SFTP path must not contain NUL")
        if type(self.mode) is not int or self.mode < 0:
            raise ValueError("mode must be a non-negative integer")


@dataclass(frozen=True)
class SftpSymlinkRequest:
    service_id: SftpServiceId
    target_path: str
    link_path: str

    def __post_init__(self) -> None:
        require_identifier(self.service_id, "SFTP service id")
        if not self.target_path or not self.link_path:
            raise ValueError("SFTP symlink paths must not be empty")
        if "\x00" in self.target_path or "\x00" in self.link_path:
            raise ValueError("SFTP symlink paths must not contain NUL")


class ForwardType(str, Enum):
    LOCAL = "local"
    REMOTE = "remote"
    DYNAMIC = "dynamic"


# Backward-compatible alias.
ForwardKind = ForwardType


class ForwardState(str, Enum):
    CREATED = "created"
    STARTING = "starting"
    ACTIVE = "active"
    CLOSING = "closing"
    CLOSED = "closed"
    FAILED = "failed"
    # Legacy schema values retained for older readers.
    STOPPING = "stopping"
    STOPPED = "stopped"


@dataclass(frozen=True)
class ForwardSummary:
    id: ForwardId
    connection_id: ConnectionId
    type: ForwardType
    state: ForwardState
    bind_host: str
    bind_port: int
    destination_host: Optional[str] = None
    destination_port: Optional[int] = None
    created_at: datetime = field(default_factory=utc_now)
    active_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    owner_client_id: Optional[ClientId] = None
    failure: Optional[ServiceFailure] = None
    # Optional link to a terminal session when the forward is terminal-bound.
    session_id: Optional[SessionId] = None

    def __post_init__(self) -> None:
        require_identifier(self.id, "forward id")
        require_identifier(self.connection_id, "connection id")
        if not isinstance(self.type, ForwardType):
            raise TypeError("forward type must be a ForwardType")
        if not isinstance(self.state, ForwardState):
            raise TypeError("forward state must be a ForwardState")
        if type(self.bind_host) is not str or not self.bind_host.strip():
            raise ValueError("bind host must be a non-empty string")
        if not 0 <= self.bind_port <= 65535:
            raise ValueError("bind port must be between 0 and 65535")
        if self.type is ForwardType.DYNAMIC:
            if self.destination_host is not None or self.destination_port is not None:
                raise ValueError("dynamic forwards must not include a destination")
        else:
            if self.destination_host is None or not str(self.destination_host).strip():
                raise ValueError("destination host is required for local/remote forwards")
            if self.destination_port is None or not 1 <= self.destination_port <= 65535:
                raise ValueError("destination port must be between 1 and 65535")
        if type(self.created_at) is not datetime or self.created_at.tzinfo is None:
            raise ValueError("forward creation time must be timezone-aware")
        if self.active_at is not None and (
            type(self.active_at) is not datetime or self.active_at.tzinfo is None
        ):
            raise ValueError("forward active_at must be timezone-aware or None")
        if self.closed_at is not None and (
            type(self.closed_at) is not datetime or self.closed_at.tzinfo is None
        ):
            raise ValueError("forward closed_at must be timezone-aware or None")
        if self.owner_client_id is not None:
            require_identifier(self.owner_client_id, "forward owner client id")
        if self.failure is not None and type(self.failure) is not ServiceFailure:
            raise TypeError("forward failure must be ServiceFailure or None")
        if self.session_id is not None:
            require_identifier(self.session_id, "session id")


class TerminalForwardState(str, Enum):
    ON = "on"
    OFF = "off"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class TerminalForward:
    """A forward a terminal asked for when it opened, as it is now."""

    type: ForwardType
    #: Empty when the rule names no address (OpenSSH's default).
    bind_host: str
    bind_port: int
    state: TerminalForwardState
    #: Whether the connection would still open it; None when ssh cannot say.
    configured: Optional[bool]
    #: How many connections go through it now, also when it no longer takes
    #: new ones. None when that cannot be told, as for a remote forward.
    connections: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.type, ForwardType):
            raise TypeError("forward type must be a ForwardType")
        if not isinstance(self.state, TerminalForwardState):
            raise TypeError("forward state must be a TerminalForwardState")
        if type(self.bind_host) is not str:
            raise TypeError("bind host must be a string")
        if type(self.bind_port) is not int or not 0 <= self.bind_port <= 65535:
            raise ValueError("bind port must be between 0 and 65535")
        if self.configured is not None and type(self.configured) is not bool:
            raise TypeError("configured must be a boolean or None")
        if self.connections is not None and (
                type(self.connections) is not int or self.connections < 0):
            raise ValueError("connections must not be negative")


@dataclass(frozen=True)
class TerminalForwardFailure:
    """A forward ssh could not open for a terminal."""

    #: 0 when ssh names no port, but what is in ``listen``.
    port: int
    #: The port is on the server, not on this computer.
    remote: bool
    #: ssh's own words, untranslated; empty when it gives none.
    reason: str = ""
    #: It listens on one of the addresses of ``localhost`` only.
    partial: bool = False
    #: The address that was not found, or the socket file; empty with a port.
    listen: str = ""

    def __post_init__(self) -> None:
        if type(self.listen) is not str:
            raise TypeError("listen must be a string")
        if type(self.port) is not int or not (0 if self.listen else 1) <= self.port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if type(self.remote) is not bool or type(self.partial) is not bool:
            raise TypeError("remote and partial must be booleans")
        if type(self.reason) is not str:
            raise TypeError("reason must be a string")


@dataclass(frozen=True)
class TerminalForwardsFailed:
    """The forwards a running terminal has to do without."""

    connection_id: ConnectionId
    session_id: SessionId
    failures: Tuple[TerminalForwardFailure, ...]
    #: What ssh wrote about them.
    output: str = ""

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        require_identifier(self.session_id, "session id")
        if type(self.failures) is not tuple or not self.failures or any(
            type(item) is not TerminalForwardFailure for item in self.failures
        ):
            raise TypeError("failures must be a tuple of TerminalForwardFailure")
        if type(self.output) is not str:
            raise TypeError("output must be a string")


@dataclass(frozen=True)
class TerminalSshWarnings:
    """What ssh warned about for a running terminal, in its own words."""

    connection_id: ConnectionId
    session_id: SessionId
    #: The line to show of each warning.
    messages: Tuple[str, ...]
    #: All that ssh wrote about them.
    output: str = ""

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        require_identifier(self.session_id, "session id")
        if type(self.messages) is not tuple or not self.messages or any(
            type(item) is not str or not item for item in self.messages
        ):
            raise TypeError("messages must be a tuple of strings")
        if type(self.output) is not str:
            raise TypeError("output must be a string")


@dataclass(frozen=True)
class SharedLogin:
    """Who is on the shared connection of a connection's terminals now."""

    #: Whether it is open. Nothing else is set when not.
    open: bool
    #: Every terminal of the app on it, those of other connections included.
    terminals: Tuple[SessionId, ...] = ()
    file_managers: int = 0
    #: Commands of the app that are running, as the Docker Console's.
    commands: int = 0
    #: ``ssh`` started outside the app.
    outside: int = 0
    #: The terminal whose own ``ssh`` carries the connection: it ends with
    #: that terminal, whoever else is on it.
    carrier: Optional[SessionId] = None
    #: How long it stays open after the last one leaves; None for good.
    lingers_seconds: Optional[int] = 0
    #: Whether the Dashboard, the status bar and the Docker Console use it as
    #: well. Not when only the host's own settings ask for sharing: they then
    #: have a login of their own.
    background: bool = False
    #: False where the system cannot tell who is on it.
    complete: bool = True

    def __post_init__(self) -> None:
        if any(type(flag) is not bool for flag in (self.open, self.background, self.complete)):
            raise TypeError("open, background and complete must be booleans")
        if type(self.terminals) is not tuple:
            raise TypeError("terminals must be a tuple")
        for session_id in (*self.terminals, *([self.carrier] if self.carrier else [])):
            require_identifier(session_id, "session id")
        for count in (self.file_managers, self.commands, self.outside,
                      0 if self.lingers_seconds is None else self.lingers_seconds):
            if type(count) is not int or count < 0:
                raise ValueError("counts must not be negative")


@dataclass(frozen=True)
class CheckTerminalForwardsRequest:
    connection_id: ConnectionId
    session_ids: Tuple[SessionId, ...]

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        if type(self.session_ids) is not tuple:
            raise TypeError("session ids must be a tuple")
        for session_id in self.session_ids:
            require_identifier(session_id, "session id")


@dataclass(frozen=True)
class PortForwardSummary:
    """Legacy schema-only forward snapshot; prefer :class:`ForwardSummary`."""

    id: str
    session_id: SessionId
    kind: ForwardKind
    state: ForwardState
    bind_host: str
    bind_port: int
    target_host: str = ""
    target_port: Optional[int] = None

    def __post_init__(self) -> None:
        require_identifier(self.id, "port-forward id")
        require_identifier(self.session_id, "session id")
        if not 1 <= self.bind_port <= 65535:
            raise ValueError("bind port must be between 1 and 65535")
        if self.target_port is not None and not 1 <= self.target_port <= 65535:
            raise ValueError("target port must be between 1 and 65535")


@dataclass(frozen=True)
class OpenForwardRequest:
    connection_id: ConnectionId
    type: ForwardType
    bind_host: str
    bind_port: int
    destination_host: Optional[str] = None
    destination_port: Optional[int] = None

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        if not isinstance(self.type, ForwardType):
            raise TypeError("forward type must be a ForwardType")
        if type(self.bind_host) is not str or not self.bind_host.strip():
            raise ValueError("bind host must be a non-empty string")
        if not 0 <= self.bind_port <= 65535:
            raise ValueError("bind port must be between 0 and 65535")
        if self.type is ForwardType.DYNAMIC:
            if self.destination_host is not None or self.destination_port is not None:
                raise ValueError("dynamic forwards must not include a destination")
        else:
            if not self.destination_host or not str(self.destination_host).strip():
                raise ValueError("destination host is required")
            if self.destination_port is None or not 1 <= self.destination_port <= 65535:
                raise ValueError("destination port must be between 1 and 65535")


@dataclass(frozen=True)
class CloseForwardRequest:
    forward_id: ForwardId

    def __post_init__(self) -> None:
        require_identifier(self.forward_id, "forward id")


@dataclass(frozen=True)
class ClaimForwardRequest:
    forward_id: ForwardId

    def __post_init__(self) -> None:
        require_identifier(self.forward_id, "forward id")


@dataclass(frozen=True)
class PluginArgument:
    """One deliberate plugin argument; secret values stay out of ``repr``."""

    name: str
    value: str = field(repr=False)
    secret: bool = False

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("plugin argument name must not be empty")


@dataclass(frozen=True)
class PluginOperationRequest:
    request_id: RequestId
    plugin_id: str
    operation: str
    arguments: Tuple[PluginArgument, ...] = ()

    def __post_init__(self) -> None:
        require_identifier(self.request_id, "request id")
        if not self.plugin_id.strip():
            raise ValueError("plugin id must not be empty")
        if not self.operation.strip():
            raise ValueError("plugin operation must not be empty")


@dataclass(frozen=True)
class PluginOperationResult:
    request_id: RequestId
    plugin_id: str
    values: Tuple[Tuple[str, str], ...] = field(default=(), repr=False)


# ---------------------------------------------------------------------------
# Minimal shared operation lifecycle
# ---------------------------------------------------------------------------
#
# User-visible daemon commands that may take time (public-key deployment,
# remote authorized-key mutations, later SCP/broadcast work) share one small
# lifecycle: an opaque id, a kind, a queued/running/succeeded/failed/cancelled
# state, a safe message, start/finish timestamps and optional safe progress.
# There is deliberately no workflow language, dependency graph, resumable
# persistence, or plugin action framework here.

OperationId = NewType("OperationId", str)


class OperationKind(str, Enum):
    BROADCAST_COMMAND = "broadcast_command"
    KEY_DEPLOYMENT = "key_deployment"
    AUTHORIZED_KEY_REMOVAL = "authorized_key_removal"
    SFTP_DIRECTORY_SIZE = "sftp_directory_size"
    SFTP_REMOVE_TREE = "sftp_remove_tree"
    SFTP_COPY_TREE = "sftp_copy_tree"


_SFTP_OPERATION_KINDS = frozenset(
    {
        OperationKind.SFTP_DIRECTORY_SIZE,
        OperationKind.SFTP_REMOVE_TREE,
        OperationKind.SFTP_COPY_TREE,
    }
)


class OperationState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TERMINAL_OPERATION_STATES = frozenset(
    {OperationState.SUCCEEDED, OperationState.FAILED, OperationState.CANCELLED}
)


def is_terminal_operation_state(state: OperationState) -> bool:
    """Whether *state* ends the operation lifecycle."""
    return state in _TERMINAL_OPERATION_STATES


def is_valid_operation_transition(
    current: OperationState, target: OperationState
) -> bool:
    """Valid transitions for the minimal operation lifecycle."""
    if not isinstance(current, OperationState) or not isinstance(
        target, OperationState
    ):
        return False
    if current is OperationState.QUEUED:
        return target in (
            OperationState.RUNNING,
            OperationState.FAILED,
            OperationState.CANCELLED,
        )
    if current is OperationState.RUNNING:
        return target in _TERMINAL_OPERATION_STATES
    return False


@dataclass(frozen=True)
class OperationSummary:
    """Frontend-safe snapshot of one daemon operation."""

    operation_id: OperationId
    kind: OperationKind
    state: OperationState
    message: str
    created_at: datetime
    connection_id: Optional[ConnectionId] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    progress: Optional[float] = None
    owner_client_id: Optional[ClientId] = None
    failure: Optional[Union[ServiceFailure, SftpFailure, IdentityFailure]] = None
    result: Optional[Dict] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        require_identifier(self.operation_id, "operation id")
        if not isinstance(self.kind, OperationKind):
            raise TypeError("operation kind must be an OperationKind")
        if not isinstance(self.state, OperationState):
            raise TypeError("operation state must be an OperationState")
        if type(self.message) is not str or "\x00" in self.message:
            raise ValueError("operation message must be a string without NUL")
        if self.connection_id is not None:
            require_identifier(self.connection_id, "connection id")
        if type(self.created_at) is not datetime or self.created_at.tzinfo is None:
            raise ValueError("operation created_at must be timezone-aware")
        if self.started_at is not None and (
            type(self.started_at) is not datetime
            or self.started_at.tzinfo is None
        ):
            raise ValueError("operation started_at must be timezone-aware or None")
        if self.finished_at is not None and (
            type(self.finished_at) is not datetime
            or self.finished_at.tzinfo is None
        ):
            raise ValueError("operation finished_at must be timezone-aware or None")
        if self.progress is not None and (
            type(self.progress) is not float
            or not isfinite(self.progress)
            or not 0.0 <= self.progress <= 1.0
        ):
            raise ValueError("operation progress must be between 0.0 and 1.0 or None")
        if self.owner_client_id is not None:
            require_identifier(self.owner_client_id, "operation owner client id")
        if self.failure is not None and type(self.failure) not in {
            ServiceFailure,
            SftpFailure,
            IdentityFailure,
        }:
            raise TypeError(
                "operation failure must be ServiceFailure, SftpFailure, "
                "IdentityFailure, or None"
            )
        if self.failure is not None:
            if self.kind in _SFTP_OPERATION_KINDS:
                expected_failure_type = SftpFailure
            elif self.kind is OperationKind.KEY_DEPLOYMENT:
                expected_failure_type = IdentityFailure
            else:
                expected_failure_type = ServiceFailure
            if type(self.failure) is not expected_failure_type:
                raise TypeError(
                    "operation failure type does not match the operation kind"
                )
        if self.result is not None and type(self.result) is not dict:
            raise TypeError("operation result must be a mapping or None")
