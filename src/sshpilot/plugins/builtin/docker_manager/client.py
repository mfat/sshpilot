"""Data layer for the Docker Console plugin.

A thin wrapper that runs Docker/Podman **CLI** commands on a host over the app's
single native SSH path (``ctx.run_command``) and parses the JSON the CLI emits
with ``--format '{{json .}}'``-style templates. No docker SDK and no extra
dependencies — the CLI gives structured data via stdlib :mod:`json`, works for
both ``docker`` and ``podman``, and reuses the host's real ``~/.ssh/config`` /
auth.

Every argument is quoted through :meth:`DockerClient._q`. Remote commands (and
local ones on POSIX) keep ``sh`` quoting. A local runner on Windows, where
``run_local_command`` goes through ``cmd``, carries its own quoting (see
``RunCommand`` below).

This module is deliberately free of GTK, and its only sshpilot import is the
GTK-free :mod:`sshpilot.core.container_runtime`: it takes an injected
``run_command`` callable, so it is unit-testable offline with a fake (no Docker,
no SSH needed).
"""

from __future__ import annotations

import json
import logging
import ntpath
import os
import posixpath
import re
import shlex
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple, Union

from ....core.container_runtime import (  # noqa: F401 - some re-exported for the tabs
    PUBLISHED_PORT_RE as _PUBLISHED_PORT_RE,
    detected_runtime,
    normalize_docker_host,
    normalize_runtime,
    parse_json_rows,
    parse_published_ports,
    runtime_argv,
)

logger = logging.getLogger(__name__)

# run_command(nickname, command, *, timeout=...) -> object with
# .exit_code / .stdout / .stderr (the app's CommandResult). A runner may carry
# two optional attributes for a local shell that is not ``sh``:
# ``command_line(argv) -> str`` quotes an argv for that shell (the page sets
# ``plugins.api.local_command_line``), and ``windows`` (bool) selects the
# ``cmd`` forms of the few commands that are shell syntax, not an argv.
# A third, ``lookup``, is the runner for quick questions, which may take turns
# on one login; everything else goes to the runner itself.
RunCommand = Callable[..., Any]

# Slim `docker ps` template: only the fields the Containers tab renders
# (ID, Names, Image, Status, Ports). The full `{{json .}}` form forces the
# docker daemon to assemble per-container network data that is several
# seconds slower on hosts with a slow embedded-DNS resolver (e.g. public
# upstream servers timing out). `.State` is intentionally omitted: it is not
# a documented ``ps`` template field (the UI falls back to ``.Status``).
# ``Toolbox`` and ``Manager`` are the labels Toolbox and Distrobox put on the
# containers they create (see :func:`environment_kind`).
_PS_FORMAT = (
    '{"ID":{{json .ID}},"Names":{{json .Names}},"Image":{{json .Image}},'
    '"Status":{{json .Status}},"Ports":{{json .Ports}},'
    '"Project":{{json (.Label "com.docker.compose.project")}},'
    '"ComposeFiles":{{json (.Label "com.docker.compose.project.config_files")}},'
    '"ComposeDir":{{json (.Label "com.docker.compose.project.working_dir")}},'
    '"Toolbox":{{json (.Label "com.github.containers.toolbox")}},'
    '"Manager":{{json (.Label "manager")}}}'
)

# Personal environments made by Toolbox or Distrobox, by the name each tool
# is shown and run under.
TOOLBOX = "toolbox"
DISTROBOX = "distrobox"
ENVIRONMENT_NAMES = {TOOLBOX: "Toolbox", DISTROBOX: "Distrobox"}


def _is_absolute(path: str) -> bool:
    """Whether a host path is absolute (POSIX, or Windows with a drive)."""
    return bool(re.match(r"/|\\\\|[A-Za-z]:[\\/]", path or ""))


def environment_kind(row: dict) -> str:
    """Which tool made the container in a ``ps`` *row*: :data:`DISTROBOX`,
    :data:`TOOLBOX`, or ``""`` for any other container.

    The labels are the ones Ptyxis reads. Distrobox (and apx, which is built
    on it) sets ``manager``; it is checked first because Distrobox also sets
    Toolbox's label on some containers."""
    if str(row.get("Manager") or "") in ("distrobox", "apx"):
        return DISTROBOX
    if row.get("Toolbox"):
        return TOOLBOX
    return ""

# ``system df`` summary: one row per kind (Images, Containers, Local Volumes,
# Build Cache). Named fields because Podman's ``{{json .}}`` differs.
_DF_FORMAT = (
    '{"Type":{{json .Type}},"Size":{{json .Size}},'
    '"Reclaimable":{{json .Reclaimable}}}'
)

# Named-field templates for the listings whose ``{{json .}}`` differs between
# Docker and Podman. Podman's ``{{json .}}`` is its raw internal struct (image
# names in ``Names``, sizes in bytes, ``CPU`` as a float), so a generic
# template left the Images and Stats tabs blank or showing raw numbers. Both
# CLIs accept these documented placeholders and render them the same way.
# What each container uses, for the Images / Volumes / Networks "used by"
# columns. Mounts and Networks are newer template fields, so a runtime that
# lacks them falls back to the first, basic template.
_USAGE_FORMAT = (
    '{"ID":{{json .ID}},"Image":{{json .Image}},"State":{{json .State}},'
    '"Mounts":{{json .Mounts}},"Networks":{{json .Networks}}}'
)
_USAGE_BASIC_FORMAT = (
    '{"ID":{{json .ID}},"Image":{{json .Image}},"State":{{json .State}}}'
)
_IMAGES_FORMAT = (
    '{"Repository":{{json .Repository}},"Tag":{{json .Tag}},"ID":{{json .ID}},'
    '"Size":{{json .Size}},"CreatedSince":{{json .CreatedSince}}}'
)
_STATS_FORMAT = (
    '{"ID":{{json .ID}},"Name":{{json .Name}},"CPUPerc":{{json .CPUPerc}},'
    '"MemUsage":{{json .MemUsage}},"MemPerc":{{json .MemPerc}},'
    '"NetIO":{{json .NetIO}},"BlockIO":{{json .BlockIO}},"PIDs":{{json .PIDs}}}'
)
_HISTORY_FORMAT = (
    '{"ID":{{json .ID}},"CreatedSince":{{json .CreatedSince}},'
    '"CreatedAt":{{json .CreatedAt}},"Size":{{json .Size}},'
    '"CreatedBy":{{json .CreatedBy}},"Comment":{{json .Comment}}}'
)

# Generic one-object-per-line template for the other listings.
_JSON_FORMAT = "{{json .}}"


class DockerError(Exception):
    """Raised when a Docker/Podman command exits non-zero."""


class FolderError(DockerError):
    """The host answered, but the folder or file is missing or unreadable."""


