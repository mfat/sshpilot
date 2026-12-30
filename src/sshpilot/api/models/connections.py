"""Frontend-neutral connection request and response models."""

import re
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Mapping, Optional, Tuple, Union

from .common import (
    ConnectionId,
    SessionId,
    has_control_characters,
    require_identifier,
    validate_single_line,
    validate_ssh_host_alias,
)
from .connection_store import validate_safe_metadata
from .pre_command import PRE_COMMAND_METADATA_KEYS, PreCommandSettings
from sshpilot.core.forwards.validation import check_forwarding_rule_values

MAX_DISPLAY_NAME_LENGTH = 512


# -- Patch sentinels --------------------------------------------------------

_UNSET_TYPE = type("_UNSET_TYPE", (), {"__repr__": lambda s: "UNSET"})()
UNSET = _UNSET_TYPE


# -- Forwarding rule --------------------------------------------------------

@dataclass(frozen=True)
class ForwardingRule:
    """One port-forwarding rule.

    The field names exactly match the existing dict schema used by
    ``format_ssh_config_entry`` and ``_parse_forwarding_rules_from_config``
    so that round-tripping through the daemon is lossless.
    """

    type: str  # "local" | "remote" | "dynamic"
    listen_port: int
    listen_addr: str = ""
    remote_host: str = ""
    remote_port: int = 0
    local_host: str = ""  # remote forwards only
    local_port: int = 0  # remote forwards only
    enabled: bool = True
    socks: bool = False

    def __post_init__(self) -> None:
        if self.type not in ("local", "remote", "dynamic"):
            raise ValueError(f"forwarding rule type must be local/remote/dynamic, got {self.type!r}")
        if not isinstance(self.listen_port, int) or not 1 <= self.listen_port <= 65535:
            raise ValueError("forwarding rule listen_port must be 1-65535")


def forwarding_rule_to_dict(rule: Union['ForwardingRule', dict]) -> dict:
    """Convert to the dict schema used by the existing formatter/parser.
    Also accepts a dict and returns a validated copy.
    """
    if isinstance(rule, dict):
        d = dict(rule)
        rtype = d.get('type')
        if rtype not in ('local', 'remote', 'dynamic'):
            raise ValueError(f"forwarding rule type must be local/remote/dynamic, got {rtype!r}")
        try:
            d['listen_port'] = int(d.get('listen_port', 0) or 0)
        except (TypeError, ValueError):
            d['listen_port'] = 0
        if rtype == 'local':
            try:
                d['remote_port'] = int(d.get('remote_port', 0) or 0)
            except (TypeError, ValueError):
                d['remote_port'] = 0
        elif rtype == 'remote' and not d.get('socks'):
            try:
                d['local_port'] = int(d.get('local_port', 0) or 0)
            except (TypeError, ValueError):
                d['local_port'] = 0
        return d

    d: dict = {
        "type": rule.type,
        "listen_addr": rule.listen_addr,
        "listen_port": rule.listen_port,
        "enabled": rule.enabled,
    }
    if rule.type == "local":
        d["remote_host"] = rule.remote_host
        d["remote_port"] = rule.remote_port
    elif rule.type == "remote":
        if rule.socks:
            d["socks"] = True
        else:
            d["local_host"] = rule.local_host
            d["local_port"] = rule.local_port
    return d


def forwarding_rule_from_dict(d: dict) -> ForwardingRule:
    """Convert from the dict schema used by the existing formatter/parser."""
    return ForwardingRule(
        type=str(d.get("type", "local")),
        listen_port=int(d.get("listen_port", 0) or 0),
        listen_addr=str(d.get("listen_addr", "") or ""),
        remote_host=str(d.get("remote_host", "") or ""),
        remote_port=int(d.get("remote_port", 0) or 0),
        local_host=str(d.get("local_host", "") or ""),
        local_port=int(d.get("local_port", 0) or 0),
        enabled=bool(d.get("enabled", True)),
        socks=bool(d.get("socks", False)),
    )


# -- Patch validation -------------------------------------------------------

EDITABLE_CONFIG_FIELDS = frozenset({
    "nickname", "hostname", "username", "port", "protocol",
    "aliases",
    "auth_method", "key_select_mode",
    "identity_files", "certificate_files",
    "identity_agent", "add_keys_to_agent",
    "pkcs11_provider", "security_key_provider",
    "pubkey_auth_no",
    "proxy_jump", "proxy_command", "forward_agent",
    "forward_agent_explicit_no", "forward_agent_target",
    "identities_only_explicit_no",
    "forwarding_rules", "x11_forwarding",
    "pre_command", "local_command", "remote_command",
    "extra_ssh_config",
})

FORBIDDEN_IN_PATCH = frozenset({
    "password", "passphrase", "secret", "token",
    "credential", "cookie", "private_key",
    "__split_from_group", "__split_source", "__split_original_nickname",
    "__previous_secret_identity", "__meta", "__save_completion",
    "__secret_storage_done", "__host_tokens",
    "uuid", "id",
})


def validate_config_patch(patch: Mapping[str, Any]) -> None:
    """Reject unknown or forbidden fields in a config patch.

    Raises ``ValueError`` with a descriptive message on failure.
    """
    unknown = set(patch) - EDITABLE_CONFIG_FIELDS
    forbidden = set(patch) & FORBIDDEN_IN_PATCH
    if unknown:
        raise ValueError(f"Unknown config patch fields: {sorted(unknown)}")
    if forbidden:
        raise ValueError(f"Forbidden config patch fields: {sorted(forbidden)}")
    for key, value in patch.items():
        _validate_field_value(key, value)
        _validate_field_lines(key, value)


# Fields whose value is written across several ssh_config lines on purpose.
# Every other patch field lands on one line, where a line break would start a
# directive of the caller's choosing.
_MULTILINE_PATCH_FIELDS = frozenset({"extra_ssh_config", "pre_command"})


def _validate_field_lines(key: str, value: Any) -> None:
    if isinstance(value, str):
        if has_control_characters(
            value, allow_newlines=key in _MULTILINE_PATCH_FIELDS
        ):
            raise ValueError(
                f"{key} must not contain line breaks or control characters"
            )
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_field_lines(key, item)
    elif isinstance(value, Mapping):
        for item in value.values():
            _validate_field_lines(key, item)


def _validate_field_value(key: str, value: Any) -> None:
    """Type-check a single config-patch value."""
    if key in ("nickname", "hostname", "username", "protocol",
               "identity_agent", "add_keys_to_agent", "pkcs11_provider",
               "security_key_provider", "pre_command", "local_command",
               "remote_command", "extra_ssh_config", "proxy_command"):
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
    elif key == "port":
        if not isinstance(value, int) or not 1 <= value <= 65535:
            raise ValueError(f"{key} must be an integer 1-65535")
    elif key in ("auth_method", "key_select_mode"):
        if not isinstance(value, int) or value < 0:
            raise ValueError(f"{key} must be a non-negative integer")
    elif key in (
        "x11_forwarding", "pubkey_auth_no", "forward_agent",
        "forward_agent_explicit_no", "identities_only_explicit_no",
    ):
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean")
    elif key == "forward_agent_target":
        if type(value) is not str:
            raise ValueError("forward_agent_target must be a string")
    elif key in ("identity_files", "certificate_files", "proxy_jump", "aliases"):
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{key} must be a list")
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f"each item in {key} must be a string")
    elif key == "forwarding_rules":
        if not isinstance(value, (list, tuple)):
            raise ValueError("forwarding_rules must be a list")
        for item in value:
            if not isinstance(item, dict):
                raise ValueError("each forwarding rule must be a dict")
            rtype = item.get("type")
            if rtype not in ("local", "remote", "dynamic"):
                raise ValueError(f"forwarding rule type must be local/remote/dynamic, got {rtype!r}")
            check_forwarding_rule_values(item)
    elif key == "extra_ssh_config":
        if not isinstance(value, str):
            raise ValueError("extra_ssh_config must be a string")
        if len(value) > 65536:
            raise ValueError("extra_ssh_config exceeds 64KB limit")


