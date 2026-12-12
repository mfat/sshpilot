"""Daemon-owned privileged (sudo) remote file operations.

The privileged file path runs the canonical native SSH launch
(``ssh <alias> <remote_command>``) exactly like daemon authorized-key
operations, so the saved connection's SSH configuration (ProxyJump,
identities, ports, host-key policy) applies unchanged. The remote command is a
sudo read or write built daemon-side from a validated remote path — never a
client-supplied shell string.

Sudo passwords never cross the wire as DTOs or event payloads. The daemon
presents a protected ``PASSWORD`` interaction through the
:class:`~sshpilot.daemon.interaction_broker.InteractionBroker`, awaits the
one-use secret, feeds it directly to the child stdin, and clears it afterwards.
Stored sudo passwords reuse the existing per-connection secret schema
(``sudo_password_spec``); a stored password that proves wrong is cleared and
the daemon re-prompts through the broker.

``sudo tee`` writes through an existing file's inode, so ownership and mode of
an existing root-owned file are preserved without the daemon needing to know
them. Replacement is revision-safe: the daemon re-reads the authoritative
current content (through sudo), compares ``expected_revision``, and refuses to
write on ``FILE_REVISION_CONFLICT`` — the caller holds the per-target lock.

The sudo stderr contract is kept locale-stable by prefixing every remote
command with ``env LC_ALL=C``, so the password-required / wrong-password /
denied classification does not depend on the host's language. A single
``replace()`` (its re-read, backup, and write are separate SSH sessions) reuses
one in-memory sudo password so a password host prompts once per save, and a host
without usable sudo (``sudo: command not found``) fails fast with
``UNSUPPORTED_CAPABILITY`` instead of a misleading "missing file".
"""

from __future__ import annotations

import logging
import os
import selectors
import secrets
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Tuple

from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.common import ConnectionId, SessionId
from sshpilot.api.models.interactions import (
    InteractionType,
    PasswordPrompt,
    RememberPolicy,
    SecretDecision,
)
from sshpilot.core.secrets.keys import password_key_host
from sshpilot.askpass_utils import (
    clear_sudo_password,
    is_sudo_denied_error,
    lookup_sudo_password,
    store_sudo_password,
)

logger = logging.getLogger(__name__)

REMOTE_COMMAND_TIMEOUT = 30.0
SSH_ERROR_EXIT = 255
MAX_SUDO_ATTEMPTS = 3
MAX_READ_BYTES = 1024 * 1024
# Output of the other commands (test, backup, write): a few lines at most.
_MAX_COMMAND_OUTPUT_BYTES = 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024

_SUDO_READ_HEAD = "cat"
_SUDO_WRITE_HEAD = "tee"

_PASSWORD_REQUIRED_MARKERS = (
    "a password is required",
    "password required",
)
_WRONG_PASSWORD_MARKERS = (
    "sorry, try again",
    "incorrect password",
)
_NOT_FOUND_MARKERS = (
    "no such file",
    "not found",
)
_SUDO_UNAVAILABLE_MARKERS = (
    "sudo: command not found",
    "sudo: not found",
    "must have a tty to run sudo",
)


class _SudoPasswordContext:
    """In-memory sudo password reuse scoped to one ``replace()`` call.

    A single save runs up to three sudo invocations (the authoritative
    re-read, the ``cp -a`` backup, and the ``tee`` write) as separate SSH
    sessions, so sudo's own credential timestamp never carries between them.
    Reusing the just-validated password for the sibling commands spares the
    user one prompt per extra invocation. The value lives only in daemon
    memory for the duration of the operation — it is never logged, persisted,
    or sent anywhere except the ssh child's stdin.
    """

    __slots__ = ("password",)

    def __init__(self) -> None:
        self.password: Optional[str] = None


@dataclass(frozen=True)
class PrivilegedFileContent:
    content: bytes
    exists: bool
    mode: Optional[int]


@dataclass(frozen=True)
class PrivilegedReplaceResult:
    path: str
    revision: str
    size: int
    backup_path: Optional[str]


@dataclass
class _CommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    exists: bool = True


@dataclass
class _PromptResult:
    password: Optional[str] = field(repr=False)
    remember_policy: RememberPolicy
    from_stored: bool = False


def _sudo_read_command(path: str, *, passwordless: bool) -> str:
    sudo = "sudo -n" if passwordless else "sudo -S -p ''"
    return f"env LC_ALL=C {sudo} -- {_SUDO_READ_HEAD} -- {shlex.quote(path)}"


