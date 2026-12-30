"""The one place a daemon-owned OpenSSH child is constructed and run.

Before this module the launch stack was a set of layers -- argv composition
(:mod:`sshpilot.core.ssh.launch`), auth resolution
(:mod:`sshpilot.ssh_connection_builder`), the per-kind provider
(:mod:`sshpilot.daemon.connection_launch_provider`) and the askpass broker
(:mod:`sshpilot.daemon.interaction_broker`) -- with no entry point over them.
Each feature picked its own combination and then hand-wrote the same six
follow-up steps: the interaction policy, the askpass ``REQUIRE`` level, the
scope id convention, the ``Popen`` flags, the process-registry record, and the
``mark_authenticated()``-before-``cancel_session()`` ordering.

Nothing enforced any of it, and the cost was real: three call sites re-derived
the credential ordering in near-identical comments, one omitted it entirely
(so a remembered sudo password was discarded), and two spawned children that
never reached the on-disk process registry -- taking every Host Info probe and
every exec-mode backup transfer with them, because those delegate here.

This module is the choke point. It does not replace the layers below it; it is
the only sanctioned way to reach them. Two entry points:

``SshLauncher.open()``
    One-shot operations (scp, remote commands, ``ssh-copy-id``, broadcast,
    privileged file access). Owns composition, brokering, spawning, the
    registry record and the credential lifecycle. Callers describe intent and
    consume a process; they never receive argv/env, because that tuple is
    exactly what let every previous caller invent its own wiring.

``SshLauncher.prepare_session()``
    Long-lived sessions (terminal, SFTP, forward). These are spawned by
    session runtimes that already own their own process lifecycle and registry
    records correctly, so the launcher owns construction only -- but it owns
    it through the same policy table, so a session cannot drift from an
    operation on the axes they share.

The per-kind constants that used to live at six separate call sites are now
:data:`_POLICIES`, one reviewable table. Adding a feature means adding a row,
and no field has a default: you cannot add a row without deciding every axis.

:mod:`tests.architecture.test_ssh_launch_boundary` is what makes "must" real.
Convention without a test is what produced the drift this module removes.
"""

from __future__ import annotations

import logging
import os
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Sequence, Tuple

from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.broadcast import HostCommandFailureCode
from sshpilot.api.models.common import ConnectionId, SessionId
from sshpilot.api.models.interactions import ExecutionInteractionMode

from .process_registry import (
    KIND_HELPER,
    KIND_FORWARD,
    KIND_SESSION,
    KIND_SFTP,
    KIND_TRANSFER,
    forget_owned_process,
    record_owned_process_or_abandon,
)

logger = logging.getLogger(__name__)


def _launch_prepared_message(kind: str, argv: Sequence[str]) -> str:
    """Program and argument count only — argv itself can carry a key or command."""

    program = os.path.basename(str(argv[0])) if argv else ""
    return f"launch prepared kind={kind} program={program} argc={len(argv)}"


#: A launch scope is the public identity a frontend binds its interaction
#: presenter to, so it is never a private random string. Callers pass the
#: resource id the frontend already knows (TransferId, OperationId, service
#: id) and this alias records that they are all the same kind of thing.
ScopeId = SessionId


class LaunchKind(str, Enum):
    """What is being launched. Selects a row in :data:`_POLICIES`."""

    TERMINAL = "terminal"
    SFTP = "sftp"
    FORWARD = "forward"
    SCP = "scp"
    REMOTE_COMMAND = "remote_command"
    COPY_ID = "copy_id"


