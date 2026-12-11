"""Frontend-neutral notices for the launcher's pre-connection command step.

A connection may carry a *pre-connection command* -- a local shell string run
just before SSH dials out, almost always a port knock (``fwknop``/``knock``)
or a VPN dial-up that authorises a short access window. The daemon launcher
owns it (:mod:`sshpilot.daemon.pre_connection_command`), and it runs for every
launch kind, not just terminals.

By default the step **does not fail a launch**: SSH's own error tells the user
far more than a pre-step veto, which is the behaviour this feature shipped
with. A connection may opt into the opposite with
:attr:`PreCommandSettings.abort_on_failure`, and the notice then reports
:attr:`PreConnectionCommandNotice.aborted` so the frontend does not tell
someone the connection continues when it did not.

Either way these notices are not failures in the domain sense and deliberately
do not travel through ``SessionFailure``/``SftpFailure``/``ScpFailure`` or any
other per-domain failure vocabulary -- a pre-command that exits non-zero must
not make a connection that then succeeds look like it failed.

What travels is a stable reason code plus numbers, and -- only when the
command failed -- what it printed. The command *text* never travels: it can
embed a token or a password, and nothing on the frontend needs it. Neither does
a rendered sentence; the wording belongs to
``sshpilot.gtk.pre_command_messages``, which owns translation.

Output is the exception, added deliberately: a shell shows you a failing
knock's own words, and the terminal tab is where the user is already looking.
It is bounded, sent only on a finished failure, and goes to the same clients
that already receive terminal content.
"""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Mapping, Optional

from .common import ConnectionId, require_identifier


#: Metadata keys the pre-connection command occupies on a connection. It
#: lives in ``connections.json`` metadata rather than as a comment in
#: ``~/.ssh/config``: it is not an SSH directive, and a comment shaped like one
#: invites the reader to believe OpenSSH honours it. Wake-on-LAN -- the same
#: kind of thing, an app-owned action that runs before connecting -- already
#: stores itself this way, and metadata applies to every protocol, so SSH and
#: plugin connections need no separate arrangement.
class KnockProtocol(str, Enum):
    TCP = "tcp"
    UDP = "udp"


@dataclass(frozen=True)
class KnockStep:
    """One port in a knock sequence."""

    port: int
    protocol: KnockProtocol = KnockProtocol.TCP

    def __post_init__(self) -> None:
        if (
            type(self.port) is not int
            or isinstance(self.port, bool)
            or not 1 <= self.port <= 65535
        ):
            raise ValueError("a knock port must be between 1 and 65535")
        if not isinstance(self.protocol, KnockProtocol):
            raise TypeError("a knock protocol must be a KnockProtocol")

    def __str__(self) -> str:
        return f"{self.port}:{self.protocol.value}"


#: Enough for any real sequence; a longer one is a typo or a paste accident,
#: and each step costs a packet and a delay.
MAX_KNOCK_STEPS = 32


def parse_knock_sequence(text) -> tuple:
    """Parse ``7000,8000,9000`` or ``7000:udp 8000:tcp`` into steps.

    The syntax ``knock(1)`` uses, so a sequence can be pasted from whatever
    the user already has in their notes or their knockd config. Separators are
    commas or whitespace, protocol defaults to TCP, and an empty string is no
    sequence rather than an error.

    Raises ``ValueError`` with a specific message for anything malformed: this
    parses what a person typed, and "that is not a port" has to be sayable.
    """
    if not isinstance(text, str) or not text.strip():
        return ()
    steps = []
    for token in text.replace(",", " ").split():
        port_text, separator, protocol_text = token.partition(":")
        try:
            port = int(port_text)
        except ValueError:
            raise ValueError(f"{port_text!r} is not a port number") from None
        # A bare port means TCP, but a trailing colon does not: "7000:" is a
        # half-typed ":udp", and quietly reading it as TCP would knock the
        # wrong protocol for a sequence the user believes they finished.
        protocol_text = protocol_text.lower() if separator else "tcp"
        try:
            protocol = KnockProtocol(protocol_text)
        except ValueError:
            raise ValueError(
                f"{protocol_text!r} is not a protocol; use tcp or udp"
            ) from None
        steps.append(KnockStep(port=port, protocol=protocol))
        if len(steps) > MAX_KNOCK_STEPS:
            raise ValueError(f"a knock sequence may have at most {MAX_KNOCK_STEPS} ports")
    return tuple(steps)