# The check, backup and write are separate commands naming the file by path,
# and a write by path follows symlinks, so whoever can write a directory on
# the way could swap in a link to any root-owned file in between.
#
# Where the server allows it (Linux with sha256sum), the root-side script
# therefore opens the file once, compares *that* open file with the content
# the save is based on, and writes through the same handle: a swap before the
# open fails the comparison, a later one changes nothing. That holds whoever
# owns the folder, so files of a service account's folder can be edited. A
# file reached through a symlink (Debian's sites-enabled) is accepted only
# when nobody but root could have placed a link on the way.
#
# Elsewhere it falls back to what sudoedit does: refuse a symlink, and any
# directory up the path that root does not own or that group or others can
# write (sticky /tmp-style directories included).
_EXIT_UNSAFE_PATH = 4
_EXIT_CONTENT_CHANGED = 5
_EXIT_NO_BACKUP = 6


def _safe_path_check(owner_uid: int = 0, *, allow_links: bool = False) -> str:
    """Shell text that exits unless only root can change the way to ``$2``.

    With *allow_links* a directory that is itself a symlink needs the right
    owner only; a link's mode bits say nothing and are 0777 on Linux.
    """
    skip_link = (
        f'if [ -L "$d" ] && [ -n "$(find "$d" -maxdepth 0 -user {int(owner_uid)} '
        '-print 2>/dev/null)" ]; then d=$(dirname -- "$d"); continue; fi; '
        if allow_links else ''
    )
    return (
        ('' if allow_links else '[ ! -L "$2" ] || exit 4; ')
        + 'd=$(dirname -- "$2"); '
        'while :; do '
        + skip_link +
        f'if [ -n "$(find "$d" -maxdepth 0 \\( ! -user {int(owner_uid)} '
        '-o -perm -0020 -o -perm -0002 \\) -print 2>/dev/null)" ]; then exit 4; fi; '
        '[ "$d" = / ] && break; [ "$d" = . ] && break; d=$(dirname -- "$d"); '
        'done; '
    )


def _write_script(owner_uid: int = 0) -> str:
    """Root-side write of stdin to ``$2`` if its content still has SHA-256 ``$3``.

    With a ``$4`` the content is first copied to a file of that suffix, whose
    path goes to stdout. The copy is taken from the same open file, beside the
    file itself: by path, ``cp -a`` copied a symlink as a symlink, and the
    "backup" showed the new text; and a copy beside the link would be a second
    site to a server that loads all of ``sites-enabled``.
    """
    backup = (
        'if [ -n "$4" ]; then '
        f'if [ -e "$real$4" ] || [ -L "$real$4" ]; then exit {_EXIT_NO_BACKUP}; fi; '
        'cp -L --preserve=all -- "$src" "$real$4" 2>/dev/null '
        f'|| cp -p -- "$src" "$real$4" || exit {_EXIT_NO_BACKUP}; '
        "printf '%s\\n' \"$real$4\"; fi; "
    )
    return (
        'if [ -e /proc/self/fd/0 ] && command -v sha256sum >/dev/null 2>&1 '
        '&& command -v readlink >/dev/null 2>&1; then '
        'exec 3< "$2" || exit 4; '
        # Opened again through the handle, so each reads from the start.
        'h=$(sha256sum < /proc/self/fd/3); '
        f'[ "${{h%% *}}" = "$3" ] || exit {_EXIT_CONTENT_CHANGED}; '
        'if [ "$(readlink /proc/self/fd/3)" != "$2" ]; then '
        + _safe_path_check(owner_uid, allow_links=True)
        + 'fi; '
        'real=$(readlink /proc/self/fd/3); src=/proc/self/fd/3; '
        + backup
        + 'exec cat > /proc/self/fd/3; '
        'fi; '
        + _safe_path_check(owner_uid)
        + 'real=$2; src=$2; '
        + backup
        + f'exec {_SUDO_WRITE_HEAD} -- "$2" > /dev/null'
    )