# -- Enums and base types ---------------------------------------------------

class ConnectionHealth(str, Enum):
    """Persistent host availability, distinct from terminal session state."""

    UNKNOWN = "unknown"
    CHECKING = "checking"
    REACHABLE = "reachable"
    UNREACHABLE = "unreachable"


class AuthenticationMethod(str, Enum):
    KEY = "key"
    PASSWORD = "password"


@dataclass(frozen=True)
class GroupReference:
    id: str
    name: str = ""

    def __post_init__(self) -> None:
        require_identifier(self.id, "group id")


# -- Connection models ------------------------------------------------------

@dataclass(frozen=True)
class ConnectionSummary:
    """The deliberate, secret-free connection shape used by list views."""

    id: ConnectionId
    nickname: str
    host: str
    hostname: str
    username: str
    port: int
    protocol: str = "ssh"
    health: ConnectionHealth = ConnectionHealth.UNKNOWN
    groups: Tuple[GroupReference, ...] = ()
    display_name: str = ""
    #: A non-SSH connection's target in one line, from its protocol backend
    #: (``web · podman``, ``/dev/ttyUSB0 @ 115200``); empty for SSH and for
    #: a protocol the daemon cannot describe.
    target_summary: str = ""
    #: An SSH connection whose config file the daemon cannot write (a Home
    #: Manager link into the read-only /nix/store, a read-only mount, plain
    #: permissions). Frontends offer it view-only; non-SSH connections live
    #: in the daemon's own state and are never read-only.
    config_read_only: bool = False

    def __post_init__(self) -> None:
        require_identifier(self.id, "connection id")
        if type(self.config_read_only) is not bool:
            raise TypeError("connection config_read_only must be a boolean")
        if not self.nickname.strip():
            raise ValueError("connection nickname must not be empty")
        if type(self.display_name) is not str:
            raise TypeError("connection display name must be a string")
        display_name = self.display_name.strip() or self.nickname
        if len(display_name) > MAX_DISPLAY_NAME_LENGTH:
            raise ValueError("connection display name is too long")
        object.__setattr__(self, "display_name", display_name)
        if type(self.target_summary) is not str or "\x00" in self.target_summary:
            raise TypeError("connection target summary must be a string without NUL")
        if len(self.target_summary) > MAX_DISPLAY_NAME_LENGTH:
            raise ValueError("connection target summary is too long")
        if not 1 <= self.port <= 65535:
            raise ValueError("connection port must be between 1 and 65535")
        if not self.protocol.strip():
            raise ValueError("connection protocol must not be empty")

    @property
    def display_target(self) -> str:
        host = self.hostname or self.host or self.nickname
        return f"{self.username}@{host}" if self.username else host


# Core identity columns persisted alongside plugin FieldSpec values. Excluded
# from ``plugin_data`` projections so editors don't duplicate them.
CONNECTION_CORE_DATA_FIELDS = frozenset(
    {
        "nickname",
        "hostname",
        "host",
        "username",
        "port",
        "protocol",
        "id",
        "uuid",
        "display_name",
        "generation",
        "order",
        "aliases",
        "source",
        "authored_directives",
    }
)
# Field names that must never carry a secret into ``plugin_data``.  Shared by
# every layer that filters plugin values (the daemon projection, the GTK
# plugin services facade, and the connection-store backup path) so the three
# can never drift apart.
PLUGIN_DATA_SENSITIVE_PARTS = (
    "password",
    "passphrase",
    "secret",
    "token",
    "credential",
    "private_key",
)


def is_sensitive_field_name(key: str) -> bool:
    """Whether a connection ``data`` key looks like it holds a secret."""
    lowered = str(key).lower()
    return any(part in lowered for part in PLUGIN_DATA_SENSITIVE_PARTS)