def format_knock_sequence(steps) -> str:
    """Render steps back to the syntax :func:`parse_knock_sequence` accepts."""
    return " ".join(
        str(step.port) if step.protocol is KnockProtocol.TCP else str(step)
        for step in steps
    )


#: What ``%p`` means when a connection names no port, matching OpenSSH.
DEFAULT_SSH_PORT = 22

#: Wake-on-LAN's own switch for waking the host when a connection opens. The
#: address keys (``wol_mac``, ``wol_broadcast_ip``, ``wol_port``) predate it.
WAKE_ON_CONNECT_METADATA_KEY = "wol_on_connect"

PRE_COMMAND_METADATA_KEYS = (
    "pre_command",
    "pre_command_knock",
    "pre_command_mode",
    "pre_command_timeout",
    "pre_command_abort",
)


class PreCommandMode(str, Enum):
    """Which of the two ways of opening the way to a host this connection uses.

    They are alternatives, not layers. A port sequence is the simple case and
    needs nothing installed; a command is the escape hatch, and someone who
    needs both a knock and a VPN writes that themselves in one shell line.
    Offering both at once would ask every user to understand an ordering
    question that only the escape hatch's users have.

    Stored explicitly rather than inferred from which field is empty, because
    inference cannot tell "I chose a command and have not written it yet" from
    "I chose a knock": clearing a command to disable it would silently reopen
    the connection in knock mode.
    """

    KNOCK = "knock"
    COMMAND = "command"