def _sudo_write_command(
    path: str,
    *,
    passwordless: bool,
    marker: str = "",
    revision: str = "",
    backup_suffix: str = "",
) -> str:
    """*revision*: SHA-256 of the content the write replaces."""
    arguments = " ".join(map(shlex.quote, (path, revision, backup_suffix)))
    if passwordless:
        return (
            f"env LC_ALL=C sudo -n -- sh -c {shlex.quote(_write_script())} sh "
            f"- {arguments}"
        )
    # sudo -S reads the password line only when PAM asks for one. When no
    # module prompts (pam_ssh_agent_auth, Kerberos), the line would reach tee
    # and be written as the file's first line. The privileged side therefore
    # first reads up to a one-time marker sent after the password, dropping a
    # password line sudo left unread; without the marker nothing is written.
    script = (
        'IFS= read -r line; [ "$line" = "$1" ] || IFS= read -r line; '
        '[ "$line" = "$1" ] || exit 3; '
        + _write_script()
    )
    return (
        f"env LC_ALL=C sudo -S -p '' -- sh -c {shlex.quote(script)} sh "
        f"{shlex.quote(marker)} {arguments}"
    )


def _reported_backup(stdout: bytes, suffix: str) -> Optional[str]:
    """The backup's path as the write script printed it (login scripts may
    print before it)."""
    for line in reversed((stdout or b"").decode("utf-8", errors="surrogateescape").splitlines()):
        if line.startswith("/") and line.endswith(suffix):
            return line
    return None


def _file_revision(content: bytes, exists: bool) -> str:
    if not exists:
        return "absent"
    import hashlib

    return hashlib.sha256(content).hexdigest()


def _is_password_required(stderr: bytes) -> bool:
    text = (stderr or b"").decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in _PASSWORD_REQUIRED_MARKERS)


def _is_wrong_password(stderr: bytes) -> bool:
    text = (stderr or b"").decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in _WRONG_PASSWORD_MARKERS)


def _is_missing(stderr: bytes) -> bool:
    text = (stderr or b"").decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in _NOT_FOUND_MARKERS)


def _is_sudo_unavailable(returncode: int, stderr: bytes) -> bool:
    """True when sudo itself cannot run on the host.

    Covers sudo not being installed (the remote shell reports
    ``sudo: command not found`` with exit 127) and the legacy ``requiretty``
    policy that rejects the non-interactive SSH channel. Must be classified
    *before* the missing-file markers: ``sudo: command not found`` contains
    "not found", so treating it as an absent file would silently surface a
    privileged read as an empty document instead of a typed error.
    """
    if returncode == 127:
        return True
    text = (stderr or b"").decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in _SUDO_UNAVAILABLE_MARKERS)


def _denied_error(connection_id: ConnectionId) -> SshPilotError:
    return SshPilotError(
        ErrorCode.REMOTE_PERMISSION_DENIED,
        "The user is not allowed to run sudo on this host",
        connection_id=connection_id,
    )


def _sudo_unavailable_error(connection_id: ConnectionId) -> SshPilotError:
    return SshPilotError(
        ErrorCode.UNSUPPORTED_CAPABILITY,
        "sudo is unavailable on this host",
        connection_id=connection_id,
    )


from .ssh_launch import (
    IO_CAPTURE,
    IO_CAPTURE_WITH_STDIN,
    RemoteCommandLaunch,
    SshLauncher,
)