@dataclass(frozen=True)
class _KindPolicy:
    """Every axis a caller used to decide for itself.

    Three of these fields were previously conflated by callers into a vague
    notion of "interaction mode". They are independent and they do not
    collapse -- SFTP is ``normal`` policy *and* headless, SCP is ``broker``
    policy *and* headless, a terminal is ``normal`` and not headless:

    ``interaction_policy``
        ``normal``/``broker``/``none``; reaches ``resolve_native_auth`` and
        decides how the auth layer resolves credentials.
    ``headless``
        Sets ``SSH_ASKPASS_REQUIRE`` to ``force`` rather than ``prefer``. A
        child with no TTY must never be allowed to fall back to one.
    ``ExecutionInteractionMode``
        Whether prompts may be published at all. Per-call, not per-kind, so it
        is an argument to :meth:`SshLauncher.open` rather than a column here.

    No field has a default: a new kind must state its position on all of them.
    """

    command_type: str
    interaction_policy: str
    headless: bool
    trailing_args: Tuple[str, ...]
    registry_kind: str
    diagnostics: bool
    #: Run the connection's pre-connection command before this launch. It is a
    #: column rather than a blanket rule so a seventh kind cannot inherit the
    #: answer by accident: the step is a port knock or a VPN dial-up, and
    #: "does this launch open a socket to the host" is a decision, not a
    #: default. Every kind that dials out answers ``True`` today -- running it
    #: for terminals alone is the bug this column exists to prevent.
    pre_connection_command: bool
    #: Provider methods to try in order. The ``prepare_daemon_*`` variants add
    #: a command-thread assertion and are preferred when the provider offers
    #: them; the bare names are the same call without it.
    provider_methods: Tuple[str, ...]


#: The six wirings that used to live at six call sites, as data.
_POLICIES: Mapping[LaunchKind, _KindPolicy] = {
    LaunchKind.TERMINAL: _KindPolicy(
        command_type="ssh",
        interaction_policy="normal",
        headless=False,
        trailing_args=(),
        registry_kind=KIND_SESSION,
        diagnostics=True,
        pre_connection_command=True,
        provider_methods=("prepare_daemon_terminal_launch", "prepare_terminal_launch"),
    ),
    LaunchKind.SFTP: _KindPolicy(
        command_type="sftp",
        interaction_policy="normal",
        headless=True,
        trailing_args=("sftp",),
        registry_kind=KIND_SFTP,
        diagnostics=False,
        pre_connection_command=True,
        provider_methods=("prepare_daemon_sftp_launch", "prepare_sftp_launch"),
    ),
    LaunchKind.FORWARD: _KindPolicy(
        command_type="ssh",
        interaction_policy="normal",
        # ``ssh -N -T -L ...`` is spawned with no TTY, so every prompt must
        # reach the broker; ``prefer`` would let OpenSSH try a terminal that
        # is not there and the forward would fail instead of asking.
        headless=True,
        trailing_args=(),
        registry_kind=KIND_FORWARD,
        diagnostics=False,
        pre_connection_command=True,
        provider_methods=("prepare_daemon_forward_launch", "prepare_forward_launch"),
    ),
    LaunchKind.SCP: _KindPolicy(
        command_type="scp",
        interaction_policy="broker",
        headless=True,
        trailing_args=(),
        registry_kind=KIND_TRANSFER,
        diagnostics=False,
        pre_connection_command=True,
        provider_methods=("prepare_daemon_scp_launch", "prepare_scp_launch"),
    ),
    LaunchKind.REMOTE_COMMAND: _KindPolicy(
        command_type="ssh",
        interaction_policy="broker",
        headless=True,
        trailing_args=(),
        # One-shot commands (broadcast, Host Info probes, sudo file reads,
        # authorized-key reads) are helpers, not sessions. The kind is shown
        # to the user when a child outlives the daemon, so it must describe
        # what the child actually is.
        registry_kind=KIND_HELPER,
        diagnostics=False,
        pre_connection_command=True,
        provider_methods=("prepare_remote_command_launch",),
    ),
    LaunchKind.COPY_ID: _KindPolicy(
        command_type="ssh",
        interaction_policy="broker",
        headless=True,
        trailing_args=(),
        registry_kind=KIND_HELPER,
        diagnostics=False,
        pre_connection_command=True,
        provider_methods=("prepare_copy_id_launch",),
    ),
}


# --- Intents -----------------------------------------------------------------
#
# A tagged union rather than one struct with an ``extra_args`` field. Untyped
# extra arguments are precisely the channel the old conventions travelled
# through -- forward smuggled ``-N -T <flag> <rule>``, SFTP smuggled ``-s`` --
# so a shared escape hatch would let the next feature invent its own wiring
# through the front door and still satisfy the boundary test. Flags belong to
# the provider; intents carry only what the caller genuinely chooses.