@dataclass(frozen=True)
class PreCommandSettings:
    """One connection's pre-connection command and how to run it."""

    command: str = ""
    #: A port-knock sequence in ``knock(1)`` syntax, sent by the daemon itself
    #: before the command runs. Kept separate from :attr:`command` because it
    #: needs no external tool and no shell, so it works in the Flatpak where
    #: ``knock`` cannot be installed. The two compose: sequence first, then
    #: command, which is what a host wanting both a knock and an fwknop SPA
    #: or a VPN dial-up needs.
    knock_sequence: str = ""
    #: Seconds before the command is killed. ``0`` defers to the daemon-wide
    #: default, so a connection that never set one follows the app.
    timeout: int = 0
    #: The host the knock sequence is sent to. Not user-authored config: the
    #: lookup resolves it from the connection, the same way it expands ``%h``,
    #: so the runner stays ignorant of what a connection is. A knock needs no
    #: ``%h`` of its own -- there is only ever one host worth knocking.
    hostname: str = ""
    #: Which field is live. The other is kept, so switching back and forth
    #: does not destroy what was typed.
    mode: PreCommandMode = PreCommandMode.KNOCK
    #: Refuse the launch when the command does not succeed. Off by default:
    #: SSH's own error tells the user far more than a pre-step veto, which is
    #: the behaviour this feature shipped with. On, it is a hard gate.
    abort_on_failure: bool = False
    #: Wake-on-LAN, from the connection's ``wol_*`` metadata (the same values
    #: the sidebar's Wake on LAN item uses). With a MAC address and
    #: :attr:`wake_before_connect`, a launch first checks whether the host
    #: answers and, if not, wakes it and waits for it.
    wake_mac: str = ""
    wake_broadcast_ip: str = ""
    wake_port: int = 9
    #: ``wol_on_connect``; on unless switched off, so saving a MAC address is
    #: enough to have connections wake the host.
    wake_before_connect: bool = True
    #: The port the connection dials, probed to tell an awake host from a
    #: sleeping one. Like :attr:`hostname`, resolved by the lookup; ``0`` when
    #: unknown, which skips the probe.
    target_port: int = 0
    #: ``False`` when the connection reaches the host through a jump host or
    #: proxy. Wake-on-LAN only works on the local network, and this machine
    #: cannot probe a host it only reaches through another, so no wake then.
    direct: bool = True

    def __post_init__(self) -> None:
        if type(self.command) is not str:
            raise TypeError("pre-connection command must be a string")
        if type(self.knock_sequence) is not str:
            raise TypeError("knock sequence must be a string")
        if type(self.hostname) is not str:
            raise TypeError("pre-connection hostname must be a string")
        if not isinstance(self.mode, PreCommandMode):
            raise TypeError("mode must be a PreCommandMode")
        if type(self.timeout) is not int or isinstance(self.timeout, bool):
            raise TypeError("pre-connection command timeout must be an integer")
        if self.timeout < 0:
            raise ValueError("pre-connection command timeout must not be negative")
        if type(self.abort_on_failure) is not bool:
            raise TypeError("pre-connection command abort flag must be a boolean")
        for name in ("wake_mac", "wake_broadcast_ip"):
            if type(getattr(self, name)) is not str:
                raise TypeError(f"{name} must be a string")
        for name in ("wake_port", "target_port"):
            value = getattr(self, name)
            if type(value) is not int or isinstance(value, bool) or not 0 <= value <= 65535:
                raise ValueError(f"{name} must be a port number")
        for name in ("wake_before_connect", "direct"):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"{name} must be a boolean")

    @property
    def runs_knock(self) -> bool:
        return self.mode is PreCommandMode.KNOCK and bool(self.knock_sequence.strip())

    @property
    def runs_command(self) -> bool:
        return self.mode is PreCommandMode.COMMAND and bool(self.command.strip())

    @property
    def configured(self) -> bool:
        return self.runs_knock or self.runs_command

    @property
    def runs_wake(self) -> bool:
        """Whether a launch should make sure the host is awake first."""
        return (
            self.wake_before_connect
            and self.direct
            and bool(self.wake_mac.strip())
            and bool(self.hostname.strip())
        )

    @property
    def knock_steps(self) -> tuple:
        """The parsed sequence, or none at all if it does not parse.

        Tolerant here and strict in the editor: the dialog rejects a bad
        sequence while the user can still see and fix it, so anything that
        reaches a launch was either valid when saved or was edited by hand.
        Refusing to connect over it at that point helps nobody.
        """
        if not self.runs_knock:
            return ()
        try:
            return parse_knock_sequence(self.knock_sequence)
        except ValueError:
            return ()

    @classmethod
    def from_metadata(cls, values) -> "PreCommandSettings":
        """Read the settings out of one connection's metadata mapping.

        Tolerant by design: metadata is a free-form JSON mapping, so a value
        of the wrong shape reads as "unset" rather than failing a launch.
        """
        values = values if isinstance(values, Mapping) else {}
        command = values.get("pre_command")
        command = command.strip() if isinstance(command, str) else ""
        sequence = values.get("pre_command_knock")
        sequence = sequence.strip() if isinstance(sequence, str) else ""
        timeout = values.get("pre_command_timeout")
        if type(timeout) is not int or isinstance(timeout, bool) or timeout < 0:
            timeout = 0
        abort = values.get("pre_command_abort")
        mac = values.get("wol_mac")
        broadcast = values.get("wol_broadcast_ip")
        return cls(
            command=command,
            knock_sequence=sequence,
            mode=_mode_from_metadata(values.get("pre_command_mode"), command, sequence),
            timeout=timeout,
            abort_on_failure=abort is True,
            wake_mac=mac.strip() if isinstance(mac, str) else "",
            wake_broadcast_ip=broadcast.strip() if isinstance(broadcast, str) else "",
            wake_port=_port_from_metadata(values.get("wol_port"), default=9),
            wake_before_connect=values.get("wol_on_connect") is not False,
        )


def _port_from_metadata(value, *, default: int) -> int:
    """A port stored as a number or a numeric string; *default* otherwise."""
    if isinstance(value, bool):
        return default
    try:
        port = int(str(value).strip()) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default
    return port if 1 <= port <= 65535 else default


