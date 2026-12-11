"""Frontend-neutral session lifecycle models for Protocol v1."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import FrozenSet, Mapping, Optional, Union

from ..errors import ErrorCode

from .common import (
    AttachmentId,
    ClientId,
    ConnectionId,
    SessionId,
    require_identifier,
    utc_now,
)
from .terminal import TerminalDimensions


class SessionState(str, Enum):
    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    CLOSING = "closing"
    EXITED = "exited"
    FAILED = "failed"
    CLOSED = "closed"


@dataclass(frozen=True)
class OpenSessionRequest:
    connection_id: ConnectionId
    dimensions: Optional[TerminalDimensions] = None
    remote_command: Optional[str] = None
    force_tty: bool = False

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        if self.dimensions is not None and type(self.dimensions) is not TerminalDimensions:
            raise TypeError("initial terminal dimensions must be TerminalDimensions or None")
        if self.remote_command is not None and not str(self.remote_command).strip():
            raise ValueError("remote command must be a non-empty string or None")
        if type(self.force_tty) is not bool:
            raise TypeError("force tty must be a boolean")


@dataclass(frozen=True)
class InputOwner:
    client_id: ClientId
    attachment_id: AttachmentId

    def __post_init__(self) -> None:
        require_identifier(self.client_id, "client id")
        require_identifier(self.attachment_id, "attachment id")


@dataclass(frozen=True)
class SessionCapabilities:
    supported: FrozenSet[str] = frozenset()

    def __post_init__(self) -> None:
        if type(self.supported) is not frozenset:
            raise TypeError("session capabilities must be a frozenset")
        for capability in self.supported:
            require_identifier(capability, "session capability")


@dataclass(frozen=True)
class SessionExitInfo:
    exit_code: Optional[int] = None
    signal: Optional[int] = None
    reason: str = ""

    def __post_init__(self) -> None:
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise TypeError("session exit code must be an integer or None")
        if self.exit_code is not None and self.exit_code < 0:
            raise ValueError("session exit code must not be negative")
        if self.signal is not None and (type(self.signal) is not int or self.signal <= 0):
            raise ValueError("session exit signal must be positive or None")
        if self.exit_code is not None and self.signal is not None:
            raise ValueError("session exit code and signal are mutually exclusive")
        if type(self.reason) is not str:
            raise TypeError("session exit reason must be a string")


class SessionFailureCode(str, Enum):
    """Stable presentation reasons for daemon session failures."""

    START_FAILED = "start_failed"
    AUTH_CANCELLED = "auth_cancelled"
    AUTH_INCOMPLETE = "auth_incomplete"
    COMMAND_QUEUE_FULL = "command_queue_full"
    TERMINATION_FAILED = "termination_failed"
    ENDED_BEFORE_OUTPUT = "ended_before_output"
    SSH_EXITED = "ssh_exited"
    SSH_DIAGNOSTIC = "ssh_diagnostic"
    # Permission denied, and OpenSSH attempted none of the methods the server
    # accepts: the connection's configuration leaves all of them out.
    AUTH_METHODS_NOT_TRIED = "auth_methods_not_tried"
    # The protocol-neutral pair for non-SSH sessions (telnet, serial, ...),
    # which neither authenticate through SSH Pilot nor are SSH sessions.
    PROCESS_EXITED = "process_exited"
    PROCESS_FAILED = "process_failed"


_SESSION_FAILURE_PARAMETER_KEYS = {
    code: frozenset() for code in SessionFailureCode
}
_SESSION_FAILURE_PARAMETER_KEYS[SessionFailureCode.SSH_EXITED] = frozenset({"status"})
_SESSION_FAILURE_PARAMETER_KEYS[SessionFailureCode.PROCESS_EXITED] = frozenset({"status"})


@dataclass(frozen=True)
class SessionFailure:
    """One localizable session reason and optional opaque diagnostic."""

    code: SessionFailureCode
    error_code: ErrorCode
    parameters: Mapping[str, int] = field(default_factory=dict)
    diagnostic: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.code, SessionFailureCode):
            raise TypeError("session failure code is invalid")
        if not isinstance(self.error_code, ErrorCode):
            raise TypeError("session failure error code is invalid")
        if not isinstance(self.parameters, Mapping):
            raise TypeError("session failure parameters must be a mapping")
        parameters = dict(self.parameters)
        if set(parameters) != _SESSION_FAILURE_PARAMETER_KEYS[self.code]:
            raise ValueError("session failure parameters do not match the code")
        if "status" in parameters and (
            type(parameters["status"]) is not int or parameters["status"] <= 0
        ):
            raise ValueError("session failure exit status must be positive")
        if type(self.diagnostic) is not str or "\x00" in self.diagnostic:
            raise ValueError("session failure diagnostic must be a string without NUL")
        object.__setattr__(self, "parameters", MappingProxyType(parameters))


class PluginSessionFailureCode(str, Enum):
    """Stable presentation reasons for built-in plugin launch failures."""

    CONTAINER_REQUIRED = "container_required"
    CONTAINER_RUNTIME_UNAVAILABLE = "container_runtime_unavailable"
    POD_REQUIRED = "pod_required"
    KUBECTL_UNAVAILABLE = "kubectl_unavailable"
    MOSH_UNAVAILABLE = "mosh_unavailable"
    HOST_REQUIRED = "host_required"
    MOSH_PREPARATION_FAILED = "mosh_preparation_failed"
    ARGUMENTS_INVALID = "arguments_invalid"
    SERIAL_DEVICE_REQUIRED = "serial_device_required"
    SERIAL_SCREEN_HARDWARE_FLOW_UNSUPPORTED = (
        "serial_screen_hardware_flow_unsupported"
    )
    SERIAL_SCREEN_DATABITS_UNSUPPORTED = "serial_screen_databits_unsupported"
    SERIAL_SCREEN_HARDWARE_FLOW_AND_DATABITS_UNSUPPORTED = (
        "serial_screen_hardware_flow_and_databits_unsupported"
    )
    SERIAL_PROGRAMS_UNAVAILABLE = "serial_programs_unavailable"
    SERIAL_SCREEN_TERMINAL_OPTIONS_UNSUPPORTED = (
        "serial_screen_terminal_options_unsupported"
    )
    SERIAL_DEVICE_ACCESS_DENIED = "serial_device_access_denied"
    RDP_CLIENT_UNAVAILABLE = "rdp_client_unavailable"
    TELNET_UNAVAILABLE = "telnet_unavailable"
    #: Windows: PuTTY's plink, which opens COM ports, is not installed.
    SERIAL_PLINK_UNAVAILABLE = "serial_plink_unavailable"
    #: Windows: plink cannot change line endings, echo locally or log.
    SERIAL_PLINK_TERMINAL_OPTIONS_UNSUPPORTED = (
        "serial_plink_terminal_options_unsupported"
    )


# Plugin fields whose text goes on a command line (ARGUMENTS_INVALID).
_ARGUMENT_FIELDS = frozenset({
    "command", "extra_ssh_opts", "extra_rdp_args",
    "pod", "container", "namespace", "kube_context", "device", "baud",
})

_PLUGIN_SESSION_FAILURE_PARAMETER_KEYS = {
    code: frozenset() for code in PluginSessionFailureCode
}
_PLUGIN_SESSION_FAILURE_PARAMETER_KEYS.update(
    {
        PluginSessionFailureCode.CONTAINER_RUNTIME_UNAVAILABLE: frozenset(
            {"runtime"}
        ),
        PluginSessionFailureCode.KUBECTL_UNAVAILABLE: frozenset({"program"}),
        PluginSessionFailureCode.TELNET_UNAVAILABLE: frozenset({"program"}),
        PluginSessionFailureCode.MOSH_UNAVAILABLE: frozenset(
            {"client_program", "server_program"}
        ),
        PluginSessionFailureCode.ARGUMENTS_INVALID: frozenset({"field"}),
        PluginSessionFailureCode.SERIAL_SCREEN_HARDWARE_FLOW_UNSUPPORTED: frozenset(
            {"fallback_program", "preferred_program", "flow"}
        ),
        PluginSessionFailureCode.SERIAL_SCREEN_DATABITS_UNSUPPORTED: frozenset(
            {"fallback_program", "preferred_program", "databits"}
        ),
        PluginSessionFailureCode.SERIAL_SCREEN_HARDWARE_FLOW_AND_DATABITS_UNSUPPORTED: frozenset(
            {"fallback_program", "preferred_program", "flow", "databits"}
        ),
        PluginSessionFailureCode.SERIAL_PROGRAMS_UNAVAILABLE: frozenset(
            {"preferred_program", "fallback_program"}
        ),
        PluginSessionFailureCode.SERIAL_SCREEN_TERMINAL_OPTIONS_UNSUPPORTED: frozenset(
            {"fallback_program", "preferred_program"}
        ),
        PluginSessionFailureCode.SERIAL_DEVICE_ACCESS_DENIED: frozenset(
            {"device", "group"}
        ),
        PluginSessionFailureCode.RDP_CLIENT_UNAVAILABLE: frozenset(
            {"preferred_program", "fallback_program"}
        ),
    }
)


@dataclass(frozen=True)
class PluginSessionFailure:
    """One localizable built-in plugin launch failure and opaque diagnostic."""

    code: PluginSessionFailureCode
    error_code: ErrorCode
    parameters: Mapping[str, str] = field(default_factory=dict)
    diagnostic: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.code, PluginSessionFailureCode):
            raise TypeError("plugin session failure code is invalid")
        if self.error_code is not ErrorCode.SESSION_STARTUP_FAILED:
            raise ValueError(
                "plugin session failure error code must be session_startup_failed"
            )
        if not isinstance(self.parameters, Mapping):
            raise TypeError("plugin session failure parameters must be a mapping")
        parameters = dict(self.parameters)
        if set(parameters) != _PLUGIN_SESSION_FAILURE_PARAMETER_KEYS[self.code]:
            raise ValueError(
                "plugin session failure parameters do not match the failure code"
            )
        if any(
            type(value) is not str or not value or "\x00" in value
            for value in parameters.values()
        ):
            raise ValueError(
                "plugin session failure parameters must be non-empty strings"
            )
        if self.code is PluginSessionFailureCode.CONTAINER_RUNTIME_UNAVAILABLE:
            if parameters["runtime"] not in {"docker", "podman"}:
                raise ValueError("plugin session failure runtime is invalid")
        if self.code is PluginSessionFailureCode.KUBECTL_UNAVAILABLE:
            if parameters["program"] != "kubectl":
                raise ValueError("plugin session failure program is invalid")
        if self.code is PluginSessionFailureCode.TELNET_UNAVAILABLE:
            if parameters["program"] != "telnet":
                raise ValueError("plugin session failure program is invalid")
        if self.code is PluginSessionFailureCode.MOSH_UNAVAILABLE:
            if parameters != {
                "client_program": "mosh",
                "server_program": "mosh-server",
            }:
                raise ValueError("plugin session failure Mosh programs are invalid")
        if self.code is PluginSessionFailureCode.ARGUMENTS_INVALID:
            if parameters["field"] not in _ARGUMENT_FIELDS:
                raise ValueError("plugin session failure field is invalid")
        if self.code in {
            PluginSessionFailureCode.SERIAL_SCREEN_HARDWARE_FLOW_UNSUPPORTED,
            PluginSessionFailureCode.SERIAL_SCREEN_DATABITS_UNSUPPORTED,
            PluginSessionFailureCode.SERIAL_SCREEN_HARDWARE_FLOW_AND_DATABITS_UNSUPPORTED,
            PluginSessionFailureCode.SERIAL_PROGRAMS_UNAVAILABLE,
            PluginSessionFailureCode.SERIAL_SCREEN_TERMINAL_OPTIONS_UNSUPPORTED,
        }:
            if (
                parameters["fallback_program"] != "screen"
                or parameters["preferred_program"] != "picocom"
            ):
                raise ValueError("plugin session failure serial programs are invalid")
        if self.code is PluginSessionFailureCode.RDP_CLIENT_UNAVAILABLE:
            if parameters != {
                "preferred_program": "sdl-freerdp3",
                "fallback_program": "xfreerdp3",
            }:
                raise ValueError("plugin session failure RDP programs are invalid")
        if "flow" in parameters and parameters["flow"] != "RTS/CTS":
            raise ValueError("plugin session failure flow control is invalid")
        if "databits" in parameters and parameters["databits"] not in {"5", "6"}:
            raise ValueError("plugin session failure data bits are invalid")
        if type(self.diagnostic) is not str or "\x00" in self.diagnostic:
            raise ValueError(
                "plugin session failure diagnostic must be a string without NUL"
            )
        object.__setattr__(self, "parameters", MappingProxyType(parameters))


SessionFailureValue = Union[SessionFailure, PluginSessionFailure]


@dataclass(frozen=True)
class SessionSummary:
    id: SessionId
    connection_id: ConnectionId
    state: SessionState
    created_at: datetime = field(default_factory=utc_now)
    input_owner: Optional[InputOwner] = None
    capabilities: SessionCapabilities = field(default_factory=SessionCapabilities)
    exit_info: Optional[SessionExitInfo] = None
    failure: Optional[SessionFailureValue] = None
    attachment_count: int = 0

    def __post_init__(self) -> None:
        require_identifier(self.id, "session id")
        require_identifier(self.connection_id, "connection id")
        if not isinstance(self.state, SessionState):
            raise TypeError("session state must be a SessionState")
        if type(self.created_at) is not datetime or self.created_at.tzinfo is None:
            raise ValueError("session creation time must be timezone-aware")
        if self.input_owner is not None and type(self.input_owner) is not InputOwner:
            raise TypeError("session input owner must be InputOwner or None")
        if type(self.capabilities) is not SessionCapabilities:
            raise TypeError("session capabilities must be SessionCapabilities")
        if self.exit_info is not None and type(self.exit_info) is not SessionExitInfo:
            raise TypeError("session exit information must be SessionExitInfo or None")
        if self.failure is not None and type(self.failure) not in {
            SessionFailure,
            PluginSessionFailure,
        }:
            raise TypeError(
                "session failure must be SessionFailure, PluginSessionFailure, or None"
            )
        if type(self.attachment_count) is not int or self.attachment_count < 0:
            raise ValueError("session attachment count must not be negative")


@dataclass(frozen=True)
class AttachSessionRequest:
    session_id: SessionId
    request_input: bool = True
    want_terminal_output: bool = False
    from_sequence: int = 0
    # The frontend acknowledges displayed output (TerminalOutputAck). Needs
    # the daemon's ``terminal.flow_control`` capability and terminal output.
    flow_control: bool = False

    def __post_init__(self) -> None:
        require_identifier(self.session_id, "session id")
        if type(self.request_input) is not bool:
            raise TypeError("request input must be a boolean")
        if type(self.want_terminal_output) is not bool:
            raise TypeError("terminal output preference must be a boolean")
        if type(self.from_sequence) is not int or self.from_sequence < 0:
            raise ValueError("terminal replay sequence must not be negative")
        if type(self.flow_control) is not bool:
            raise TypeError("terminal flow control must be a boolean")
        if self.flow_control and not self.want_terminal_output:
            raise ValueError("terminal flow control needs terminal output")


@dataclass(frozen=True)
class AttachmentInfo:
    id: AttachmentId
    session_id: SessionId
    client_id: ClientId
    input_owner: bool

    def __post_init__(self) -> None:
        require_identifier(self.id, "attachment id")
        require_identifier(self.session_id, "session id")
        require_identifier(self.client_id, "client id")
        if type(self.input_owner) is not bool:
            raise TypeError("attachment input owner must be a boolean")


@dataclass(frozen=True)
class AttachSessionResult:
    session: SessionSummary
    attachment: AttachmentInfo
    available_start: int = 0
    live_sequence: int = 0
    replay_truncated: bool = False
    eof: bool = False

    def __post_init__(self) -> None:
        if type(self.session) is not SessionSummary:
            raise TypeError("attach result session must be SessionSummary")
        if type(self.attachment) is not AttachmentInfo:
            raise TypeError("attach result attachment must be AttachmentInfo")
        if self.attachment.session_id != self.session.id:
            raise ValueError("attachment and session identifiers must match")
        if (
            type(self.available_start) is not int
            or type(self.live_sequence) is not int
            or self.available_start < 0
            or self.live_sequence < self.available_start
        ):
            raise ValueError("attach result contains invalid terminal bounds")
        if type(self.replay_truncated) is not bool or type(self.eof) is not bool:
            raise TypeError("attach terminal state flags must be booleans")


@dataclass(frozen=True)
class DetachSessionRequest:
    session_id: SessionId
    attachment_id: AttachmentId

    def __post_init__(self) -> None:
        require_identifier(self.session_id, "session id")
        require_identifier(self.attachment_id, "attachment id")


@dataclass(frozen=True)
class CloseSessionRequest:
    session_id: SessionId

    def __post_init__(self) -> None:
        require_identifier(self.session_id, "session id")
