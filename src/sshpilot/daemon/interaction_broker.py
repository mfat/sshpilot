"""Daemon-owned typed interaction state and one-use secret delivery."""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.transport import endpoint as transport_endpoint
from sshpilot.api.events import (
    CoreEventCallback,
    EventPublisher,
    EventType,
    Subscription,
)
from sshpilot.api.interaction_identity import new_interaction_id
from sshpilot.platform.windows import askpass_launcher
from sshpilot.platform.windows.environment import fallback_display
from sshpilot.api.models import (
    ChallengePrompt,
    ConfirmationPrompt,
    ClientId,
    ConnectionId,
    ExecutionInteractionMode,
    HostKeyDecision,
    HostKeyPrompt,
    HostKeyStatus,
    InteractionClaim,
    InteractionDecisionRequest,
    InteractionId,
    InteractionPrompt,
    InteractionState,
    InteractionSummary,
    InteractionType,
    PassphrasePrompt,
    PasswordPrompt,
    PresencePrompt,
    RememberPolicy,
    SecretDecision,
    SessionId,
)
from sshpilot.api.transport.secret_frames import SecretFrame

logger = logging.getLogger(__name__)
from sshpilot.askpass_utils import (
    _extract_key_path,
    append_askpass_log,
    classify_prompt,
)
from sshpilot.daemon.process_registry import (
    ASKPASS_TOKEN_VARIABLE,
    asked_for_a_hop,
    terminate_owned_ancestor,
)
from sshpilot.daemon.session_runtime import SessionLaunchSpec
from sshpilot.logging_support import log_context

DEFAULT_SECRET_INTERACTION_TIMEOUT = 120.0
DEFAULT_HOST_KEY_INTERACTION_TIMEOUT = 180.0
#: OpenSSH names the key as ``'%.100s'`` in its passphrase prompt
#: (sshconnect2.c), so a longer key path arrives cut to exactly this length.
OPENSSH_PROMPT_KEY_PATH_WIDTH = 100
#: ``ssh`` options that take a value (ssh(1) synopsis).
_SSH_OPTIONS_WITH_VALUE = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
DEFAULT_PRESENCE_INTERACTION_TIMEOUT = 600.0
# Backup export/import encryption passphrase prompts are a short, self-contained
# step in an otherwise fast local operation — 120s (tuned for SSH auth retries)
# leaves the UI looking hung far longer than the prompt itself warrants.
DEFAULT_BACKUP_ENCRYPTION_INTERACTION_TIMEOUT = 30.0
DEFAULT_COMPLETED_INTERACTION_LIMIT = 100
# Each open prompt holds a worker until the user answers or it expires;
# with four, four dialogs left open (or a server re-asking) stalled every
# other login. Waiting threads cost little.
DEFAULT_ASKPASS_WORKERS = 16
DEFAULT_ASKPASS_QUEUE_LIMIT = 32
_ASKPASS_LENGTH = struct.Struct(">I")
_MAX_ASKPASS_REQUEST = 8 * 1024
_MAX_SECRET_SIZE = 16 * 1024

_FINAL_STATES = frozenset(
    {
        InteractionState.ANSWERED,
        InteractionState.CANCELLED,
        InteractionState.EXPIRED,
        InteractionState.FAILED,
    }
)
_SECRET_TYPES = frozenset(
    {
        InteractionType.PASSWORD,
        InteractionType.PRIVATE_KEY_PASSPHRASE,
        InteractionType.KEYBOARD_INTERACTIVE,
        InteractionType.CONFIRMATION,
    }
)


@dataclass
class InteractionResult:
    """Private one-use broker result; callers must clear secret after use."""

    decision: HostKeyDecision | SecretDecision
    remember_policy: RememberPolicy
    secret: Optional[bytearray] = field(default=None, repr=False)

    def clear(self) -> None:
        if self.secret is not None:
            self.secret[:] = b"\0" * len(self.secret)
            self.secret.clear()
            self.secret = None


@dataclass
class _InteractionRecord:
    summary: InteractionSummary
    deadline: float
    claim_nonce: Optional[str] = None
    awaiting_secret: bool = False
    result: Optional[InteractionResult] = None
    result_taken: bool = False


@dataclass
class _PendingRemember:
    interaction_type: InteractionType
    key: str
    secret: bytearray = field(repr=False)
    # Set once this credential's loss has been reported, so the teardown
    # warning does not repeat what was already logged when it was queued.
    loss_reported: bool = False
    # RememberPolicy.REMEMBER_FOR_SESSION: kept in daemon memory, not stored.
    session_only: bool = False

    def clear(self) -> None:
        self.secret[:] = b"\0" * len(self.secret)
        self.secret.clear()


@dataclass
class _AskpassContext:
    token: str = field(repr=False)
    session_id: SessionId
    connection_id: ConnectionId
    hostname: str
    username: str
    port: int
    control_path: str
    control_target: str
    control_argv: tuple[str, ...]
    attempts: Dict[str, int]
    stored_attempted: set[str]
    pending_remember: list[_PendingRemember]
    user_known_hosts_paths: tuple[Path, ...]
    #: ``ssh`` options and destination to ask ``ssh -G`` with, when a prompt
    #: needs the effective configuration later (a cut key path).
    probe_argv: tuple[str, ...] = ()
    probe_target: str = ""
    probe_env: Optional[dict] = field(default=None, repr=False)
    allow_stored_secrets: bool = True
    #: The login password alone: False leaves saved key passphrases in use.
    allow_stored_password: bool = True
    confirm_passphrase: bool = False
    interaction_mode: ExecutionInteractionMode = ExecutionInteractionMode.INTERACTIVE
    confirmation_secret: Optional[bytearray] = field(default=None, repr=False)
    cancelled: bool = False
    closed: bool = False
    # True once ``mark_authenticated`` has run for this session. Credentials
    # remembered after that point have missed their only commit and are lost.
    commit_point_passed: bool = False


_CLASSIFY_LOCK_TIMEOUT = 0.5

_PASSWORD_PROMPT_ACCOUNT_RE = re.compile(r"(.+)@([^@]+)'s password: ?")
_INTERACTIVE_PROMPT_ACCOUNT_RE = re.compile(r"\((.+?)@([^@)]+)\)(?: |$)")


def _prompt_account(raw_prompt: str) -> Optional[Tuple[str, str]]:
    """The (user, host) OpenSSH wrote into a login prompt, or ``None``."""
    lines = [line for line in (raw_prompt or "").splitlines() if line.strip()]
    if not lines:
        return None
    # OpenSSH puts "(user@host) " in front of a keyboard-interactive prompt.
    # Everything after it, further lines included, is the server's text: a
    # jump host could end it with a line naming the destination's account.
    match = _INTERACTIVE_PROMPT_ACCOUNT_RE.match(lines[0].lstrip())
    if match is None:
        match = _PASSWORD_PROMPT_ACCOUNT_RE.fullmatch(lines[-1].strip())
    if match is None:
        return None
    return match.group(1), match.group(2)


def _inline_helper_source() -> str:
    """``askpass_helper.py`` as one standalone script that runs ``main()``."""

    helper_source = Path(__file__).with_name("askpass_helper.py").read_text(
        encoding="utf-8"
    )
    lines = []
    skipping_main_guard = False
    for line in helper_source.splitlines():
        if line.startswith("if __name__"):
            skipping_main_guard = True
            continue
        if skipping_main_guard:
            if line and not line.startswith((" ", "\t")):
                skipping_main_guard = False
            else:
                continue
        lines.append(line)
    return "\n".join(lines) + "\nraise SystemExit(main())\n"


def _ssh_options_and_destination(
    argv: Sequence[str],
) -> tuple[tuple[str, ...], str]:
    """``(options, destination)`` of an ``ssh`` command line, else ``((), "")``.

    Read as OpenSSH reads it: the first argument that is neither an option
    nor an option's value is the destination; anything after it is the remote
    command. Only ``ssh`` itself qualifies (not scp, sftp or a plugin's tool).
    """

    if not argv:
        return (), ""
    program = str(argv[0]).replace("\\", "/").rsplit("/", 1)[-1].lower()
    if program not in {"ssh", "ssh.exe"}:
        return (), ""
    index = 1
    while index < len(argv):
        argument = str(argv[index])
        if argument == "--":
            if index + 1 < len(argv):
                return tuple(str(a) for a in argv[:index]), str(argv[index + 1])
            return (), ""
        if argument.startswith("-") and len(argument) > 1:
            letters = argument[1:]
            for position, letter in enumerate(letters):
                if letter in _SSH_OPTIONS_WITH_VALUE:
                    if position == len(letters) - 1:
                        index += 1  # the value is the next argument
                    break
            index += 1
            continue
        return tuple(str(a) for a in argv[:index]), argument
    return (), ""


def _operation_destination(argv: Sequence[str]) -> str:
    """The OpenSSH destination on an operation command line.

    Most launches put the host last. The Windows ssh-copy-id fallback is
    ``ssh [options] -- host command``, so there the host is the argument
    after ``--``. Prompts must name the host.
    """

    if len(argv) >= 3 and argv[-3] == "--":
        return str(argv[-2])
    return str(argv[-1]) if argv else ""