def _mode_from_metadata(value, command: str, sequence: str) -> PreCommandMode:
    """The stored mode, or the one a connection written before it implies.

    Every existing connection predates this key and has only a command, so the
    fallback has to be ``COMMAND`` whenever one is present -- reading those as
    knock-mode would silently stop running a command someone relies on.
    """
    try:
        return PreCommandMode(value)
    except (TypeError, ValueError):
        pass
    if sequence.strip():
        return PreCommandMode.KNOCK
    if command.strip():
        return PreCommandMode.COMMAND
    # Nothing configured: offer the simple case, which needs nothing installed.
    return PreCommandMode.KNOCK


_CMD_UNSAFE = frozenset("&|<>^%!\" \t")


def _quote_shell_token(value: str) -> str:
    """Quote *value* for the shell that runs a pre-connection command.

    On Windows this keeps spaces and ``&|<>^`` literal, but ``cmd /c`` still
    expands ``%NAME%`` inside double quotes and has no escape for it there.
    """
    if sys.platform != "win32":
        return shlex.quote(value)
    if not value:
        return '""'
    if any(char in _CMD_UNSAFE for char in value):
        return '"' + value.replace('"', '""') + '"'
    return value


def _quote_for_context(value: str, state: Optional[str]) -> str:
    """*value* as literal text where it lands: bare, in "..." or in '...'."""
    if state is None:
        return _quote_shell_token(value)
    if state == '"':
        return "".join("\\" + ch if ch in '\\"$`' else ch for ch in value)
    if state == "'":
        return value.replace("'", "'\\''")
    return shlex.quote(value)


def expand_pre_command_tokens(
    command: str, *, hostname: str = "", port: object = "", username: str = ""
) -> str:
    """Expand ``%h``/``%p``/``%u`` in *command*, shell-quoted.

    The same three tokens OpenSSH uses, so the vocabulary is one a user of
    this app already knows. Without them a knock has to hardcode the host it
    is knocking for, and then rots silently the first time the connection is
    re-pointed or renamed.

    Values are quoted for the shell that will run the result: ``sh -lc`` on
    POSIX, and ``cmd.exe`` on Windows (single quotes are literal there, so a
    username such as ``DOMAIN\\user`` must not be wrapped in them). A
    hostname is the user's own configuration rather than hostile input, but a
    space or a quote in one should stay a hostname rather than becoming
    another argument. ``%%`` is a literal percent, and an unknown ``%x`` is
    left alone -- ``date +%H`` must survive being written here.

    An unset port expands to 22, not to nothing. A connection that never names
    a port is using the default, and ``knock %h %p`` has to knock a port
    rather than pass an empty argument. The config loader already fills 22 in,
    so this matters for the editor's Test button, which reads the field as it
    stands and would otherwise disagree with the launch it is meant to
    rehearse.
    """
    if not isinstance(command, str) or "%" not in command:
        return command if isinstance(command, str) else ""
    raw = {
        "h": str(hostname or ""),
        "p": str(port or DEFAULT_SSH_PORT),
        "u": str(username or ""),
    }
    posix = sys.platform != "win32"
    out = []
    index = 0
    length = len(command)
    # Where the token sits decides its quoting: a value quoted for the bare
    # word (shlex.quote's '...') inside the user's own "..." left $(...) in
    # a pasted username live, run before ssh dialled.
    state = ""          # "", "'" or '"'
    while index < length:
        char = command[index]
        if char != "%" or index + 1 >= length:
            if posix:
                if state == "'" and char == "'":
                    state = ""
                elif state != "'" and char == "\\" and index + 1 < length:
                    out.append(command[index:index + 2])
                    index += 2
                    continue
                elif state == "" and char in "'\"":
                    state = char
                elif state == '"' and char == '"':
                    state = ""
            out.append(char)
            index += 1
            continue
        token = command[index + 1]
        if token == "%":
            out.append("%")
            index += 2
        elif token in raw:
            out.append(_quote_for_context(raw[token], state if posix else None))
            index += 2
        else:
            # Not ours. Leave it exactly as written -- strftime and printf
            # formats are ordinary things to find in a shell command.
            out.append(char)
            index += 1
    return "".join(out)