@dataclass(frozen=True)
class TerminalLaunch:
    remote_command: Optional[str] = None
    force_tty: bool = False

    kind = LaunchKind.TERMINAL

    def provider_kwargs(self) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {}
        if self.remote_command is not None:
            kwargs["remote_command"] = self.remote_command
        if self.force_tty:
            kwargs["force_tty"] = True
        return kwargs


@dataclass(frozen=True)
class SftpLaunch:
    kind = LaunchKind.SFTP

    def provider_kwargs(self) -> Dict[str, Any]:
        return {}


@dataclass(frozen=True)
class ForwardLaunch:
    forward_type: str
    bind_host: str
    bind_port: int
    destination_host: Optional[str] = None
    destination_port: Optional[int] = None

    kind = LaunchKind.FORWARD

    def provider_kwargs(self) -> Dict[str, Any]:
        return {
            "forward_type": self.forward_type,
            "bind_host": self.bind_host,
            "bind_port": self.bind_port,
            "destination_host": self.destination_host,
            "destination_port": self.destination_port,
        }


@dataclass(frozen=True)
class ScpLaunch:
    """SCP is the one intent with caller-supplied operands.

    ``extra_args`` here is not an escape hatch for ssh flags: it carries
    only scp flags (currently ``-r``) assembled by the SCP backend from a
    validated request. Path operands never travel here: the builder emits
    ``extra_args`` before preference ``ssh_overrides``, so a path landing
    first would turn those overrides into fake source filenames. Sources
    are spliced after every builder option via
    ``NativeScpBackend.build_argv``; the destination travels as
    ``target_override``.
    """

    extra_args: Tuple[str, ...] = ()
    target_override: Optional[str] = None

    kind = LaunchKind.SCP

    def provider_kwargs(self) -> Dict[str, Any]:
        return {
            "extra_args": list(self.extra_args),
            "target_override": self.target_override,
        }


@dataclass(frozen=True)
class RemoteCommandLaunch:
    remote_command: str
    #: Hold the multiplex master for this connection even when multiplexing
    #: is otherwise off (``ssh.controlmaster`` preference or an authored
    #: per-host ``ControlMaster``). The first command authenticates normally
    #: and becomes the master; later commands to the same host ride it
    #: instead of re-authenticating. This is how Host Info's autofill-only
    #: live samples keep working on connections whose password was typed but
    #: not stored. It reaches the provider as a parameter (not as appended
    #: argv) so the launch builder keeps owning option order: OpenSSH takes
    #: everything after the destination for the remote command, so multiplex
    #: options appended there would run on the remote host.
    require_master: bool = False
    #: Nobody asked for this command, so nothing about it may ask for the
    #: user: no security key (FIDO ``sk-`` types) waiting for a touch, and no
    #: password manager consulted unless OpenSSH really needs a secret.
    background: bool = False
    #: ``"login"`` or ``"methods"``: the command only tries the login (see
    #: :class:`~sshpilot.api.models.broadcast.LoginCheck`).
    login_check: str = ""
    #: The file OpenSSH writes its own log to (``-E``), for a login check.
    login_log: str = ""

    kind = LaunchKind.REMOTE_COMMAND

    def provider_args(self) -> Tuple[Any, ...]:
        return (self.remote_command,)

    def provider_kwargs(self) -> Dict[str, Any]:
        # Sent only when set: every provider fake spells its parameters
        # explicitly, so the default path must stay byte-identical.
        kwargs: Dict[str, Any] = {}
        if self.require_master:
            kwargs["require_master"] = True
        if self.background:
            kwargs["background"] = True
        if self.login_check:
            kwargs["login_check"] = self.login_check
            kwargs["login_log"] = self.login_log
        return kwargs


@dataclass(frozen=True)
class CopyIdLaunch:
    public_key_path: str
    force: bool = False

    kind = LaunchKind.COPY_ID

    def provider_args(self) -> Tuple[Any, ...]:
        return (self.public_key_path,)

    def provider_kwargs(self) -> Dict[str, Any]:
        return {"force": self.force}


LaunchIntent = Any  # one of the frozen dataclasses above


# --- Spawning ----------------------------------------------------------------