def extract_plugin_data(
    protocol: str, data: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """Return secret-free protocol FieldSpec values from a connection record.

    This is the single plugin-value filter, applied in *both* directions: what
    the daemon strips when projecting ``ConnectionDetails.plugin_data`` is
    exactly what the client refuses to persist.  A narrower write-side filter
    would let a FieldSpec keyed like a core column (``source``, ``uuid``,
    ``generation``, …) be saved into ``record.data`` — where it collides with
    the record's own bookkeeping — and then be stripped on read, so the field
    reopens blank and is saved back empty.
    """
    if (protocol or "ssh") == "ssh":
        return {}
    result: Dict[str, Any] = {}
    for key, value in dict(data or {}).items():
        if key in CONNECTION_CORE_DATA_FIELDS or key.startswith("__"):
            continue
        # Metadata keys are not FieldSpec values. A connection written by an
        # older build may still carry the pre-connection command in ``data``;
        # surfacing it here would hand the protocol a field it never declared
        # and save it back as one.
        if key in PRE_COMMAND_METADATA_KEYS:
            continue
        if is_sensitive_field_name(key):
            continue
        result[key] = value
    return result


@dataclass(frozen=True)
class ConnectionDetails(ConnectionSummary):
    """Full v1 connection response without secret values or sensitive paths."""

    aliases: Tuple[str, ...] = ()
    authentication_method: AuthenticationMethod = AuthenticationMethod.KEY
    identity_configured: bool = False
    certificate_configured: bool = False
    x11_forwarding: bool = False
    forwarding_rule_count: int = 0
    proxy_jump: Tuple[str, ...] = ()
    # Non-SSH protocol FieldSpec values (device, container, pod, …). Empty for SSH.
    # Free text such as a Docker command or extra FreeRDP arguments: kept out
    # of reprs and redacted in MCP output, like an SSH host's ProxyCommand.
    plugin_data: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.forwarding_rule_count < 0:
            raise ValueError("forwarding rule count must not be negative")
        if type(self.plugin_data) is not dict:
            object.__setattr__(self, "plugin_data", dict(self.plugin_data))


# -- Editor capabilities and details ----------------------------------------

@dataclass(frozen=True)
class ConnectionEditorCapabilities:
    """Which connection-editor features the daemon currently supports.

    Advertised in the handshake response. The frontend enables/disables
    controls based on this.  During incremental rollout ``writable_fields``
    grows as each category lands.
    """

    writable_fields: FrozenSet[str] = field(default_factory=frozenset)
    supports_secrets: bool = False
    supports_metadata: bool = False
    supports_groups: bool = False
    supports_split: bool = False


@dataclass(frozen=True)
class ConnectionMutationResult:
    """The authoritative result of a successful connection save."""

    connection_id: str
    nickname: str
    generation: int
    changed: bool = True
    changed_fields: Tuple[str, ...] = ()
    display_name: str = ""

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        if not self.nickname.strip():
            raise ValueError("connection nickname must not be empty")
        if type(self.display_name) is not str:
            raise TypeError("connection display name must be a string")
        display_name = self.display_name.strip() or self.nickname
        if len(display_name) > MAX_DISPLAY_NAME_LENGTH:
            raise ValueError("connection display name is too long")
        object.__setattr__(self, "display_name", display_name)
        if self.generation < 0:
            raise ValueError("generation must not be negative")
        if type(self.changed) is not bool:
            raise TypeError("changed must be a boolean")
        if type(self.changed_fields) is not tuple:
            raise TypeError("changed fields must be a tuple")
        if any(type(field) is not str or not field.strip() for field in self.changed_fields):
            raise ValueError("changed fields must contain non-empty strings")
        if not self.changed and self.changed_fields:
            raise ValueError("unchanged result must not contain changed fields")


@dataclass(frozen=True)
class EarlierDirective:
    """An option OpenSSH obtains before it reaches a host's own block.

    OpenSSH keeps the first value it obtains, so this line decides the option
    for the host whatever the host's own block says. ``block`` is the header
    of the block that holds the line (``Host *``, ``Match all``), empty for a
    line above every block; ``file`` and ``line`` locate it.
    """

    key: str
    value: str
    block: str
    file: str
    line: int

    def __post_init__(self) -> None:
        for name in ("key", "value", "block", "file"):
            text = getattr(self, name)
            if type(text) is not str or "\x00" in text:
                raise ValueError(f"earlier directive {name} is invalid")
        if not self.key or self.key != self.key.lower():
            raise ValueError("earlier directive key must be a lower-case keyword")
        if type(self.line) is not int or self.line < 1:
            raise ValueError("earlier directive line must be a positive integer")


@dataclass(frozen=True)
class ConfigConflict:
    """A saved host's own value that an earlier block keeps from being used.

    The host's block sets ``key`` to ``own_value``, but ``earlier`` sets it
    first, and OpenSSH keeps the first value it obtains. ``key`` is the
    lower-case keyword, the same as ``earlier.key``.
    """

    connection_id: str
    host: str
    key: str
    own_value: str
    earlier: EarlierDirective

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        for name in ("host", "key", "own_value"):
            text = getattr(self, name)
            if type(text) is not str or not text or "\x00" in text:
                raise ValueError(f"config conflict {name} is invalid")
        if not isinstance(self.earlier, EarlierDirective):
            raise TypeError("config conflict earlier directive is invalid")
        if self.key != self.earlier.key:
            raise ValueError("config conflict key must match its earlier directive")


@dataclass(frozen=True)
class ConfigSyntaxError:
    """A line of the SSH configuration that OpenSSH rejects.

    OpenSSH refuses the whole configuration over one such line, so no SSH
    connection starts until it is corrected. ``file`` and ``line`` locate it;
    ``diagnostic`` is OpenSSH's own text for it, shown as it is and never
    interpreted.
    """

    file: str
    line: int
    diagnostic: str = ""

    def __post_init__(self) -> None:
        for name in ("file", "diagnostic"):
            text = getattr(self, name)
            if type(text) is not str or "\x00" in text:
                raise ValueError(f"config syntax error {name} is invalid")
        if not self.file:
            raise ValueError("config syntax error file must not be empty")
        if type(self.line) is not int or self.line < 1:
            raise ValueError("config syntax error line must be a positive integer")


class SshConfigDraftLineState(str, Enum):
    """What OpenSSH does with one option line of an evaluated draft."""

    #: Its block applies and this line supplies the option's value.
    APPLIED = "applied"
    #: Its block applies, but an earlier line already set the option.
    SHADOWED = "shadowed"
    #: Its block applies; OpenSSH collects every value of this option.
    ACCUMULATED = "accumulated"
    #: Its block does not apply to the target.
    INACTIVE = "inactive"
    #: Its block applies, but Settings force the option on the command line.
    FORCED = "forced"
    #: An ``Include`` line that was read.
    INCLUDE = "include"


def _draft_text(value: Any, name: str, *, empty: bool = True) -> None:
    if type(value) is not str or "\x00" in value or (not empty and not value):
        raise ValueError(f"SSH config draft {name} is invalid")


def _draft_line(value: Any, name: str, *, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError(f"SSH config draft {name} is invalid")


@dataclass(frozen=True)
class DraftTestSettings:
    """What an editor's form says beside the SSH configuration, for a test of
    it (``open_draft_test_connection``)."""

    #: The saved connection the form edits, whatever name the form gives it;
    #: empty for a new one.
    connection_id: str = ""
    #: The step to run before connecting, in place of the saved one.
    pre_connect: PreCommandSettings = field(
        default_factory=PreCommandSettings, repr=False
    )
    #: The login profile whose saved password is used; empty for none.
    login_profile_id: str = ""

    def __post_init__(self) -> None:
        _draft_text(self.connection_id, "connection id")
        _draft_text(self.login_profile_id, "login profile id")
        if type(self.pre_connect) is not PreCommandSettings:
            raise TypeError("draft test pre_connect must be PreCommandSettings")


@dataclass(frozen=True)
class EvaluateSshConfigDraftRequest:
    """Ask what OpenSSH would use for ``host`` if ``text`` were saved.

    ``text`` is the whole root SSH configuration as it would be written.
    ``user`` and ``port`` stand for ``ssh -l``/``-p`` on the command line.
    OpenSSH runs a ``Match exec`` command to evaluate its block, so a draft
    is not evaluated while it holds such a command that the saved
    configuration does not. ``allowed_exec`` lists, word for word, the new
    commands the user agreed to run; any other new command keeps the draft
    pending.
    """

    text: str = field(repr=False)
    host: str
    user: Optional[str] = None
    port: Optional[int] = None
    allowed_exec: Tuple[str, ...] = ()
    #: The file ``text`` is a draft of, as ``SshConfigText.files`` listed it
    #: (empty: the root). The draft of an included file is read where the
    #: root reads the file, after everything the root reads before it.
    file: str = ""
    #: Read by ``open_draft_test_connection`` only. ``None``: a saved host's
    #: own settings are used.
    test_settings: Optional[DraftTestSettings] = None

    def __post_init__(self) -> None:
        if self.test_settings is not None and (
            type(self.test_settings) is not DraftTestSettings
        ):
            raise TypeError("SSH config draft test_settings is invalid")
        _draft_text(self.text, "text")
        _draft_text(self.file, "file")
        _draft_text(self.host, "host", empty=False)
        if self.user is not None:
            _draft_text(self.user, "user", empty=False)
        if self.port is not None and (
            type(self.port) is not int or not 1 <= self.port <= 65535
        ):
            raise ValueError("SSH config draft port is invalid")
        if type(self.allowed_exec) is not tuple:
            raise TypeError("SSH config draft allowed_exec must be a tuple")
        for command in self.allowed_exec:
            _draft_text(command, "allowed exec command", empty=False)


@dataclass(frozen=True)
class SshConfigDraftValue:
    """One ``keyword value`` pair: a line of ``ssh -G`` or a forced option."""

    key: str
    value: str

    def __post_init__(self) -> None:
        _draft_text(self.key, "key", empty=False)
        _draft_text(self.value, "value")


@dataclass(frozen=True)
class SshConfigDraftSource:
    """The line that supplies an option's value.

    ``file`` is empty for a line of the draft itself, else the file OpenSSH
    read it from (an included file or the system-wide configuration).
    ``block`` is the header of the block holding the line, empty above every
    block.
    """

    key: str
    file: str
    line: int
    block: str

    def __post_init__(self) -> None:
        _draft_text(self.key, "source key", empty=False)
        _draft_text(self.file, "source file")
        _draft_text(self.block, "source block")
        _draft_line(self.line, "source line", minimum=1)


@dataclass(frozen=True)
class SshConfigDraftLine:
    """The state of one option line of the draft.

    For ``SHADOWED``, ``decided_file``/``decided_line``/``decided_block``
    name the earlier line that set the option (as in
    :class:`SshConfigDraftSource`); otherwise they are empty and 0.
    """

    line: int
    state: SshConfigDraftLineState
    decided_file: str = ""
    decided_line: int = 0
    decided_block: str = ""

    def __post_init__(self) -> None:
        _draft_line(self.line, "line", minimum=1)
        if not isinstance(self.state, SshConfigDraftLineState):
            raise TypeError("SSH config draft line state is invalid")
        _draft_text(self.decided_file, "decided file")
        _draft_text(self.decided_block, "decided block")
        _draft_line(self.decided_line, "decided line")


@dataclass(frozen=True)
class SshConfigDraftInclude:
    """The files one ``Include`` line of the draft reads, in order."""

    line: int
    files: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _draft_line(self.line, "include line", minimum=1)
        if type(self.files) is not tuple:
            raise TypeError("SSH config draft include files must be a tuple")
        for path in self.files:
            _draft_text(path, "include file", empty=False)


@dataclass(frozen=True)
class SshConfigDraftError:
    """A line OpenSSH rejects. ``file`` is empty for the draft itself;
    ``line`` is 0 when OpenSSH names none. ``diagnostic`` is OpenSSH's own
    text, shown as it is and never interpreted."""

    file: str
    line: int
    diagnostic: str

    def __post_init__(self) -> None:
        _draft_text(self.file, "error file")
        _draft_text(self.diagnostic, "error diagnostic")
        _draft_line(self.line, "error line")


@dataclass(frozen=True)
class SshConfigDraftEvaluation:
    """What OpenSSH resolves for a host from a draft root configuration.

    The draft is evaluated the way a launch reads the saved file: with the
    system-wide configuration when the root is the user's own
    ``~/.ssh/config`` (``system_config`` names it, empty when it is not
    read), with ``Include`` lines read where OpenSSH reads them, and with
    the options Settings force on the command line (``forced``).

    ``pending_exec`` is not empty when the draft adds ``Match exec``
    commands the request did not allow, each listed word for word: nothing
    was evaluated. ``errors`` is not empty when OpenSSH rejects the draft.
    Otherwise ``values`` is ``ssh -G`` for the host, ``defaults`` the
    keywords whose value is OpenSSH's built-in one, ``matched_blocks`` the
    header lines of the ``Host``/``Match`` blocks of the draft that apply,
    ``lines`` the state of each option line, ``sources`` the line supplying
    each option, and ``includes`` what each ``Include`` line read.
    """

    values: Tuple[SshConfigDraftValue, ...] = ()
    defaults: Tuple[str, ...] = ()
    matched_blocks: Tuple[int, ...] = ()
    lines: Tuple[SshConfigDraftLine, ...] = ()
    sources: Tuple[SshConfigDraftSource, ...] = ()
    includes: Tuple[SshConfigDraftInclude, ...] = ()
    forced: Tuple[SshConfigDraftValue, ...] = ()
    errors: Tuple[SshConfigDraftError, ...] = ()
    pending_exec: Tuple[str, ...] = ()
    system_config: str = ""
    isolated: bool = False
    #: Keywords the command line sets (``user`` for a "user@host" checked,
    #: ``port``): no line is their source, and a ``SHADOWED`` line with
    #: ``decided_line`` 0 lost to the command line.
    command_line: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name, kind in (
            ("values", SshConfigDraftValue),
            ("lines", SshConfigDraftLine),
            ("sources", SshConfigDraftSource),
            ("includes", SshConfigDraftInclude),
            ("forced", SshConfigDraftValue),
            ("errors", SshConfigDraftError),
        ):
            items = getattr(self, name)
            if type(items) is not tuple or any(type(item) is not kind for item in items):
                raise TypeError(f"SSH config draft {name} is invalid")
        for name in ("defaults", "pending_exec", "command_line"):
            items = getattr(self, name)
            if type(items) is not tuple:
                raise TypeError(f"SSH config draft {name} must be a tuple")
            for item in items:
                _draft_text(item, name, empty=False)
        if type(self.matched_blocks) is not tuple:
            raise TypeError("SSH config draft matched_blocks must be a tuple")
        for line in self.matched_blocks:
            _draft_line(line, "matched block", minimum=1)
        _draft_text(self.system_config, "system config")
        if type(self.isolated) is not bool:
            raise TypeError("SSH config draft isolated must be a boolean")

    @property
    def evaluated(self) -> bool:
        """OpenSSH accepted the draft and resolved the host."""
        return not self.errors and not self.pending_exec


@dataclass(frozen=True)
class EffectiveConfigComparison:
    """Daemon-owned authored-vs-effective OpenSSH comparison."""

    connection_id: str
    host: str
    available: bool
    has_diff: bool = False
    changes: Tuple[Dict[str, Any], ...] = ()
    own: Tuple[str, ...] = ()
    full: Tuple[str, ...] = ()
    generation: int = 0
    #: Options a block before the host's own block already decides, one entry
    #: per keyword. A value the host's block gives for one of them is not
    #: used. Accumulating options (IdentityFile, the forwards, ...) never
    #: appear: OpenSSH collects those from every block.
    earlier: Tuple[EarlierDirective, ...] = ()

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        if type(self.earlier) is not tuple or any(
            not isinstance(item, EarlierDirective) for item in self.earlier
        ):
            raise TypeError("effective config earlier directives are invalid")
        if type(self.host) is not str or "\x00" in self.host:
            raise ValueError("effective config host is invalid")
        if type(self.available) is not bool or type(self.has_diff) is not bool:
            raise TypeError("effective config flags must be booleans")
        if type(self.changes) is not tuple:
            raise TypeError("effective config changes must be a tuple")
        if type(self.own) is not tuple or type(self.full) is not tuple:
            raise TypeError("effective config lines must be tuples")
        if any(type(line) is not str or "\x00" in line for line in (*self.own, *self.full)):
            raise ValueError("effective config lines are invalid")
        if self.generation < 0:
            raise ValueError("effective config generation must not be negative")


@dataclass(frozen=True)
class UnsavedHostCheckRequest:
    """Semantic destination facts for daemon-owned save-prompt detection."""

    hostname: str
    username: str = ""
    connection_id: Optional[str] = None
    # ``None`` preserves the distinction between an omitted CLI option and an
    # explicit ``-p 22``.  The daemon must not turn an omitted port into an
    # OpenSSH override before resolving Host/Include/Match rules.
    port: Optional[int] = None
    protocol: str = "ssh"
    proxy_jump: Tuple[str, ...] = ()
    # A protocol without a host (serial, containers, pods) names its target
    # in its own fields: ``(("device", "/dev/ttyUSB0"),)``. The frontend,
    # which knows the protocol's fields, supplies them; the daemon compares
    # them with saved connections of the same protocol instead of the host.
    target: Tuple[Tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if type(self.hostname) is not str or not self.hostname.strip() or "\x00" in self.hostname:
            raise ValueError("hostname must be non-empty")
        if type(self.username) is not str or "\x00" in self.username:
            raise ValueError("username is invalid")
        if self.port is not None and (type(self.port) is not int or not 1 <= self.port <= 65535):
            raise ValueError("port must be between 1 and 65535")
        if type(self.protocol) is not str or not self.protocol.strip():
            raise ValueError("protocol must not be empty")
        if type(self.proxy_jump) is not tuple:
            raise TypeError("proxy_jump must be a tuple")
        if any(type(item) is not str or not item.strip() or "\x00" in item for item in self.proxy_jump):
            raise ValueError("proxy_jump contains an invalid destination")
        if type(self.target) is not tuple:
            raise TypeError("target must be a tuple")
        for item in self.target:
            if (
                type(item) is not tuple
                or len(item) != 2
                or any(type(part) is not str or "\x00" in part for part in item)
                or not item[0].strip()
            ):
                raise ValueError("target must hold (field, value) text pairs")
        if self.connection_id is not None:
            require_identifier(self.connection_id, "connection id")


@dataclass(frozen=True)
class UnsavedHostCheckResult:
    """Authoritative result for whether a destination is already saved."""

    saved: bool
    hostname: str
    username: str
    generation: int

    def __post_init__(self) -> None:
        if type(self.saved) is not bool:
            raise TypeError("saved must be a boolean")
        if type(self.hostname) is not str or type(self.username) is not str:
            raise TypeError("destination identity must be text")
        if self.generation < 0:
            raise ValueError("generation must not be negative")


@dataclass(frozen=True)
class ConnectionEditorDetails(ConnectionDetails):
    """Full editor state for local authenticated clients.

    Contains filesystem paths and complete configuration.  Not safe for
    untrusted consumers.  Gated behind ``CONNECTIONS_CONFIG_READ``.
    """

    # Authentication
    key_select_mode: int = 0
    identity_files: Tuple[str, ...] = ()
    certificate_files: Tuple[str, ...] = ()
    identity_agent: str = ""
    add_keys_to_agent: str = ""
    pkcs11_provider: str = ""
    security_key_provider: str = ""
    pubkey_auth_no: bool = False
    # Routing
    forward_agent: bool = False
    forward_agent_explicit_no: bool = False
    forward_agent_target: str = ""  # socket path / $ENV; empty when yes/no
    proxy_command: str = ""  # Routing-tab row; OpenSSH applies the first of ProxyJump/ProxyCommand in the file
    # Forwarding
    forwarding_rules: Tuple[ForwardingRule, ...] = ()
    # Commands
    pre_command: str = ""
    local_command: str = ""
    remote_command: str = ""
    request_tty: str = ""  # preserved, no widget
    # Advanced
    extra_ssh_config: str = ""
    identity_file_none: bool = False  # IdentityFile none suppression
    x11_forwarding_explicit_no: bool = False
    identities_only_explicit_no: bool = False
    preferred_authentications: str = ""  # preserved for round-trip
    # Context
    source: str = ""  # config file owning this block
    generation: int = 0  # revision counter for stale detection
    # Lowercased directives this Host block authored. Everything else the
    # editor shows is inherited — OpenSSH resolves it from a global block or
    # its own defaults — so the editor must not present those values as if the
    # user had set them. Empty means "no evidence" (a record that did not come
    # from a parsed Host block), never "authored nothing".
    authored_directives: Tuple[str, ...] = ()
    # The other tokens on the SSH ``Host`` line that declares this
    # connection: more names, patterns, negations. Not empty means the block
    # is not this host's alone: an update reaches every host the line
    # matches and must say so (``UpdateConnectionRequest.shared_block``), or
    # the connection is given a block of its own (``connections.split``).
    shared_host_tokens: Tuple[str, ...] = ()


# -- Secret request / response models --------------------------------------

def _require_previous_port(value: Any) -> None:
    if type(value) is not int or not 0 <= value <= 65535:
        raise ValueError("previous port must be between 0 and 65535")


@dataclass(frozen=True)
class StoreConnectionPasswordRequest:
    """Store or update a login password for a connection."""

    connection_id: ConnectionId
    password: str = field(repr=False)
    previous_hostname: str = ""
    previous_host: str = ""
    previous_username: str = ""
    #: Port the password was saved for; 0 reads as 22.
    previous_port: int = 0

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        _require_previous_port(self.previous_port)


@dataclass(frozen=True)
class SetSessionConnectionPasswordRequest:
    """Identify a daemon-memory-only password supplied in a protected frame."""

    connection_id: ConnectionId

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")


@dataclass(frozen=True)
class DeleteConnectionPasswordRequest:
    """Delete all stored login passwords for a connection."""

    connection_id: ConnectionId
    previous_hostname: str = ""
    previous_host: str = ""
    previous_username: str = ""
    #: Port the password was saved for; 0 reads as 22.
    previous_port: int = 0

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        _require_previous_port(self.previous_port)


@dataclass(frozen=True)
class StoreKeyPassphraseRequest:
    """Store a key passphrase supplied through a protected interaction."""

    key_path: str
    interaction_scope_id: SessionId

    def __post_init__(self) -> None:
        if not self.key_path.strip():
            raise ValueError("key_path must not be empty")
        require_identifier(
            self.interaction_scope_id,
            "key interaction scope id",
        )
        if not str(self.interaction_scope_id).startswith("key-operation-"):
            raise ValueError(
                "key interaction scope id must start with 'key-operation-'"
            )


@dataclass(frozen=True)
class LookupKeyPassphraseRequest:
    """Look up a stored key passphrase."""

    key_path: str

    def __post_init__(self) -> None:
        require_identifier(self.key_path, "key path")


@dataclass(frozen=True)
class DeleteKeyPassphraseRequest:
    """Request to delete an SSH key passphrase."""

    key_path: str

    def __post_init__(self) -> None:
        require_identifier(self.key_path, "key path")


# -- Group request / response models ---------------------------------------

@dataclass(frozen=True)
class AssignConnectionToGroupRequest:
    """Move a connection to a group (or root if group_id is empty)."""

    connection_id: ConnectionId
    group_id: str = ""

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")


@dataclass(frozen=True)
class CreateGroupRequest:
    """Create a new group."""

    name: str
    parent_id: str = ""
    color: str = ""

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("group name must not be empty")


@dataclass(frozen=True)
class DeleteGroupRequest:
    """Delete a group."""

    group_id: str

    def __post_init__(self) -> None:
        if not self.group_id.strip():
            raise ValueError("group_id must not be empty")


@dataclass(frozen=True)
class RenameGroupRequest:
    """Rename a group."""

    group_id: str
    new_name: str

    def __post_init__(self) -> None:
        if not self.group_id.strip():
            raise ValueError("group_id must not be empty")
        if not self.new_name.strip():
            raise ValueError("new_name must not be empty")


# -- Request / Response models ----------------------------------------------

@dataclass(frozen=True)
class CreateConnectionRequest:
    nickname: str
    hostname: str
    username: str = ""
    port: int = 22
    protocol: str = "ssh"
    display_name: str = ""
    config_patch: Mapping[str, Any] = field(default_factory=dict)
    plugin_data: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_ssh_host_alias(self.nickname)
        if type(self.hostname) is not str:
            raise TypeError("connection hostname must be a string")
        if type(self.username) is not str:
            raise TypeError("connection username must be a string")
        validate_single_line(self.hostname, "connection hostname")
        validate_single_line(self.username, "connection username")
        validate_single_line(self.display_name, "connection display name")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("connection port must be between 1 and 65535")
        if type(self.protocol) is not str or not self.protocol.strip():
            raise ValueError("connection protocol must not be empty")
        if type(self.display_name) is not str:
            raise TypeError("connection display name must be a string")
        if self.display_name and (
            not self.display_name.strip()
            or len(self.display_name) > MAX_DISPLAY_NAME_LENGTH
        ):
            raise ValueError("connection display name is invalid")
        if self.config_patch:
            normalized_patch = dict(self.config_patch)
            object.__setattr__(self, "config_patch", normalized_patch)
            validate_config_patch(self.config_patch)
        if type(self.plugin_data) is not dict:
            object.__setattr__(self, "plugin_data", dict(self.plugin_data))



@dataclass(frozen=True)
class UpdateConnectionRequest:
    """Patch a connection's configuration.

    Core identity fields use ``None`` = preserve (backward-compatible).
    Newer fields use ``UNSET`` = preserve, ``""`` = clear, value = apply.

    ``config_patch`` is a presence-aware dict: keys present in the dict
    are applied; absent keys are preserved.  The codec builds this from
    explicitly present keys in the incoming JSON — omission means preserve.

    ``expected_generation`` guards stale editors: ``None`` means no
    generation supplied (the check is skipped); zero is a legitimate
    first-generation value and is enforced like any other.

    ``shared_block`` is the caller's word that it means every host of the
    connection's ``Host`` line (``ConnectionEditorDetails.shared_host_tokens``
    not empty). Without it such a block is not edited: the update fails with
    ``MUTATION_AMBIGUOUS``. With it the line is kept as written, so the
    nickname cannot change. It means nothing for a block of one host.
    """

    nickname: Union[str, None, _UNSET_TYPE] = UNSET
    hostname: Union[str, None, _UNSET_TYPE] = UNSET
    username: Union[str, None, _UNSET_TYPE] = UNSET
    port: Union[int, str, None, _UNSET_TYPE] = UNSET  # "" clears (inherit)
    display_name: Union[str, None, _UNSET_TYPE] = UNSET
    config_patch: Mapping[str, Any] = field(default_factory=dict)
    plugin_data: Mapping[str, Any] = field(default_factory=dict)
    expected_generation: Optional[int] = None  # stale-editor detection
    shared_block: bool = False  # edit a Host block other hosts share

    def __post_init__(self) -> None:
        if type(self.shared_block) is not bool:
            raise TypeError("shared_block must be a boolean")
        has_core = any(
            v is not None and v is not UNSET
            for v in (self.nickname, self.hostname, self.username, self.port, self.display_name)
        )
        has_patch = bool(self.config_patch) or bool(self.plugin_data)
        if not has_core and not has_patch:
            raise ValueError("connection update must contain at least one field")
        if self.nickname is not None and self.nickname is not UNSET and (
            type(self.nickname) is not str or not self.nickname.strip()
        ):
            raise ValueError("connection nickname must not be empty")
        if self.nickname is not None and self.nickname is not UNSET:
            validate_ssh_host_alias(self.nickname)
        if self.hostname is not None and self.hostname is not UNSET and type(self.hostname) is not str:
            raise TypeError("connection hostname must be a string")
        if self.username is not None and self.username is not UNSET and type(self.username) is not str:
            raise TypeError("connection username must be a string")
        for name, value in (
            ("connection hostname", self.hostname),
            ("connection username", self.username),
            ("connection display name", self.display_name),
        ):
            if isinstance(value, str):
                validate_single_line(value, name)
        # ``""`` clears an authored Port so the host inherits again, matching
        # how an emptied username clears ``User``. Any other string is invalid.
        if self.port is not None and self.port is not UNSET:
            if type(self.port) is str:
                if self.port.strip():
                    raise ValueError("connection port must be an integer or empty")
            elif type(self.port) is not int or not 1 <= self.port <= 65535:
                raise ValueError("connection port must be between 1 and 65535")
        if self.display_name is not None and self.display_name is not UNSET:
            if type(self.display_name) is not str or not self.display_name.strip():
                raise ValueError("connection display name must not be empty")
            if len(self.display_name) > MAX_DISPLAY_NAME_LENGTH:
                raise ValueError("connection display name is too long")
        if has_patch:
            normalized_patch = dict(self.config_patch)
            for k, v in list(normalized_patch.items()):
                if k in ("proxy_jump", "aliases") and isinstance(v, str):
                    normalized_patch[k] = [h.strip() for h in re.split(r'[\s,]+', v) if h.strip()]
                elif k in ("identity_files", "certificate_files") and isinstance(v, str):
                    normalized_patch[k] = [f.strip() for f in re.split(r'[\r\n,]+', v) if f.strip()]
            object.__setattr__(self, "config_patch", normalized_patch)
            validate_config_patch(self.config_patch)
        if type(self.plugin_data) is not dict:
            object.__setattr__(self, "plugin_data", dict(self.plugin_data))



@dataclass(frozen=True)
class EvaluateConnectionEditRequest:
    """Ask what OpenSSH would use for a connection once an edit is saved.

    The daemon renders the file exactly as saving the edit would write it
    (the same merge of the edit into the Host block), writes nothing, and
    evaluates that text as :class:`EvaluateSshConfigDraftRequest` does.

    ``connection_id`` with no ``update``: the connection as saved.
    ``connection_id`` with ``update``: the edit of a saved connection.
    ``create`` (no ``connection_id``): a connection not saved yet, whose
    block is appended where a create appends it.

    ``without_own`` names keywords (lower case) to answer a second
    question for: the same text with the host's own lines for those
    keywords left out, and without the options Settings ▸ SSH Options
    force, which is what the host inherits for them from the
    configuration.
    """

    connection_id: Optional[str] = None
    update: Optional["UpdateConnectionRequest"] = None
    create: Optional["CreateConnectionRequest"] = None
    without_own: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.connection_id is not None and (
            type(self.connection_id) is not str or not self.connection_id.strip()
        ):
            raise ValueError("connection edit connection_id is invalid")
        if self.update is not None and type(self.update) is not UpdateConnectionRequest:
            raise TypeError("connection edit update must be an update request")
        if self.create is not None and type(self.create) is not CreateConnectionRequest:
            raise TypeError("connection edit create must be a create request")
        if self.create is not None:
            if self.connection_id is not None or self.update is not None:
                raise ValueError("a connection edit is either a create or an update")
            if self.create.protocol != "ssh":
                raise ValueError("only SSH connections have an SSH configuration")
        elif self.connection_id is None:
            raise ValueError("a connection edit needs connection_id or create")
        if type(self.without_own) is not tuple:
            raise TypeError("connection edit without_own must be a tuple")
        for keyword in self.without_own:
            if type(keyword) is not str or not keyword or not keyword.isalnum():
                raise ValueError("connection edit without_own keyword is invalid")


class ConnectionEditRefusal(str, Enum):
    """Why an edit could not be rendered; saving it would fail the same way."""

    #: A field the edit sets is not valid (a host name pattern, ...).
    INVALID = "invalid"
    #: Another connection already has the name the edit gives this one.
    NAME_TAKEN = "name_taken"
    #: The connection is not in the configuration (any more).
    NOT_FOUND = "not_found"
    #: The Host line is shared or changed, and the edit cannot say how to
    #: change it.
    DECLARATION = "declaration"
    #: The configuration could not be read.
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class SshConfigOwnLine:
    """One option line of the host's own ``Host`` block in the rendered
    text: its line number, its keyword (lower case) and its value."""

    line: int
    key: str
    value: str

    def __post_init__(self) -> None:
        _draft_line(self.line, "own line", minimum=1)
        _draft_text(self.key, "own line key", empty=False)
        _draft_text(self.value, "own line value")


@dataclass(frozen=True)
class ConnectionEditEvaluation:
    """What OpenSSH would use for the edited connection.

    ``host`` is the name the host has after the edit and ``file`` the file
    its block is written to (empty: the root; else as
    ``SshConfigText.files`` lists it), and ``text`` that file as the save
    would write it. ``own_lines`` are the option lines of the host's own
    blocks in it; the line numbers of ``evaluation.lines`` and
    ``evaluation.errors`` (with an empty file) refer to the same text. ``without_own`` is the second answer the
    request asked for (``None`` when it asked none).

    ``refusal`` is set, and both answers are ``None``, when the edit cannot
    be rendered: saving it would be refused for the same reason.
    """

    host: str = ""
    file: str = ""
    text: str = field(default="", repr=False)
    own_lines: Tuple[SshConfigOwnLine, ...] = ()
    evaluation: Optional[SshConfigDraftEvaluation] = None
    without_own: Optional[SshConfigDraftEvaluation] = None
    refusal: Optional[ConnectionEditRefusal] = None

    def __post_init__(self) -> None:
        _draft_text(self.host, "host")
        _draft_text(self.file, "file")
        _draft_text(self.text, "text")
        if type(self.own_lines) is not tuple or any(
            type(item) is not SshConfigOwnLine for item in self.own_lines
        ):
            raise TypeError("connection edit own lines are invalid")
        for name in ("evaluation", "without_own"):
            value = getattr(self, name)
            if value is not None and type(value) is not SshConfigDraftEvaluation:
                raise TypeError(f"connection edit {name} is invalid")
        if self.refusal is not None:
            if not isinstance(self.refusal, ConnectionEditRefusal):
                raise TypeError("connection edit refusal is invalid")
            if self.evaluation is not None or self.without_own is not None:
                raise ValueError("a refused connection edit has no evaluation")


@dataclass(frozen=True)
class DeleteConnectionRequest:
    connection_id: ConnectionId

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")


@dataclass(frozen=True)
class DeleteConnectionResult:
    connection_id: ConnectionId
    deleted: bool

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        if type(self.deleted) is not bool:
            raise TypeError("connection deleted result must be a boolean")


@dataclass(frozen=True)
class DeleteConnectionsRequest:
    """Delete several connections in one commit; all of them or none."""

    connection_ids: Tuple[ConnectionId, ...]

    def __post_init__(self) -> None:
        if type(self.connection_ids) is not tuple or not self.connection_ids:
            raise ValueError("connection ids must be a non-empty tuple")
        for connection_id in self.connection_ids:
            require_identifier(connection_id, "connection id")
        if len(set(self.connection_ids)) != len(self.connection_ids):
            raise ValueError("connection ids must be unique")


@dataclass(frozen=True)
class DeleteConnectionsResult:
    connection_ids: Tuple[ConnectionId, ...]

    def __post_init__(self) -> None:
        if type(self.connection_ids) is not tuple:
            raise TypeError("deleted connection ids must be a tuple")
        for connection_id in self.connection_ids:
            require_identifier(connection_id, "connection id")


@dataclass(frozen=True)
class SplitConnectionRequest:
    """Split a connection out of a multi-host SSH config block.

    Removes ``original_host_token`` from the block identified by
    ``source_config_path`` and appends a new standalone ``Host`` block
    built from ``config_patch``.  ``expected_generation`` is reserved
    for stale-editor detection: ``None`` means no generation supplied
    (the check is skipped); zero is a legitimate generation and is
    enforced like any other value.
    """

    connection_id: ConnectionId
    original_host_token: str
    source_config_path: str
    nickname: str
    hostname: Optional[str] = None
    username: Optional[str] = None
    port: Optional[int] = None
    config_patch: Mapping[str, Any] = field(default_factory=dict)
    expected_generation: Optional[int] = None

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        if not self.original_host_token or not self.original_host_token.strip():
            raise ValueError("original_host_token must be a non-empty string")
        if not self.source_config_path or not self.source_config_path.strip():
            raise ValueError("source_config_path must be a non-empty string")
        if not isinstance(self.config_patch, Mapping):
            raise TypeError("config_patch must be a mapping")


@dataclass(frozen=True)
class ConnectionValidationError:
    field: str
    code: str
    message: str


@dataclass(frozen=True)
class ConnectionValidationResult:
    valid: bool
    errors: Tuple[ConnectionValidationError, ...] = ()

    def __post_init__(self) -> None:
        if self.valid and self.errors:
            raise ValueError("a valid result cannot contain validation errors")

@dataclass(frozen=True)
class StorePluginSecretRequest:
    plugin_id: str
    key: str
    value: str = field(repr=False)

@dataclass(frozen=True)
class GetPluginSecretRequest:
    plugin_id: str
    key: str

@dataclass(frozen=True)
class DeletePluginSecretRequest:
    plugin_id: str
    key: str

def store_plugin_secret_request_to_wire(request: StorePluginSecretRequest) -> dict:
    return {"plugin_id": request.plugin_id, "key": request.key, "value": request.value}

def store_plugin_secret_request_from_wire(payload: dict) -> StorePluginSecretRequest:
    return StorePluginSecretRequest(
        plugin_id=payload["plugin_id"],
        key=payload["key"],
        value=payload["value"],
    )

def get_plugin_secret_request_to_wire(request: GetPluginSecretRequest) -> dict:
    return {"plugin_id": request.plugin_id, "key": request.key}

def get_plugin_secret_request_from_wire(payload: dict) -> GetPluginSecretRequest:
    return GetPluginSecretRequest(
        plugin_id=payload["plugin_id"],
        key=payload["key"],
    )

def delete_plugin_secret_request_to_wire(request: DeletePluginSecretRequest) -> dict:
    return {"plugin_id": request.plugin_id, "key": request.key}

def delete_plugin_secret_request_from_wire(payload: dict) -> DeletePluginSecretRequest:
    return DeletePluginSecretRequest(
        plugin_id=payload["plugin_id"],
        key=payload["key"],
    )


# -- Raw SSH config text (daemon-resolved editor document) -------------------

@dataclass(frozen=True)
class SshConfigFileRef:
    """One file of the SSH configuration: the root, or a file it reads
    through ``Include``.

    ``file`` is how the file is asked for (``get_ssh_config_text``,
    ``SaveSshConfigTextRequest``, ``EvaluateSshConfigDraftRequest``): empty
    for the root, otherwise a name the daemon gave out. It is never a path
    of the client's choosing: the daemon answers only for the names it
    listed, the files its own reading of the configuration reached.
    """

    file: str
    display_name: str
    writable: bool

    def __post_init__(self) -> None:
        if type(self.file) is not str or "\x00" in self.file:
            raise ValueError("SSH config file name must be safe text")
        if type(self.display_name) is not str or not self.display_name.strip():
            raise ValueError("SSH config display name must be a non-empty string")
        if type(self.writable) is not bool:
            raise TypeError("SSH config writable must be a boolean")


@dataclass(frozen=True)
class SshConfigText:
    """The text of one SSH config file plus editor metadata.

    The daemon resolves which root is active (normal or isolated mode) and
    never accepts a filesystem path from the client. ``display_name`` is the
    daemon-computed display label (home-collapsed); ``writable`` reflects
    whether the daemon's hardened atomic write path can replace the file.

    ``file`` names the file the text is of (empty: the root) and ``files``
    lists every file of the configuration, the root first: see
    :class:`SshConfigFileRef`. ``revision`` is of the whole configuration,
    whichever file was asked for.
    """

    text: str = field(repr=False)
    revision: str
    display_name: str
    writable: bool
    file: str = ""
    files: Tuple[SshConfigFileRef, ...] = ()

    def __post_init__(self) -> None:
        if type(self.text) is not str or "\x00" in self.text:
            raise ValueError("SSH config text must be safe text")
        require_identifier(self.revision, "SSH config revision")
        if type(self.display_name) is not str or not self.display_name.strip():
            raise ValueError("SSH config display name must be a non-empty string")
        if type(self.writable) is not bool:
            raise TypeError("SSH config writable must be a boolean")
        if type(self.file) is not str or "\x00" in self.file:
            raise ValueError("SSH config file name must be safe text")
        if type(self.files) is not tuple or any(
            type(item) is not SshConfigFileRef for item in self.files
        ):
            raise TypeError("SSH config files must be a tuple of SshConfigFileRef")


@dataclass(frozen=True)
class SaveSshConfigTextRequest:
    """Optimistic raw-text replacement of one SSH config file.

    ``expected_revision`` is the revision returned by the preceding load;
    the daemon rejects the save when any participating config file changed
    since the editor loaded it. ``file`` names the file to replace as
    ``SshConfigText.files`` listed it (empty: the root); a name the
    configuration no longer reads is refused.
    """

    text: str = field(repr=False)
    expected_revision: str
    file: str = ""

    def __post_init__(self) -> None:
        if type(self.text) is not str or "\x00" in self.text:
            raise ValueError("SSH config text must be safe text")
        require_identifier(self.expected_revision, "expected SSH config revision")
        if type(self.file) is not str or "\x00" in self.file:
            raise ValueError("SSH config file name must be safe text")


# -- Ásbrú import -----------------------------------------------------------

class AsbruImportMessageCode(str, Enum):
    """Stable presentation reasons limited to the Ásbrú import path."""

    EXPORT_NOT_FOUND = "export_not_found"
    EXPORT_UNREADABLE = "export_unreadable"
    PYYAML_MISSING = "pyyaml_missing"
    YAML_INVALID = "yaml_invalid"
    EXPORT_EMPTY = "export_empty"
    EXPORT_NOT_MAPPING = "export_not_mapping"
    NO_ENTRIES = "no_entries"
    LIVE_CONFIG = "live_config"
    FULL_CONFIG_SECTION = "full_config_section"
    SKIPPED_NON_SSH = "skipped_non_ssh"
    SKIPPED_MISSING_NAME = "skipped_missing_name"
    SKIPPED_MISSING_HOST = "skipped_missing_host"
    EXPECT_NOT_IMPORTED = "expect_not_imported"
    RENAMED_ALIAS = "renamed_alias"
    SKIPPED_EMPTY_GROUP = "skipped_empty_group"
    GROUPS_ONLY = "groups_only"
    LOAD_FAILED = "load_failed"
    GROUP_CREATE_FAILED = "group_create_failed"
    GROUP_NO_ID = "group_no_id"
    CONNECTION_CREATE_FAILED = "connection_create_failed"
    ASSIGN_FAILED = "assign_failed"
    PARSE_FAILED = "parse_failed"
    ALL_EXIST = "all_exist"
    PARTIAL_FAILURES = "partial_failures"
    IMPORTED = "imported"
    NO_CHANGES = "no_changes"


_ASBRU_MESSAGE_PARAMETER_KEYS = {
    code: frozenset() for code in AsbruImportMessageCode
}
_ASBRU_MESSAGE_PARAMETER_KEYS.update({
    AsbruImportMessageCode.EXPORT_NOT_FOUND: frozenset({"path"}),
    AsbruImportMessageCode.EXPORT_UNREADABLE: frozenset({"path"}),
    AsbruImportMessageCode.SKIPPED_NON_SSH: frozenset({"name", "method"}),
    AsbruImportMessageCode.SKIPPED_MISSING_NAME: frozenset({"source_id"}),
    AsbruImportMessageCode.SKIPPED_MISSING_HOST: frozenset({"name"}),
    AsbruImportMessageCode.EXPECT_NOT_IMPORTED: frozenset({"name"}),
    AsbruImportMessageCode.RENAMED_ALIAS: frozenset({"name", "nickname"}),
    AsbruImportMessageCode.SKIPPED_EMPTY_GROUP: frozenset({"name"}),
    AsbruImportMessageCode.GROUP_CREATE_FAILED: frozenset({"name"}),
    AsbruImportMessageCode.GROUP_NO_ID: frozenset({"name"}),
    AsbruImportMessageCode.CONNECTION_CREATE_FAILED: frozenset({"nickname"}),
    AsbruImportMessageCode.ASSIGN_FAILED: frozenset({"nickname"}),
})


@dataclass(frozen=True)
class AsbruImportMessage:
    """One Ásbrú reason, exact parameters, and optional opaque diagnostic."""

    code: AsbruImportMessageCode
    parameters: Mapping[str, str] = field(default_factory=dict)
    diagnostic: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.code, AsbruImportMessageCode):
            raise TypeError("invalid Ásbrú import message code")
        if not isinstance(self.parameters, Mapping):
            raise TypeError("Ásbrú import parameters must be a mapping")
        parameters = dict(self.parameters)
        if set(parameters) != _ASBRU_MESSAGE_PARAMETER_KEYS[self.code]:
            raise ValueError("Ásbrú import parameters do not match the code")
        if any(type(value) is not str or "\x00" in value for value in parameters.values()):
            raise ValueError("Ásbrú import parameters must be text without NUL")
        if type(self.diagnostic) is not str or "\x00" in self.diagnostic:
            raise ValueError("Ásbrú import diagnostic must be text without NUL")
        object.__setattr__(self, "parameters", MappingProxyType(parameters))


_ASBRU_WARNING_CODES = frozenset({
    AsbruImportMessageCode.FULL_CONFIG_SECTION,
    AsbruImportMessageCode.SKIPPED_NON_SSH,
    AsbruImportMessageCode.SKIPPED_MISSING_NAME,
    AsbruImportMessageCode.SKIPPED_MISSING_HOST,
    AsbruImportMessageCode.EXPECT_NOT_IMPORTED,
    AsbruImportMessageCode.RENAMED_ALIAS,
    AsbruImportMessageCode.SKIPPED_EMPTY_GROUP,
    AsbruImportMessageCode.GROUPS_ONLY,
})
_ASBRU_ERROR_CODES = frozenset({
    AsbruImportMessageCode.EXPORT_NOT_FOUND,
    AsbruImportMessageCode.EXPORT_UNREADABLE,
    AsbruImportMessageCode.PYYAML_MISSING,
    AsbruImportMessageCode.YAML_INVALID,
    AsbruImportMessageCode.EXPORT_EMPTY,
    AsbruImportMessageCode.EXPORT_NOT_MAPPING,
    AsbruImportMessageCode.NO_ENTRIES,
    AsbruImportMessageCode.LIVE_CONFIG,
    AsbruImportMessageCode.LOAD_FAILED,
})
_ASBRU_PARTIAL_CODES = frozenset({
    AsbruImportMessageCode.GROUP_CREATE_FAILED,
    AsbruImportMessageCode.GROUP_NO_ID,
    AsbruImportMessageCode.CONNECTION_CREATE_FAILED,
    AsbruImportMessageCode.ASSIGN_FAILED,
})
_ASBRU_SUMMARY_CODES = frozenset({
    AsbruImportMessageCode.PARSE_FAILED,
    AsbruImportMessageCode.ALL_EXIST,
    AsbruImportMessageCode.PARTIAL_FAILURES,
    AsbruImportMessageCode.IMPORTED,
    AsbruImportMessageCode.NO_CHANGES,
})


def _require_asbru_messages(values: Tuple[AsbruImportMessage, ...], allowed: frozenset, label: str) -> None:
    if type(values) is not tuple or any(
        type(item) is not AsbruImportMessage or item.code not in allowed
        for item in values
    ):
        raise ValueError(f"Ásbrú import {label} contain an invalid reason")


class AsbruImportMode(str, Enum):
    """Conflict policy for Ásbrú imports.

    ``SKIP`` adds only new nicknames/groups (default; never overwrites).
    """

    SKIP = "skip"


@dataclass(frozen=True)
class AsbruImportRequest:
    """Import connections from an Ásbrú Connection Manager export YAML."""

    source: str
    mode: AsbruImportMode = AsbruImportMode.SKIP

    def __post_init__(self) -> None:
        if type(self.source) is not str or not self.source.strip():
            raise ValueError("Ásbrú import source path must be a non-empty string")
        if "\x00" in self.source:
            raise ValueError("Ásbrú import source path must not contain NUL")
        if type(self.mode) is not AsbruImportMode:
            object.__setattr__(self, "mode", AsbruImportMode(str(self.mode)))


@dataclass(frozen=True)
class AsbruImportPreview:
    """Dry-run summary of an Ásbrú export without mutating configuration."""

    ok: bool
    source: str
    connections_to_add: Tuple[str, ...] = ()
    connections_to_skip: Tuple[str, ...] = ()
    groups_to_add: Tuple[str, ...] = ()
    groups_to_reuse: Tuple[str, ...] = ()
    warnings: Tuple[AsbruImportMessage, ...] = ()
    errors: Tuple[AsbruImportMessage, ...] = ()

    def __post_init__(self) -> None:
        if type(self.source) is not str:
            raise TypeError("Ásbrú import preview source must be a string")
        _require_asbru_messages(self.warnings, _ASBRU_WARNING_CODES, "warnings")
        _require_asbru_messages(self.errors, _ASBRU_ERROR_CODES, "errors")


@dataclass(frozen=True)
class AsbruImportResult:
    """Outcome of applying an Ásbrú import."""

    ok: bool
    source: str
    connections_added: Tuple[str, ...] = ()
    connections_skipped: Tuple[str, ...] = ()
    groups_added: Tuple[str, ...] = ()
    groups_reused: Tuple[str, ...] = ()
    warnings: Tuple[AsbruImportMessage, ...] = ()
    errors: Tuple[AsbruImportMessage, ...] = ()
    partial_failures: Tuple[AsbruImportMessage, ...] = ()
    message: Optional[AsbruImportMessage] = None

    def __post_init__(self) -> None:
        if type(self.source) is not str:
            raise TypeError("Ásbrú import result source must be a string")
        _require_asbru_messages(self.warnings, _ASBRU_WARNING_CODES, "warnings")
        _require_asbru_messages(self.errors, _ASBRU_ERROR_CODES, "errors")
        _require_asbru_messages(self.partial_failures, _ASBRU_PARTIAL_CODES, "partial failures")
        if self.message is not None and (
            type(self.message) is not AsbruImportMessage
            or self.message.code not in _ASBRU_SUMMARY_CODES
        ):
            raise ValueError("Ásbrú import result contains an invalid summary")


# -- UpdateConnectionMetadataRequest hardening ------------------------------

@dataclass(frozen=True)
class UpdateConnectionMetadataRequest:
    """Update non-SSH metadata (tags, WoL settings) for a connection."""

    connection_id: ConnectionId
    meta: Mapping[str, Any]

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        object.__setattr__(self, "meta", validate_safe_metadata(self.meta))