class InteractionBroker:
    """Serialize typed interaction lifecycle and secret handoff."""

    def __init__(
        self,
        *,
        client_is_eligible: Optional[
            Callable[[SessionId, ClientId], bool]
        ] = None,
        secret_timeout: float = DEFAULT_SECRET_INTERACTION_TIMEOUT,
        host_key_timeout: float = DEFAULT_HOST_KEY_INTERACTION_TIMEOUT,
        presence_timeout: float = DEFAULT_PRESENCE_INTERACTION_TIMEOUT,
        completed_limit: int = DEFAULT_COMPLETED_INTERACTION_LIMIT,
        password_lookup: Optional[Callable[[ConnectionId], Optional[str]]] = None,
        password_store: Optional[Callable[[ConnectionId, str], bool]] = None,
        passphrase_lookup: Optional[Callable[[str], Optional[str]]] = None,
        passphrase_store: Optional[Callable[[str, str], bool]] = None,
        askpass_workers: int = DEFAULT_ASKPASS_WORKERS,
        askpass_queue_limit: int = DEFAULT_ASKPASS_QUEUE_LIMIT,
    ) -> None:
        if secret_timeout <= 0 or host_key_timeout <= 0 or presence_timeout <= 0:
            raise ValueError("interaction timeouts must be positive")
        if completed_limit < 1:
            raise ValueError("completed interaction limit must be positive")
        if askpass_workers < 1 or askpass_queue_limit < 1:
            raise ValueError("askpass worker and queue limits must be positive")
        self._client_is_eligible = client_is_eligible or (lambda _session, _client: True)
        self._secret_timeout = float(secret_timeout)
        self._host_key_timeout = float(host_key_timeout)
        self._presence_timeout = float(presence_timeout)
        self._completed_limit = completed_limit
        self._password_lookup = password_lookup
        self._password_store = password_store
        self._passphrase_lookup = passphrase_lookup
        self._passphrase_store = passphrase_store
        self._condition = threading.Condition(threading.RLock())
        self._records: Dict[InteractionId, _InteractionRecord] = {}
        self._completed: Deque[InteractionId] = deque()
        self._direct_scope_owners: Dict[SessionId, ClientId] = {}
        self._closed = False
        #: RememberPolicy.REMEMBER_FOR_SESSION answers, by
        #: ("password", connection id) or ("passphrase", key path). Memory
        #: only; wiped when a repeated prompt proves one wrong and on close.
        self._session_secrets: Dict[Tuple[str, str], bytearray] = {}
        self._askpass_contexts: Dict[str, _AskpassContext] = {}
        # Set beside SSH_ASKPASS on every launch (Windows frozen builds name
        # the console exe there and say which helper it should run).
        self._askpass_launch_env: Dict[str, str] = {}
        self._askpass_transports: set[socket.socket] = set()
        # The helper behind each open request, as it reported itself.
        self._askpass_helper_pids: Dict[socket.socket, int] = {}
        self._askpass_queue: queue.Queue[Optional[socket.socket]] = queue.Queue(
            maxsize=askpass_queue_limit
        )
        self._private_dir = Path(
            tempfile.mkdtemp(prefix=f"sshpilot-interaction-{os.getpid()}-")
        )
        os.chmod(self._private_dir, 0o700)
        self._askpass_socket_path = self._private_dir / "askpass.sock"
        if transport_endpoint.USES_TCP_ENDPOINT:
            # Windows: SSH_ASKPASS is a real exe (never a .cmd, see
            # _write_windows_helper_launcher), and the listener is loopback
            # TCP. Each request still carries its
            # per-launch broker token, which is the channel's authority.
            # The directory form: Python 3.13+ mkdtemp leaves only SYSTEM and
            # Administrators inheritable, so a non-inherited user grant made
            # the askpass launcher unrunnable (CreateProcessW error 5) and OpenSSH
            # read every prompt as an empty answer.
            transport_endpoint.restrict_directory_to_current_user(self._private_dir)
            self._write_helper_launcher()
            self._askpass_listener, port = transport_endpoint.create_tcp_listener()
            self._askpass_address = f"tcp:127.0.0.1:{port}"
        else:
            self._askpass_helper_path = self._private_dir / "askpass"
            self._write_helper_launcher()
            self._askpass_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._askpass_listener.bind(str(self._askpass_socket_path))
            os.chmod(self._askpass_socket_path, 0o600, follow_symlinks=False)
            self._askpass_address = str(self._askpass_socket_path)
        self._askpass_listener.listen(askpass_queue_limit)
        self._askpass_listener.settimeout(0.2)
        self._askpass_workers = tuple(
            threading.Thread(
                target=self._askpass_worker_main,
                name=f"sshpilot-askpass-{index}",
                daemon=False,
            )
            for index in range(askpass_workers)
        )
        self._askpass_acceptor = threading.Thread(
            target=self._askpass_accept_main,
            name="sshpilot-askpass-accept",
            daemon=False,
        )
        self._publisher = EventPublisher()
        self._scheduler = threading.Thread(
            target=self._scheduler_main,
            name="sshpilot-interaction-deadlines",
            daemon=False,
        )
        for worker in self._askpass_workers:
            worker.start()
        self._askpass_acceptor.start()
        self._scheduler.start()

    def subscribe_events(self, callback: CoreEventCallback) -> Subscription:
        return self._publisher.subscribe(callback)

    def client_owns_direct_scope(
        self,
        session_id: SessionId,
        client_id: ClientId,
    ) -> bool:
        """Return whether *client_id* owns a direct protected interaction."""
        with self._condition:
            return self._direct_scope_owners.get(session_id) == client_id

    def prepare_launch(
        self,
        spec: SessionLaunchSpec,
        launch_builder: Callable[..., tuple[Sequence[str], dict[str, str]]],
        *,
        trailing_args: Sequence[str] = (),
        headless: bool = False,
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """Prepare canonical SSH argv, OpenSSH trust, and daemon askpass.

        Host-key verification is left to the real OpenSSH child. Unknown hosts
        surface as askpass prompts and are routed through
        ``HOST_KEY_CONFIRMATION``. There is no ``ssh-keyscan`` preflight on the
        connect critical path.

        ``trailing_args`` are appended after the target host once broker
        options have been inserted (e.g. ``("sftp",)`` for the SFTP subsystem
        request) — the host must stay ``argv[-1]`` while broker options are
        inserted.
        """

        kwargs = {"interaction_policy": "normal"}
        if spec.remote_command is not None:
            kwargs["remote_command"] = spec.remote_command
        if spec.force_tty:
            kwargs["force_tty"] = True
        argv_value, environment_value = launch_builder(
            spec.connection_id,
            **kwargs,
        )
        argv = tuple(argv_value)
        # Keep the normal OpenSSH child environment.  Replace only SSH Pilot's
        # private, process-local askpass transport below.
        environment = dict(environment_value)
        if not argv or len(argv) < 2:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The SSH launch command is invalid",
                connection_id=spec.connection_id,
                session_id=spec.session_id,
            )
        target = argv[-1]
        # A plugin protocol's argv is not an ssh command line: probing
        # ``docker exec … -G sh`` runs an exec, and ``kubectl exec … -- -G``
        # runs ``-G`` inside the pod. The spec already carries the identity.
        if getattr(spec, "protocol", "ssh") == "ssh":
            effective = self._effective_ssh_config(argv, environment)
        else:
            effective = {}
        hostname = effective.get("hostname", spec.hostname)
        username = effective.get("user", spec.username)
        try:
            port = int(effective.get("port", spec.port))
        except (TypeError, ValueError):
            port = spec.port
        token = secrets.token_urlsafe(32)
        # OpenSSH and its effective configuration own host-key persistence.
        context = _AskpassContext(
            token=token,
            session_id=spec.session_id,
            connection_id=spec.connection_id,
            hostname=hostname,
            username=username,
            port=port,
            control_path="",
            control_target=target,
            control_argv=(),
            attempts={},
            stored_attempted=set(),
            pending_remember=[],
            user_known_hosts_paths=self._known_hosts_paths(effective),
            **self._probe_fields(argv, environment),
        )
        with self._condition:
            self._require_open_locked()
            self._askpass_contexts[token] = context
            self._condition.notify_all()
        environment.pop("SSHPILOT_DAEMON_ASKPASS_ACTIVE", None)
        for name in tuple(environment):
            if (
                name in {"SSH_ASKPASS", "SSH_ASKPASS_REQUIRE"}
                or name.startswith("SSHPILOT_ASKPASS_")
                or name.startswith("SSHPILOT_SESSION_")
                or name.startswith("SSHPILOT_DAEMON_ASKPASS_")

            ):
                environment.pop(name, None)
        # Every daemon-owned SSH child must have a broker. Even when the auth
        # resolver found no stored secret, OpenSSH can still need an unknown
        # host decision, an unstored password/passphrase, MFA/PIN, or hardware
        # presence. The daemon PTY has no frontend able to answer those prompts.
        askpass_active = True
        if askpass_active:
            environment["SSH_ASKPASS"] = str(self._askpass_helper_path)
            environment.update(self._askpass_launch_env)
            environment["SSH_ASKPASS_REQUIRE"] = "force" if headless else "prefer"
            environment["DISPLAY"] = environment.get("DISPLAY") or fallback_display(
                ":sshpilot-daemon"
            )
            environment["SSHPILOT_DAEMON_ASKPASS_SOCKET"] = self._askpass_address
            environment[ASKPASS_TOKEN_VARIABLE] = token
        append_askpass_log(
            f"ASKPASS: daemon broker ready for {username}@{hostname}:{port} "
            f"session={spec.session_id}"
        )
        if trailing_args:
            argv = (*argv, *trailing_args)
        return argv, environment

    def prepare_operation_launch(
        self,
        argv: Sequence[str],
        environment: Mapping[str, str],
        *,
        scope_id: SessionId,
        connection_id: Optional[ConnectionId],
        hostname: str = "",
        username: str = "",
        port: int = 22,
        allow_stored_secrets: bool = True,
        allow_stored_password: bool = True,
        confirm_passphrase: bool = False,
        interaction_mode: ExecutionInteractionMode = ExecutionInteractionMode.INTERACTIVE,
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """Broker askpass environment for a non-session OpenSSH launch.

        Long-running daemon operations (``ssh-copy-id`` deployment, remote
        authorized-key mutations, agent key loading) run OpenSSH children
        that must surface password/passphrase/host-key prompts as typed
        interactions even though no terminal session exists.  The returned
        environment is *environment* with SSH Pilot's private askpass
        transport replaced by the broker's, exactly like
        :meth:`prepare_launch`.  The caller owns context cleanup via
        ``cancel_session(scope_id)`` once the child exits.
        """

        argv = tuple(argv)
        if not argv:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The operation launch command is invalid",
            )
        if not isinstance(interaction_mode, ExecutionInteractionMode):
            raise TypeError("interaction_mode must be an ExecutionInteractionMode")
        env = dict(environment)
        destination = _operation_destination(argv)
        if not hostname:
            # Headless operation callers (ssh-copy-id, ssh-add, remote
            # commands) do not always know the connection's display host; the
            # launch target carries it. Deriving safe display metadata here
            # keeps every typed prompt (password, passphrase, host-key)
            # constructible for every headless operation — a PASSWORD prompt
            # with an empty hostname would fail model validation and the
            # askpass worker would silently drop it.
            target_hostname, target_username = self._target_identity(destination)
            hostname = target_hostname
            if target_username and not username:
                username = target_username
        token = secrets.token_urlsafe(32)
        context = _AskpassContext(
            token=token,
            session_id=scope_id,
            connection_id=connection_id or ConnectionId("identity-agent"),
            hostname=hostname,
            username=username,
            port=port,
            control_path="",
            control_target=destination,
            control_argv=(),
            attempts={},
            stored_attempted=set(),
            pending_remember=[],
            user_known_hosts_paths=(),
            **self._probe_fields(argv, env),
            allow_stored_secrets=allow_stored_secrets,
            allow_stored_password=allow_stored_password,
            confirm_passphrase=confirm_passphrase,
            interaction_mode=interaction_mode,
        )
        with self._condition:
            self._require_open_locked()
            self._askpass_contexts[token] = context
            self._condition.notify_all()
        env.pop("SSHPILOT_DAEMON_ASKPASS_ACTIVE", None)
        for name in tuple(env):
            if (
                name in {"SSH_ASKPASS", "SSH_ASKPASS_REQUIRE"}
                or name.startswith("SSHPILOT_ASKPASS_")
                or name.startswith("SSHPILOT_SESSION_")
                or name.startswith("SSHPILOT_DAEMON_ASKPASS_")
            ):
                env.pop(name, None)
        # Headless OpenSSH children have no TTY: every prompt must reach the
        # broker (REQUIRE=force), never fall back to a missing terminal.
        env["SSH_ASKPASS"] = str(self._askpass_helper_path)
        env.update(self._askpass_launch_env)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = env.get("DISPLAY") or fallback_display(":sshpilot-daemon")
        env["SSHPILOT_DAEMON_ASKPASS_SOCKET"] = self._askpass_address
        env[ASKPASS_TOKEN_VARIABLE] = token
        append_askpass_log(
            f"ASKPASS: daemon broker ready for operation scope={scope_id}"
        )
        return argv, env

    @staticmethod
    def _target_identity(target: str) -> tuple[str, str]:
        """Best-effort ``(hostname, username)`` from a launch target.

        Headless operation callers pass the OpenSSH target as ``argv[-1]``
        (e.g. ``alice@example.com`` for ssh-copy-id). When the caller supplies
        no explicit hostname/username, this derives safe display values from
        the target so typed prompts can be constructed. The target may be
        ``user@host[:port]``, ``host[:port]``, an IPv6 bracket form, a remote
        command, or a local path — the result is sanitized to a non-empty
        display string, never validated OpenSSH config.
        """

        raw = str(target or "").split("/", 1)[0]
        if "@" in raw:
            user, _, host_part = raw.rpartition("@")
        else:
            user = ""
            host_part = raw
        if host_part.startswith("[") and "]" in host_part:
            hostname = host_part[1:].split("]", 1)[0]
        elif host_part.count(":") == 1 and host_part.rsplit(":", 1)[1].isdigit():
            hostname = host_part.rsplit(":", 1)[0]
        else:
            hostname = host_part
        cleaned = "".join(
            char for char in hostname if char == "\t" or ord(char) >= 0x20
        ).strip()
        if not cleaned or len(cleaned) > 255:
            # Last resort: a fixed safe display value. An empty or over-long
            # value would fail prompt-model validation and the askpass worker
            # would silently drop the interaction again.
            return "unknown", user
        return cleaned, user

    @staticmethod
    def _strict_host_key_mode(
        argv: Sequence[str],
        effective: dict[str, str],
    ) -> str:
        """Resolve StrictHostKeyChecking; default matches Preferences (accept-new).

        OpenSSH keeps the first obtained value for each option, so scan argv
        left-to-right and stop at the first StrictHostKeyChecking=.
        """

        index = 0
        end = len(argv) - 1
        found: Optional[str] = None
        while index < end and found is None:
            argument = argv[index]
            if argument == "-o" and index + 1 < end:
                value = argv[index + 1]
                if value.startswith("StrictHostKeyChecking="):
                    found = value.split("=", 1)[1]
                index += 2
                continue
            if argument.startswith("-o") and len(argument) > 2:
                value = argument[2:]
                if value.startswith("StrictHostKeyChecking="):
                    found = value.split("=", 1)[1]
            index += 1
        raw = found or effective.get("stricthostkeychecking") or "accept-new"
        mode = str(raw).strip().lower()
        if mode == "off":
            return "no"
        if mode in {"accept-new", "yes", "no", "ask"}:
            return mode
        return "accept-new"

    @staticmethod
    def _broker_option_prefixes(options: Sequence[str]) -> tuple[str, ...]:
        """Option name prefixes we insert — only those are stripped from argv."""

        prefixes: list[str] = []
        index = 0
        while index < len(options):
            if options[index] == "-o" and index + 1 < len(options):
                value = options[index + 1]
                if "=" in value:
                    prefixes.append(value.split("=", 1)[0] + "=")
                index += 2
                continue
            index += 1
        return tuple(prefixes)

    @classmethod
    def _with_broker_options(
        cls,
        argv: Sequence[str],
        options: Sequence[str],
    ) -> tuple[str, ...]:
        if len(argv) < 2:
            raise ValueError("SSH launch argv is incomplete")
        prefixes = cls._broker_option_prefixes(options)
        target = argv[-1]
        head: list[str] = []
        index = 0
        end = len(argv) - 1
        while index < end:
            argument = argv[index]
            if argument == "-o" and index + 1 < end:
                value = argv[index + 1]
                if any(value.startswith(prefix) for prefix in prefixes):
                    index += 2
                    continue
                head.extend((argument, value))
                index += 2
                continue
            if argument.startswith("-o") and len(argument) > 2:
                value = argument[2:]
                if any(value.startswith(prefix) for prefix in prefixes):
                    index += 1
                    continue
            head.append(argument)
            index += 1
        insert_at = 1
        if len(head) >= 3 and head[1] == "-F":
            insert_at = 3
        return tuple((*head[:insert_at], *options, *head[insert_at:], target))

    def _effective_ssh_config(
        self,
        argv: Sequence[str],
        environment: Optional[dict[str, str]] = None,
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        for key, value in self._ssh_g_lines(argv[:-1], argv[-1], environment):
            if key not in result:
                result[key] = value
        return result

    def _ssh_g_lines(
        self,
        options: Sequence[str],
        target: str,
        environment: Optional[dict[str, str]] = None,
    ) -> list[tuple[str, str]]:
        """``ssh -G`` for *target* as ``(lowercase key, value)`` lines."""

        # ``ssh … -s <host> sftp`` (and any pre-host ``-s``) must not be fed to
        # ``ssh -G`` — OpenSSH treats ``-s`` as a subsystem request and the
        # probe can hang instead of dumping config.
        probe = tuple(argument for argument in options if argument != "-s")
        try:
            # Probe with the same sanitized environment as the SSH child.
            # Only the broker-private askpass variables are added later.
            probe_env = dict(environment or os.environ)
            completed = subprocess.run(
                (*probe, "-G", target),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=5,
                text=True,
                env=probe_env,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        lines: list[tuple[str, str]] = []
        for line in completed.stdout.splitlines():
            key, separator, value = line.partition(" ")
            if separator and key:
                lines.append((key.lower(), value.strip()))
        return lines

    @staticmethod
    def _probe_fields(argv: Sequence[str], environment: Mapping[str, str]) -> dict:
        options, target = _ssh_options_and_destination(argv)
        if not target:
            return {}
        return {
            "probe_argv": options,
            "probe_target": target,
            "probe_env": dict(environment),
        }

    def _full_key_path(self, token: str, cut: str) -> str:
        """The key file a cut passphrase prompt names, or *cut* itself.

        OpenSSH prints only the first 100 characters of the key path, so a
        longer path would be looked up (and remembered) under the wrong name
        and saved passphrases never autofill. ``ssh -G`` lists the launch's
        key files; exactly one must start with the cut text.
        """

        with self._condition:
            context = self._askpass_contexts.get(token)
            if context is None or not context.probe_target:
                return cut
            options = context.probe_argv
            target = context.probe_target
            environment = context.probe_env
        prefix = cut.replace("\\", "/")
        matches = set()
        for key, value in self._ssh_g_lines(options, target, environment):
            if key != "identityfile":
                continue
            path = os.path.expanduser(value)
            spelled = path.replace("\\", "/")
            if len(spelled) > len(prefix) and spelled.startswith(prefix):
                matches.add(path)
        if len(matches) == 1:
            return matches.pop()
        return cut

    @staticmethod
    def _parse_host_key_askpass_prompt(
        raw_prompt: str,
        *,
        hostname: str,
        port: int,
    ) -> Optional[HostKeyPrompt]:
        """Build a typed host-key prompt from OpenSSH askpass text."""

        fingerprint_match = re.search(r"(SHA256:[A-Za-z0-9+/=]+)", raw_prompt)
        if fingerprint_match is None:
            return None
        fingerprint = fingerprint_match.group(1)
        if len(fingerprint) > 128:
            return None
        type_match = re.search(
            r"\b(ED25519|ECDSA|RSA|DSA)\b(?:\s+key)?\s+fingerprint",
            raw_prompt,
            flags=re.IGNORECASE,
        )
        raw_type = (type_match.group(1) if type_match else "UNKNOWN").upper()
        key_type = {
            "ED25519": "ssh-ed25519",
            "ECDSA": "ecdsa-sha2-nistp256",
            "RSA": "ssh-rsa",
            "DSA": "ssh-dss",
        }.get(raw_type, raw_type.lower())
        upper = raw_prompt.upper()
        if (
            "IDENTIFICATION HAS CHANGED" in upper
            or "HOST KEY VERIFICATION FAILED" in upper
            or "OFFENDING" in upper
        ):
            status = HostKeyStatus.CHANGED
        else:
            status = HostKeyStatus.UNKNOWN
        host = hostname
        host_match = re.search(
            r"authenticity of host ['\[]([^'\]\s]+)",
            raw_prompt,
            flags=re.IGNORECASE,
        )
        if host_match is not None:
            host = host_match.group(1).strip("[]")
        try:
            return HostKeyPrompt(
                hostname=host or hostname or "unknown",
                port=port,
                key_type=key_type,
                fingerprint=fingerprint,
                status=status,
            )
        except (TypeError, ValueError):
            return None

    def _resolve_host_key_askpass(
        self,
        token: str,
        raw_prompt: str,
        *,
        helper_transport: Optional[socket.socket] = None,
    ) -> Optional[bytearray]:
        """Answer OpenSSH host-key askpass via HOST_KEY_CONFIRMATION."""

        with self._condition:
            context = self._askpass_contexts.get(token)
            if context is None or context.closed or self._closed:
                return None
            session_id = context.session_id
            connection_id = context.connection_id
            hostname = context.hostname
            port = context.port
            if context.interaction_mode is ExecutionInteractionMode.AUTOFILL_ONLY:
                return None
        prompt = self._parse_host_key_askpass_prompt(
            raw_prompt,
            hostname=hostname,
            port=port,
        )
        if prompt is None:
            logger.warning(
                "askpass host-key prompt could not be parsed prompt=%r",
                raw_prompt[:200],
            )
            append_askpass_log(
                f"ASKPASS: host-key prompt unparsed prompt={raw_prompt[:200]!r}"
            )
            return None
        append_askpass_log(
            f"ASKPASS: host-key confirmation for {hostname}:{port} "
            f"status={getattr(prompt.status, 'name', prompt.status)}"
        )
        interaction = self.create(
            session_id=session_id,
            connection_id=connection_id,
            interaction_type=InteractionType.HOST_KEY_CONFIRMATION,
            prompt=prompt,
        )
        result = self.wait_for_result(
            interaction.id,
            cancel_check=(
                None
                if helper_transport is None
                else lambda: self._transport_is_closed(helper_transport)
            ),
        )
        if result is None or not isinstance(result.decision, HostKeyDecision):
            append_askpass_log("ASKPASS: host-key confirmation cancelled or failed")
            if result is not None:
                result.clear()
            return None
        decision = result.decision
        result.clear()
        if decision is HostKeyDecision.REJECT:
            append_askpass_log("ASKPASS: host-key rejected by user")
            return None
        # CHANGED keys: dialog only offers Reject; refuse accept paths defensively.
        if prompt.status is not HostKeyStatus.UNKNOWN:
            append_askpass_log("ASKPASS: host-key accept refused (non-UNKNOWN status)")
            return None
        append_askpass_log("ASKPASS: host-key accepted")
        # OpenSSH askpass expects a yes/no line; helper appends the newline.
        return bytearray(b"yes")

    def create(
        self,
        *,
        session_id: SessionId,
        connection_id: ConnectionId,
        interaction_type: InteractionType,
        prompt: InteractionPrompt,
        attempt: int = 1,
        timeout: Optional[float] = None,
    ) -> InteractionSummary:
        duration = timeout
        if duration is None:
            duration = (
                self._host_key_timeout
                if interaction_type is InteractionType.HOST_KEY_CONFIRMATION
                else self._presence_timeout
                if interaction_type is InteractionType.SECURITY_KEY_PRESENCE
                else self._secret_timeout
            )
        if duration <= 0:
            raise ValueError("interaction timeout must be positive")
        now = datetime.now(timezone.utc)
        summary = InteractionSummary(
            id=new_interaction_id(),
            session_id=session_id,
            connection_id=connection_id,
            type=interaction_type,
            state=InteractionState.PENDING,
            created_at=now,
            expires_at=now + timedelta(seconds=duration),
            attempt=attempt,
            prompt=prompt,
        )
        with self._condition:
            self._require_open_locked()
            self._records[summary.id] = _InteractionRecord(
                summary=summary,
                deadline=monotonic() + duration,
            )
            self._condition.notify_all()
        self._publish(EventType.INTERACTION_CREATED, summary)
        with log_context(
            interaction=summary.id,
            session=summary.session_id,
            connection=summary.connection_id,
        ):
            logger.info("interaction created type=%s", summary.type.value)
        return summary

    def request_client_secret(
        self,
        *,
        owner_client_id: ClientId,
        session_id: SessionId,
        connection_id: ConnectionId,
        interaction_type: InteractionType,
        prompt: InteractionPrompt,
        timeout: Optional[float] = None,
    ) -> Optional[bytearray]:
        """Collect one secret for a daemon-owned non-process operation."""
        result, _state = self._request_client_secret_result(
            owner_client_id=owner_client_id,
            session_id=session_id,
            connection_id=connection_id,
            interaction_type=interaction_type,
            prompt=prompt,
            timeout=timeout,
        )
        return None if result is None else result.secret

    def request_client_secret_with_remember(
        self,
        *,
        owner_client_id: ClientId,
        session_id: SessionId,
        connection_id: ConnectionId,
        interaction_type: InteractionType,
        prompt: InteractionPrompt,
        timeout: Optional[float] = None,
    ) -> tuple[Optional[bytearray], RememberPolicy]:
        """Like :meth:`request_client_secret`, but also reports the
        ``remember_policy`` the client attached to its response (e.g. a
        "remember this" checkbox) — needed by callers that offer to persist
        the secret without a second prompt."""
        result, _state = self._request_client_secret_result(
            owner_client_id=owner_client_id,
            session_id=session_id,
            connection_id=connection_id,
            interaction_type=interaction_type,
            prompt=prompt,
            timeout=timeout,
        )
        if result is None:
            return None, RememberPolicy.DO_NOT_STORE
        return result.secret, result.remember_policy

    def request_client_secret_with_status(
        self,
        *,
        owner_client_id: ClientId,
        session_id: SessionId,
        connection_id: ConnectionId,
        interaction_type: InteractionType,
        prompt: InteractionPrompt,
        timeout: Optional[float] = None,
    ) -> tuple[Optional[bytearray], InteractionState]:
        """Like :meth:`request_client_secret`, but also reports the
        interaction's final :class:`InteractionState`. Callers that need to
        tell an explicit user cancellation apart from a timed-out prompt
        (rather than collapsing both into a bare ``None``) should use this
        instead of :meth:`request_client_secret`."""
        result, state = self._request_client_secret_result(
            owner_client_id=owner_client_id,
            session_id=session_id,
            connection_id=connection_id,
            interaction_type=interaction_type,
            prompt=prompt,
            timeout=timeout,
        )
        return (None if result is None else result.secret), state

    def _request_client_secret_result(
        self,
        *,
        owner_client_id: ClientId,
        session_id: SessionId,
        connection_id: ConnectionId,
        interaction_type: InteractionType,
        prompt: InteractionPrompt,
        timeout: Optional[float] = None,
    ) -> tuple[Optional[InteractionResult], InteractionState]:
        """Run one direct-scope interaction and return its raw result plus
        its final :class:`InteractionState`.

        Registering ``owner_client_id`` as the session's direct scope owner
        (via ``_direct_scope_owners``) is what makes the server actually
        forward this interaction's events to that client — see
        ``DaemonServer._client_can_interact``. A session id with no
        registered owner and no recognized prefix (sftp-/forward-/
        operation-/transfer-/key-operation-) is invisible to every client, so
        skipping this registration (calling ``create()`` +
        ``wait_for_result()`` directly, as every secret-backend caller used
        to) means the interaction is created but nobody is ever notified —
        it silently expires at its timeout with no dialog ever shown.
        The caller owns clearing ``result.secret``.
        """
        with self._condition:
            self._require_open_locked()
            if session_id in self._direct_scope_owners:
                raise ValueError("protected interaction scope is already active")
            self._direct_scope_owners[session_id] = owner_client_id
        result: Optional[InteractionResult] = None
        state = InteractionState.CANCELLED
        try:
            summary = self.create(
                session_id=session_id,
                connection_id=connection_id,
                interaction_type=interaction_type,
                prompt=prompt,
                attempt=1,
                timeout=timeout,
            )
            result, state = self._wait_for_result_with_state(summary.id)
            if result is None or result.secret is None:
                return None, state
            return result, state
        finally:
            with self._condition:
                self._direct_scope_owners.pop(session_id, None)
            self.cancel_session(session_id)

    def list(self, client_id: ClientId) -> List[InteractionSummary]:
        with self._condition:
            return [
                record.summary
                for record in self._records.values()
                if self._visible_locked(record, client_id)
            ]

    def get(
        self,
        interaction_id: InteractionId,
        client_id: ClientId,
    ) -> InteractionSummary:
        with self._condition:
            record = self._record_locked(interaction_id)
            self._require_visible_locked(record, client_id)
            return record.summary

    def claim(
        self,
        interaction_id: InteractionId,
        client_id: ClientId,
    ) -> InteractionClaim:
        changed: Optional[InteractionSummary] = None
        with self._condition:
            record = self._record_locked(interaction_id)
            self._require_pending_locked(record)
            self._require_visible_locked(record, client_id)
            existing = record.summary.responder_client_id
            if existing is not None and existing != client_id:
                raise self._error(
                    ErrorCode.INTERACTION_CLAIM_CONFLICT,
                    "Another client owns this interaction",
                    record,
                    retryable=True,
                )
            if existing is None:
                record.claim_nonce = secrets.token_hex(16)
                changed = self._replace_summary(
                    record,
                    state=InteractionState.CLAIMED,
                    responder_client_id=client_id,
                )
            assert record.claim_nonce is not None
            claim = InteractionClaim(
                interaction_id=interaction_id,
                responder_client_id=client_id,
                nonce=record.claim_nonce,
                expires_at=record.summary.expires_at,
            )
        if changed is not None:
            self._publish(EventType.INTERACTION_STATE_CHANGED, changed)
            with log_context(
                interaction=changed.id,
                session=changed.session_id,
                connection=changed.connection_id,
                client=client_id,
            ):
                logger.info("interaction claimed")
        return claim

    def release(self, interaction_id: InteractionId, client_id: ClientId) -> None:
        changed: Optional[InteractionSummary] = None
        with self._condition:
            record = self._record_locked(interaction_id)
            self._require_pending_locked(record)
            if record.summary.responder_client_id not in (None, client_id):
                raise self._unauthorised(record)
            if record.awaiting_secret:
                raise self._error(
                    ErrorCode.INTERACTION_SECRET_EXPECTED,
                    "A secret response is already reserved",
                    record,
                )
            if record.summary.responder_client_id is not None:
                record.claim_nonce = None
                changed = self._replace_summary(
                    record,
                    state=InteractionState.PENDING,
                    responder_client_id=None,
                )
        if changed is not None:
            self._publish(EventType.INTERACTION_STATE_CHANGED, changed)

    def respond(
        self,
        request: InteractionDecisionRequest,
        client_id: ClientId,
    ) -> None:
        publish: Optional[InteractionSummary] = None
        with self._condition:
            record = self._record_locked(request.interaction_id)
            self._require_pending_locked(record)
            self._require_responder_locked(record, client_id)
            if record.summary.type is InteractionType.HOST_KEY_CONFIRMATION:
                decision = request.host_key_decision
                if decision is None:
                    raise self._invalid_decision(record)
                if request.remember_policy is not RememberPolicy.DO_NOT_STORE:
                    raise self._invalid_decision(record)
                record.result = InteractionResult(
                    decision=decision,
                    remember_policy=RememberPolicy.DO_NOT_STORE,
                )
                publish = self._finish_locked(record, InteractionState.ANSWERED)
            else:
                decision = request.secret_decision
                if decision is None:
                    raise self._invalid_decision(record)
                if (
                    record.summary.type is InteractionType.SECURITY_KEY_PRESENCE
                    and decision is SecretDecision.SUBMIT
                ):
                    raise self._invalid_decision(record)
                if decision is SecretDecision.CANCEL:
                    record.result = InteractionResult(
                        decision=decision,
                        remember_policy=RememberPolicy.DO_NOT_STORE,
                    )
                    publish = self._finish_locked(
                        record,
                        InteractionState.CANCELLED,
                    )
                elif record.awaiting_secret:
                    raise self._error(
                        ErrorCode.INTERACTION_SECRET_DUPLICATE,
                        "A secret response is already reserved",
                        record,
                    )
                else:
                    record.awaiting_secret = True
                    record.result = InteractionResult(
                        decision=decision,
                        remember_policy=request.remember_policy,
                    )
            self._condition.notify_all()
        if publish is not None:
            self._publish(EventType.INTERACTION_STATE_CHANGED, publish)

    def submit_secret(self, frame: SecretFrame, client_id: ClientId) -> None:
        publish: Optional[InteractionSummary] = None
        try:
            with self._condition:
                record = self._record_locked(frame.interaction_id)
                self._require_pending_locked(record)
                self._require_responder_locked(record, client_id)
                if record.summary.type not in _SECRET_TYPES or not record.awaiting_secret:
                    raise self._error(
                        ErrorCode.INTERACTION_SECRET_EXPECTED,
                        "This interaction is not awaiting a secret",
                        record,
                    )
                if (
                    record.claim_nonce is None
                    or bytes.fromhex(record.claim_nonce) != frame.nonce
                ):
                    raise self._unauthorised(record)
                if record.result is None or record.result.secret is not None:
                    raise self._error(
                        ErrorCode.INTERACTION_SECRET_DUPLICATE,
                        "The secret response has already been supplied",
                        record,
                    )
                record.result.secret = bytearray(frame.secret)
                publish = self._finish_locked(record, InteractionState.ANSWERED)
                self._condition.notify_all()
        finally:
            frame.clear()
        if publish is not None:
            self._publish(EventType.INTERACTION_STATE_CHANGED, publish)

    def classify_startup_failure(self, session_id: SessionId) -> ErrorCode:
        """Map a failed auth-gate wait to a stable error code.

        The session runtime calls this holding its own lock, while claim(),
        list() and respond() hold this broker's lock and then ask the runtime
        whether a client may see a prompt. Waiting here for that lock could
        deadlock the daemon (two hosts failing and prompting at once), so the
        wait is bounded and a timeout reads as a plain startup failure.
        """

        if not self._condition.acquire(timeout=_CLASSIFY_LOCK_TIMEOUT):
            return ErrorCode.SESSION_STARTUP_FAILED
        try:
            for record in reversed(list(self._records.values())):
                if record.summary.session_id != session_id:
                    continue
                if record.summary.state is InteractionState.CANCELLED:
                    return ErrorCode.OPERATION_CANCELLED
                if record.summary.state is InteractionState.EXPIRED:
                    return ErrorCode.SESSION_STARTUP_FAILED
        finally:
            self._condition.release()
        return ErrorCode.SESSION_STARTUP_FAILED

    def mark_authenticated(self, session_id: SessionId) -> None:
        """Commit credentials explicitly marked for storage after login.

        A session id can own more than one askpass context: privileged file
        access borrows the SFTP session's id and opens a second context for
        its own SSH child. Committing only the first match would leave the
        borrower's pending secrets on the second context, where
        ``cancel_session`` later discards them. Drain every open context for
        the id; each context still has its own single commit point.
        """

        for context in self._contexts_for_session(session_id):
            self._store_authenticated_secrets(context.token)
            self._harden_known_hosts_permissions(context)

    def _contexts_for_session(
        self, session_id: SessionId
    ) -> tuple[_AskpassContext, ...]:
        with self._condition:
            return tuple(
                context
                for context in self._askpass_contexts.values()
                if context.session_id == session_id and not context.closed
            )

    @staticmethod
    def _known_hosts_paths(effective: dict[str, str]) -> tuple[Path, ...]:
        raw = effective.get("userknownhostsfile", "~/.ssh/known_hosts")
        paths = tuple(
            Path(item).expanduser()
            for item in raw.split()
            if item and item.lower() != "none"
        )
        return paths or (Path("~/.ssh/known_hosts").expanduser(),)

    @staticmethod
    def _harden_known_hosts_permissions(context: _AskpassContext) -> None:
        """Keep OpenSSH-owned known_hosts files private after acceptance."""

        for path in context.user_known_hosts_paths:
            try:
                if path.is_file() and not path.is_symlink():
                    path.chmod(0o600)
            except OSError:
                logger.warning(
                    "Could not harden OpenSSH known_hosts permissions path=%s",
                    path,
                )

    def _context_for_session(self, session_id: SessionId) -> Optional[_AskpassContext]:
        with self._condition:
            for context in self._askpass_contexts.values():
                if context.session_id == session_id and not context.closed:
                    return context
        return None

    def _mark_context_cancelled(
        self, token: str, helper_transport: Optional[socket.socket] = None
    ) -> None:
        """Record that the user dismissed a prompt for this SSH child.

        An askpass helper that declines is indistinguishable to OpenSSH from a
        wrong answer, so it re-prompts until NumberOfPasswordPrompts is spent
        (three keyboard-interactive rounds, and one round can carry several
        questions). Without this flag every Cancel is answered by an identical
        replacement dialog a few milliseconds later, which reads as a prompt
        that cannot be dismissed at all (issue #1236).

        Declining those retries is not enough for the server: each one is an
        empty answer, so one Cancel reaches it as three failed logins, enough
        to trip a rate limit or a ban. The child that asked is therefore
        ended here, while its helper is still waiting and can be traced back
        to it. Where it cannot be traced (an older helper, an unreadable
        process table) the flag still keeps the retries silent.
        """
        with self._condition:
            context = self._askpass_contexts.get(token)
            first = context is not None and not context.cancelled
            if context is not None:
                context.cancelled = True
            helper_pid = self._askpass_helper_pids.get(helper_transport)
        if not first or helper_pid is None:
            return
        # Only the child launched for this prompt (its token) is ended.
        ended = terminate_owned_ancestor(helper_pid, token=token)
        append_askpass_log(
            "ASKPASS: prompt cancelled; "
            + ("ended the connection" if ended else "connection left to end")
        )

    def _context_cancelled(self, token: str) -> bool:
        with self._condition:
            context = self._askpass_contexts.get(token)
            return context is not None and context.cancelled

    def _was_cancelled(self, interaction_id: InteractionId) -> bool:
        """True when this interaction ended in ``CANCELLED``.

        Read after the wait returns, so an unanswered prompt (``EXPIRED``,
        ``FAILED``) is not mistaken for a user refusal. A record already
        evicted from the completed ring counts as not cancelled.
        """
        with self._condition:
            record = self._records.get(interaction_id)
            return (
                record is not None
                and record.summary.state is InteractionState.CANCELLED
            )

    def wait_for_result(
        self,
        interaction_id: InteractionId,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Optional[InteractionResult]:
        result, _state = self._wait_for_result_with_state(
            interaction_id, cancel_check=cancel_check
        )
        return result

    def _wait_for_result_with_state(
        self,
        interaction_id: InteractionId,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> tuple[Optional[InteractionResult], InteractionState]:
        """Like :meth:`wait_for_result`, but also returns the interaction's
        final state so callers can distinguish ``CANCELLED`` from
        ``EXPIRED`` instead of both collapsing to ``None``."""
        changed_summary: Optional[InteractionSummary] = None
        with self._condition:
            record = self._record_locked(interaction_id)
            while record.summary.state not in _FINAL_STATES and not self._closed:
                if cancel_check is not None and cancel_check():
                    self._clear_result_locked(record)
                    changed_summary = self._finish_locked(
                        record,
                        InteractionState.CANCELLED,
                    )
                    self._condition.notify_all()
                    break
                remaining = record.deadline - monotonic()
                if remaining <= 0:
                    self._clear_result_locked(record)
                    changed_summary = self._finish_locked(
                        record,
                        InteractionState.EXPIRED,
                    )
                    self._condition.notify_all()
                    break
                self._condition.wait(
                    min(remaining, 0.1)
                    if cancel_check is not None
                    else remaining
                )
            if record.summary.state is InteractionState.EXPIRED:
                result = None
            elif record.summary.state in {
                InteractionState.CANCELLED,
                InteractionState.FAILED,
            }:
                result = None
            elif record.result_taken or record.result is None:
                result = None
            else:
                record.result_taken = True
                result = record.result
                record.result = None
            final_state = record.summary.state
        if changed_summary is not None:
            self._publish(EventType.INTERACTION_STATE_CHANGED, changed_summary)
        return result, final_state

    @staticmethod
    def _transport_is_closed(transport: socket.socket) -> bool:
        timeout = transport.gettimeout()
        try:
            transport.setblocking(False)
            return transport.recv(1, socket.MSG_PEEK) == b""
        except BlockingIOError:
            return False
        except OSError:
            return True
        finally:
            try:
                transport.settimeout(timeout)
            except OSError:
                pass

    def _transport_cancel_check(
        self,
        helper_transport: Optional[socket.socket],
    ) -> tuple[Optional[Callable[[], bool]], List[bool]]:
        """Cancel-check for a helper socket plus a flag recording whether it fired.

        A prompt cancelled because the askpass helper went away is OpenSSH
        tearing the prompt down, not the user pressing Cancel — only the latter
        may suppress this SSH child's remaining prompts.
        """
        fired: List[bool] = [False]
        if helper_transport is None:
            return None, fired

        def _check() -> bool:
            if self._transport_is_closed(helper_transport):
                fired[0] = True
                return True
            return False

        return _check, fired

    def cancel(
        self,
        interaction_id: InteractionId,
        *,
        client_id: Optional[ClientId] = None,
    ) -> None:
        publish: Optional[InteractionSummary] = None
        with self._condition:
            record = self._record_locked(interaction_id)
            if client_id is not None:
                self._require_responder_locked(record, client_id)
            if record.summary.state in _FINAL_STATES:
                return
            self._clear_result_locked(record)
            publish = self._finish_locked(record, InteractionState.CANCELLED)
            self._condition.notify_all()
        self._publish(EventType.INTERACTION_STATE_CHANGED, publish)

    def disconnect_client(self, client_id: ClientId) -> None:
        changed: list[InteractionSummary] = []
        direct_scopes: tuple[SessionId, ...] = ()
        with self._condition:
            direct_scopes = tuple(
                scope
                for scope, owner in self._direct_scope_owners.items()
                if owner == client_id
            )
            for scope in direct_scopes:
                self._direct_scope_owners.pop(scope, None)
            for record in tuple(self._records.values()):
                if (
                    record.summary.responder_client_id == client_id
                    and record.summary.state not in _FINAL_STATES
                ):
                    if record.awaiting_secret:
                        record.awaiting_secret = False
                        self._clear_result_locked(record)
                    record.claim_nonce = None
                    changed.append(
                        self._replace_summary(
                            record,
                            state=InteractionState.PENDING,
                            responder_client_id=None,
                        )
                    )
            self._condition.notify_all()
        for summary in changed:
            self._publish(EventType.INTERACTION_STATE_CHANGED, summary)
        for scope in direct_scopes:
            self.cancel_session(scope)

    def cancel_session(self, session_id: SessionId) -> None:
        changed: list[InteractionSummary] = []
        with self._condition:
            for token, context in tuple(self._askpass_contexts.items()):
                if context.session_id == session_id:
                    self._clear_context_locked(context)
                    del self._askpass_contexts[token]
            for record in tuple(self._records.values()):
                if (
                    record.summary.session_id == session_id
                    and record.summary.state not in _FINAL_STATES
                ):
                    self._clear_result_locked(record)
                    changed.append(
                        self._finish_locked(record, InteractionState.CANCELLED)
                    )
            self._condition.notify_all()
        for summary in changed:
            self._publish(EventType.INTERACTION_STATE_CHANGED, summary)

    def _clear_context_locked(self, context: _AskpassContext) -> None:
        context.closed = True
        if context.confirmation_secret is not None:
            context.confirmation_secret[:] = b"\0" * len(
                context.confirmation_secret
            )
            context.confirmation_secret.clear()
            context.confirmation_secret = None
        unreported = [
            pending
            for pending in context.pending_remember
            if not pending.loss_reported
        ]
        if unreported:
            # The user asked to remember these, but ``mark_authenticated``
            # never ran for this session, so they were never committed. Say so
            # — otherwise a credential the user explicitly chose to save is
            # discarded without a trace anywhere in the logs.
            logger.warning(
                "Remembered credentials discarded unstored count=%d types=%s "
                "connection=%s session=%s target=%s@%s: the session never "
                "reported successful authentication",
                len(unreported),
                ",".join(
                    sorted({pending.interaction_type.value for pending in unreported})
                ),
                context.connection_id,
                context.session_id,
                context.username or "unknown",
                context.hostname,
            )
        for pending in context.pending_remember:
            pending.clear()
        context.pending_remember.clear()
        for name in (
            context.control_path,
            str(self._private_dir / f"k-{context.session_id[-12:]}"),
        ):
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def close(self, timeout: float = 2.0) -> None:
        changed: list[InteractionSummary] = []
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._direct_scope_owners.clear()
            for value in self._session_secrets.values():
                value[:] = b"\0" * len(value)
            self._session_secrets.clear()
            contexts = tuple(self._askpass_contexts.values())
            self._askpass_contexts.clear()
            for context in contexts:
                self._clear_context_locked(context)
            for record in tuple(self._records.values()):
                if record.summary.state not in _FINAL_STATES:
                    self._clear_result_locked(record)
                    changed.append(
                        self._finish_locked(record, InteractionState.CANCELLED)
                    )
            transports = tuple(self._askpass_transports)
            self._condition.notify_all()
        try:
            self._askpass_listener.close()
        except OSError:
            pass
        for transport in transports:
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                transport.close()
            except OSError:
                pass
        shutdown_deadline = monotonic() + max(0.0, timeout)
        for _worker in self._askpass_workers:
            while True:
                remaining = shutdown_deadline - monotonic()
                if remaining <= 0:
                    break
                try:
                    self._askpass_queue.put(None, timeout=min(0.05, remaining))
                    break
                except queue.Full:
                    continue
        for summary in changed:
            self._publish(EventType.INTERACTION_STATE_CHANGED, summary)
        if threading.current_thread() is not self._scheduler:
            self._scheduler.join(max(0.0, shutdown_deadline - monotonic()))
        for thread in (
            self._askpass_acceptor,
            *self._askpass_workers,
        ):
            if threading.current_thread() is not thread:
                thread.join(max(0.0, shutdown_deadline - monotonic()))
        self._publisher.close()
        shutil.rmtree(self._private_dir, ignore_errors=True)

    def _write_helper_launcher(self) -> None:
        if transport_endpoint.USES_TCP_ENDPOINT:
            self._write_windows_helper_launcher()
            return
        if getattr(sys, "frozen", False):
            # sys.executable is this application's own binary in a frozen
            # (PyInstaller) build, not a Python interpreter: a shebang of
            # "#!{sys.executable}" followed by inlined Python source (the
            # non-frozen branch below) would make OpenSSH's exec of this
            # script just relaunch the GUI instead of running the askpass
            # helper. Route through /bin/sh so the interpreter-argument
            # splitting is portable, and re-invoke this binary with the
            # internal dispatch flag handled in run.py — the daemon's own
            # source tree is already inside the bundle, so nothing needs
            # inlining here.
            source = (
                "#!/bin/sh\n"
                f'exec "{sys.executable}" --internal-askpass "$@"\n'
            )
        else:
            # Inline the helper module so the OpenSSH askpass child does not
            # depend on PYTHONPATH or an installed sshpilot package (ssh may
            # spawn with a reduced environment; import failures look like
            # missing secrets).
            source = f"#!{sys.executable}\n" + _inline_helper_source()
        descriptor = os.open(
            self._askpass_helper_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o700,
        )
        try:
            os.write(descriptor, source.encode())
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _write_windows_helper_launcher(self) -> None:
        """Point ``SSH_ASKPASS`` at a real executable for OpenSSH for Windows.

        Never a ``.cmd``: cmd.exe would parse the prompt, and prompt text can
        come from the server (keyboard-interactive), so a ``"`` in it lets
        the rest run as commands. See ``platform/windows/askpass_launcher``.
        A frozen build names its console exe, which ``run.py`` dispatches to
        the helper by :data:`ASKPASS_MODE_VARIABLE`; a source checkout gets
        an ``askpass.exe`` (pip's launcher) that runs the inlined helper with
        ``python -I``, so nothing from the cwd or PYTHON* env vars is
        imported into the process that handles the secret.
        """

        if getattr(sys, "frozen", False):
            self._askpass_helper_path = Path(
                askpass_launcher.frozen_console_executable() or sys.executable
            )
            self._askpass_launch_env = {
                askpass_launcher.ASKPASS_MODE_VARIABLE: askpass_launcher.DAEMON_MODE
            }
            return
        self._askpass_helper_path = self._private_dir / "askpass.exe"
        if askpass_launcher.write_python_launcher_exe(
            str(self._askpass_helper_path), _inline_helper_source()
        ):
            return
        raise RuntimeError(
            "askpass launcher unavailable: pip's console launcher is needed "
            "to run sshPilot from source on Windows"
        )

    def _askpass_accept_main(self) -> None:
        while True:
            with self._condition:
                if self._closed:
                    return
            try:
                transport, _address = self._askpass_listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self._same_user_peer(transport):
                transport.close()
                continue
            with self._condition:
                if self._closed:
                    transport.close()
                    return
                self._askpass_transports.add(transport)
            try:
                self._askpass_queue.put_nowait(transport)
            except queue.Full:
                with self._condition:
                    self._askpass_transports.discard(transport)
                transport.close()

    @staticmethod
    def _same_user_peer(transport: socket.socket) -> bool:
        if transport.family != getattr(socket, "AF_UNIX", None):
            # Loopback TCP (Windows): the per-request broker token decides.
            return True
        if not hasattr(socket, "SO_PEERCRED") or not hasattr(os, "getuid"):
            return True
        try:
            credentials = transport.getsockopt(
                socket.SOL_SOCKET,
                socket.SO_PEERCRED,
                struct.calcsize("3i"),
            )
            _pid, uid, _gid = struct.unpack("3i", credentials)
            return uid == os.getuid()
        except OSError:
            return False

    def _askpass_worker_main(self) -> None:
        while True:
            transport = self._askpass_queue.get()
            if transport is None:
                return
            secret: Optional[bytearray] = None
            try:
                transport.settimeout(
                    max(
                        self._secret_timeout,
                        self._host_key_timeout,
                        self._presence_timeout,
                    )
                    + 5
                )
                request_size = _ASKPASS_LENGTH.unpack(
                    self._receive_exact(transport, _ASKPASS_LENGTH.size)
                )[0]
                if request_size < 1 or request_size > _MAX_ASKPASS_REQUEST:
                    continue
                value = json.loads(
                    self._receive_exact(transport, request_size).decode("utf-8")
                )
                if type(value) is not dict or not (
                    {"token", "prompt"} <= set(value) <= {"token", "prompt", "hint", "pid"}
                ):
                    continue
                token = value["token"]
                prompt = value["prompt"]
                hint = value.get("hint", "")
                helper_pid = value.get("pid")
                if type(helper_pid) is int and helper_pid > 1:
                    with self._condition:
                        self._askpass_helper_pids[transport] = helper_pid
                if (
                    type(token) is not str
                    or type(prompt) is not str
                    or type(hint) is not str
                    or len(token) > 256
                    or len(prompt) > 4096
                ):
                    continue
                append_askpass_log(
                    f"ASKPASS called with prompt: {prompt[:200]!r} "
                    f"hint={(os.environ.get('SSH_ASKPASS_PROMPT') or '').strip().lower()!r}"
                )
                secret = self._resolve_askpass_secret(
                    token,
                    prompt,
                    hint=hint,
                    helper_transport=transport,
                )
                if secret is None or len(secret) > _MAX_SECRET_SIZE:
                    continue
                transport.sendall(
                    _ASKPASS_LENGTH.pack(len(secret)) + bytes(secret)
                )
            except (
                EOFError,
                OSError,
                UnicodeError,
                ValueError,
                json.JSONDecodeError,
            ):
                pass
            finally:
                if secret is not None:
                    secret[:] = b"\0" * len(secret)
                    secret.clear()
                try:
                    transport.close()
                except OSError:
                    pass
                with self._condition:
                    self._askpass_transports.discard(transport)
                    self._askpass_helper_pids.pop(transport, None)

    @staticmethod
    def _receive_exact(transport: socket.socket, size: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < size:
            chunk = transport.recv(size - len(chunks))
            if not chunk:
                raise EOFError
            chunks.extend(chunk)
        return bytes(chunks)

    def _resolve_askpass_secret(
        self,
        token: str,
        raw_prompt: str,
        *,
        hint: str = "",
        helper_transport: Optional[socket.socket] = None,
    ) -> Optional[bytearray]:
        if self._context_cancelled(token):
            # The user already dismissed a prompt for this SSH child. Decline
            # the rest of OpenSSH's retries silently instead of replacing the
            # dialog they just closed; ssh spends its remaining attempts and
            # exits, and classify_startup_failure reports OPERATION_CANCELLED.
            append_askpass_log(
                "ASKPASS: prompt declined; user cancelled this connection"
            )
            return None
        normalized_hint = hint.strip().lower()
        prompt_type = (
            "presence" if normalized_hint == "none"
            else "confirmation" if normalized_hint == "confirm"
            else classify_prompt(raw_prompt)
        )
        if prompt_type == "hostkey":
            return self._resolve_host_key_askpass(
                token,
                raw_prompt,
                helper_transport=helper_transport,
            )
        if prompt_type == "presence":
            return self._resolve_nonstored_askpass(
                token, raw_prompt, presence=True, helper_transport=helper_transport
            )
        if prompt_type == "confirmation":
            return self._resolve_nonstored_askpass(
                token, raw_prompt, presence=False, confirmation=True,
                helper_transport=helper_transport,
            )
        if prompt_type == "password" and (
            self._prompt_names_another_account(token, raw_prompt)
            or self._asked_by_a_hop(helper_transport)
        ):
            # A jump host's own login (the hop's ssh -W inherits this launch's
            # token) or any other account than this connection's: never offer
            # the connection's saved password, nor remember an answer under it.
            append_askpass_log("ASKPASS: password prompt for another account; no autofill")
            return self._resolve_nonstored_askpass(
                token, raw_prompt, presence=False, helper_transport=helper_transport
            )
        if prompt_type not in {"password", "passphrase"}:
            # This deliberately includes unknown prompts: the in-process helper
            # treats them as keyboard-interactive because askpass invocation
            # under REQUIRE=prefer does not reliably fall back to the PTY.
            return self._resolve_nonstored_askpass(
                token, raw_prompt, presence=False, helper_transport=helper_transport
            )
        key_path = self._passphrase_key(raw_prompt) if prompt_type == "passphrase" else ""
        if len(key_path) == OPENSSH_PROMPT_KEY_PATH_WIDTH:
            key_path = self._full_key_path(token, key_path)
        with self._condition:
            context = self._askpass_contexts.get(token)
            if context is None or context.closed or self._closed:
                return None
            if (
                prompt_type == "passphrase"
                and context.confirm_passphrase
                and context.confirmation_secret is not None
                and self._is_passphrase_confirmation_prompt(raw_prompt)
                and context.interaction_mode is ExecutionInteractionMode.INTERACTIVE
            ):
                secret = bytearray(context.confirmation_secret)
                context.confirmation_secret[:] = b"\0" * len(
                    context.confirmation_secret
                )
                context.confirmation_secret.clear()
                context.confirmation_secret = None
                return secret
            attempt_key = f"{prompt_type}:{key_path}"
            attempt = context.attempts.get(attempt_key, 0) + 1
            context.attempts[attempt_key] = attempt
            # Only skip stored autofill after we already *returned* a stored
            # secret for this prompt. A miss/exception must not burn the only
            # autofill chance — secrets may not be ready on the first askpass
            # call (daemon secret init), and OpenSSH will ask again.
            password_barred = (
                prompt_type == "password" and not context.allow_stored_password
            )
            try_stored = (
                context.allow_stored_secrets
                and not password_barred
                and attempt_key not in context.stored_attempted
            )
            interaction_type = (
                InteractionType.PASSWORD
                if prompt_type == "password"
                else InteractionType.PRIVATE_KEY_PASSPHRASE
            )
            session_id = context.session_id
            connection_id = context.connection_id
            hostname = context.hostname
            username = context.username
            port = context.port
            confirmation_required = context.confirm_passphrase
            interaction_mode = context.interaction_mode
            allow_stored_secrets = context.allow_stored_secrets
            if attempt > 1:
                # A repeated prompt proves the previous answer failed, whether
                # or not the next one asks to be remembered.
                retained = []
                for pending in context.pending_remember:
                    if (
                        pending.interaction_type is interaction_type
                        and pending.key == key_path
                    ):
                        pending.clear()
                    else:
                        retained.append(pending)
                context.pending_remember[:] = retained
        stored: Optional[str] = None
        session_key = self._session_secret_key(interaction_type, connection_id, key_path)
        if not try_stored and attempt > 1 and not password_barred:
            # The secret offered for this prompt was refused: if it came from
            # session memory it is wrong now (changed password, other key).
            self._forget_session_secret(session_key)
        if try_stored:
            try:
                if interaction_type is InteractionType.PASSWORD:
                    if self._password_lookup is not None:
                        stored = self._password_lookup(connection_id)
                elif self._passphrase_lookup is not None and key_path:
                    stored = self._passphrase_lookup(key_path)
                elif interaction_type is InteractionType.PRIVATE_KEY_PASSPHRASE:
                    logger.warning(
                        "askpass passphrase: lookup skipped prompt=%r key=%r "
                        "has_lookup=%s",
                        raw_prompt[:200],
                        key_path,
                        self._passphrase_lookup is not None,
                    )
            except Exception:
                logger.exception(
                    "askpass stored-secret lookup failed type=%s key=%r",
                    interaction_type,
                    key_path,
                )
                stored = None
            if not stored:
                stored = self._session_secret(session_key)
            if interaction_type is InteractionType.PRIVATE_KEY_PASSPHRASE:
                logger.info(
                    "askpass passphrase: prompt=%r key=%s stored=%s lookup=%s "
                    "attempt=%s",
                    raw_prompt[:160],
                    key_path or "<none>",
                    bool(stored),
                    self._passphrase_lookup is not None,
                    attempt,
                )
                append_askpass_log(
                    f"ASKPASS: passphrase prompt key={key_path or '<none>'} "
                    f"stored={bool(stored)} lookup={self._passphrase_lookup is not None} "
                    f"attempt={attempt}"
                )
            elif interaction_type is InteractionType.PASSWORD:
                append_askpass_log(
                    f"ASKPASS: password prompt for {username}@{hostname} "
                    f"stored={bool(stored)} attempt={attempt}"
                )
        elif interaction_type is InteractionType.PRIVATE_KEY_PASSPHRASE:
            logger.info(
                "askpass skipped stored passphrase already_offered=true "
                "prompt=%r key=%s attempt=%s",
                raw_prompt[:160],
                key_path or "<none>",
                attempt,
            )
            append_askpass_log(
                f"ASKPASS: passphrase retry (stored already offered) "
                f"key={key_path or '<none>'} attempt={attempt}"
            )
        elif interaction_type is InteractionType.PASSWORD:
            append_askpass_log(
                f"ASKPASS: password retry for {username}@{hostname} attempt={attempt}"
            )
        if stored:
            encoded = stored.encode("utf-8")
            if b"\0" not in encoded and len(encoded) <= _MAX_SECRET_SIZE:
                with self._condition:
                    context = self._askpass_contexts.get(token)
                    if context is not None:
                        context.stored_attempted.add(attempt_key)
                if interaction_type is InteractionType.PASSWORD:
                    append_askpass_log(
                        f"ASKPASS: Returning stored password for {username}@{hostname}"
                    )
                else:
                    append_askpass_log(
                        f"ASKPASS: Returning stored passphrase for {key_path or '<none>'}"
                    )
                return bytearray(encoded)
        if interaction_mode is ExecutionInteractionMode.AUTOFILL_ONLY:
            append_askpass_log(
                f"ASKPASS: no stored {prompt_type}; passive operation declined interaction"
            )
            return None
        if interaction_type is InteractionType.PASSWORD:
            public_prompt: InteractionPrompt = PasswordPrompt(
                username=username or "unknown",
                hostname=hostname,
                port=port,
                attempt=attempt,
                can_remember=self._password_store is not None,
                stored_secret_available=bool(stored),
            )
            append_askpass_log(
                f"ASKPASS: no stored password for {username}@{hostname}; asking user"
            )
        else:
            public_prompt = PassphrasePrompt(
                key_display_name=self._key_display_name(key_path),
                key_fingerprint=None,
                attempt=attempt,
                # Key operations (allow_stored_secrets=False) never authenticate,
                # so nothing would commit a remembered passphrase.
                can_remember=(
                    self._passphrase_store is not None
                    and bool(key_path)
                    and allow_stored_secrets
                ),
                stored_secret_available=bool(stored),
                confirmation_required=confirmation_required,
            )
            append_askpass_log(
                f"ASKPASS: no stored passphrase for {key_path or '<none>'}; asking user"
            )
        interaction = self.create(
            session_id=session_id,
            connection_id=connection_id,
            interaction_type=interaction_type,
            prompt=public_prompt,
            attempt=attempt,
        )
        cancel_check, transport_gone = self._transport_cancel_check(helper_transport)
        result = self.wait_for_result(interaction.id, cancel_check=cancel_check)
        if not transport_gone[0] and self._was_cancelled(interaction.id):
            self._mark_context_cancelled(token, helper_transport)
        if (
            result is None
            or result.decision is not SecretDecision.SUBMIT
            or result.secret is None
        ):
            append_askpass_log("ASKPASS: user cancelled or failed secret prompt")
            if result is not None:
                result.clear()
            return None
        secret = result.secret
        result.secret = None
        if interaction_type is InteractionType.PRIVATE_KEY_PASSPHRASE:
            with self._condition:
                current = self._askpass_contexts.get(token)
                if (
                    current is not None
                    and not current.closed
                    and current.confirm_passphrase
                ):
                    if not secret or b"\n" in secret or b"\r" in secret:
                        # ssh-keygen reads the passphrase only up to a line
                        # break: one at the start set no passphrase at all.
                        # Decline both prompts; the key check then fails it.
                        result.clear()
                        secret[:] = b"\0" * len(secret)
                        secret.clear()
                        current.cancelled = True
                        return None
                    if current.confirmation_secret is not None:
                        current.confirmation_secret[:] = b"\0" * len(
                            current.confirmation_secret
                        )
                        current.confirmation_secret.clear()
                    current.confirmation_secret = bytearray(secret)
        append_askpass_log("ASKPASS: Returning secret from user dialog")
        if result.remember_policy in {
            RememberPolicy.STORE_AFTER_SUCCESS,
            RememberPolicy.REPLACE_STORED_AFTER_SUCCESS,
            RememberPolicy.REMEMBER_FOR_SESSION,
        }:
            with self._condition:
                current = self._askpass_contexts.get(token)
                if current is not None and not current.closed:
                    if current.commit_point_passed:
                        # ``mark_authenticated`` already ran for this session,
                        # and it never runs twice. Nothing will commit this
                        # credential, and we know that now rather than at
                        # teardown — say so while the user is still watching.
                        logger.warning(
                            "Remembered credential cannot be stored type=%s "
                            "connection=%s session=%s target=%s@%s: the session "
                            "reported authentication before the credential was "
                            "entered, so its only commit point has passed",
                            interaction_type.value,
                            current.connection_id,
                            current.session_id,
                            current.username or "unknown",
                            current.hostname,
                        )
                    current.pending_remember.append(
                        _PendingRemember(
                            interaction_type=interaction_type,
                            key=key_path,
                            secret=bytearray(secret),
                            loss_reported=current.commit_point_passed,
                            session_only=(
                                result.remember_policy
                                is RememberPolicy.REMEMBER_FOR_SESSION
                            ),
                        )
                    )
        result.clear()
        return secret

    @staticmethod
    def _session_secret_key(
        interaction_type: InteractionType, connection_id, key_path: str
    ) -> Optional[Tuple[str, str]]:
        if interaction_type is InteractionType.PASSWORD:
            return ("password", str(connection_id))
        if interaction_type is InteractionType.PRIVATE_KEY_PASSPHRASE and key_path:
            return ("passphrase", key_path)
        return None

    def _remember_for_session(self, item: "_PendingRemember", connection_id) -> None:
        key = self._session_secret_key(item.interaction_type, connection_id, item.key)
        try:
            if key is None:
                return
            with self._condition:
                if self._closed:
                    return
                previous = self._session_secrets.pop(key, None)
                if previous is not None:
                    previous[:] = b"\0" * len(previous)
                self._session_secrets[key] = bytearray(item.secret)
            logger.info(
                "Remembering a %s for this daemon session connection=%s",
                item.interaction_type.value,
                connection_id,
            )
        finally:
            item.clear()

    def _session_secret(self, key: Optional[Tuple[str, str]]) -> Optional[str]:
        if key is None:
            return None
        with self._condition:
            value = self._session_secrets.get(key)
            return None if value is None else value.decode("utf-8", "replace")

    def _forget_session_secret(self, key: Optional[Tuple[str, str]]) -> None:
        if key is None:
            return
        with self._condition:
            value = self._session_secrets.pop(key, None)
        if value is not None:
            value[:] = b"\0" * len(value)
            logger.info("Dropped a session-remembered %s after a repeated prompt", key[0])

    def _store_authenticated_secrets(self, token: str) -> None:
        with self._condition:
            context = self._askpass_contexts.get(token)
            if context is None or context.closed:
                return
            pending = tuple(context.pending_remember)
            context.pending_remember.clear()
            # This is this context's commit point. ``mark_authenticated`` may
            # still run again for the same session id when a borrower opened a
            # second context (privileged file access); that drains the other
            # context, not this one a second time.
            context.commit_point_passed = True
            connection_id = context.connection_id
            hostname = context.hostname
            username = context.username
        for item in pending:
            if item.session_only:
                self._remember_for_session(item, connection_id)
                continue
            try:
                value = item.secret.decode("utf-8")
                stored = False
                if item.interaction_type is InteractionType.PASSWORD:
                    if self._password_store is None:
                        raise RuntimeError("no password store is configured")
                    stored = bool(self._password_store(connection_id, value))
                elif self._passphrase_store is None:
                    raise RuntimeError("no passphrase store is configured")
                elif not item.key:
                    raise RuntimeError("the passphrase has no key path")
                else:
                    stored = bool(self._passphrase_store(item.key, value))
                if not stored:
                    raise RuntimeError("credential storage did not commit")
            except Exception:
                logger.warning(
                    "Remembered SSH credential could not be stored type=%s "
                    "connection=%s target=%s@%s key=%s",
                    item.interaction_type.value,
                    connection_id,
                    username or "unknown",
                    hostname,
                    item.key or "<none>",
                    exc_info=True,
                )
            finally:
                item.clear()

    def _resolve_nonstored_askpass(
        self,
        token: str,
        raw_prompt: str,
        *,
        presence: bool,
        confirmation: bool = False,
        helper_transport: Optional[socket.socket],
    ) -> Optional[bytearray]:
        with self._condition:
            context = self._askpass_contexts.get(token)
            if context is None or context.closed or self._closed:
                return None
            if context.interaction_mode is ExecutionInteractionMode.AUTOFILL_ONLY:
                return None
            key = (
                "presence"
                if presence
                else "confirmation"
                if confirmation
                else "interactive"
            )
            attempt = context.attempts.get(key, 0) + 1
            context.attempts[key] = attempt
            interaction_type = (
                InteractionType.SECURITY_KEY_PRESENCE if presence
                else InteractionType.CONFIRMATION if confirmation
                else InteractionType.KEYBOARD_INTERACTIVE
            )
            prompt: InteractionPrompt = (
                PresencePrompt(text=raw_prompt.strip() or "Touch your security key")
                if presence
                else ConfirmationPrompt(
                    text=raw_prompt.strip() or "Confirm SSH operation"
                )
                if confirmation
                else ChallengePrompt(text=raw_prompt.strip() or "Authentication response", attempt=attempt)
            )
            session_id = context.session_id
            connection_id = context.connection_id
        interaction = self.create(
            session_id=session_id,
            connection_id=connection_id,
            interaction_type=interaction_type,
            prompt=prompt,
            attempt=attempt,
        )
        cancel_check, transport_gone = self._transport_cancel_check(helper_transport)
        if presence:
            # Presence is a passive notification.  OpenSSH ends its askpass
            # helper when the hardware operation finishes; no answer frame is
            # required (or meaningful).  Closing the reminder is not a refusal
            # to authenticate, so it never suppresses later prompts.
            self.wait_for_result(interaction.id, cancel_check=cancel_check)
            return None
        result = self.wait_for_result(interaction.id, cancel_check=cancel_check)
        if not transport_gone[0] and self._was_cancelled(interaction.id):
            self._mark_context_cancelled(token, helper_transport)
        if result is None or result.decision is not SecretDecision.SUBMIT or result.secret is None:
            if result is not None:
                result.clear()
            return None
        secret = result.secret
        result.secret = None
        result.clear()
        return secret

    def _asked_by_a_hop(self, helper_transport: Optional[socket.socket]) -> bool:
        """Whether a jump host's ``ssh`` asks. Its prompt says no port, so one
        with the target's user and address reads like the target's own."""
        with self._condition:
            helper_pid = self._askpass_helper_pids.get(helper_transport)
        return asked_for_a_hop(helper_pid)

    def _prompt_names_another_account(self, token: str, raw_prompt: str) -> bool:
        """Whether OpenSSH's prompt names a user@host other than this launch's.

        OpenSSH writes the account into its password prompt ("user@host's
        password: ") and in front of keyboard-interactive prompts
        ("(user@host) Password:"), with the HostName (or HostKeyAlias) it
        connects to. A prompt naming no account is not judged here.
        """
        named = _prompt_account(raw_prompt)
        if named is None:
            return False
        user, host = named
        with self._condition:
            context = self._askpass_contexts.get(token)
            if context is None:
                return False
            known = {(context.username, (context.hostname or "").lower())}
            options, target, environment = (
                context.probe_argv, context.probe_target, context.probe_env
            )
        if (user, host.lower()) in known:
            return False
        effective: dict[str, str] = {}
        if target:
            for key, value in self._ssh_g_lines(options, target, environment):
                effective.setdefault(key, value)
            ssh_user = effective.get("user", "")
            for name in (effective.get("hostname"), effective.get("hostkeyalias")):
                if name and name.lower() != "none" and (user, host.lower()) == (
                    ssh_user, name.lower()
                ):
                    return False
        # With no account to compare against, nothing is known to differ.
        return bool(effective) or bool(context.username and context.hostname)

    @staticmethod
    def _passphrase_key(raw_prompt: str) -> str:
        # Same quoted + unquoted OpenSSH forms as askpass_utils._extract_key_path
        # (e.g. "Enter passphrase for /home/u/.ssh/id_rsa: ").
        value = _extract_key_path(raw_prompt)
        if not value or len(value) > 4096 or "\0" in value:
            return ""
        return value

    @staticmethod
    def _key_display_name(key_path: str) -> str:
        """The key's file name for the dialog.

        For a new key ssh-keygen asks ``Enter passphrase for "<path>" (empty
        for no passphrase): ``, and *key_path* is everything after "for". Only
        the name shown is cut out of it: read as a real path, it would look up
        what is saved for an earlier key of that name and use it for this one.
        """
        new_key = re.fullmatch(r'"([^"\n]+)"(?: \([^()\n]*\))?', key_path or "")
        name = Path(new_key.group(1) if new_key else key_path or "").name
        return name or "SSH key"

    @staticmethod
    def _is_passphrase_confirmation_prompt(raw_prompt: str) -> bool:
        value = (raw_prompt or "").strip().lower()
        return any(marker in value for marker in ("again", "same passphrase", "confirm"))

    def _scheduler_main(self) -> None:
        while True:
            expired: list[InteractionSummary] = []
            with self._condition:
                if self._closed:
                    return
                now = monotonic()
                deadlines: list[float] = []
                for record in tuple(self._records.values()):
                    if record.summary.state in _FINAL_STATES:
                        continue
                    if record.deadline <= now:
                        self._clear_result_locked(record)
                        expired.append(
                            self._finish_locked(record, InteractionState.EXPIRED)
                        )
                    else:
                        deadlines.append(record.deadline)
                if not expired:
                    wait = None if not deadlines else max(0.0, min(deadlines) - now)
                    self._condition.wait(wait)
                    continue
                self._condition.notify_all()
            for summary in expired:
                self._publish(EventType.INTERACTION_STATE_CHANGED, summary)

    def _finish_locked(
        self,
        record: _InteractionRecord,
        state: InteractionState,
    ) -> InteractionSummary:
        if record.summary.state in _FINAL_STATES:
            return record.summary
        record.awaiting_secret = False
        record.claim_nonce = None
        summary = self._replace_summary(record, state=state)
        with log_context(
            interaction=summary.id,
            session=summary.session_id,
            connection=summary.connection_id,
        ):
            logger.info("interaction state changed to=%s", state.value)
        self._completed.append(summary.id)
        self._evict_completed_locked()
        return summary

    def _evict_completed_locked(self) -> None:
        while len(self._completed) > self._completed_limit:
            interaction_id = self._completed.popleft()
            record = self._records.get(interaction_id)
            if record is None or record.summary.state not in _FINAL_STATES:
                continue
            self._clear_result_locked(record)
            del self._records[interaction_id]

    @staticmethod
    def _clear_result_locked(record: _InteractionRecord) -> None:
        if record.result is not None:
            record.result.clear()
            record.result = None
        record.result_taken = False
        record.awaiting_secret = False

    @staticmethod
    def _replace_summary(
        record: _InteractionRecord,
        *,
        state: InteractionState,
        responder_client_id: Optional[ClientId] = None,
    ) -> InteractionSummary:
        old = record.summary
        record.summary = InteractionSummary(
            id=old.id,
            session_id=old.session_id,
            connection_id=old.connection_id,
            type=old.type,
            state=state,
            created_at=old.created_at,
            expires_at=old.expires_at,
            attempt=old.attempt,
            prompt=old.prompt,
            responder_client_id=responder_client_id,
        )
        return record.summary

    def _publish(self, event_type: EventType, summary: InteractionSummary) -> None:
        self._publisher.publish(
            event_type,
            summary,
            connection_id=summary.connection_id,
            session_id=summary.session_id,
        )

    def _visible_locked(
        self,
        record: _InteractionRecord,
        client_id: ClientId,
    ) -> bool:
        direct_owner = self._direct_scope_owners.get(record.summary.session_id)
        return direct_owner == client_id if direct_owner is not None else (
            self._client_is_eligible(record.summary.session_id, client_id)
        )

    def _require_visible_locked(
        self,
        record: _InteractionRecord,
        client_id: ClientId,
    ) -> None:
        if not self._visible_locked(record, client_id):
            raise self._unauthorised(record)

    def _require_responder_locked(
        self,
        record: _InteractionRecord,
        client_id: ClientId,
    ) -> None:
        self._require_visible_locked(record, client_id)
        if record.summary.responder_client_id != client_id:
            raise self._unauthorised(record)

    @staticmethod
    def _require_pending_locked(record: _InteractionRecord) -> None:
        if record.summary.state in _FINAL_STATES:
            code = (
                ErrorCode.INTERACTION_EXPIRED
                if record.summary.state is InteractionState.EXPIRED
                else ErrorCode.INTERACTION_ALREADY_ANSWERED
            )
            raise InteractionBroker._error(
                code,
                "The interaction is no longer pending",
                record,
            )

    def _record_locked(self, interaction_id: InteractionId) -> _InteractionRecord:
        record = self._records.get(interaction_id)
        if record is None:
            raise SshPilotError(
                ErrorCode.INTERACTION_NOT_FOUND,
                "The interaction was not found",
                details={"interaction_id": interaction_id},
            )
        return record

    def _require_open_locked(self) -> None:
        if self._closed:
            raise SshPilotError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "The interaction broker is shutting down",
                retryable=True,
            )

    @staticmethod
    def _error(
        code: ErrorCode,
        message: str,
        record: _InteractionRecord,
        *,
        retryable: bool = False,
    ) -> SshPilotError:
        return SshPilotError(
            code,
            message,
            details={"interaction_id": record.summary.id},
            retryable=retryable,
            connection_id=record.summary.connection_id,
            session_id=record.summary.session_id,
        )

    @staticmethod
    def _unauthorised(record: _InteractionRecord) -> SshPilotError:
        return InteractionBroker._error(
            ErrorCode.INTERACTION_RESPONDER_UNAUTHORIZED,
            "This client is not authorised to respond",
            record,
        )

    @staticmethod
    def _invalid_decision(record: _InteractionRecord) -> SshPilotError:
        return InteractionBroker._error(
            ErrorCode.INVALID_REQUEST,
            "The interaction decision does not match its type",
            record,
        )

    def __enter__(self) -> InteractionBroker:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def active_ids(self) -> Iterable[InteractionId]:
        with self._condition:
            return tuple(
                identifier
                for identifier, record in self._records.items()
                if record.summary.state not in _FINAL_STATES
            )