class PreCommandStage(str, Enum):
    """Which half of the pre-connection step a notice is about.

    A connection may configure a knock sequence, a shell command, or both, and
    "Running pre-connection command…" is simply wrong on a host that only
    knocks. Since port knocking is the feature most people come here for, the
    UI has to be able to name it.
    """

    KNOCK = "knock"
    COMMAND = "command"
    #: Wake-on-LAN, which runs before either: a sleeping host can be neither
    #: knocked nor reached by a command's VPN.
    WAKE = "wake"


@dataclass(frozen=True)
class PreCommandTestResult:
    """What happened when the user asked to try the command now.

    Unlike a launch notice this *does* carry output: the user asked to see it,
    it is on screen only for them, and a knock that fails is usually only
    diagnosable from what the tool printed. It is still bounded, and the
    daemon never logs it above DEBUG.
    """

    reason: "PreCommandReason"
    exit_code: Optional[int] = None
    duration_ms: int = 0
    output: str = ""
    #: Which half failed, so the Test result can say "knock" rather than
    #: blaming a command the user may not even have set.
    stage: PreCommandStage = PreCommandStage.COMMAND

    MAX_OUTPUT_CHARS = 4000

    def __post_init__(self) -> None:
        if not isinstance(self.reason, PreCommandReason):
            raise TypeError("reason must be a PreCommandReason")
        if not isinstance(self.stage, PreCommandStage):
            raise TypeError("stage must be a PreCommandStage")
        if self.exit_code is not None and (
            type(self.exit_code) is not int or isinstance(self.exit_code, bool)
        ):
            raise TypeError("exit_code must be an integer or None")
        if (
            type(self.duration_ms) is not int
            or isinstance(self.duration_ms, bool)
            or self.duration_ms < 0
        ):
            raise ValueError("duration_ms must not be negative")
        if type(self.output) is not str:
            raise TypeError("output must be a string")
        if len(self.output) > self.MAX_OUTPUT_CHARS:
            raise ValueError("test output exceeds the size limit")

    @property
    def succeeded(self) -> bool:
        return self.reason is PreCommandReason.OK


class PreCommandLaunchKind(str, Enum):
    """Which kind of launch the pre-connection command is running for.

    Mirrors ``sshpilot.daemon.ssh_launch.LaunchKind`` value for value. It is
    restated here because the API layer must not import the daemon, and
    ``tests/daemon/test_pre_connection_command.py`` asserts the two sets stay
    identical so the copy cannot drift.

    The frontend routes on it: a terminal notice belongs on the tab, an SFTP
    notice on the file-manager pane, and a forward or helper notice has no
    surface of its own and falls back to a window toast.
    """

    TERMINAL = "terminal"
    SFTP = "sftp"
    FORWARD = "forward"
    SCP = "scp"
    REMOTE_COMMAND = "remote_command"
    COPY_ID = "copy_id"


class PreCommandPhase(str, Enum):
    """Two phases, so the UI is a trivial state machine.

    Show progress on :attr:`RUNNING`, clear it on :attr:`FINISHED`, and alert
    when a finished notice carries a reason other than
    :attr:`PreCommandReason.OK`.
    """

    RUNNING = "running"
    FINISHED = "finished"


class PreCommandReason(str, Enum):
    """Why a finished pre-connection command finished.

    :attr:`OK` is also what a :attr:`PreCommandPhase.RUNNING` notice carries,
    since nothing has gone wrong yet.
    """

    OK = "ok"
    NONZERO_EXIT = "nonzero_exit"
    TIMED_OUT = "timed_out"
    START_FAILED = "start_failed"
    #: Reused a recent run instead of executing again. Not a failure, and not
    #: presented -- a coalesced notice exists so a frontend that showed the
    #: running state can clear it.
    COALESCED = "coalesced"