@dataclass(frozen=True)
class IoPolicy:
    """How a spawned child's standard streams are wired.

    Callers pick one of the module-level policies rather than writing
    ``Popen`` flags, which is how ``shell``/``start_new_session``/``close_fds``
    came to differ across otherwise identical call sites.
    """

    stdin: int = subprocess.DEVNULL
    stdout: int = subprocess.DEVNULL
    stderr: int = subprocess.DEVNULL
    bufsize: int = -1
    #: POSIX only; a child in its own process group can be signalled as a
    #: group when it spawns helpers of its own.
    new_process_group: bool = True
    #: Decode the child's pipes. ``ssh-copy-id`` output is shown to the user
    #: verbatim, so it is read as text with replacement rather than bytes.
    text: bool = False
    errors: Optional[str] = None


#: Capture stderr only -- SCP reports failures there and writes nothing useful
#: to stdout.
IO_STDERR_ONLY = IoPolicy(stderr=subprocess.PIPE)
#: Capture both streams, with stdin open for a payload.
IO_CAPTURE_WITH_STDIN = IoPolicy(
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
)
#: A conversation over all three pipes: unbuffered, so every read returns what
#: has arrived.
IO_CONVERSATION = IoPolicy(
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
)
#: Capture both streams, no stdin.
IO_CAPTURE = IoPolicy(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
#: Like :data:`IO_CAPTURE`, but decode as text -- authorized-key reads return
#: line-oriented content the caller parses as ``str``.
IO_CAPTURE_TEXT = IoPolicy(
    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace"
)
#: Like :data:`IO_CAPTURE_WITH_STDIN`, but decode as text.
IO_CAPTURE_TEXT_WITH_STDIN = IoPolicy(
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    errors="replace",
)
#: One interleaved text stream -- ``ssh-copy-id`` narrates to both pipes and
#: the user is shown the transcript in order.
IO_MERGED_TEXT = IoPolicy(
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    errors="replace",
)


class LaunchStartError(SshPilotError):
    """The child could not be started.

    A start failure means different things to different callers -- a transfer
    reports ``PROCESS_START_FAILED`` with the OS diagnostic, a session reports
    a startup failure -- so the scope raises this and lets the caller restate
    it in its own domain terms. :attr:`os_error` is the original cause.
    """

    def __init__(self, message: str, *, os_error: OSError, connection_id=None) -> None:
        super().__init__(
            ErrorCode.SESSION_STARTUP_FAILED, message, connection_id=connection_id
        )
        self.os_error = os_error


class PreparedLaunch:
    """One brokered argv/env pair, bound to the scope that owns its lifecycle.

    Two ways to start it, because the daemon genuinely has two kinds of
    caller:

    :meth:`spawn`
        The launcher starts the child and records it. Used by callers with no
        I/O machinery of their own.

    :attr:`argv` / :attr:`environment` + :meth:`Scope.adopt`
        For a caller whose runner owns a select loop with bounded output
        retention (broadcast, and therefore Host Info and exec-mode backup).
        Handing those two values out is safe here in a way it was not before:
        the brokering, the credential lifecycle and the ownership record all
        still belong to the scope. Only the ``Popen`` flags stay with the
        runner, and the boundary test records which files still hold them.
    """

    def __init__(self, argv: Sequence[str], environment: Mapping[str, str], scope: "LaunchScope") -> None:
        self._argv = tuple(argv)
        self._environment = dict(environment)
        self._scope = scope

    @property
    def argv(self) -> Tuple[str, ...]:
        return self._argv

    @property
    def environment(self) -> Dict[str, str]:
        return dict(self._environment)

    @property
    def target(self) -> str:
        """The OpenSSH target (``argv[-1]``), for prompts and diagnostics."""

        return self._argv[-1] if self._argv else ""

    def with_argv(self, argv: Sequence[str]) -> "PreparedLaunch":
        """A retry that rewrites flags, on the same scope and environment.

        The legacy-SCP fallback needs this. Keeping it on the scope means a
        retry can never escape the brokered credentials of the first attempt.
        """

        return PreparedLaunch(argv, self._environment, self._scope)

    def spawn(self, io: IoPolicy = IO_STDERR_ONLY) -> Any:
        return self._scope._spawn(self._argv, self._environment, io)


class LaunchScope:
    """One interaction scope, its launches, and the lifecycle around them.

    A scope may hold several launches: a broadcast runs one command across
    many hosts under a single operation id, and the frontend binds one
    interaction presenter to that id.

    The credential ordering is the point of this class. ``cancel_session``
    destroys the askpass context and clears its pending remembered secrets, so
    ``mark_authenticated`` must run first or a credential the user explicitly
    asked to save is discarded. Three call sites re-derived that in comments
    and a fourth omitted it. Here it lives in :meth:`close`, which the context
    manager always runs, and callers only report whether authentication
    succeeded.
    """

    def __init__(
        self,
        *,
        launcher: "SshLauncher",
        broker: Any,
        scope_id: ScopeId,
        connection_id: Optional[ConnectionId],
        popen: Callable[..., Any],
        owns_scope: bool,
    ) -> None:
        self._launcher = launcher
        self._broker = broker
        self._scope_id = scope_id
        self._connection_id = connection_id
        self._popen = popen
        # Filled by :meth:`prepare` from the intent's policy row. Callers no
        # longer pass a kind into :meth:`SshLauncher.open`: a wrong open()
        # default was how broadcast briefly labelled helpers as sessions.
        self._registry_kind: Optional[str] = None
        self._owns_scope = owns_scope
        self._authenticated = False
        self._processes: list[Any] = []
        self._closed = False

    @property
    def scope_id(self) -> ScopeId:
        return self._scope_id

    # -- preparing -----------------------------------------------------------

    def prepare(
        self,
        intent: "LaunchIntent",
        *,
        connection_id: Optional[ConnectionId] = None,
        hostname: str = "",
        username: str = "",
        port: int = 22,
        allow_stored_secrets: bool = True,
        allow_stored_password: bool = True,
        confirm_passphrase: bool = False,
        interaction_mode: ExecutionInteractionMode = (
            ExecutionInteractionMode.INTERACTIVE
        ),
    ) -> PreparedLaunch:
        """Compose and broker one launch inside this scope."""

        if self._closed:
            raise RuntimeError("launch scope is closed")
        target_connection = connection_id or self._connection_id
        policy = _policy_for(intent)
        # The policy table is the only place registry kind is decided. Setting
        # it here (not on ``open``) keeps open/spawn/adopt from drifting from
        # the intent that actually runs.
        self._registry_kind = policy.registry_kind
        base_argv, base_env = self._launcher._compose(intent, target_connection, policy)
        # Only forward the credential options a caller actually asked for.
        # Sending the broker's own defaults back to it would widen the call
        # surface every collaborator has to implement, for no behaviour.
        options = {}
        if not allow_stored_secrets:
            options["allow_stored_secrets"] = False
        if not allow_stored_password:
            options["allow_stored_password"] = False
        if confirm_passphrase:
            options["confirm_passphrase"] = True
        argv, environment = self._broker.prepare_operation_launch(
            tuple(base_argv),
            dict(base_env),
            scope_id=self._scope_id,
            connection_id=target_connection,
            hostname=hostname,
            username=username,
            port=port,
            interaction_mode=interaction_mode,
            **options,
        )
        logger.debug("%s", _launch_prepared_message(intent.kind.value, argv))
        self._launcher._run_pre_connection_command(
            policy,
            intent,
            connection_id=target_connection,
            scope_id=self._scope_id,
            argv=argv,
            environment=environment,
        )
        return PreparedLaunch(argv, environment, self)

    # -- owning children -----------------------------------------------------

    def adopt(self, process: Any, *, process_group: bool = False) -> None:
        """Record *process* as daemon-owned.

        The on-disk registry is the only record that survives a daemon that
        had to be killed; it is what lets the app later prove which orphans
        are its own rather than matching on process names. Two services used
        to skip it, and everything layered on them skipped it too.
        """

        if process is None:
            return
        if self._registry_kind is None:
            raise RuntimeError("prepare a launch before adopting a child")
        record_owned_process_or_abandon(
            process,
            kind=self._registry_kind,
            process_group=process_group,
        )
        self._processes.append(process)

    def _spawn(
        self,
        argv: Sequence[str],
        environment: Mapping[str, str],
        io: IoPolicy,
    ) -> Any:
        if self._closed:
            raise RuntimeError("launch scope is closed")
        if not argv:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The SSH launch command is invalid",
                connection_id=self._connection_id,
            )
        process_group = bool(io.new_process_group) and os.name != "nt"
        try:
            process = self._popen(
                list(argv),
                env=dict(environment),
                shell=False,
                stdin=io.stdin,
                stdout=io.stdout,
                stderr=io.stderr,
                bufsize=io.bufsize,
                close_fds=True,
                **({"text": True} if io.text else {}),
                **({"errors": io.errors} if io.errors else {}),
                **({"start_new_session": True} if process_group else {}),
            )
        except OSError as exc:
            raise LaunchStartError(
                "The SSH command could not be started",
                os_error=exc,
                connection_id=self._connection_id,
            ) from exc
        setattr(process, "_sshpilot_process_group", process_group)
        self.adopt(process, process_group=process_group)
        return process

    # -- lifecycle -----------------------------------------------------------

    def authenticated(self) -> None:
        """Report that authentication succeeded somewhere in this scope.

        Call it after a successful run; the ordering against teardown is
        handled in :meth:`close`, not by the caller.
        """

        self._authenticated = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for process in self._processes:
            # Only drop the ownership record once the child is provably gone.
            # A process still running (or one whose state we cannot read) keeps
            # its entry: losing the record of a live child is the failure this
            # registry exists to prevent, and a stale entry is harmless because
            # pid plus creation time must both match to act on it.
            pid = getattr(process, "pid", None)
            poll = getattr(process, "poll", None)
            if pid is None or not callable(poll):
                continue
            try:
                exited = poll() is not None
            except Exception:
                exited = False
            if exited:
                forget_owned_process(pid)
        if self._authenticated:
            self._broker.mark_authenticated(self._scope_id)
        if self._owns_scope:
            self._broker.cancel_session(self._scope_id)