class DockerClient:
    # Substrings that mark a Docker-socket permission failure (non-root user not
    # in the ``docker`` group). Used to decide whether to retry with sudo.
    _PERMISSION_MARKERS = (
        "permission denied",
        "dial unix",
        "connect: permission denied",
        "got permission denied",
    )

    # Substrings that mark a daemon socket that does not exist at the address
    # the CLI tried (e.g. a rootless daemon whose socket lives under
    # ``$XDG_RUNTIME_DIR``). sudo cannot help with these.
    _MISSING_SOCKET_MARKERS = (
        "no such file or directory",
    )

    # Rootless/desktop socket locations probed when the default socket is
    # missing, in order. Expanded by ``sh`` on the host.
    _ROOTLESS_SOCKETS = (
        '"${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/docker.sock"',
        '"$HOME/.docker/run/docker.sock"',
        '"$HOME/.docker/desktop/docker.sock"',
    )

    # Substrings in sudo stderr when the user cannot use sudo at all (as opposed
    # to merely needing a password or entering a wrong one).
    _SUDO_NOT_ALLOWED_MARKERS = (
        "is not in the sudoers",
        "is not allowed to execute",
        "is not allowed to run sudo",
        "unknown user",
    )

    # Sentinel used as sudo's prompt (``sudo -p``) for interactive terminal
    # commands. Locale-independent, so the terminal can reliably detect it and
    # auto-type the password (see ``ctx.open_command_terminal`` pty auto-fill).
    SUDO_PROMPT = "[sshPilot] sudo password:"

    def __init__(self, run_command: RunCommand, nickname: str,
                 runtime: str = "docker", *, use_sudo: bool = False,
                 sudo_password: Optional[str] = None,
                 docker_host: Optional[str] = None,
                 timeout: float = 30) -> None:
        self._run_command = run_command
        self._run_lookup = getattr(run_command, "lookup", None) or run_command
        self.nickname = nickname
        # The runtime leads every command line: only the two the page stores.
        self.runtime = normalize_runtime(runtime)
        self.use_sudo = use_sudo
        # When set (with ``use_sudo``) the host needs a password for sudo:
        # captured commands feed it to ``sudo -S`` over stdin, interactive
        # commands use ``sudo -p`` so the terminal can auto-type it.
        self.sudo_password = sudo_password
        # Daemon address passed as ``-H`` (docker) / ``--url`` (podman); empty
        # means the CLI's own default (``DOCKER_HOST``/context/system socket).
        self.docker_host = normalize_docker_host(docker_host)
        self.timeout = timeout
        # Why the last :meth:`detect_runtime` found nothing, when it could not
        # run at all (see there); None when it ran.
        self.detect_error: Optional[str] = None
        self._command_line: Callable[[Sequence[str]], str] = (
            getattr(run_command, "command_line", None) or shlex.join)
        self._windows = bool(getattr(run_command, "windows", False))

    def _q(self, arg: str) -> str:
        """Quote one argument for the shell that runs the command."""
        return self._command_line([arg])

    @property
    def _password_mode(self) -> bool:
        """sudo is enabled *and* a password must be supplied (not passwordless)."""
        return self.use_sudo and self.sudo_password is not None

    @classmethod
    def is_permission_error(cls, text: str) -> bool:
        # "dial unix …: connect: no such file or directory" also contains
        # "dial unix", but that is a missing socket, not a permission problem.
        if cls.is_missing_socket_error(text):
            return False
        low = (text or "").lower()
        return any(marker in low for marker in cls._PERMISSION_MARKERS)

    @classmethod
    def is_missing_socket_error(cls, text: str) -> bool:
        low = (text or "").lower()
        return (("dial unix" in low or ".sock" in low)
                and any(marker in low for marker in cls._MISSING_SOCKET_MARKERS))

    @classmethod
    def is_sudo_denied_error(cls, text: str) -> bool:
        low = (text or "").lower()
        return any(marker in low for marker in cls._SUDO_NOT_ALLOWED_MARKERS)

    # Captured commands: ``sudo -S`` (read the password from stdin) when a
    # password is required, else ``sudo -n`` — non-interactive so it fails fast
    # (rather than hanging on a password prompt) when passwordless sudo isn't
    # configured. Interactive terminal commands use ``sudo -p <sentinel>`` so the
    # terminal can detect the prompt and auto-type the password, else plain
    # ``sudo`` so the PTY can prompt.
    def _runtime_cmd(self) -> str:
        """The runtime plus its daemon-address flag, if one is set."""
        return " ".join(
            self._q(arg) for arg in runtime_argv(self.runtime, self.docker_host))

    def _captured_runtime(self) -> str:
        if not self.use_sudo:
            return self._runtime_cmd()
        if self._password_mode:
            return f"sudo -S -p {self._q('')} {self._runtime_cmd()}"
        return f"sudo -n {self._runtime_cmd()}"

    def _interactive_runtime(self) -> str:
        if not self.use_sudo:
            return self._runtime_cmd()
        if self._password_mode:
            return f"sudo -p {self._q(self.SUDO_PROMPT)} {self._runtime_cmd()}"
        return f"sudo {self._runtime_cmd()}"

    def _run(self, command: str, *, timeout: Optional[float] = None,
             lookup: bool = False) -> Any:
        """Invoke the injected ``run_command``, feeding the sudo password to
        ``sudo -S`` over stdin only in password mode (so plain ``run_command``
        implementations that take no ``input`` keep working)."""
        kwargs: dict = {"timeout": timeout if timeout is not None else self.timeout}
        if self._password_mode:
            kwargs["input"] = f"{self.sudo_password}\n"
        return self._invoke(command, lookup=lookup, **kwargs)

    def _invoke(self, command: str, *, lookup: bool = False, **kwargs: Any) -> Any:
        """Run *command* via the injected callable and log at DEBUG (visible
        with ``--verbose``). Never logs stdin (may contain a sudo password)."""
        mode = self.runtime + ("+sudo" if self.use_sudo else "")
        logger.debug("docker[%s/%s] run: %s", self.nickname, mode, command)
        try:
            run = self._run_lookup if lookup else self._run_command
            res = run(self.nickname, command, **kwargs)
        except Exception:
            logger.debug("docker[%s/%s] raised for: %s",
                         self.nickname, mode, command, exc_info=True)
            raise
        self._log_result(res)
        return res

    def _log_result(self, res: Any) -> None:
        exit_code = getattr(res, "exit_code", None)
        stdout = getattr(res, "stdout", "") or ""
        stderr = getattr(res, "stderr", "") or ""
        logger.debug(
            "docker[%s] exit=%s stdout=%dB stderr=%dB",
            self.nickname, exit_code, len(stdout), len(stderr),
        )
        if exit_code not in (0, None):
            detail = (stderr or stdout).strip()
            if detail:
                # Cap so a huge docker/SSH dump does not flood the log.
                logger.debug("docker[%s] failure output: %.800s",
                             self.nickname, detail)

    # -- low level ----------------------------------------------------
    def _exec(self, args: str, *, timeout: Optional[float] = None,
              lookup: bool = False) -> Any:
        """Run ``<runtime> <args>`` on the host and return the CommandResult."""
        return self._run(f"{self._captured_runtime()} {args}", timeout=timeout,
                         lookup=lookup)

    def _exec_json(self, args: str, *, timeout: Optional[float] = None,
                   lookup: bool = True) -> List[dict]:
        res = self._exec(args, timeout=timeout, lookup=lookup)
        if getattr(res, "exit_code", 1) != 0:
            raise DockerError((res.stderr or res.stdout or "command failed").strip())
        rows = self._parse_ndjson(res.stdout)
        logger.debug("docker[%s] parsed %d JSON row(s) from %s",
                     self.nickname, len(rows), args.split()[0] if args else "?")
        return rows

    @staticmethod
    def _parse_ndjson(text: str) -> List[dict]:
        """The JSON objects in *text* (see :func:`parse_json_rows`), logging
        the lines that did not parse."""
        rows, skipped = parse_json_rows(text)
        for line in skipped:
            logger.debug("skipping unparseable docker output line: %.200r", line)
        if skipped:
            logger.debug("%d docker output line(s) failed to parse", len(skipped))
        return rows

    # -- runtime detection -------------------------------------------
    def detect_runtime(self) -> Optional[str]:
        """Return ``'docker'`` or ``'podman'`` (whichever the host has), else None."""
        # Call the injected runner directly (not ``_run``): detection must not
        # feed a sudo password on stdin, and it is not a ``<runtime> …`` command.
        # Use ``sh -c`` (not ``sh -lc``): a login shell sources profiles that
        # often hang on non-interactive SSH and burn the full command timeout.
        if self._windows:
            cmd = ("where docker >nul 2>&1 && echo docker || "
                   "(where podman >nul 2>&1 && echo podman)")
        else:
            cmd = (
                "sh -c 'command -v docker >/dev/null 2>&1 && echo docker || "
                "(command -v podman >/dev/null 2>&1 && echo podman)'"
            )
        res = self._invoke(cmd, timeout=self.timeout, lookup=True)
        out = (getattr(res, "stdout", "") or "").strip().lower()
        # The probe itself never fails (``… || …``), so a failure here is the
        # connection (timeout, unverified host key, refused login): that, not
        # "neither found", is what the caller should report.
        code = getattr(res, "exit_code", 0)
        self.detect_error = None
        if not out and code not in (0, 1, None):
            self.detect_error = ((getattr(res, "stderr", "") or "").strip()
                                 or "Command failed")
        runtime = detected_runtime(out)
        if runtime:
            logger.debug("docker[%s] detected runtime: %s", self.nickname, runtime)
        else:
            logger.debug("docker[%s] detected runtime: none (stdout=%r)",
                         self.nickname, out)
        return runtime

    def find_rootless_socket(self) -> Optional[str]:
        """``unix://`` address of the first rootless/desktop Docker socket that
        exists on the host, else None. POSIX hosts only (``None`` under
        ``cmd``). Like :meth:`detect_runtime`, this is not a ``<runtime> …``
        command and never uses sudo."""
        if self._windows:
            return None
        loop = ("for s in " + " ".join(self._ROOTLESS_SOCKETS)
                + '; do [ -S "$s" ] && { echo "$s"; exit 0; }; done; exit 1')
        res = self._invoke(f"sh -c {self._q(loop)}", timeout=self.timeout, lookup=True)
        if getattr(res, "exit_code", 1) != 0:
            return None
        lines = (getattr(res, "stdout", "") or "").strip().splitlines()
        path = lines[-1].strip() if lines else ""
        if not path.startswith("/"):
            return None
        logger.debug("docker[%s] found rootless socket: %s", self.nickname, path)
        return normalize_docker_host(path)

    # -- queries ------------------------------------------------------
    def ps(self, all: bool = True) -> List[dict]:
        flag = "-a " if all else ""
        return self._exec_json(f"ps {flag}--format {self._q(_PS_FORMAT)}")

    def stats(self) -> List[dict]:
        return self._exec_json(f"stats --no-stream --format {self._q(_STATS_FORMAT)}")

    def stats_one(self, container_id: str) -> dict:
        """One-shot stats for a single container (empty dict on failure/empty)."""
        rows = self._exec_json(
            f"stats --no-stream --format {self._q(_STATS_FORMAT)} {self._q(container_id)}")
        return rows[0] if rows else {}

    def container_usage(self) -> List[dict]:
        """``[{ID, Image, State, Mounts, Networks}]`` for every container;
        Mounts and Networks are comma-separated names (absent on a runtime
        whose ``ps`` lacks those fields)."""
        # --no-trunc: by default ``.Mounts`` cuts long volume names short,
        # which would then not match the Volumes list.
        try:
            return self._exec_json(
                f"ps -a --no-trunc --format {self._q(_USAGE_FORMAT)}")
        except DockerError:
            return self._exec_json(
                f"ps -a --no-trunc --format {self._q(_USAGE_BASIC_FORMAT)}")

    def images(self) -> List[dict]:
        return self._exec_json(f"images --format {self._q(_IMAGES_FORMAT)}")

    def volumes(self) -> List[dict]:
        return self._exec_json(f"volume ls --format {self._q(_JSON_FORMAT)}")

    def volume_inspect(self, name: str) -> dict:
        rows = self._exec_json(f"volume inspect {self._q(name)} --format {self._q(_JSON_FORMAT)}")
        return rows[0] if rows else {}

    def remove_volume(self, name: str, *, force: bool = False) -> Any:
        flag = " -f" if force else ""
        return self._exec(f"volume rm{flag} {self._q(name)}")

    def networks(self) -> List[dict]:
        """Available networks: ``[{Name, Driver, ...}, ...]``.

        Podman spells the keys in lower case (``name``, ``id``, ``driver``) and
        has no ``Scope``; they are mapped to Docker's names here. A named
        template cannot be shared because Podman rejects ``.Scope``."""
        rows = self._exec_json(f"network ls --format {self._q(_JSON_FORMAT)}")
        return [self._docker_network_keys(r) for r in rows]

    @staticmethod
    def _docker_network_keys(row: dict) -> dict:
        out = dict(row)
        for podman_key, docker_key in (("name", "Name"), ("id", "ID"),
                                       ("driver", "Driver")):
            if not out.get(docker_key) and out.get(podman_key):
                value = out[podman_key]
                out[docker_key] = value[:12] if docker_key == "ID" else value
        return out

    def network_inspect(self, name: str) -> dict:
        rows = self._exec_json(f"network inspect {self._q(name)} --format {self._q(_JSON_FORMAT)}")
        return rows[0] if rows else {}

    def network_connect(self, network: str, container_id: str) -> Any:
        return self._checked(f"network connect {self._q(network)} {self._q(container_id)}")

    def network_disconnect(self, network: str, container_id: str) -> Any:
        return self._checked(
            f"network disconnect {self._q(network)} {self._q(container_id)}")

    def _checked(self, args: str, **kwargs: Any) -> Any:
        res = self._exec(args, **kwargs)
        if getattr(res, "exit_code", 1) != 0:
            raise DockerError((res.stderr or res.stdout or "command failed").strip())
        return res

    def remove_network(self, name: str) -> Any:
        return self._exec(f"network rm {self._q(name)}")

    def ping(self) -> Any:
        """Cheap access probe (``<runtime> ps -q``); returns the CommandResult so
        callers can inspect exit_code/stderr (e.g. to detect a permission error
        and decide whether to retry with sudo)."""
        return self._exec("ps -q", lookup=True)

    def logs_snapshot(self, container_id: str, *, tail: int = 100,
                      timestamps: bool = False) -> str:
        """Return the last ``tail`` log lines (non-following) as text."""
        ts = "-t " if timestamps else ""
        res = self._exec(f"logs {ts}--tail {int(tail)} {self._q(container_id)}")
        # docker writes container logs to both stdout and stderr; show both.
        return ((res.stdout or "") + (res.stderr or "")).rstrip("\n")

    # -- actions ------------------------------------------------------
    _LIFECYCLE = {"start", "stop", "restart", "kill", "pause", "unpause", "rm"}
    # Stopping waits for the container's own grace period (compose
    # ``stop_grace_period``, ``docker run --stop-timeout``), which databases
    # commonly set to minutes; the default command timeout would give up while
    # Docker is still doing exactly what it was asked to (#1456).
    _SLOW_ACTION_TIMEOUT = 600.0
    _SLOW_LIFECYCLE = {"stop", "restart"}

    def lifecycle(self, action: str, container_id: str, *, force: bool = False) -> Any:
        if action not in self._LIFECYCLE:
            raise ValueError(f"unsupported action: {action!r}")
        flag = " -f" if (force and action == "rm") else ""
        timeout = (self._SLOW_ACTION_TIMEOUT
                   if action in self._SLOW_LIFECYCLE else None)
        return self._exec(f"{action}{flag} {self._q(container_id)}",
                          timeout=timeout)

    def remove_image(self, image_id: str, *, force: bool = False) -> Any:
        flag = " -f" if force else ""
        return self._exec(f"rmi{flag} {self._q(image_id)}")

    def system_df(self) -> List[dict]:
        """Disk usage per kind: ``[{Type, Size, Reclaimable}, ...]``."""
        # Docker measures every image, volume and layer for this.
        return self._exec_json(f"system df --format {self._q(_DF_FORMAT)}", lookup=False)

    def system_prune(self) -> Any:
        return self._exec("system prune -f")

    def volume_prune(self) -> Any:
        return self._exec("volume prune -f")

    # -- command strings for ctx.open_command_terminal ----------------
    # These return shell command strings (run on the host) for streamed /
    # interactive output that a captured run_command cannot show.
    def logs_follow_command(self, container_id: str, *, tail: int = 100,
                            timestamps: bool = False) -> str:
        parts = [self._interactive_runtime(), "logs", "-f"]
        if timestamps:
            parts.append("-t")
        if tail:
            parts += ["--tail", str(int(tail))]
        parts.append(self._q(container_id))
        return " ".join(parts)

    def logs_follow_stream_command(self, container_id: str, *, tail: int = 100,
                                   timestamps: bool = False) -> str:
        """Same as :meth:`logs_follow_command` but with the captured runtime
        (``sudo -S`` / ``sudo -n``) so a non-PTY stream can feed a password."""
        parts = [self._captured_runtime(), "logs", "-f"]
        if timestamps:
            parts.append("-t")
        if tail:
            parts += ["--tail", str(int(tail))]
        parts.append(self._q(container_id))
        return " ".join(parts)

    def exec_shell_command(self, container_id: str, *, user: Optional[str] = None,
                           workdir: Optional[str] = None,
                           environment: str = "", name: str = "") -> str:
        """`exec -it` into the container, preferring bash with an sh fallback.

        The shell is resolved via the container's PATH (not hard-coded
        ``/bin/bash``/``/bin/sh``), so images whose shell lives elsewhere still
        work. A single ``exec`` is used so exiting bash with a non-zero status
        does not spuriously re-open sh.

        A Toolbox or Distrobox container (*environment*, from
        :func:`environment_kind`, with its *name*) is entered with its own
        tool instead, as the user, in their home and with their shell; see
        :meth:`_enter_environment_command`."""
        c = self._q(container_id)
        opts = ""
        if user:
            opts += f"-u {self._q(user)} "
        if workdir:
            opts += f"-w {self._q(workdir)} "
        # Resolved inside the container by its own PATH; prefer bash, else sh.
        picker = "command -v bash >/dev/null 2>&1 && exec bash || exec sh"
        exec_cmd = (f"{self._interactive_runtime()} exec -it {opts}{c} "
                    f"sh -c {self._q(picker)}")
        if environment and name and not (user or workdir):
            enter = self._enter_environment_command(
                environment, name, container_id, picker)
            if enter:
                return enter
        return exec_cmd

    def _enter_environment_command(self, environment: str, name: str,
                                   container_id: str, picker: str) -> Optional[str]:
        """``toolbox enter`` / ``distrobox enter`` for a container that tool
        made, falling back to a plain ``exec`` if the tool is not installed.

        None where the tool cannot reach the container: the tools talk to the
        user's own runtime, so not through sudo or another daemon address,
        and Toolbox only to Podman. Windows has neither tool."""
        if self.use_sudo or self.docker_host or self._windows:
            return None
        if environment == TOOLBOX:
            if self.runtime != "podman":
                return None
            enter = ["toolbox", "enter", name]
        elif environment == DISTROBOX:
            # Distrobox picks Podman when both are installed: point it at
            # the runtime this console lists.
            enter = ["env", f"DBX_CONTAINER_MANAGER={self.runtime}",
                     "distrobox", "enter", name]
        else:
            return None
        # Run by sh, whatever the login shell is, so the quoting is sh's.
        fallback = shlex.join(
            [self.runtime, "exec", "-it", container_id, "sh", "-c", picker])
        script = (f"if command -v {environment} >/dev/null 2>&1; "
                  f"then exec {shlex.join(enter)}; else exec {fallback}; fi")
        return f"sh -c {self._q(script)}"

    def stats_stream_command(self) -> str:
        return f"{self._interactive_runtime()} stats"

    def events_command(self) -> str:
        """Stream container lifecycle events as NDJSON (for in-page updates).

        Uses the captured runtime so a non-PTY stream can feed ``sudo -S``.
        """
        return (
            f"{self._captured_runtime()} events "
            f"--filter type=container --format {self._q(_JSON_FORMAT)}"
        )

    # -- details / inspect -------------------------------------------
    def inspect(self, container_id: str) -> dict:
        """Full ``inspect`` of a container as a dict (empty on failure)."""
        rows = self._exec_json(
            f"inspect {self._q(container_id)} --format {self._q(_JSON_FORMAT)}")
        return rows[0] if rows else {}

    # -- images ------------------------------------------------------
    def image_history(self, image: str) -> List[dict]:
        return self._exec_json(
            f"history --no-trunc --format {self._q(_HISTORY_FORMAT)} {self._q(image)}")

    def image_prune(self) -> Any:
        return self._exec("image prune -f")

    # -- image updates ---------------------------------------------------
    _DIGESTS_FORMAT = (
        '{"ID":{{json .ID}},"RepoTags":{{json .RepoTags}},'
        '"RepoDigests":{{json .RepoDigests}}}'
    )

    def image_digests(self, image_ids: Sequence[str]) -> List[dict]:
        """``[{ID, RepoTags, RepoDigests}]`` for *image_ids*: the registry
        digests each local image was pulled as, to compare with what the
        registry serves now. Same template on Docker and Podman."""
        ids = [i for i in image_ids if i]
        if not ids:
            return []
        quoted = " ".join(self._q(i) for i in ids)
        return self._exec_json(
            f"image inspect --format {self._q(self._DIGESTS_FORMAT)} {quoted}")

    # -- volume files (through a throwaway helper container) ---------------
    # Volume data lives under the daemon's root-only directory, so it is read
    # from inside a container that mounts the volume read-only, with no
    # network. busybox is tiny and has ``stat -c``; it is pulled on first use.
    VOLUME_HELPER_IMAGE = "docker.io/library/busybox:latest"
    _LIST_SCRIPT = (
        'cd "/v$1" || exit 2; for f in .* *; do case "$f" in .|..) continue;; esac; '
        '[ -e "$f" ] || [ -L "$f" ] || continue; '
        'stat -c "%F|%s|%Y|%n" -- "$f"; done'
    )

    def _volume_run(self, volume: str, script: str, path: str) -> Any:
        mount = f"{volume}:/v:ro"
        return self._exec(
            f"run --rm --network none -v {self._q(mount)} "
            f"{self.VOLUME_HELPER_IMAGE} sh -c {self._q(script)} sh {self._q(path)}",
            timeout=max(self.timeout, 120))

    @staticmethod
    def _volume_path(path: str) -> str:
        """A path inside the volume, normalised to ``/a/b`` (``/`` for the
        root). ``..`` cannot climb out of the mount."""
        parts: List[str] = []
        for part in (path or "/").split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(part)
        return "/" + "/".join(parts)

    def volume_list(self, volume: str, path: str = "/") -> List[dict]:
        """Entries of *path* inside *volume*: ``[{name, type, size, mtime}]``
        with type ``dir`` / ``file`` / ``link`` / ``other``, directories
        first, then by name."""
        res = self._volume_run(volume, self._LIST_SCRIPT, self._volume_path(path))
        if getattr(res, "exit_code", 1) != 0:
            raise DockerError((res.stderr or res.stdout or "listing failed").strip())
        kinds = {"directory": "dir", "regular file": "file",
                 "regular empty file": "file", "symbolic link": "link"}
        entries = []
        for line in (res.stdout or "").splitlines():
            ftype, _sep, rest = line.partition("|")
            size, _sep, rest = rest.partition("|")
            mtime, _sep, name = rest.partition("|")
            if not name:
                continue
            entries.append({
                "name": name,
                "type": kinds.get(ftype.strip().lower(), "other"),
                "size": int(size) if size.isdigit() else 0,
                "mtime": int(mtime) if mtime.isdigit() else 0,
            })
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        return entries

    VOLUME_PREVIEW_BYTES = 1024 * 1024

    def volume_read(self, volume: str, path: str) -> str:
        """The first megabyte of a file inside *volume*, as text."""
        script = f'head -c {self.VOLUME_PREVIEW_BYTES} "/v$1"'
        res = self._volume_run(volume, script, self._volume_path(path))
        if getattr(res, "exit_code", 1) != 0:
            raise DockerError((res.stderr or res.stdout or "read failed").strip())
        return res.stdout or ""

    def volume_shell_command(self, volume: str) -> str:
        """Interactive shell in a throwaway container with *volume* mounted
        read-write at ``/volume``."""
        mount = f"{volume}:/volume"
        return (f"{self._interactive_runtime()} run --rm -it "
                f"-v {self._q(mount)} -w /volume {self.VOLUME_HELPER_IMAGE} sh")

    def pull_command(self, ref: str) -> str:
        """Streamed `pull` (progress shown in a terminal tab)."""
        return f"{self._interactive_runtime()} pull {self._q(ref)}"

    # -- compose -----------------------------------------------------
    _COMPOSE_ACTIONS = {"stop", "start", "restart"}

    def compose_ls(self) -> List[dict]:
        """Compose projects: ``[{Name, Status, ConfigFiles}, ...]`` (Compose v2).

        Older Compose builds support neither ``--all`` (include stopped projects)
        nor ``--format json``, so we degrade through the variants on an
        "unknown flag" error and parse the plain table as the last resort."""
        # (args, returns-json) in order of richest → most compatible.
        variants = (
            ("compose ls --all --format json", True),
            ("compose ls --format json", True),
            ("compose ls --all", False),
            ("compose ls", False),
        )
        res = None
        for args, is_json in variants:
            res = self._exec(args, lookup=True)
            if getattr(res, "exit_code", 1) == 0:
                return self._locate_config_files(
                    self._parse_ndjson(res.stdout) if is_json
                    else self._parse_compose_table(res.stdout))
            text = ((res.stderr or "") + (res.stdout or "")).lower()
            if not ("unknown flag" in text or "unknown shorthand" in text
                    or "--all" in text or "--format" in text):
                break  # a real error (daemon down, no compose) — stop degrading
        raise DockerError(
            ((getattr(res, "stderr", "") or getattr(res, "stdout", "") or "command failed")).strip())

    def _locate_config_files(self, projects: List[dict]) -> List[dict]:
        """Give the files of *projects* their folder where ``compose ls`` has
        none. docker-compose v1 records ``-f`` as it was typed, so the list
        says ``docker-compose.yml``; the folder is only on the containers,
        which are asked for it when a project needs it (#1488)."""
        lacking = [p for p in projects
                   if any(not _is_absolute(f) for f in
                          self.split_config_files(p.get("ConfigFiles")))]
        if not lacking:
            return projects
        try:
            containers = self.ps()
        except Exception:  # the list is still useful without the folders
            logger.debug("could not look up compose folders", exc_info=True)
            return projects
        for project in lacking:
            files = self.project_config_files(
                c for c in containers if c.get("Project") == project.get("Name"))
            if files:
                project["ConfigFiles"] = ",".join(files)
        return projects

    @classmethod
    def project_config_files(cls, containers: Iterable[dict]) -> List[str]:
        """Every compose file the ``ps`` rows of one project were created
        from, in order and without repeats. Stacks started from different
        files in one folder share a project name, so no single container
        knows them all (#1488)."""
        files: List[str] = []
        for c in containers:
            for path in cls._absolute_config_files(
                    cls.split_config_files(c.get("ComposeFiles")),
                    c.get("ComposeDir") or ""):
                if path not in files:
                    files.append(path)
        return files

    @staticmethod
    def _absolute_config_files(files: List[str], folder: str) -> List[str]:
        """*files* with the project *folder* put in front of relative ones.

        The folder is by default that of the first file, while the paths are
        relative to where Compose was run: ``-f app/a.yml`` run in ``/srv``
        gives the folder ``/srv/app``."""
        if not files or not _is_absolute(folder):
            return files
        folder = folder.rstrip("/") or "/"
        first_dir = "" if _is_absolute(files[0]) else posixpath.dirname(files[0])
        run_dir = folder
        if first_dir and folder.endswith("/" + first_dir):
            run_dir = folder[:-len(first_dir)]
        out = []
        for path in files:
            if _is_absolute(path) or path == "-":  # "-": read from stdin
                out.append(path)
            elif posixpath.dirname(path) == first_dir:
                out.append(posixpath.join(folder, posixpath.basename(path)))
            else:
                out.append(posixpath.normpath(posixpath.join(run_dir, path)))
        return out

    @staticmethod
    def _parse_compose_table(text: str) -> List[dict]:
        """Parse the columnar ``docker compose ls`` output (no ``--format``).

        Columns are separated by runs of 2+ spaces:
        ``NAME    STATUS    CONFIG FILES``."""
        lines = [ln for ln in (text or "").splitlines() if ln.strip()]
        if lines and lines[0].strip().upper().startswith("NAME"):
            lines = lines[1:]
        out: List[dict] = []
        for line in lines:
            cols = re.split(r"\s{2,}", line.strip())
            row = {"Name": cols[0]}
            if len(cols) > 1:
                row["Status"] = cols[1]
            if len(cols) > 2:
                row["ConfigFiles"] = cols[2]
            out.append(row)
        return out

    @staticmethod
    def split_config_files(config_files: Union[str, Sequence[str], None]) -> List[str]:
        """``compose ls`` lists every file of a project comma-separated (base
        file first, then overrides) — return them as a list, in order."""
        if not config_files:
            return []
        if isinstance(config_files, str):
            config_files = config_files.split(",")
        return [f.strip() for f in config_files if f and f.strip()]

    def _compose_target(self, project: Optional[str],
                        config_files: Union[str, Sequence[str], None]) -> str:
        """``-p <project> -f <file> …``: the project as Compose itself names it,
        with *all* its files. Passing only the base file drops the overrides, so
        Compose sees a different config and recreates the services they touch
        (#1456)."""
        parts: List[str] = []
        if project:
            parts += ["-p", self._q(project)]
        for path in self.split_config_files(config_files):
            parts += ["-f", self._q(path)]
        return " ".join(parts)

    def compose(self, project: str, action: str,
                config_files: Union[str, Sequence[str], None] = None) -> Any:
        """Quick captured compose action on an existing project's containers.

        With the project's files Compose behaves as it does when run in the
        project folder; without them it only knows the containers that exist.
        A project whose files are gone from the host falls back to the latter."""
        if action not in self._COMPOSE_ACTIONS:
            raise ValueError(f"unsupported compose action: {action!r}")
        files = self.split_config_files(config_files)
        res = self._exec(f"compose {self._compose_target(project, files)} {action}",
                         timeout=self._SLOW_ACTION_TIMEOUT)
        if files and getattr(res, "exit_code", 1) != 0:
            text = ((res.stderr or "") + (res.stdout or "")).lower()
            if "no such file" in text and any(f.lower() in text for f in files):
                res = self._exec(f"compose -p {self._q(project)} {action}",
                                 timeout=self._SLOW_ACTION_TIMEOUT)
        return res

    def compose_ps(self, project: str) -> List[dict]:
        """Per-service breakdown of a compose project: ``[{Name, Service, State,
        Status, Ports}, ...]``, stopped and crashed services included (``-a``):
        those are the ones a user opens this view for. Degrades like
        :meth:`compose_ls` when a flag isn't supported (older Compose) —
        parsing the plain table instead."""
        p = self._q(project)
        for args, is_json in ((f"compose -p {p} ps -a --format json", True),
                              (f"compose -p {p} ps --format json", True),
                              (f"compose -p {p} ps -a", False),
                              (f"compose -p {p} ps", False)):
            res = self._exec(args, lookup=True)
            if getattr(res, "exit_code", 1) == 0:
                return (self._parse_ndjson(res.stdout) if is_json
                        else self._parse_compose_table(res.stdout))
            text = ((res.stderr or "") + (res.stdout or "")).lower()
            if not ("unknown flag" in text or "unknown shorthand" in text
                    or "--format" in text):
                raise DockerError(
                    ((res.stderr or res.stdout or "command failed")).strip())
        return self._parse_compose_table(res.stdout)

    def compose_up_command(self, config_files: Union[str, Sequence[str]],
                           project: Optional[str] = None, *,
                           force_recreate: bool = False,
                           pull: bool = False,
                           extra_args: Sequence[str] = ()) -> str:
        """Streamed `compose up -d` from the project's files: like running it in
        the project folder, it creates/starts what is missing and recreates only
        services whose configuration changed.

        ``extra_args`` is an argv the user typed (``--scale web=2``, service
        names, …): every token is quoted, so it reaches ``compose up`` as
        arguments and never as shell syntax."""
        parts = [f"{self._interactive_runtime()} compose",
                 self._compose_target(project, config_files), "up -d"]
        if pull:
            # Fetch newer images first; services whose image changed are
            # recreated by the same `up`.
            parts.append("--pull always")
        if force_recreate:
            parts.append("--force-recreate")
        parts += [self._q(arg) for arg in extra_args]
        return " ".join(p for p in parts if p)

    def compose_logs_snapshot(self, project: str, *, tail: int = 100,
                              timestamps: bool = False) -> str:
        """The last ``tail`` lines of every service of *project*, merged and
        prefixed with the service name, as Compose prints them."""
        ts = "-t " if timestamps else ""
        res = self._exec(f"compose -p {self._q(project)} logs --no-color {ts}"
                         f"--tail {int(tail)}")
        if getattr(res, "exit_code", 1) != 0:
            raise DockerError((res.stderr or res.stdout or "command failed").strip())
        return (res.stdout or "").rstrip("\n")

    def compose_logs_follow_command(self, project: str, *, tail: int = 100,
                                    timestamps: bool = False,
                                    interactive: bool = False) -> str:
        """``compose logs -f`` for a whole stack: the interactive form for a
        terminal tab, the captured form for the in-app stream."""
        runtime = self._interactive_runtime() if interactive else self._captured_runtime()
        parts = [runtime, "compose", "-p", self._q(project), "logs", "-f"]
        if not interactive:
            parts.append("--no-color")
        if timestamps:
            parts.append("-t")
        if tail:
            parts += ["--tail", str(int(tail))]
        return " ".join(parts)

    def compose_down_command(self, project: str) -> str:
        """Streamed `compose down` (tear the stack down) by project name."""
        return (f"{self._interactive_runtime()} compose "
                f"-p {self._q(project)} down")

    # -- a new stack from a folder or compose file ---------------------
    # The names Compose looks for in a project folder, in its own order. The
    # first override file is used along with the base file.
    COMPOSE_FILES = ("compose.yaml", "compose.yml",
                     "docker-compose.yml", "docker-compose.yaml")
    COMPOSE_OVERRIDES = ("compose.override.yml", "compose.override.yaml",
                         "docker-compose.override.yml", "docker-compose.override.yaml")

    # Prints the absolute folder ("P"), the file when a file was named ("F"),
    # then its folders ("s" with a compose file inside, else "d") and YAML
    # files ("f").
    _FOLDER_SCRIPT = r"""unset CDPATH
p=$1
case $p in
  '') p=$HOME;;
  '~') p=$HOME;;
  '~/'*) p=$HOME/${p#??};;
esac
file=
if [ -f "$p" ]; then file=$(basename -- "$p"); p=$(dirname -- "$p"); fi
cd -- "$p" 2>/dev/null && [ -r . ] || exit 3
printf 'P|%s\n' "$(pwd)"
[ -z "$file" ] || printf 'F|%s\n' "$file"
for e in *; do
  if [ -d "$e" ]; then
    kind=d
    for c in COMPOSE_NAMES; do
      if [ -f "$e/$c" ]; then kind=s; break; fi
    done
    printf '%s|%s\n' "$kind" "$e"
  elif [ -f "$e" ]; then
    case $e in *.yml|*.yaml) printf 'f|%s\n' "$e";; esac
  fi
done
""".replace("COMPOSE_NAMES", " ".join(COMPOSE_FILES))

    def compose_folder(self, path: str = "") -> dict:
        """What a new stack can be started from at *path* on the host: a
        folder, a compose file in it, or ``""`` for the home folder.

        Returns ``{"path", "parent", "entries", "files", "is_file"}``:
        the absolute folder and its parent (``""`` at the top), its folders
        and YAML files as ``[{name, path, type}]`` (type ``stack`` is a folder
        holding a compose file, else ``dir`` / ``file``), and the files
        ``compose up`` would use there: the named file, or what Compose finds
        by itself in the folder (empty when there is none)."""
        if self._windows:
            folder, chosen, found = self._windows_folder(path)
            join, parent = ntpath.join, ntpath.dirname(folder)
        else:
            res = self._host_sh(self._FOLDER_SCRIPT, path, privileged=False)
            if (getattr(res, "exit_code", 1) == 3 and self.use_sudo
                    and path.startswith("/")):
                # A folder only root may read, as for reading its files.
                res = self._host_sh(self._FOLDER_SCRIPT, path, privileged=True)
            if getattr(res, "exit_code", 1) == 3:
                raise FolderError(path)
            if getattr(res, "exit_code", 1) != 0:
                raise DockerError((res.stderr or res.stdout or "listing failed").strip())
            folder, chosen, found = "", "", []
            for line in (res.stdout or "").splitlines():
                kind, _sep, name = line.partition("|")
                if kind == "P":
                    folder = name
                elif kind == "F":
                    chosen = name
                elif kind in ("s", "d", "f") and name:
                    found.append((kind, name))
            if not folder:
                raise DockerError("listing failed")
            join, parent = posixpath.join, posixpath.dirname(folder)
        kinds = {"s": "stack", "d": "dir", "f": "file"}
        found.sort(key=lambda e: (e[0] == "f", e[1].lower()))
        if chosen:
            files = [chosen]
        else:
            names = {name for kind, name in found if kind == "f"}
            files = [n for n in self.COMPOSE_FILES if n in names][:1]
            if files:
                files += [n for n in self.COMPOSE_OVERRIDES if n in names][:1]
        return {
            "path": folder,
            "parent": "" if parent == folder else parent,
            "entries": [{"name": name, "path": join(folder, name),
                         "type": kinds[kind]} for kind, name in found],
            "files": [join(folder, name) for name in files],
            "is_file": bool(chosen),
        }

    def _windows_folder(self, path: str) -> Tuple[str, str, List[Tuple[str, str]]]:
        """:attr:`_FOLDER_SCRIPT` for this Windows computer, which has no sh."""
        folder = os.path.abspath(os.path.expanduser(path or "~"))
        chosen = ""
        if os.path.isfile(folder):
            folder, chosen = os.path.split(folder)
        found = []
        try:
            for name in os.listdir(folder):
                full = os.path.join(folder, name)
                if os.path.isdir(full):
                    stack = any(os.path.isfile(os.path.join(full, c))
                                for c in self.COMPOSE_FILES)
                    if not name.startswith("."):
                        found.append(("s" if stack else "d", name))
                elif name.lower().endswith((".yml", ".yaml")):
                    found.append(("f", name))
        except OSError as exc:
            raise FolderError(path) from exc
        return folder, chosen, found

    def compose_services(self, config_files: Union[str, Sequence[str]]) -> List[dict]:
        """The services ``compose up`` would start from *config_files*:
        ``[{name, image, scale}]``, where scale is how many containers the
        files ask for (0 = none). Compose reads the files itself, so
        overrides, ``.env`` and profiles count as they will for ``up``.

        A Compose without JSON output gives the names only (scale 1)."""
        target = self._compose_target(None, config_files)
        res = self._exec(f"compose {target} config --format json")
        if getattr(res, "exit_code", 1) == 0:
            # Not _parse_ndjson: it logs what it cannot parse, and this text
            # holds the stack's environment, passwords included.
            text = res.stdout or ""
            try:
                services = json.loads(text[text.index("{"):]).get("services") or {}
            except (ValueError, AttributeError):
                raise DockerError("unexpected output from compose config") from None
            return [{"name": name, "image": str((spec or {}).get("image") or ""),
                     "scale": self._service_scale(spec or {})}
                    for name, spec in services.items()]
        text = ((res.stderr or "") + (res.stdout or "")).lower()
        if any(t in text for t in ("unknown flag", "unrecognized arguments",
                                   "no such option")):
            res = self._exec(f"compose {target} config --services")
            if getattr(res, "exit_code", 1) == 0:
                return [{"name": name.strip(), "image": "", "scale": 1}
                        for name in (res.stdout or "").splitlines() if name.strip()]
        raise DockerError((res.stderr or res.stdout or "command failed").strip())

    @staticmethod
    def _service_scale(spec: dict) -> int:
        deploy = spec.get("deploy")
        for value in (spec.get("scale"),
                      deploy.get("replicas") if isinstance(deploy, dict) else None):
            if value is not None:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    break
        return 1

    @staticmethod
    def scale_args(services: Iterable[dict], wanted: Iterable[str]) -> List[str]:
        """``--scale`` options that start only the *wanted* ones of
        *services* (see :meth:`compose_services`). A service that already does
        what is wanted is left to its files, with the scale they set."""
        wanted = set(wanted)
        args: List[str] = []
        for service in services:
            on = service["name"] in wanted
            if on != (service["scale"] > 0):
                args += ["--scale", f"{service['name']}={int(on)}"]
        return args

    # -- misc --------------------------------------------------------
    def read_file(self, path: str) -> str:
        """Read a host file (e.g. a compose file) via ``cat`` (``type`` under
        ``cmd``) — NOT a docker command, so it is not runtime-prefixed (sudo
        still honoured)."""
        if self._password_mode:
            prefix = f"sudo -S -p {self._q('')} "
        elif self.use_sudo:
            prefix = "sudo -n "
        else:
            prefix = ""
        reader = "type" if self._windows else "cat"
        res = self._run(f"{prefix}{reader} {self._q(path)}")
        if getattr(res, "exit_code", 1) != 0:
            raise DockerError((res.stderr or res.stdout or "read failed").strip())
        return res.stdout or ""

    def _file_prefix(self) -> str:
        if self._password_mode:
            return f"sudo -S -p {self._q('')} "
        if self.use_sudo:
            return "sudo -n "
        return ""

    @property
    def can_write_files(self) -> bool:
        """Writing host files needs a POSIX shell (not the local Windows cmd)."""
        return not self._windows

    # Writes the draft as the connecting user, never with sudo: stdin carries
    # the file content and nothing else. mktemp creates a new file (O_EXCL,
    # mode 0600) with an unpredictable name in the user's temp directory.
    _DRAFT_SCRIPT = 'umask 077; d=$(mktemp) || exit 1; cat > "$d" || { rm -f "$d"; exit 1; }; printf %s "$d"'

    # Publishes a validated draft over the compose file: the only step that
    # may run with sudo. It reads nothing from stdin (a password sudo did
    # not need is never consumed as data). The copy goes to a fresh,
    # exclusively created file next to the target, gets the target's owner
    # and mode, is flushed, then renamed over it: the original is replaced
    # whole or left untouched, never truncated. A symlinked compose file is
    # resolved so its real target is updated and the link is kept.
    _PUBLISH_SCRIPT = r"""exec </dev/null
set -eu
src=$1
dst=$(readlink -f -- "$2")
[ -f "$dst" ] || { echo "not a regular file: $dst" >&2; exit 1; }
if mode=$(stat -c %a -- "$dst" 2>/dev/null); then
  owner=$(stat -c %u:%g -- "$dst")
else
  mode=$(stat -f %Lp -- "$dst"); owner=$(stat -f %u:%g -- "$dst")
fi
new=$(mktemp "$(dirname -- "$dst")/.sshpilot-XXXXXXXX")
trap 'rm -f -- "$new"' EXIT
cat -- "$src" > "$new"
chown -- "$owner" "$new"
chmod -- "$mode" "$new"
sync -- "$new" 2>/dev/null || sync
mv -f -- "$new" "$dst"
trap - EXIT
"""

    def _host_sh(self, script: str, *args: str, privileged: bool,
                 content: Optional[str] = None) -> Any:
        """Run a POSIX ``sh`` script on the host. Only *privileged* runs get
        the sudo prefix, and only they are fed the sudo password; *content*
        is only ever sent to an unprivileged run, so the two never share a
        stream."""
        argv = " ".join(self._q(a) for a in args)
        prefix = self._file_prefix() if privileged else ""
        command = f"{prefix}sh -c {self._q(script)} sh {argv}".rstrip()
        kwargs: dict = {"timeout": self.timeout}
        if privileged and content is not None:
            raise ValueError("content is never sent to a privileged command")
        if privileged and self._password_mode:
            kwargs["input"] = f"{self.sudo_password}\n"
        elif content is not None:
            kwargs["input"] = content
        return self._invoke(command, **kwargs)

    def save_compose_file(self, project: str,
                          config_files: Union[str, Sequence[str], None],
                          path: str, text: str) -> None:
        """Replace compose file *path* with *text*, but only if Compose accepts
        the project with the new file in place of the old one.

        1. The draft goes to a private temp file of the connecting user
           (no sudo; stdin carries only the text).
        2. ``compose config -q`` checks the project with the draft in place
           of *path*. ``--project-directory`` is the folder of the project's
           first file, as Compose would pick, so relative paths and ``.env``
           resolve exactly as for the saved file.
        3. Only then is the draft published (see ``_PUBLISH_SCRIPT``): with
           sudo when the console uses it, atomically, keeping owner and mode.

        The temp draft is always removed. A draft Compose rejects raises its
        error, with the temp path shown as *path*."""
        if not self.can_write_files:
            raise DockerError("Editing files is not supported on this host")
        files = self.split_config_files(config_files)
        if path not in files:
            files.append(path)
        project_dir = files[0].rsplit("/", 1)[0] or "/"
        res = self._host_sh(self._DRAFT_SCRIPT, privileged=False, content=text)
        draft = (getattr(res, "stdout", "") or "").strip()
        if getattr(res, "exit_code", 1) != 0 or not draft.startswith("/"):
            raise DockerError((res.stderr or res.stdout or "write failed").strip())
        try:
            target = " ".join(
                ["-p", self._q(project), "--project-directory", self._q(project_dir)]
                + [part for f in files for part in ("-f", self._q(draft if f == path else f))])
            check = self._exec(f"compose {target} config -q")
            if getattr(check, "exit_code", 1) != 0:
                detail = (check.stderr or check.stdout or "invalid compose file").strip()
                raise DockerError(detail.replace(draft, path))
            res = self._host_sh(self._PUBLISH_SCRIPT, draft, path, privileged=True)
            if getattr(res, "exit_code", 1) != 0:
                raise DockerError((res.stderr or res.stdout or "write failed").strip())
        finally:
            self._host_sh('rm -f -- "$1"', draft, privileged=False)

    # -- container creation ------------------------------------------
    def create_run_args(self, image: str, *, name: Optional[str] = None,
                        ports=None, volumes=None, envs=None,
                        restart: Optional[str] = None,
                        command: Union[str, List[str], None] = None,
                        network: Optional[str] = None,
                        interactive: bool = False, tty: bool = False,
                        user: Optional[str] = None,
                        memory: Optional[str] = None,
                        cpus: Optional[str] = None) -> str:
        """Build the ``run -d …`` argument string. ``ports``/``volumes`` are
        ``[(a, b), …]`` → ``a:b``; ``envs`` is ``[(k, v), …]`` → ``k=v``; all
        values are shell-quoted.

        ``command`` is an argv: a list is used as-is, a string is ``shlex.split``;
        either way every token is quoted (:meth:`_q`), so a value can never break out
        of its argument into the remote shell. (A malformed string raises
        ``ValueError`` from ``shlex.split`` — callers validate before calling.)

        Advanced flags (all optional): ``interactive``/``tty`` add ``-i``/``-t``;
        ``network`` adds ``--network`` (skipped for the default ``bridge``);
        ``user``/``memory``/``cpus`` add ``--user``/``--memory``/``--cpus``."""
        parts: List[str] = ["run", "-d"]
        if interactive:
            parts.append("-i")
        if tty:
            parts.append("-t")
        if name:
            parts += ["--name", self._q(name)]
        if network and network != "bridge":
            parts += ["--network", self._q(network)]
        if user:
            parts += ["--user", self._q(user)]
        if memory:
            parts += ["--memory", self._q(memory)]
        if cpus:
            parts += ["--cpus", self._q(cpus)]
        for host, cont in (ports or []):
            parts += ["-p", self._q(f"{host}:{cont}")]
        for src, dst in (volumes or []):
            parts += ["-v", self._q(f"{src}:{dst}")]
        for key, value in (envs or []):
            parts += ["-e", self._q(f"{key}={value}")]
        if restart and restart != "no":
            parts += ["--restart", self._q(restart)]
        parts.append(self._q(image))
        argv = shlex.split(command) if isinstance(command, str) else list(command or [])
        parts += [self._q(tok) for tok in argv]
        return " ".join(parts)

    def create_container(self, image: str, **kwargs: Any) -> Any:
        """Create + start a detached container; returns the CommandResult."""
        return self._exec(self.create_run_args(image, **kwargs), timeout=120)
