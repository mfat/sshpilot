"""Ownership, termination, and verification of sshPilot's ControlMasters.

OpenSSH backgrounds a multiplexing master into its own session, so it is not
a child of anything we hold a handle to and it outlives both the session that
created it and the daemon that launched that session — for its whole
``ControlPersist`` window, holding an authenticated connection to the remote
host open. Quitting the application has to end those too, which means being
able to name exactly which masters are ours.

Ownership here is structural, not heuristic: sshPilot passes an explicit
``ControlPath`` under a private 0700 directory it created, so a socket in that
directory is by construction a master sshPilot asked for. It is then confirmed
per socket with ``ssh -O check``, which answers only if that socket really is
a live master, and reports its PID — giving a verifiable identity to terminate
and, afterwards, to prove terminated.

The directory is per *user*, not per daemon. A daemon started on an explicit
``--socket`` (a test fixture, a second development instance) shares it with
the user's real daemon and owns none of it, so both the daemon's own shutdown
and the GUI's forced-teardown fallback must ask the same question before
sweeping. That question is :func:`owns_default_control_master_namespace`,
defined once here so the two callers cannot drift apart.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Mapping, Optional, Sequence, Tuple

from .lifecycle import resolve_socket_path
from ..ssh_multiplex import CONTROL_COMMAND_OPTIONS, output_shows_no_master

logger = logging.getLogger(__name__)

# ``ssh -O check`` prints e.g. "Master running (pid=12345)".
_MASTER_PID_PATTERN = re.compile(rb"\(pid=(\d+)\)")
# The socket accepted the connection but did not complete the mux handshake:
# something is listening, so this is not evidence of absence. Seen from a real
# master that is in the middle of exiting.
_HANDSHAKE_FAILED_PATTERN = re.compile(
    rb"master hello exchange failed|mux_client_request_alive"
)

#: Pauses before re-asking a ControlPath whose check failed in a way we do not
#: recognise. A master that is exiting answers like that for a moment and then
#: reads as gone; a socket that stays broken is still reported as UNKNOWN.
#: Timeouts are not retried -- each would cost a full timeout.
UNRECOGNIZED_RETRY_DELAYS = (0.1, 0.25, 0.5)

DEFAULT_CONTROL_COMMAND_TIMEOUT = 2.0


def owns_default_control_master_namespace(socket_path: Optional[os.PathLike]) -> bool:
    """Whether a daemon on ``socket_path`` owns the shared master directory.

    The ControlMaster directory is per-user while daemons are per-socket, so
    only the daemon on the default socket may retire the masters in it. Any
    instance on an explicit path shares the directory with the real daemon and
    would be tearing down someone else's live sessions.
    """

    if socket_path is None:
        return False
    # A failure to resolve the default socket propagates: callers must decide
    # explicitly, because "cannot tell" is not "does not own".
    return Path(socket_path) == resolve_socket_path()


class MasterState(str, Enum):
    """What we actually know about a ControlPath.

    ABSENT requires *positive evidence* that nothing is listening. Anything
    that merely prevented us from finding out — ssh missing, a timed-out or
    failed probe, an unreadable directory, output we cannot parse — is
    UNKNOWN, never ABSENT. The distinction is load-bearing: only ABSENT
    permits unlinking a socket, and only ABSENT permits a successful quit.
    """

    LIVE = "live"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ControlMasterProbe:
    """The result of asking one ControlPath whether a master is behind it."""

    path: Path
    state: MasterState
    pid: Optional[int] = None
    reason: str = ""

    def describe(self) -> str:
        if self.state is MasterState.LIVE:
            if self.pid is None:
                return f"ControlMaster on {self.path.name}"
            return f"ControlMaster pid={self.pid} on {self.path.name}"
        return f"ControlMaster on {self.path.name} could not be checked ({self.reason})"


@dataclass(frozen=True)
class OwnedControlMaster:
    """A live master on a ControlPath sshPilot created."""

    path: Path
    pid: Optional[int]

    def describe(self) -> str:
        if self.pid is None:
            return f"ControlMaster on {self.path.name}"
        return f"ControlMaster pid={self.pid} on {self.path.name}"


def control_masters_possible() -> bool:
    """Whether this platform can have sshPilot ControlMasters at all.

    On Windows sshPilot forces multiplexing off (``ControlPath=none``), so
    nothing in the socket directory can be a master it asked for. Stray files
    there are not live connections and must not hold up quit. Tests patch
    this seam to drive either branch on any host.
    """

    try:
        from sshpilot.ssh_multiplex import MULTIPLEXING_SUPPORTED
    except Exception:
        return True
    return bool(MULTIPLEXING_SUPPORTED)


def control_master_directory() -> Optional[Path]:
    """The directory sshPilot points ``ControlPath`` at, if it is resolvable.

    ``None`` means *unresolved*, not *empty*: callers must treat it as an
    inability to enumerate masters rather than as proof there are none.
    """

    try:
        from sshpilot.ssh_multiplex import socket_dir

        return Path(socket_dir())
    except Exception:
        logger.debug("Could not resolve the ControlMaster directory", exc_info=True)
        return None


def list_control_paths(directory: Path) -> Tuple[Path, ...]:
    """Every candidate ControlPath in ``directory``.

    Raises ``OSError`` when the directory cannot be listed — an unreadable
    directory is unknown territory, not an empty one. A directory that does
    not exist is genuinely empty: sshPilot creates it before the first master.
    """

    try:
        return tuple(sorted(directory / name for name in os.listdir(directory)))
    except FileNotFoundError:
        return ()


def _run_control_command(
    path: Path, action: str, *, timeout: float, options: Sequence[str] = ()
) -> Optional[subprocess.CompletedProcess]:
    """Run one ``ssh -O`` command. ``None`` means it could not be completed."""
    try:
        return subprocess.run(
            [
                "ssh",
                *CONTROL_COMMAND_OPTIONS,
                "-o",
                f"ControlPath={path}",
                "-O",
                action,
                *options,
                # The host argument only feeds token expansion, which a
                # literal ControlPath does not need.
                "sshpilot-controlmaster",
            ],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("ssh -O %s failed for %s", action, path.name, exc_info=True)
        return None


def probe_control_master(
    path: Path,
    *,
    timeout: float = DEFAULT_CONTROL_COMMAND_TIMEOUT,
    retry_delays: Sequence[float] = UNRECOGNIZED_RETRY_DELAYS,
) -> ControlMasterProbe:
    """Ask one ControlPath whether a master is behind it.

    Only a completed ``ssh -O check`` that reports failure is evidence of
    ABSENT — that is a socket whose master is gone. A probe that could not
    run or could not finish tells us nothing, and saying "absent" there would
    unlink the socket of a master that is alive and holding a remote
    connection open.

    A check that fails in a way we do not recognise (including a failed mux
    handshake) is asked again after each of ``retry_delays``: a master that
    is exiting answers like that briefly before its socket disappears. What is
    still unrecognised after the last retry stays UNKNOWN.
    """

    probe, retryable = _probe_control_master_once(path, timeout=timeout)
    for delay in retry_delays:
        if not retryable:
            break
        time.sleep(delay)
        probe, retryable = _probe_control_master_once(path, timeout=timeout)
    return probe


def _probe_control_master_once(
    path: Path, *, timeout: float
) -> Tuple[ControlMasterProbe, bool]:
    """One ``ssh -O check``. The flag says whether asking again could help."""

    try:
        result = subprocess.run(
            [
                "ssh",
                # See CONTROL_COMMAND_OPTIONS: the user's ssh_config must not
                # be able to divert the check (issue #1361), and a failed
                # check must not fall through to a real connection.
                *CONTROL_COMMAND_OPTIONS,
                "-o",
                f"ControlPath={path}",
                "-O",
                "check",
                # The host argument only feeds token expansion, which a
                # literal ControlPath does not need.
                "sshpilot-controlmaster",
            ],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ControlMasterProbe(
            path=path, state=MasterState.UNKNOWN, reason="the check timed out"
        ), False
    except FileNotFoundError:
        return ControlMasterProbe(
            path=path, state=MasterState.UNKNOWN, reason="ssh is unavailable"
        ), False
    except (OSError, subprocess.SubprocessError):
        return ControlMasterProbe(
            path=path, state=MasterState.UNKNOWN, reason="the check could not run"
        ), False

    output = (result.stderr or b"") + (result.stdout or b"")
    if result.returncode == 0:
        match = _MASTER_PID_PATTERN.search(output)
        if match is None:
            # It answered as a live master but we cannot name it. Live is the
            # safe reading; an unnameable master is still a master.
            return ControlMasterProbe(
                path=path,
                state=MasterState.LIVE,
                reason="the master did not report a pid",
            ), False
        return ControlMasterProbe(
            path=path, state=MasterState.LIVE, pid=int(match.group(1))
        ), False

    if output_shows_no_master(output):
        return ControlMasterProbe(path=path, state=MasterState.ABSENT), False
    if _HANDSHAKE_FAILED_PATTERN.search(output):
        return ControlMasterProbe(
            path=path,
            state=MasterState.UNKNOWN,
            reason="the socket accepted the connection but did not answer as a master",
        ), True
    return ControlMasterProbe(
        path=path,
        state=MasterState.UNKNOWN,
        reason="the check failed for an unrecognized reason",
    ), True


def master_pid(
    path: Path, *, timeout: float = DEFAULT_CONTROL_COMMAND_TIMEOUT
) -> Optional[int]:
    """The process of the master at *path*, or None when none answers."""

    result = _run_control_command(path, "check", timeout=timeout)
    if result is None or result.returncode != 0:
        return None
    found = re.search(rb"pid=(\d+)", (result.stderr or b"") + (result.stdout or b""))
    return int(found[1]) if found else None


def cancel_forward(
    path: Path, option: Sequence[str], *, timeout: float = DEFAULT_CONTROL_COMMAND_TIMEOUT
) -> None:
    """Ask the master at *path* to close one forward (``-L``, ``-R`` or ``-D``)."""

    _run_control_command(path, "cancel", timeout=timeout, options=option)


def launch_rides_live_master(
    argv: Sequence[str], environment: Mapping[str, str], *,
    timeout: float = DEFAULT_CONTROL_COMMAND_TIMEOUT,
    runner=None,
) -> bool:
    """Whether *argv* would reuse an already-live multiplex master.

    Two steps, and the first one is why this is not simply ``-O check`` on
    *argv*. The ControlPath sshPilot passes contains ``%C``, OpenSSH's
    per-connection hash, so there is a path to probe only after ssh expands
    it -- and ``-O`` has to precede the destination, while *argv* may carry a
    remote command after it. Appending ``-O check`` therefore does not probe
    anything: ssh reads it as more remote command, connects, and runs it.

    ``ssh -G`` resolves the effective configuration and exits without
    connecting, ignoring any trailing command, so it answers what the
    ControlPath expands to for *this* launch and nothing else. The expanded,
    literal path is then probed by :func:`probe_control_master`.

    Only ``ssh`` is asked: ``sftp`` and ``scp`` take neither flag, and a
    plugin protocol's argv is not an ssh command line at all. Anything
    unanswerable is False, because the cost of being wrong is asymmetric --
    a needless run of a pre-connection step is noise, while skipping one that
    was needed fails the connection.
    """
    path = resolve_launch_control_path(
        argv, environment, timeout=timeout, runner=runner
    )
    if path is None:
        return False
    # No retries: an unrecognised answer means "not live" here either way, and
    # retrying would only delay the launch.
    return probe_control_master(
        path, timeout=timeout, retry_delays=()
    ).state is MasterState.LIVE


def resolve_launch_control_path(
    argv: Sequence[str], environment: Mapping[str, str], *,
    timeout: float = DEFAULT_CONTROL_COMMAND_TIMEOUT,
    runner=None,
) -> Optional[Path]:
    """The ControlPath *argv* resolves to, or None when it has no usable one."""

    argv = tuple(argv)
    if len(argv) < 2:
        return None
    if os.path.basename(argv[0]) not in ("ssh", "ssh.exe"):
        return None
    run = runner if runner is not None else subprocess.run
    try:
        result = run(
            [argv[0], "-G", *argv[1:]],
            env=dict(environment) or None,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError):
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    stdout = getattr(result, "stdout", b"") or b""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    for line in stdout.splitlines():
        key, _, value = line.partition(" ")
        if key.strip().lower() != "controlpath":
            continue
        value = value.strip()
        # ``none`` is OpenSSH's way of saying multiplexing is off here.
        if not value or value.lower() == "none":
            return None
        return Path(value)
    return None


def survey_control_masters(
    *, directory: Optional[Path] = None, timeout: float = DEFAULT_CONTROL_COMMAND_TIMEOUT
) -> Tuple[ControlMasterProbe, ...]:
    """Probe every ControlPath sshPilot created.

    Raises ``OSError`` when the directory itself cannot be enumerated, and
    ``LookupError`` when it cannot even be resolved. Neither is reported as
    "no masters": an unreadable directory could be hiding any number of live
    connections.

    With no explicit ``directory`` on a platform where sshPilot never
    multiplexes (:func:`control_masters_possible`), there is nothing to
    survey and the result is empty without touching the directory.
    """

    if directory is None and not control_masters_possible():
        return ()
    base = directory if directory is not None else control_master_directory()
    if base is None:
        raise LookupError("the ControlMaster directory could not be resolved")
    return tuple(
        probe_control_master(path, timeout=timeout) for path in list_control_paths(base)
    )


def list_owned_control_masters(
    *, directory: Optional[Path] = None, timeout: float = DEFAULT_CONTROL_COMMAND_TIMEOUT
) -> Tuple[OwnedControlMaster, ...]:
    """Every master known to be LIVE. Unknown states are *not* included here.

    Callers that must not fail open should use :func:`survey_control_masters`
    and handle UNKNOWN explicitly; this convenience view is for reporting.
    """

    return tuple(
        OwnedControlMaster(path=probe.path, pid=probe.pid)
        for probe in survey_control_masters(directory=directory, timeout=timeout)
        if probe.state is MasterState.LIVE
    )


def terminate_owned_control_masters(
    *,
    directory: Optional[Path] = None,
    timeout: float = DEFAULT_CONTROL_COMMAND_TIMEOUT,
) -> Tuple[ControlMasterProbe, ...]:
    """Ask every owned master to exit; return everything not proven gone.

    ``ssh -O exit`` terminates the master immediately and unlinks its socket.
    A ControlPath positively proven ABSENT is a crashed master's leftover and
    its socket file is removed here. A path we could not check is left
    strictly alone — unlinking it would strand a live master with an open
    authenticated connection and no way to reach it again.

    The return value is the point: anything still LIVE, or whose state is
    UNKNOWN, comes back so quit can refuse rather than assume.
    """

    probes = survey_control_masters(directory=directory, timeout=timeout)
    for probe in probes:
        if probe.state is MasterState.ABSENT:
            try:
                probe.path.unlink()
            except OSError:
                pass
        elif probe.state is MasterState.LIVE:
            _run_control_command(probe.path, "exit", timeout=timeout)

    remaining = survey_control_masters(directory=directory, timeout=timeout)
    return tuple(
        probe for probe in remaining if probe.state is not MasterState.ABSENT
    )