class SshLauncher:
    """The only sanctioned way to construct or run a daemon OpenSSH child."""

    def __init__(
        self,
        launch_provider: Any,
        interaction_broker: Any,
        *,
        readiness_manager: Any = None,
        pre_command_runner: Any = None,
        popen: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self._provider = launch_provider
        self._broker = interaction_broker
        self._readiness = readiness_manager
        # Usually None: the daemon hangs the one runner off the launch
        # provider instead, so every launcher finds it without each service
        # passing it along. This parameter is the injection seam for tests.
        self._pre_command = pre_command_runner
        self._popen = popen

    # -- one-shot operations -------------------------------------------------

    @contextmanager
    def open(
        self,
        *,
        scope_id: ScopeId,
        connection_id: Optional[ConnectionId] = None,
        owns_scope: bool = True,
    ) -> Iterator[LaunchScope]:
        """Open an interaction scope and always tear it down correctly.

        Remembered credentials are committed first whenever the caller
        reported success, and every child started or adopted inside the scope
        reaches the process registry. Registry kind comes from the intent
        passed to :meth:`LaunchScope.prepare`, not from this call.

        ``owns_scope=False`` marks but does not cancel. A few operations run
        *inside* a scope someone else owns: privileged sudo commands borrow
        the SFTP session's scope, because a prompt raised while editing a file
        must reach the presenter already bound to that session. Cancelling
        there would destroy a live session's askpass context, so the owner --
        the session -- cancels, and the borrower only reports success.
        """

        if self._broker is None:
            raise SshPilotError(
                ErrorCode.ASKPASS_HELPER_UNAVAILABLE,
                "Typed SSH interactions are unavailable",
                connection_id=connection_id,
            )
        scope = LaunchScope(
            launcher=self,
            broker=self._broker,
            scope_id=scope_id,
            connection_id=connection_id,
            popen=self._popen,
            owns_scope=owns_scope,
        )
        try:
            yield scope
        finally:
            scope.close()

    # -- long-lived sessions -------------------------------------------------

    def prepare_session(
        self, spec: Any, intent: "LaunchIntent"
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        """Build argv/env for a session runtime that owns its own process.

        Terminal, SFTP and forward sessions are spawned by runtimes that
        already register their children and cancel their scopes when the
        session ends. The launcher owns construction so those three cannot
        drift from the policy table on the axes they share with operations,
        and hands back argv/env because the spawn genuinely belongs to the
        runtime -- a PTY child needs ``pass_fds``, which no shared spawner
        can express.
        """

        if self._broker is None:
            raise SshPilotError(
                ErrorCode.ASKPASS_HELPER_UNAVAILABLE,
                "Typed SSH interactions are unavailable",
                connection_id=getattr(spec, "connection_id", None),
                session_id=getattr(spec, "session_id", None),
            )
        policy = _policy_for(intent)
        argv, environment = self._broker.prepare_launch(
            spec,
            self._session_builder(intent, policy),
            trailing_args=policy.trailing_args,
            headless=policy.headless,
        )
        if policy.diagnostics and self._readiness is not None:
            diagnostics_path = self._readiness.prepare_launch(
                spec.session_id, argv, environment
            )
            if diagnostics_path is not None:
                from .ssh_readiness import insert_ssh_diagnostics_options

                argv = insert_ssh_diagnostics_options(argv, diagnostics_path)
        logger.debug("%s", _launch_prepared_message(intent.kind.value, argv))
        self._run_pre_connection_command(
            policy,
            intent,
            connection_id=getattr(spec, "connection_id", None),
            scope_id=getattr(spec, "session_id", None),
            argv=argv,
            environment=environment,
            protocol=getattr(spec, "protocol", "ssh") or "ssh",
        )
        return argv, environment

    # -- internals -----------------------------------------------------------

    def _run_pre_connection_command(
        self,
        policy: _KindPolicy,
        intent: "LaunchIntent",
        *,
        connection_id: Optional[ConnectionId],
        scope_id: Optional[ScopeId],
        argv: Sequence[str] = (),
        environment: Mapping[str, str] = {},
        protocol: str = "ssh",
    ) -> None:
        """Run the connection's pre-connection command for this launch.

        Called at the *end* of preparation, not the start. The command is
        typically a port knock or a VPN dial-up authorising a short access
        window, so it has to sit as close to the spawn as possible -- and
        after brokering, so a keyring unlock can never land between the knock
        and the connect and outlast the window the knock opened. That ordering
        was a deliberate frontend decision before this moved; it survives the
        move. Preparation and spawn are milliseconds apart (``PtySessionProcessRunner.start``
        calls the builder and then immediately allocates the PTY), so "end of
        preparation" really is "just before the child".

        Blocking, and safe to be: every caller is already on a
        ``BoundedCommandExecutor`` worker, never the dispatch thread. The step
        never raises -- an optional pre-step must not strand a launch, and
        SSH's own error tells the user far more than a pre-step veto.
        """

        if not policy.pre_connection_command:
            return
        if not _protocol_wants_pre_connect(protocol):
            # The editor hides the page for such a protocol, but a command
            # typed before switching to it is still in the metadata.
            logger.info("pre-connection command skipped reason=protocol_opt_out")
            return
        # Injected for tests; in the daemon it rides the launch provider, so
        # every launcher finds the one runner without four services having to
        # pass it along. See ConnectionApplicationService.attach_pre_command_runner.
        runner = self._pre_command
        if runner is None:
            runner = getattr(self._provider, "pre_command_runner", None)
        if runner is None:
            return
        if connection_id is None or scope_id is None:
            return
        # A launch that rides a live multiplex master opens no connection, so
        # there is nothing for a port knock or a VPN dial-up to authorise.
        # Host Info made this impossible to ignore: it samples every two
        # seconds over a master it already holds, which knocked the host every
        # few seconds for as long as the dashboard stayed open -- enough to
        # trip the replay protection and rate limiting that knock daemons
        # have. The first launch still knocks; it is the one that builds the
        # master.
        if argv and self._rides_live_master(argv, environment):
            logger.info(
                "pre-connection command skipped kind=%s reason=multiplex_master",
                intent.kind.value,
            )
            return
        from sshpilot.api.models.pre_command import PreCommandLaunchKind

        try:
            kind = PreCommandLaunchKind(intent.kind.value)
        except ValueError:
            # A launch kind with no public counterpart cannot be narrated to
            # the user, so it does not get the step either.
            logger.debug("launch kind has no pre-connection command identity")
            return
        if runner.run(connection_id, scope_id=str(scope_id), kind=kind) is False:
            # The connection asked for a hard gate and the command did not
            # succeed. The notice already told the user why -- this only has
            # to stop the launch, so the message stays deliberately plain:
            # a session raised from here is restated generically by the
            # runtime anyway, and the alert carries the detail.
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The pre-connect command did not succeed",
                details={"code": HostCommandFailureCode.PRE_CONNECT_FAILED.value},
                connection_id=connection_id,
            )

    @staticmethod
    def _rides_live_master(
        argv: Sequence[str], environment: Mapping[str, str]
    ) -> bool:
        """Whether this launch would reuse an existing authenticated transport."""

        from .control_masters import launch_rides_live_master

        try:
            return launch_rides_live_master(argv, environment)
        except Exception:
            # Never let a probe decide a launch. An unanswerable question
            # means the step runs, which is the safe direction.
            logger.debug("multiplex master probe failed", exc_info=True)
            return False

    def _session_builder(
        self, intent: "LaunchIntent", policy: _KindPolicy
    ) -> Callable[..., tuple]:
        method = self._provider_method(policy)
        extra = intent.provider_kwargs()

        def _builder(connection_id: Any, **kwargs: Any) -> tuple:
            # The broker supplies ``interaction_policy`` and the session's own
            # remote_command/force_tty; the intent supplies the rest.
            merged = dict(extra)
            merged.update(kwargs)
            return method(connection_id, **merged)

        return _builder

    def _compose(
        self,
        intent: "LaunchIntent",
        connection_id: Optional[ConnectionId],
        policy: _KindPolicy,
    ) -> Tuple[Sequence[str], Mapping[str, str]]:
        method = self._provider_method(policy)
        args = getattr(intent, "provider_args", lambda: ())()
        kwargs = dict(intent.provider_kwargs())
        # ``ssh-copy-id`` composes its own auth and takes no policy argument.
        if policy.interaction_policy and intent.kind is not LaunchKind.COPY_ID:
            kwargs["interaction_policy"] = policy.interaction_policy
        result = method(connection_id, *args, **kwargs)
        if not result:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The SSH launch could not be prepared",
                connection_id=connection_id,
            )
        argv, environment = result
        return argv, environment

    def _provider_method(self, policy: _KindPolicy) -> Callable[..., tuple]:
        for name in policy.provider_methods:
            method = getattr(self._provider, name, None)
            if callable(method):
                return method
        raise SshPilotError(
            ErrorCode.SESSION_STARTUP_FAILED,
            "The launch provider cannot prepare this launch",
        )