class PrivilegedFileService:
    """Run sudo file reads/writes over the canonical native SSH launch.

    ``launch_provider`` is the daemon ``ConnectionLaunchProvider`` (its
    ``prepare_remote_command_launch`` builds ``ssh <alias> <remote_command>``)
    and ``broker`` is the daemon InteractionBroker used for both the SSH
    child's own auth prompts (via ``prepare_operation_launch``) and the
    protected sudo-password prompt. Password lookup/store/clear callables are
    injectable for tests and default to the existing ``sudo_password_spec``
    secret backend.
    """

    def __init__(
        self,
        launch_provider: Any,
        broker: Any,
        *,
        popen: Callable[..., "subprocess.Popen"] = subprocess.Popen,
        environ: Optional[dict] = None,
        command_timeout: float = REMOTE_COMMAND_TIMEOUT,
        max_password_attempts: int = MAX_SUDO_ATTEMPTS,
        max_read_bytes: int = MAX_READ_BYTES,
        secret_lookup: Callable[[str, str], str] = lookup_sudo_password,
        secret_store: Callable[[str, str, str], bool] = store_sudo_password,
        secret_clear: Callable[[str, str], bool] = clear_sudo_password,
        legacy_secret_host: Optional[Callable[[ConnectionId], str]] = None,
        profile_sudo_lookup: Optional[Callable[[ConnectionId], Optional[str]]] = None,
    ) -> None:
        if launch_provider is None or broker is None:
            raise TypeError("a launch provider and interaction broker are required")
        if command_timeout <= 0:
            raise ValueError("the privileged command timeout must be positive")
        if type(max_password_attempts) is not int or max_password_attempts < 1:
            raise ValueError("the sudo attempt limit must be positive")
        if type(max_read_bytes) is not int or max_read_bytes < 1:
            raise ValueError("the privileged read limit must be positive")
        self._launch_provider = launch_provider
        self._broker = broker
        self._popen = popen
        # Resolve ``self._popen`` at spawn time, not construction time: tests
        # (and the wiring harness) replace it on a live service.
        self._launcher = SshLauncher(
            launch_provider,
            broker,
            popen=lambda *args, **kwargs: self._popen(*args, **kwargs),
        )
        self._environ = dict(environ if environ is not None else os.environ)
        self._command_timeout = float(command_timeout)
        self._max_password_attempts = max_password_attempts
        self._max_read_bytes = max_read_bytes
        self._secret_lookup = secret_lookup
        self._secret_store = secret_store
        self._secret_clear = secret_clear
        self._legacy_secret_host = legacy_secret_host
        # A linked login profile's sudo password is shared by every
        # connection using the profile; it is tried before the per-host secret
        # and is never deleted here when it turns out to be wrong.
        self._profile_sudo_lookup = profile_sudo_lookup

    # -- public operations -------------------------------------------------

    def read(
        self,
        *,
        connection_id: ConnectionId,
        scope_id: SessionId,
        hostname: str,
        username: str,
        port: int,
        path: str,
    ) -> PrivilegedFileContent:
        """Read ``path`` as root. Passwordless sudo is attempted first; a
        stored sudo password is tried next; then a protected prompt."""
        return self._read_content(
            connection_id=connection_id,
            scope_id=scope_id,
            hostname=hostname,
            username=username,
            port=port,
            path=path,
            password_context=None,
        )

    def _read_content(
        self,
        *,
        connection_id: ConnectionId,
        scope_id: SessionId,
        hostname: str,
        username: str,
        port: int,
        path: str,
        password_context: Optional[_SudoPasswordContext],
    ) -> PrivilegedFileContent:
        result = self._execute(
            connection_id,
            scope_id,
            lambda passwordless: _sudo_read_command(path, passwordless=passwordless),
            _stdin_for_password,
            hostname=hostname,
            username=username,
            port=port,
            allow_missing=True,
            read_limit=self._max_read_bytes,
            password_context=password_context,
        )
        if not result.exists:
            return PrivilegedFileContent(content=b"", exists=False, mode=None)
        return PrivilegedFileContent(content=result.stdout, exists=True, mode=None)

    def replace(
        self,
        *,
        connection_id: ConnectionId,
        scope_id: SessionId,
        hostname: str,
        username: str,
        port: int,
        path: str,
        payload: bytes,
        expected_revision: str,
        backup: bool,
    ) -> PrivilegedReplaceResult:
        """Write ``payload`` to ``path`` as root, revision-safe.

        The caller holds the per-target lock covering this authoritative read,
        revision comparison and write. The backup is taken by the write itself,
        from the file it verified; writing through that inode keeps the file's
        owner and mode. The read and the write share one in-memory password context so a password
        host prompts once per save instead of once per sudo invocation.
        """
        password_context = _SudoPasswordContext()
        current = self._read_content(
            connection_id=connection_id,
            scope_id=scope_id,
            hostname=hostname,
            username=username,
            port=port,
            path=path,
            password_context=password_context,
        )
        if not current.exists:
            raise SshPilotError(
                ErrorCode.FILE_REVISION_CONFLICT,
                "The remote file no longer exists",
                connection_id=connection_id,
            )
        current_revision = _file_revision(current.content, current.exists)
        if current_revision != expected_revision:
            raise SshPilotError(
                ErrorCode.FILE_REVISION_CONFLICT,
                "The remote file changed since it was read",
                connection_id=connection_id,
            )
        backup_suffix = f".bak-{time.time_ns()}" if backup else ""

        marker = "sshpilot-" + secrets.token_hex(16)

        def _stdin(password: Optional[str]) -> Optional[bytes]:
            if password is None:
                return payload
            return _stdin_with_payload(password, marker.encode("ascii") + b"\n" + payload)

        result = self._execute(
            connection_id,
            scope_id,
            lambda passwordless: _sudo_write_command(
                path, passwordless=passwordless, marker=marker, revision=current_revision,
                backup_suffix=backup_suffix,
            ),
            _stdin,
            hostname=hostname,
            username=username,
            port=port,
            password_context=password_context,
            exit_errors={
                _EXIT_UNSAFE_PATH: (
                    ErrorCode.FILE_REPLACEMENT_FAILED,
                    "Another user could redirect a write to this path",
                ),
                _EXIT_CONTENT_CHANGED: (
                    ErrorCode.FILE_REVISION_CONFLICT,
                    "The remote file changed since it was read",
                ),
                _EXIT_NO_BACKUP: (
                    ErrorCode.FILE_REPLACEMENT_FAILED,
                    "The backup could not be made, so nothing was written",
                ),
            },
        )
        if not result.exists:
            raise SshPilotError(
                ErrorCode.FILE_REPLACEMENT_FAILED,
                "The remote file could not be replaced",
                connection_id=connection_id,
            )
        return PrivilegedReplaceResult(
            path=path,
            revision=_file_revision(payload, True),
            size=len(payload),
            backup_path=(
                _reported_backup(result.stdout, backup_suffix) or f"{path}{backup_suffix}"
                if backup_suffix else None
            ),
        )

    # -- sudo execution ----------------------------------------------------

    def _execute(
        self,
        connection_id: ConnectionId,
        scope_id: SessionId,
        command_builder: Callable[[bool], str],
        stdin_builder: Callable[[Optional[str]], Optional[bytes]],
        *,
        hostname: str,
        username: str,
        port: int,
        allow_missing: bool = False,
        read_limit: Optional[int] = None,
        password_context: Optional[_SudoPasswordContext] = None,
        exit_errors: Optional[Mapping[int, Tuple[ErrorCode, str]]] = None,
    ) -> _CommandResult:
        """Run a sudo command, resolving the password when required.

        A validated password already used earlier in the same operation
        (``password_context``) is tried before the stored secret and the
        protected prompt; successful passwords are remembered back into it.

        Returns a ``_CommandResult`` with ``exists`` reflecting whether the
        target path is present (missing marker classification). Raises
        ``SshPilotError`` for denied/cancelled/exhausted/timeout/oversized
        conditions. ``exit_errors`` names the error for exit codes of the
        command's own.
        """

        def command_failed(result: _CommandResult) -> SshPilotError:
            code, message = (exit_errors or {}).get(
                result.returncode,
                (ErrorCode.REMOTE_COMMAND_FAILED, "The remote command failed"),
            )
            return SshPilotError(code, message, connection_id=connection_id)

        result = self._run(
            connection_id,
            scope_id,
            command_builder(passwordless=True),
            stdin_builder(None),
            read_limit=read_limit,
        )
        if result.returncode == 0:
            result.exists = True
            return result
        if _is_sudo_unavailable(result.returncode, result.stderr):
            raise _sudo_unavailable_error(connection_id)
        if is_sudo_denied_error(result.stderr.decode("utf-8", errors="replace")):
            raise _denied_error(connection_id)
        if allow_missing and _is_missing(result.stderr):
            result.exists = False
            return result
        if result.returncode == SSH_ERROR_EXIT:
            raise SshPilotError(
                ErrorCode.REMOTE_COMMAND_FAILED,
                "The SSH connection could not run the remote command",
                connection_id=connection_id,
            )
        if not _is_password_required(result.stderr):
            raise command_failed(result)

        context_password = (
            password_context.password if password_context is not None else None
        )
        # Keyed with the port: another server on the same address (NAT port
        # forward, container, tunnel) was handed this one's sudo password.
        # An entry from before that is read only where it can be no other
        # connection's, and moves to the new key once sudo has accepted it.
        secret_host = password_key_host(hostname, port)
        stored_host = secret_host
        profile_password = None
        if not context_password and self._profile_sudo_lookup is not None:
            try:
                profile_password = self._profile_sudo_lookup(connection_id) or None
            except Exception:
                logger.debug("Login profile sudo password lookup failed", exc_info=True)
        password = (
            context_password
            or profile_password
            or self._secret_lookup(secret_host, username)
        )
        if not password and self._legacy_secret_host is not None:
            try:
                stored_host = self._legacy_secret_host(connection_id) or secret_host
            except Exception:
                logger.debug("Old sudo password lookup failed", exc_info=True)
            if stored_host != secret_host:
                password = self._secret_lookup(stored_host, username)
        from_profile = bool(profile_password) and not context_password
        from_stored = bool(password) and not context_password and not from_profile
        from_context = bool(context_password)
        attempt = 1
        while attempt <= self._max_password_attempts:
            if not password:
                prompt = self._prompt_password(
                    scope_id, connection_id, hostname, username, port, attempt
                )
                if prompt.password is None:
                    raise SshPilotError(
                        ErrorCode.OPERATION_CANCELLED,
                        "The sudo password prompt was cancelled",
                        connection_id=connection_id,
                    )
                password = prompt.password
                remember_policy = prompt.remember_policy
            else:
                remember_policy = RememberPolicy.DO_NOT_STORE
            stdin = stdin_builder(password)
            result = self._run(
                connection_id,
                scope_id,
                command_builder(passwordless=False),
                stdin,
                read_limit=read_limit,
            )
            if result.returncode == 0:
                result.exists = True
                if password_context is not None:
                    password_context.password = password
                if from_stored and stored_host != secret_host:
                    try:
                        if self._secret_store(secret_host, username, password):
                            self._secret_clear(stored_host, username)
                    except Exception:
                        logger.debug("Could not move a sudo password", exc_info=True)
                self._remember_password(
                    secret_host,
                    username,
                    password,
                    remember_policy,
                    from_stored,
                )
                return result
            if _is_sudo_unavailable(result.returncode, result.stderr):
                raise _sudo_unavailable_error(connection_id)
            if is_sudo_denied_error(result.stderr.decode("utf-8", errors="replace")):
                raise _denied_error(connection_id)
            if allow_missing and _is_missing(result.stderr):
                result.exists = False
                return result
            if result.returncode == SSH_ERROR_EXIT:
                raise SshPilotError(
                    ErrorCode.REMOTE_COMMAND_FAILED,
                    "The SSH connection could not run the remote command",
                    connection_id=connection_id,
                )
            if not _is_password_required(result.stderr) and not _is_wrong_password(
                result.stderr
            ):
                raise command_failed(result)
            if from_stored:
                try:
                    self._secret_clear(stored_host, username)
                except Exception:
                    logger.debug("Failed to clear a wrong stored sudo password", exc_info=True)
                from_stored = False
            if from_context:
                if password_context is not None:
                    password_context.password = None
                from_context = False
            from_profile = False
            password = None
            attempt += 1
        raise SshPilotError(
            ErrorCode.AUTHENTICATION_ATTEMPTS_EXHAUSTED,
            "The sudo password was not accepted",
            connection_id=connection_id,
        )

    def _remember_password(
        self,
        hostname: str,
        username: str,
        password: str,
        policy: RememberPolicy,
        from_stored: bool,
    ) -> None:
        if policy in {
            RememberPolicy.STORE_AFTER_SUCCESS,
            RememberPolicy.REPLACE_STORED_AFTER_SUCCESS,
        }:
            try:
                self._secret_store(hostname, username, password)
            except Exception:
                logger.debug("Could not store the sudo password", exc_info=True)
        elif policy is RememberPolicy.DELETE_STORED_SECRET and from_stored:
            try:
                self._secret_clear(hostname, username)
            except Exception:
                logger.debug("Could not clear the stored sudo password", exc_info=True)

    def _prompt_password(
        self,
        scope_id: SessionId,
        connection_id: ConnectionId,
        hostname: str,
        username: str,
        port: int,
        attempt: int,
    ) -> _PromptResult:
        """Present a protected PASSWORD interaction and collect the one-use secret."""
        summary = self._broker.create(
            session_id=scope_id,
            connection_id=connection_id,
            interaction_type=InteractionType.PASSWORD,
            prompt=PasswordPrompt(
                username=username or "unknown",
                hostname=hostname,
                port=int(port or 22),
                attempt=attempt,
                can_remember=True,
                stored_secret_available=False,
            ),
            attempt=attempt,
        )
        result = self._broker.wait_for_result(summary.id)
        if (
            result is None
            or result.decision is not SecretDecision.SUBMIT
            or result.secret is None
        ):
            if result is not None:
                result.clear()
            return _PromptResult(password=None, remember_policy=RememberPolicy.DO_NOT_STORE)
        secret = result.secret
        result.secret = None
        policy = result.remember_policy
        result.clear()
        try:
            password = bytes(secret).decode("utf-8", errors="strict")
        except (UnicodeDecodeError, ValueError):
            password = ""
        if not password or "\x00" in password:
            return _PromptResult(password=None, remember_policy=policy)
        del secret
        return _PromptResult(password=password, remember_policy=policy)

    def _run(
        self,
        connection_id: ConnectionId,
        scope_id: SessionId,
        remote_command: str,
        stdin_data: Optional[bytes],
        read_limit: Optional[int] = None,
    ) -> _CommandResult:
        # The scope belongs to the SFTP session, not to this command: a sudo
        # prompt raised while editing a file must reach the presenter already
        # bound to that session, and the session -- not this service -- is
        # what cancels it. ``owns_scope=False`` says exactly that.
        with self._launcher.open(
            scope_id=scope_id,
            connection_id=connection_id,
            owns_scope=False,
        ) as scope:
            prepared = scope.prepare(
                RemoteCommandLaunch(remote_command=remote_command),
                connection_id=connection_id,
            )
            process = prepared.spawn(
                IO_CAPTURE_WITH_STDIN if stdin_data is not None else IO_CAPTURE
            )
            result = self._communicate(
                process, connection_id, stdin_data, read_limit
            )
            if result.returncode == 0:
                # Commit SSH askpass secrets remembered on this borrowed
                # operation context. The SFTP session already called
                # ``mark_authenticated`` at handshake time; without a second
                # commit here, credentials prompted for *this* child stay
                # pending on a separate askpass context that shares the
                # session id and would be dropped when the session closes.
                # (Sudo passwords are stored separately via ``_remember_password``.)
                scope.authenticated()
            return result

    def _communicate(
        self,
        process: Any,
        connection_id: ConnectionId,
        stdin_data: Optional[bytes],
        read_limit: Optional[int],
    ) -> _CommandResult:
        try:
            # Every command is read bounded: the server writes this output,
            # and communicate() buffered whatever it sent for 30 seconds.
            stdout, stderr = self._read_bounded(
                process,
                stdin_data,
                read_limit if read_limit is not None else _MAX_COMMAND_OUTPUT_BYTES,
                connection_id,
            )
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            process.wait()
            raise SshPilotError(
                ErrorCode.OPERATION_TIMED_OUT,
                "The remote command timed out",
                connection_id=connection_id,
            ) from None
        return _CommandResult(
            returncode=process.returncode,
            stdout=stdout or b"",
            stderr=stderr or b"",
        )

    def _read_bounded(
        self,
        process: "subprocess.Popen",
        stdin_data: Optional[bytes],
        read_limit: int,
        connection_id: ConnectionId,
    ) -> tuple[bytes, bytes]:
        """Stream a privileged read, failing fast past ``read_limit`` bytes.

        A bounded reader (instead of ``communicate``) means a remote file that
        exceeds the contract fails with a typed ``FILE_CONTENT_TOO_LARGE``
        error and the child is killed instead of buffering unbounded output.
        Real pipe FDs are drained through a selector so the deadline is always
        enforced and stdout/stderr are drained concurrently, so a child that
        fills stderr while the parent reads stdout cannot deadlock.
        """
        if stdin_data is not None:
            # On its own thread, as communicate() does: a save sends the whole
            # file, and if ssh filled its output pipe meanwhile, writing it
            # all before reading anything would wait on each other.
            def _feed() -> None:
                try:
                    process.stdin.write(stdin_data)
                    process.stdin.flush()
                except (OSError, ValueError):
                    pass
                try:
                    process.stdin.close()
                except (OSError, ValueError):
                    pass

            feeder = threading.Thread(target=_feed, name="sshpilot-sudo-stdin", daemon=True)
            feeder.start()
            if not hasattr(process.stdout, "fileno"):
                feeder.join()  # test doubles read synchronously
        deadline = time.monotonic() + self._command_timeout
        out = bytearray()
        err = bytearray()

        streams = {}
        for label, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            try:
                streams[label] = stream.fileno()
            except (AttributeError, OSError, ValueError):
                streams = {}
                break

        if not streams:
            return self._read_bounded_in_memory(
                process, read_limit, connection_id, deadline
            )
        if sys.platform == "win32":
            # Windows selectors wait only on sockets, not pipes.
            return self._read_bounded_threaded(
                process, read_limit, connection_id, deadline
            )

        selector = selectors.DefaultSelector()
        try:
            for stream in streams.values():
                selector.register(stream, selectors.EVENT_READ)
            while streams:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._terminate_process(process)
                    raise subprocess.TimeoutExpired("ssh", self._command_timeout)
                try:
                    events = selector.select(timeout=max(0.0, remaining))
                except OSError:
                    break
                if not events:
                    self._terminate_process(process)
                    raise subprocess.TimeoutExpired("ssh", self._command_timeout)
                for key, _mask in events:
                    label = _stream_label(streams, key.fd)
                    if label is None:
                        continue
                    try:
                        chunk = os.read(key.fd, _READ_CHUNK_BYTES)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:
                        selector.unregister(key.fd)
                        del streams[label]
                        continue
                    if not chunk:
                        selector.unregister(key.fd)
                        del streams[label]
                        continue
                    if label == "stdout":
                        out.extend(chunk)
                        if len(out) > read_limit:
                            self._terminate_process(process)
                            raise SshPilotError(
                                ErrorCode.FILE_CONTENT_TOO_LARGE,
                                "The remote file is too large",
                                connection_id=connection_id,
                            )
                    elif len(err) < _MAX_COMMAND_OUTPUT_BYTES:
                        err.extend(chunk[: _MAX_COMMAND_OUTPUT_BYTES - len(err)])
        finally:
            selector.close()
        self._wait_reap(process, deadline)
        return bytes(out), bytes(err)

    def _read_bounded_threaded(
        self,
        process: "subprocess.Popen",
        read_limit: int,
        connection_id: ConnectionId,
        deadline: float,
    ) -> tuple[bytes, bytes]:
        """The selector loop's contract (deadline, bound, concurrent drain)
        with one reader thread per pipe, for Windows."""
        out = bytearray()
        err = bytearray()
        too_large = threading.Event()

        def _pump(stream, buffer, limit):
            try:
                while True:
                    chunk = stream.read(_READ_CHUNK_BYTES)
                    if not chunk:
                        return
                    if limit is None:
                        # stderr: kept up to the cap, the rest drained.
                        if len(buffer) < _MAX_COMMAND_OUTPUT_BYTES:
                            buffer.extend(chunk[: _MAX_COMMAND_OUTPUT_BYTES - len(buffer)])
                        continue
                    buffer.extend(chunk)
                    if len(buffer) > limit:
                        too_large.set()
                        return
            except (OSError, ValueError):
                return

        readers = [
            threading.Thread(target=_pump, args=(process.stdout, out, read_limit), daemon=True),
            threading.Thread(target=_pump, args=(process.stderr, err, None), daemon=True),
        ]
        for reader in readers:
            reader.start()
        for reader in readers:
            while reader.is_alive() and not too_large.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._terminate_process(process)
                    raise subprocess.TimeoutExpired("ssh", self._command_timeout)
                reader.join(timeout=min(0.1, remaining))
            if too_large.is_set():
                self._terminate_process(process)
                raise SshPilotError(
                    ErrorCode.FILE_CONTENT_TOO_LARGE,
                    "The remote file is too large",
                    connection_id=connection_id,
                )
        self._wait_reap(process, deadline)
        return bytes(out), bytes(err)

    def _read_bounded_in_memory(
        self,
        process: "subprocess.Popen",
        read_limit: int,
        connection_id: ConnectionId,
        deadline: float,
    ) -> tuple[bytes, bytes]:
        """Fallback for non-pipe streams (test doubles) that cannot deadlock."""
        out = bytearray()
        while True:
            try:
                chunk = process.stdout.read(_READ_CHUNK_BYTES)
            except (OSError, ValueError):
                chunk = b""
            if not chunk:
                break
            out.extend(chunk)
            if len(out) > read_limit:
                self._terminate_process(process)
                raise SshPilotError(
                    ErrorCode.FILE_CONTENT_TOO_LARGE,
                    "The remote file is too large",
                    connection_id=connection_id,
                )
        try:
            stderr = process.stderr.read()
        except (OSError, ValueError):
            stderr = b""
        self._wait_reap(process, deadline)
        return bytes(out), stderr or b""

    def _wait_reap(self, process: "subprocess.Popen", deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                self._terminate_process(process)
                raise
        else:
            self._terminate_process(process)
            raise subprocess.TimeoutExpired("ssh", self._command_timeout)

    @staticmethod
    def _terminate_process(process: "subprocess.Popen") -> None:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait()
        except Exception:
            pass


def _stream_label(streams: dict, fd: int) -> Optional[str]:
    for label, registered_fd in streams.items():
        if registered_fd == fd:
            return label
    return None


def _stdin_for_password(password: Optional[str]) -> Optional[bytes]:
    if password is None:
        return None
    return password.encode("utf-8") + b"\n"


def _stdin_with_payload(password: Optional[str], payload: bytes) -> Optional[bytes]:
    if password is None:
        return payload
    return password.encode("utf-8") + b"\n" + payload
