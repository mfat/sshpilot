"""Common frontend-neutral protocol value objects."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import NewType, Optional


ConnectionId = NewType("ConnectionId", str)
SessionId = NewType("SessionId", str)
RequestId = NewType("RequestId", str)
InteractionId = NewType("InteractionId", str)
TransferId = NewType("TransferId", str)
SftpServiceId = NewType("SftpServiceId", str)
ForwardId = NewType("ForwardId", str)
ClientId = NewType("ClientId", str)
AttachmentId = NewType("AttachmentId", str)


def utc_now() -> datetime:
    """Return an aware UTC timestamp for protocol records."""

    return datetime.now(timezone.utc)


def require_identifier(value: str, field_name: str) -> str:
    """Validate a public opaque identifier without interpreting its contents."""

    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def has_control_characters(value: str, *, allow_newlines: bool = False) -> bool:
    """True when *value* holds a C0 control character, DEL or a Unicode line
    break (NEL, U+2028, U+2029); tab is allowed.

    A line break in a value that lands on one ssh_config line starts a new
    directive -- ``HostName x\\n  ProxyCommand ...`` runs a local command --
    so single-line fields must never carry one.
    """
    for char in value:
        code = ord(char)
        if char == "\t" or (allow_newlines and char == "\n"):
            continue
        if code < 0x20 or code == 0x7F or code in (0x85, 0x2028, 0x2029):
            return True
    return False


def validate_single_line(value: str, field_name: str) -> str:
    """Reject line breaks and other control characters in a one-line field."""
    if isinstance(value, str) and has_control_characters(value):
        raise ValueError(f"{field_name} must not contain line breaks or control characters")
    return value


def validate_ssh_host_alias(value: str, field_name: str = "connection nickname") -> str:
    """Validate an SSH ``Host`` token at every authoritative boundary."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    normalized = value.strip()
    if normalized.startswith("-"):
        raise ValueError(f"{field_name} must not begin with '-' because OpenSSH may parse it as an option")
    if normalized[0] in "#=":
        # "Host #db" is a comment and "Host =db" names alias "db": the
        # block would never apply to this name.
        raise ValueError(f"{field_name} must not begin with '#' or '='")
    if "\x00" in normalized:
        raise ValueError(f"{field_name} must not contain NUL")
    validate_single_line(normalized, field_name)
    return normalized


def validate_ssh_hostname(value: str, field_name: str = "connection hostname") -> str:
    """Reject shell text in a name OpenSSH substitutes into a shell command.

    For ``ProxyJump`` OpenSSH runs ``ssh [-l user] -W '[%h]:%p' jump`` through
    ``sh -c`` with the resolved ``HostName`` as ``%h``. Its own check for these
    characters covers only the destination argument -- always the Host alias
    here -- so a ``HostName`` or a jump user that comes from a config file (an
    imported or restored one included) is never checked. This is OpenSSH's
    ``valid_hostname()`` rule; it still admits ``%h``-style tokens and IPv6
    zone ids.
    """
    if not isinstance(value, str):
        return value
    if value.startswith("-") or any(
        char in "'`\"$\\;&<>|(){}" or char.isspace() for char in value
    ):
        raise ValueError(
            f"{field_name} {value!r} contains characters a shell would run "
            "as a command; edit the host name or jump host"
        )
    if value[:1] in ("#", "="):
        # Written as "HostName #db" the whole file fails to parse, and
        # "HostName =actual" is read as "actual".
        raise ValueError(f"{field_name} must not begin with '#' or '='")
    return validate_single_line(value, field_name)


@dataclass(frozen=True)
class ClientInfo:
    """Describes the frontend/client implementation."""

    name: str
    version: str
    client_id: Optional[ClientId] = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("client name must not be empty")
        if not self.version.strip():
            raise ValueError("client version must not be empty")


@dataclass(frozen=True)
class CoreInfo:
    """Describes the core implementation reached by a client."""

    name: str
    version: str
    implementation: str

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("core name must not be empty")
        if not self.version.strip():
            raise ValueError("core version must not be empty")
        if not self.implementation.strip():
            raise ValueError("core implementation must not be empty")


@dataclass(frozen=True)
class CompatibilityResult:
    """Compatibility result for one client/core protocol pairing."""

    compatible: bool
    protocol_version: str
    message: str = ""