def _protocol_wants_pre_connect(protocol: str) -> bool:
    """Whether *protocol* opens a connection a pre-connection step could serve.

    A backend declares ``pre_connect = False`` when it reaches nothing over
    the network (a local serial console). Its launch has already loaded the
    registry by the time this runs; an unknown protocol keeps the step.
    """
    if protocol == "ssh":
        return True
    try:
        from ..plugins.registry import protocol_registry

        backend = protocol_registry().get_or_none(protocol)
    except Exception:
        logger.debug("protocol registry unavailable", exc_info=True)
        return True
    if backend is None:
        return True
    return bool(getattr(backend, "pre_connect", True))


def _policy_for(intent: "LaunchIntent") -> _KindPolicy:
    kind = getattr(intent, "kind", None)
    policy = _POLICIES.get(kind) if kind is not None else None
    if policy is None:
        raise SshPilotError(
            ErrorCode.INVALID_REQUEST,
            "The launch intent is not supported",
        )
    return policy


__all__ = [
    "IO_CAPTURE",
    "IO_CAPTURE_TEXT",
    "IO_CAPTURE_TEXT_WITH_STDIN",
    "IO_CAPTURE_WITH_STDIN",
    "IO_CONVERSATION",
    "IO_MERGED_TEXT",
    "IO_STDERR_ONLY",
    "CopyIdLaunch",
    "ForwardLaunch",
    "IoPolicy",
    "LaunchKind",
    "LaunchScope",
    "LaunchStartError",
    "PreparedLaunch",
    "RemoteCommandLaunch",
    "ScopeId",
    "ScpLaunch",
    "SftpLaunch",
    "SshLauncher",
    "TerminalLaunch",
]