@dataclass(frozen=True)
class PreConnectionCommandNotice:
    """One pre-connection command lifecycle notice.

    :attr:`scope_id` is the launch scope the frontend already knows -- the
    session, SFTP service, forward, transfer or operation id -- so a surface
    bound to that scope can claim the notice the same way an interaction
    presenter claims a prompt. A frontend that has not bound the scope yet
    simply does not show the inline status; the failure alert is raised from
    the application-level subscription instead, so it can never be missed.
    """

    connection_id: ConnectionId
    scope_id: str
    kind: PreCommandLaunchKind
    phase: PreCommandPhase
    reason: PreCommandReason = PreCommandReason.OK
    #: Which half of the step this notice is about. A connection that both
    #: knocks and runs a command produces a running notice for each, so the
    #: status text follows what is actually happening.
    stage: PreCommandStage = PreCommandStage.COMMAND
    #: Exit status of the shell, when it ran to completion.
    exit_code: Optional[int] = None
    #: Wall-clock duration of the attempt. Zero for a coalesced notice.
    duration_ms: int = 0
    #: The launch was refused because this command did not succeed and the
    #: connection asked for that. Only ever true on a finished, failed notice.
    aborted: bool = False
    #: What the command printed, carried only when it failed.
    #:
    #: A shell shows you a failing knock's own words; the terminal tab is
    #: where a user of this app is already looking, so the same output goes
    #: there. Success is silent, exactly as it is in a shell -- a clean
    #: ``knock`` prints nothing -- which also keeps the wire lean and means
    #: output crosses only when it is the thing being asked about.
    output: str = ""

    MAX_OUTPUT_CHARS = 4000

    def __post_init__(self) -> None:
        require_identifier(self.connection_id, "connection id")
        require_identifier(self.scope_id, "pre-connection command scope id")
        if not isinstance(self.kind, PreCommandLaunchKind):
            raise TypeError("kind must be a PreCommandLaunchKind")
        if not isinstance(self.phase, PreCommandPhase):
            raise TypeError("phase must be a PreCommandPhase")
        if not isinstance(self.reason, PreCommandReason):
            raise TypeError("reason must be a PreCommandReason")
        if not isinstance(self.stage, PreCommandStage):
            raise TypeError("stage must be a PreCommandStage")
        if self.stage is PreCommandStage.KNOCK and self.exit_code is not None:
            # A knock has no process and so no exit status. Carrying one would
            # let the UI render "failed (exit 1)" for something that never ran
            # a program at all.
            raise ValueError("a knock notice carries no exit code")
        if self.phase is PreCommandPhase.RUNNING:
            # A running command has not finished, so it cannot have a verdict
            # or an exit status yet. Allowing one would let a frontend render
            # an outcome that is still being decided.
            if self.reason is not PreCommandReason.OK:
                raise ValueError("a running pre-command notice carries no reason")
            if self.exit_code is not None:
                raise ValueError("a running pre-command notice carries no exit code")
        if self.exit_code is not None and (
            type(self.exit_code) is not int or isinstance(self.exit_code, bool)
        ):
            raise TypeError("exit_code must be an integer or None")
        if (
            type(self.duration_ms) is not int
            or isinstance(self.duration_ms, bool)
            or self.duration_ms < 0
        ):
            raise ValueError("duration_ms must not be negative")
        if type(self.aborted) is not bool:
            raise TypeError("aborted must be a boolean")
        if type(self.output) is not str:
            raise TypeError("output must be a string")
        if len(self.output) > self.MAX_OUTPUT_CHARS:
            raise ValueError("pre-command notice output exceeds the size limit")
        if self.output and (
            self.phase is not PreCommandPhase.FINISHED
            or self.reason in (PreCommandReason.OK, PreCommandReason.COALESCED)
        ):
            # Output is carried to explain a failure. Attaching it to anything
            # else would put a command's words on screen for a connection that
            # is working.
            raise ValueError("only a failed pre-command notice carries output")
        if self.aborted and self.reason in (
            PreCommandReason.OK,
            PreCommandReason.COALESCED,
        ):
            # Nothing went wrong, so nothing can have been refused. Allowing
            # it would let a frontend announce a cancelled connection that is
            # in fact opening.
            raise ValueError("a successful pre-command notice cannot be aborted")
