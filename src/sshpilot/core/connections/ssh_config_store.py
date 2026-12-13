"""Headless atomic SSH config mutation storage (GTK-free).

``SshConfigStore`` is the daemon-owned write path for the selected SSH
configuration: it decides the owning source file from *loaded daemon state*,
never from client-supplied paths, and persists every mutation through one
hardened atomic writer (same-directory temporary file, ``fsync``, atomic
replace, parent-directory ``fsync``, links followed like OpenSSH, mode
preservation, no ``.bak`` copies).

Optimistic concurrency: every mutation compares the loaded configuration
revision immediately before commit and raises a dedicated stale-state
``CoreError`` when any participating file changed in the meantime. Mutations
are never retried automatically, and failed writes leave the previous file
bytes untouched.

All public errors are generic — they never embed filesystem paths, OS
exception text, or file contents.
"""

from __future__ import annotations

import copy
import errno
import logging
import os
import shlex
import stat
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ...api.models.common import validate_ssh_host_alias
from ...api.models.connections import SshConfigFileRef, SshConfigText
from ...ssh_config_document import (
    is_literal_host_token,
    HostBlock,
    RawSpan,
    SSHConfigDocument,
    _split_keyword,
    claimed_hosts,
    declared_hosts,
    declares_host,
    literal_host_tokens,
    split_config_lines,
)
from ...ssh_config_formatter import merged_block_lines
from ...platform.fs import fsync_directory, makedirs_private
from ...platform.windows.acl import restrict_to_current_user
from ..errors import CoreError, ErrorCode
from .models import ConnectionRecord, generate_duplicate_nickname
from .ssh_config_loader import (
    LoadedSshConfiguration,
    _compute_revision,
    _resolve_config_files,
    load_ssh_configuration,
)

_SSH_CONFIG_HEADER = "# SSH configuration file\n\n"


logger = logging.getLogger(__name__)


def _store_error(message: str) -> CoreError:
    return CoreError(ErrorCode.CONNECTION_STATE_IO_ERROR, message)


def _read_only_error() -> CoreError:
    return CoreError(
        ErrorCode.SSH_CONFIG_READ_ONLY,
        "The SSH configuration file is read-only",
        diagnostic_category="permission",
        diagnostic_reason="ssh config file not writable",
    )


def _stale_error() -> CoreError:
    return CoreError(
        ErrorCode.STALE_CONNECTION_STATE,
        "The connection configuration changed since it was last read",
    )


def _not_found_error() -> CoreError:
    return CoreError(
        ErrorCode.CONNECTION_NOT_FOUND,
        "The connection does not exist",
    )


def _already_exists_error() -> CoreError:
    return CoreError(
        ErrorCode.CONNECTION_ALREADY_EXISTS,
        "A connection with this name already exists",
    )


def _refuse_host_pattern(name: str) -> None:
    """A connection is one host: a pattern as its name would be written as a
    rule for every host it matches, and show up as no connection at all."""
    if not is_literal_host_token(name):
        raise CoreError(
            ErrorCode.VALIDATION_ERROR,
            "A connection name cannot be a Host pattern",
            details={"reason": "host_pattern"},
        )


# ---------------------------------------------------------------------------
# Hardened atomic writer
# ---------------------------------------------------------------------------

def resolve_config_link(path: Path) -> Path:
    """Return the file an SSH config path names, following links like OpenSSH.

    OpenSSH reads ``~/.ssh/config`` through any symbolic link, so a config
    managed by Home Manager, GNU Stow or chezmoi is simply that file. The
    daemon edits it in the same place. A dangling link resolves to its
    (missing) target, which then reads as empty and is never writable.
    """
    return Path(os.path.realpath(path))


def config_file_writable(path: Path) -> bool:
    """Whether the hardened writer can replace the SSH config file at *path*.

    The writer renames a same-directory temporary file over the file a link
    names, so that file's directory needs write+execute access and an
    existing file must itself be writable. A config that does not exist yet
    counts as writable when its own directory can still be created; a link
    whose target directory is missing (a sandbox hiding ``/nix/store``)
    does not. ``os.access`` also reports a read-only mount.
    """
    try:
        requested = Path(os.path.abspath(path))
        target = resolve_config_link(requested)
        directory = target.parent
        if not directory.exists():
            if target != requested:
                return False
            # The writer creates the config's own directory: look for the
            # nearest existing ancestor it would create it in.
            ancestor = directory
            while not ancestor.exists() and ancestor.parent != ancestor:
                ancestor = ancestor.parent
            return os.access(ancestor, os.W_OK | os.X_OK)
        if not os.access(directory, os.W_OK | os.X_OK):
            return False
        if target.exists():
            return os.access(target, os.W_OK)
        return True
    except OSError:
        return False


# Mirrored by gtk/ssh_config_access_messages.flatpak_override_command (core and
# frontend may not import each other); a test keeps the two identical.
def flatpak_override_command(target) -> str:
    """The command that lets the Flatpak sandbox read a linked SSH config.

    A NixOS Home Manager link names one file deep in ``/nix/store``; sharing
    the store read-only keeps working across rebuilds, which change the
    hash. Anything else shares the directory holding the target.
    """
    app_id = os.environ.get("FLATPAK_ID") or "io.github.mfat.sshpilot"
    text = str(target)
    shared = "/nix/store" if text.startswith("/nix/store/") else str(Path(text).parent)
    return (
        f"flatpak override --user --filesystem={shlex.quote(shared + ':ro')} "
        f"{app_id}"
    )


def _flatpak_grant_hint(target: Path) -> str:
    return (
        "Inside the Flatpak sandbox only ~/.ssh is shared; grant read-only "
        f"access with: {flatpak_override_command(target)}"
    )


#: Access states in which the root config's real content cannot be known.
UNAVAILABLE_ACCESS_STATES = frozenset(
    {"dangling", "no_access", "sandbox_hidden", "unreadable"}
)


def _denied_directory(path: Path) -> Optional[Path]:
    """The first directory on the way to *path* this process may not enter.

    A folder owned by another user (often left behind by ``sudo``), a mode
    of 000, or an AppArmor/SELinux rule all make a config that exists look
    missing: ``lexists`` swallows the permission error. Walking the parents
    tells the two apart.
    """
    for directory in reversed(Path(path).parents):
        try:
            if directory.is_dir() and not os.access(directory, os.X_OK):
                return directory
        except OSError:
            return directory
    return None


def _flatpak_shared_paths() -> Optional[List[Path]]:
    """Host paths the Flatpak sandbox shares, or ``None`` outside one.

    ``/.flatpak-info`` lists the effective ``filesystems`` grant after user
    overrides (a removed grant is simply absent). ``host`` and ``home``
    cover the home directory; ``xdg-*`` names never cover ``~/.ssh``.
    """
    if not os.path.exists("/.flatpak-info"):
        return None
    import configparser

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read("/.flatpak-info", encoding="utf-8")
        entries = parser.get("Context", "filesystems", fallback="")
    except (OSError, configparser.Error, UnicodeError):
        return None
    home = Path(os.path.expanduser("~"))
    # The app's own data is always there, though the grant never lists it:
    # the isolated-mode SSH config lives in it.
    shared: List[Path] = [
        Path(os.environ[name])
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")
        if os.environ.get(name)
    ]
    app_id = os.environ.get("FLATPAK_ID")
    if app_id:
        shared.append(home / ".var" / "app" / app_id)
    for entry in entries.split(";"):
        name, _, mode = entry.strip().rpartition(":")
        if mode not in ("ro", "rw", "create"):
            name = entry.strip()
        if name in ("host", "home", "~"):
            shared.append(Path("/") if name == "host" else home)
        elif name.startswith("~/"):
            shared.append(home / name[2:])
        elif name.startswith("/"):
            shared.append(Path(name))
    return shared


def flatpak_hides(path: Path) -> bool:
    """Whether the Flatpak sandbox gives no access to *path* at all.

    Inside the sandbox a folder that is not shared simply is not there, so
    a config in it reads as missing. The grant list is the only way to tell
    that from a home directory without the folder.
    """
    shared = _flatpak_shared_paths()
    if shared is None:
        return False
    target = Path(os.path.abspath(path))
    return not any(target == base or base in target.parents for base in shared)


def _classify_config_access(path: Path) -> Tuple[str, str, Path]:
    """``(state, reason, subject)``: :func:`describe_config_access` plus the
    path the state is about (the denied folder, the hidden folder, the link
    target), for the snapshot's ``ssh_config_unavailable_path``."""
    requested = Path(os.path.abspath(path))
    try:
        is_link = os.path.islink(requested)
        target = resolve_config_link(requested)
    except OSError as exc:
        return "unreadable", f"{requested} cannot be inspected ({exc.strerror})", requested
    shown = f"{requested} (a link to {target})" if is_link else str(requested)
    if not os.path.lexists(requested):
        denied = _denied_directory(requested)
        if denied is not None:
            return (
                "no_access",
                f"{requested} cannot be opened: permission denied on the "
                f"folder {denied}, so no connections are loaded",
                denied,
            )
        if flatpak_hides(requested.parent):
            return (
                "sandbox_hidden",
                f"{requested} is not visible because the Flatpak sandbox has "
                f"no access to {requested.parent}; grant it with: flatpak "
                "override --user --filesystem=~/.ssh:create "
                f"{os.environ.get('FLATPAK_ID') or 'io.github.mfat.sshpilot'}",
                requested.parent,
            )
        return (
            "missing",
            f"{shown} does not exist; no connections are loaded from it",
            requested,
        )
    if not target.exists():
        denied = _denied_directory(target)
        if denied is not None:
            return (
                "no_access",
                f"{shown} cannot be opened: permission denied on the folder "
                f"{denied}, so no connections are loaded",
                denied,
            )
        reason = (
            f"{shown} points to a file that does not exist or is not visible "
            "here, so no connections are loaded from it"
        )
        if os.path.exists("/.flatpak-info"):
            reason += ". " + _flatpak_grant_hint(target)
        return "dangling", reason, target
    if not os.access(target, os.R_OK):
        return (
            "unreadable",
            f"{shown} exists but cannot be read (permission denied)",
            target,
        )
    state, reason = _describe_writable_config(requested, target, shown)
    return state, reason, target


def describe_config_access(path: Path) -> Tuple[str, str]:
    """Classify an SSH config file for the daemon log: ``(state, reason)``.

    ``state`` is one of ``ok``, ``missing``, ``dangling``, ``no_access``
    (a folder on the way cannot be entered), ``sandbox_hidden`` (the
    Flatpak does not share its folder), ``unreadable`` or ``read_only``;
    ``reason`` is a log sentence naming the file, the file a link points
    to, and what is wrong. Log text only: public errors never carry paths.
    """
    state, reason, _subject = _classify_config_access(path)
    return state, reason


def _describe_writable_config(
    requested: Path, target: Path, shown: str
) -> Tuple[str, str]:
    if config_file_writable(requested):
        return "ok", f"{shown} is readable and writable"
    directory = target.parent
    try:
        read_only_mount = bool(os.statvfs(directory).f_flag & os.ST_RDONLY)
    except (OSError, AttributeError):
        read_only_mount = False
    if read_only_mount:
        why = f"{directory} is on a read-only filesystem"
    elif not os.access(directory, os.W_OK | os.X_OK):
        why = f"its directory {directory} is not writable"
    else:
        try:
            mode = oct(stat.S_IMODE(os.stat(target).st_mode))
        except OSError:
            mode = "unknown"
        why = f"the file itself is not writable (mode {mode})"
    return (
        "read_only",
        f"{shown} is read-only because {why}; its connections are view-only",
    )


def _atomic_write_text(
    path: Path,
    text: str,
    *,
    expected_bytes: Optional[bytes] = None,
) -> None:
    """Atomically replace *path* with *text* using a same-directory temp file.

    - Rejects exact ``str`` input only.
    - Follows symbolic links the way OpenSSH reads them: a linked config
      (Home Manager, GNU Stow, chezmoi) is written in place at the file the
      link names, in that file's directory, so the link itself survives.
      The resolved file must not turn into a link before the replacement
      (a swap mid-write aborts).
    - Existing-file metadata failure is an error; mode 0600 is used only for
      genuinely new files; an existing safe mode is preserved.
    - Leaves no ``.bak`` copy behind: rollback restores from the bytes the
      repository captured in memory, and a ``.bak`` would litter dotfiles
      repositories that a linked config lives in.
    - Flushes and ``fsync``s the temporary file, then the parent directory.
    - When *expected_bytes* is supplied, the target's current bytes must
      equal it immediately before replacement or a stale-state error is
      raised. This narrows and detects most read→write races; it cannot close
      the final interval before ``os.replace()`` without stronger locking or
      kernel primitives.
    - All public errors are generic (no paths, no OS text, no contents).
    """
    if type(text) is not str:
        raise TypeError("SSH configuration content must be exact text")

    requested = Path(path)
    try:
        target = resolve_config_link(requested)
    except OSError as exc:
        raise _store_error("The connection configuration could not be saved") from exc
    directory = target.parent

    # Existing-file metadata must be readable; a failure is an error.
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise _store_error("The connection configuration could not be saved") from exc
    if st is not None and stat.S_ISLNK(st.st_mode):
        raise _store_error("Refusing to write through a symbolic link")
    # A file the daemon cannot replace (a Home Manager link into the
    # read-only /nix/store, a read-only mount, plain permissions) gets its
    # own code so the frontend can say why instead of "could not be saved".
    if not config_file_writable(requested):
        logger.warning(
            "Not saving the SSH config: %s", describe_config_access(requested)[1]
        )
        raise _read_only_error()

    try:
        # Only the config's own directory is ever created. A link whose
        # target directory is gone stays an error rather than conjuring
        # that directory into existence.
        if target == Path(os.path.abspath(requested)):
            makedirs_private(directory)
        elif not directory.is_dir():
            raise FileNotFoundError(str(directory))
    except OSError as exc:
        raise _store_error("The connection configuration could not be saved") from exc

    fd: Optional[int] = None
    tmp_name: Optional[str] = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(directory), prefix=".sshpilot-", suffix=".tmp"
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            fd = None  # os.fdopen took ownership
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        # OpenSSH for Windows refuses ~/.ssh/config (and its Includes) when
        # another account may write it ("Bad owner or permissions"). The new
        # file would inherit the folder's ACL, so make it private before it
        # takes the config's name (#1462).
        restrict_to_current_user(tmp_name)

        # Re-check the target immediately before replacement: it must still
        # be the same bytes we loaded (no concurrent writer) and must not
        # have become a symbolic link.
        try:
            st_now = os.lstat(target)
        except FileNotFoundError:
            st_now = None
        except OSError as exc:
            raise _store_error("The connection configuration could not be saved") from exc
        if st_now is not None and stat.S_ISLNK(st_now.st_mode):
            raise _store_error("Refusing to write through a symbolic link")
        # The link itself must still name the file we checked and read: a
        # link retargeted mid-write (even at a file with identical bytes,
        # which the content check below cannot tell apart) must not be
        # followed to a destination nobody validated.
        if resolve_config_link(requested) != target:
            logger.warning(
                "Not saving the SSH config: %s was retargeted during the save",
                requested,
            )
            raise _stale_error()
        if expected_bytes is not None:
            try:
                current = target.read_bytes() if st_now is not None else None
            except OSError as exc:
                raise _store_error(
                    "The connection configuration could not be saved"
                ) from exc
            if current != expected_bytes:
                raise _stale_error()

        os.replace(tmp_name, target)
        tmp_name = None

        if st is not None:
            os.chmod(target, stat.S_IMODE(st.st_mode))
        else:
            os.chmod(target, 0o600)

        # Parent-directory durability (the rename itself must be durable).
        try:
            fsync_directory(directory)
        except OSError as exc:
            # The replacement may already have succeeded; report generically.
            raise _store_error("The connection configuration could not be saved") from exc
    except CoreError:
        raise
    except OSError as exc:
        # The pre-check can race a chmod/remount, and access(2) can disagree
        # with the real call (ACLs, some FUSE mounts): report what happened.
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            logger.warning(
                "Not saving the SSH config %s: %s", target, exc.strerror
            )
            raise _read_only_error() from exc
        raise _store_error("The connection configuration could not be saved") from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Pure mutation helpers
# ---------------------------------------------------------------------------

def _preserve_multivalue_on_update(
    record: ConnectionRecord,
    new_data: Dict[str, Any],
) -> None:
    """Fold unedited multi-value/extra directives forward on update.

    Mirrors the legacy behavior: when the save payload omits the full
    ``identity_files``/``certificate_files`` lists, the unedited extras are
    kept (with the edited primary replacing the first entry); directives
    the dialog does not always send (proxy jump/command, request tty) are
    carried forward unless the payload re-authors or clears them — an
    omitted key means "unchanged", while an explicit empty value clears.
    An omitted ``forward_agent_target`` is preserved the same way so a
    hostname-only edit cannot drop an authored socket.
    """
    data = record.data or {}

    def _reconcile(list_key: str, primary_key: str) -> None:
        if list_key in new_data:
            return
        existing = data.get(list_key) or []
        if not isinstance(existing, list) or len(existing) <= 1:
            return
        new_primary = str(new_data.get(primary_key, "") or "").strip()
        merged = ([new_primary] if new_primary else []) + [
            entry for entry in existing[1:] if entry
        ]
        deduped = list(dict.fromkeys(entry for entry in merged if entry))
        if deduped:
            new_data[list_key] = deduped

    _reconcile("identity_files", "keyfile")
    _reconcile("certificate_files", "certificate")

    extra = str(new_data.get("extra_ssh_config") or "")
    extra_keys = {
        _split_keyword(line.strip())[0].lower()
        for line in split_config_lines(extra)
        if line.strip()
    }
    for attr, directive in (
        ("proxy_jump", "proxyjump"),
        ("proxy_command", "proxycommand"),
        ("request_tty", "requesttty"),
        ("forward_agent_target", "forwardagent"),
    ):
        if attr in new_data or directive in extra_keys:
            continue
        existing = data.get(attr)
        if existing not in (None, "", False, []):
            new_data[attr] = existing


def _join_host_tokens(tokens: Sequence[str]) -> str:
    """A ``Host`` line's tokens as ssh_config(5) writes them: patterns bare
    (``*`` and ``?`` mean something to OpenSSH, nothing to a shell), a token
    holding white space, or starting with ``#`` or ``=``, in double quotes.
    Unquoted, ``Host first #db`` ends at the comment and ``Host =db`` names
    ``db``."""
    return " ".join(
        f'"{token}"'
        if not token or token[0] in "#=" or any(char.isspace() for char in token)
        else token
        for token in tokens
    )


def _still_matches(tokens: Sequence[str]) -> bool:
    """Whether a ``Host`` line left with *tokens* can still match a host: one
    holding only negations (``Host !db``) matches none, and is dropped."""
    return any(not token.startswith("!") for token in tokens)


def _without_orphaned_tails(original: List[Any], kept: List[Any]) -> List[Any]:
    """*kept* without the lines of Host blocks that were dropped from *original*.

    The document ends a Host block at an ``Include`` line, so the Include and
    the lines after it (up to the next Host or Match) are a separate span.
    OpenSSH still reads them as part of the host. Dropping only the block would
    leave them under the preceding host, or under every host when the block
    was first in its file.
    """
    kept_ids = {id(node) for node in kept}
    tails = {
        id(following)
        for node, following in zip(original, original[1:])
        if isinstance(node, HostBlock)
        and id(node) not in kept_ids
        and isinstance(following, RawSpan)
    }
    return [node for node in kept if id(node) not in tails]


def _drop_covered_mentions(doc: SSHConfigDocument, nodes: List[Any], names) -> List[Any]:
    """*nodes* with *names* taken off the ``Host`` lines where a wildcard
    beside them already matches them (``Host old *``). There the name
    changes nothing for OpenSSH, but it is how the line declares a host
    no other line names: left behind, a deleted or renamed host would
    come back from it."""
    names = set(names)
    for node in nodes:
        if not isinstance(node, HostBlock):
            continue
        covered = [
            token for token in node.tokens
            if token in names and is_literal_host_token(token)
            and token not in declared_hosts(node.tokens)
        ]
        if not covered:
            continue
        remaining = [token for token in node.tokens if token not in covered]
        header = node.lines[0]
        indent = header[: len(header) - len(header.lstrip())]
        node.tokens = remaining
        node.lines[0] = doc.render_lines(
            [f"{indent}Host {_join_host_tokens(remaining)}\n"]
        )[0]
    return nodes


def _source_of(record: ConnectionRecord) -> str:
    """Daemon-recorded source file for a connection (never client data)."""
    return record.source or str((record.data or {}).get("source") or "")


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SshConfigMutationResult:
    """Result of a store mutation: the fresh configuration plus the changed id."""

    config: LoadedSshConfiguration
    connection_id: str
    touched_path: Optional[str] = None


@dataclass(frozen=True)
class RenderedSshEdit:
    """The text of the file a create or update would write, not written.

    ``target`` is that file (the root, or the included file the host is
    declared in); ``connection_id`` the host's name after the edit.
    """

    target: Path
    text: str
    connection_id: str
    base_revision: str
    expected_bytes: Optional[bytes]
    remove_connection_id: Optional[str] = None


@dataclass(frozen=True)
class PreparedSshMutation:
    """A validated SSH replacement that has not changed durable state."""

    operation: str
    base_revision: str
    target_revision: str
    target_path: Path
    expected_bytes: Optional[bytes]
    target_text: str
    connection_id: str = ""
    remove_connection_id: Optional[str] = None
    # Further aliases removed by a batch delete, besides remove_connection_id.
    remove_connection_ids: Tuple[str, ...] = ()
    # The loader view of the target taken while preparing.  It lets the
    # identity intent reuse that parse; the pre-write recheck in ``commit``
    # never trusts it and always loads again.
    preview: Optional[LoadedSshConfiguration] = field(
        default=None, compare=False, repr=False
    )
    # Every id a ``create_many`` adds, in item order; ``connection_id`` is
    # empty for such a mutation.
    connection_ids: Tuple[str, ...] = ()

    def commit(self, store: "SshConfigStore") -> SshConfigText:
        """Commit after rechecking the base revision and expected bytes."""
        if not isinstance(store, SshConfigStore):
            raise TypeError("prepared mutation needs its owning SshConfigStore")
        if not store._revision_matches(self.base_revision):
            raise _stale_error()
        # Re-evaluate the exact target source tree immediately before the
        # replacement.  This catches dependencies introduced only by the
        # prepared Include graph (which are absent from the base revision).
        if store.preview_prepared(self, reuse=False).root_revision != self.target_revision:
            raise _stale_error()
        _atomic_write_text(
            self.target_path,
            self.target_text,
            expected_bytes=self.expected_bytes,
        )
        root = self.target_path == store.root_path
        return SshConfigText(
            text=self.target_text,
            revision=store._current_revision(),
            display_name=store._display_name(self.target_path),
            writable=config_file_writable(self.target_path),
            file="" if root else str(self.target_path),
        )


class SshConfigStore:
    """Daemon-owned, headless, atomic SSH config read/mutation store."""

    def __init__(self, root_path: Path, *, isolated: bool = False) -> None:
        self._root_path = Path(root_path)
        self._isolated = bool(isolated)
        # Per-connection mutation generations (stale-editor detection). These
        # are in-memory only; the daemon process owns them for its lifetime.
        self._generations: Dict[str, int] = {}

    @property
    def root_path(self) -> Path:
        return self._root_path

    @property
    def isolated(self) -> bool:
        """Whether this daemon-owned store represents the isolated scope."""
        return self._isolated

    # -- loading -----------------------------------------------------------

    def load(self) -> LoadedSshConfiguration:
        self._log_root_access()
        config = load_ssh_configuration(self._root_path, isolated=self._isolated)
        return self._overlay_generations(config)

    def _log_root_access(self) -> None:
        """Say in the daemon log why the root config gives no/RO connections.

        Logged when the state changes, not on every reload: an empty list
        from a link the Flatpak sandbox cannot follow, a missing file and an
        unreadable one otherwise all look the same to the user.
        """
        try:
            state, reason = describe_config_access(self._root_path)
        except Exception:  # pragma: no cover - diagnostics must never break a load
            logger.debug("Could not classify SSH config access", exc_info=True)
            return
        previous = getattr(self, "_logged_access", None)
        if previous == (state, reason):
            return
        self._logged_access = (state, reason)
        if state in UNAVAILABLE_ACCESS_STATES:
            logger.warning("SSH config: %s", reason)
        elif state != "ok" or previous is not None:
            logger.info("SSH config: %s", reason)

    def unavailable_access(self) -> Optional[Tuple[Any, Path]]:
        """``(state, subject)`` when the root config cannot be seen, else None.

        A config the daemon is refused, cannot see from inside the Flatpak,
        or that is a link to a file it cannot see is *not* an empty config:
        loading it as empty would retire every saved connection's identity
        (and its groups) the next time the sidecar is reconciled. The
        repository holds still instead and the frontend explains why.
        """
        from ...api.models.connection_store import SshConfigUnavailableReason

        self._log_root_access()
        state, _reason, subject = _classify_config_access(self._root_path)
        reason = {
            "dangling": SshConfigUnavailableReason.DANGLING_LINK,
            "no_access": SshConfigUnavailableReason.PERMISSION_DENIED,
            "unreadable": SshConfigUnavailableReason.PERMISSION_DENIED,
            "sandbox_hidden": SshConfigUnavailableReason.SANDBOX_HIDDEN,
        }.get(state)
        if reason is None:
            return None
        return reason, subject

    def _overlay_generations(
        self, config: LoadedSshConfiguration
    ) -> LoadedSshConfiguration:
        for record in config.connections:
            record.generation = self._generations.get(record.id, 0)
        return config

    def _reload_after_write(self) -> LoadedSshConfiguration:
        return self._overlay_generations(
            load_ssh_configuration(self._root_path, isolated=self._isolated)
        )

    def _revision_matches(self, expected: str) -> bool:
        """True when the on-disk revision still equals *expected*."""
        try:
            files = _resolve_config_files(self._root_path)
            return _compute_revision(files) == expected
        except (CoreError, OSError):
            return False

    # -- raw text editor (daemon-selected document) -----------------------

    def config_files(self) -> List[Path]:
        """Every file of the configuration, the root first: the files the
        daemon's own reading of it reaches through ``Include``."""
        try:
            files = [Path(item) for item in _resolve_config_files(self._root_path)]
        except (CoreError, OSError) as exc:
            raise _store_error(
                "The connection configuration could not be read"
            ) from exc
        root = self._root_path
        return [root] + [item for item in files if item != root]

    def config_file(self, name: str) -> Path:
        """The file a client names: empty for the root, otherwise one of the
        names :meth:`config_files` gave out. Any other name is refused, a
        well-formed path included: the client does not choose files."""
        if not name:
            return self._root_path
        for item in self.config_files()[1:]:
            if str(item) == name:
                return item
        raise CoreError(
            ErrorCode.VALIDATION_ERROR,
            "The SSH configuration does not read this file",
        )

    def _file_refs(self) -> Tuple[SshConfigFileRef, ...]:
        files = self.config_files()
        return tuple(
            SshConfigFileRef(
                file="" if index == 0 else str(item),
                display_name=self._display_name(item),
                writable=config_file_writable(item),
            )
            for index, item in enumerate(files)
        )

    def _display_name(self, target: Optional[Path] = None) -> str:
        """Home-collapsed display label for the editor title (never a path
        chosen by the client — the daemon resolved the file)."""
        path = str(target or self._root_path)
        try:
            home = os.path.expanduser("~")
        except Exception:
            home = ""
        if home and path.startswith(home + os.sep):
            return "~" + path[len(home):]
        if home and path == home:
            return "~"
        return path

    def _is_writable(self) -> bool:
        """True when the daemon's hardened write path can replace the root.

        Follows links like OpenSSH: what matters is the file the link names.
        A Home Manager link into /nix/store (or a dangling one inside a
        sandbox) resolves to a read-only or missing directory.
        """
        return config_file_writable(self._root_path)

    def _read_root_text(self) -> str:
        try:
            # Bytes decoded as they are: read_text() would turn CRLF into LF,
            # and a save from the editor would rewrite every line ending.
            return self._root_path.read_bytes().decode("utf-8")
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeError) as exc:
            raise _store_error(
                "The connection configuration could not be read"
            ) from exc

    def _current_revision(self) -> str:
        try:
            return _compute_revision(_resolve_config_files(self._root_path))
        except (CoreError, OSError) as exc:
            raise _store_error(
                "The connection configuration could not be read"
            ) from exc

    def get_text(self, file: str = "") -> SshConfigText:
        """Return the text of one config file for the raw editor: the
        daemon-selected root, or (*file*) one it reads through ``Include``.

        Reading never requires the document to *parse* (the editor is the tool
        that fixes a malformed config); only readability of the root and its
        recursively included files is enforced, matching the strict-load
        policy of the daemon.
        """
        target = self.config_file(file)
        if target == self._root_path:
            text = self._read_root_text()
        else:
            try:
                text = target.read_bytes().decode("utf-8")
            except (OSError, UnicodeError) as exc:
                raise _store_error(
                    "The connection configuration could not be read"
                ) from exc
        return SshConfigText(
            text=text,
            revision=self._current_revision(),
            display_name=self._display_name(target),
            writable=config_file_writable(target),
            file="" if target == self._root_path else str(target),
            files=self._file_refs(),
        )

    def replace_text(self, text: str, expected_revision: str) -> SshConfigText:
        """Replace the daemon-selected root config text atomically.

        Reuses the hardened writer (same-directory temp, fsync, atomic
        replace, mode preservation, links followed like OpenSSH) and rejects stale saves when any participating file changed
        since the editor loaded it. The text is written exactly as provided.
        """
        if type(text) is not str:
            raise TypeError("SSH configuration content must be exact text")
        if type(expected_revision) is not str or not expected_revision.strip():
            raise TypeError("an expected SSH config revision is required")
        current_bytes = (
            self._root_path.read_bytes() if self._root_path.exists() else None
        )
        if not self._revision_matches(expected_revision):
            raise _stale_error()
        _atomic_write_text(
            self._root_path,
            text,
            expected_bytes=current_bytes,
        )
        return SshConfigText(
            text=text,
            revision=self._current_revision(),
            display_name=self._display_name(),
            writable=self._is_writable(),
        )

    def prepare_replace_text(
        self, text: str, expected_revision: str, file: str = ""
    ) -> PreparedSshMutation:
        """Prepare a raw-config replacement without writing any file.

        *file* names an included file as :meth:`config_files` listed it;
        empty replaces the root.
        """
        if type(text) is not str:
            raise TypeError("SSH configuration content must be exact text")
        if type(expected_revision) is not str or not expected_revision.strip():
            raise TypeError("an expected SSH config revision is required")
        target = self.config_file(file)
        expected_bytes = target.read_bytes() if target.exists() else None
        if not self._revision_matches(expected_revision):
            raise _stale_error()
        prepared = PreparedSshMutation(
            operation="replace_text",
            base_revision=expected_revision,
            target_revision="",
            target_path=target,
            expected_bytes=expected_bytes,
            target_text=text,
        )
        return self._with_target_revision(prepared)

    def commit_prepared(self, prepared: PreparedSshMutation) -> SshConfigMutationResult:
        """Commit a prepared mutation and reload authoritative projections."""
        if type(prepared) is not PreparedSshMutation:
            raise TypeError("a PreparedSshMutation is required")
        prepared.commit(self)
        if prepared.remove_connection_id is not None:
            self._generations.pop(prepared.remove_connection_id, None)
        for removed in prepared.remove_connection_ids:
            self._generations.pop(removed, None)
        for changed_id in (prepared.connection_id, *prepared.connection_ids):
            if changed_id:
                self._generations[changed_id] = (
                    self._generations.get(changed_id, 0) + 1
                )
        fresh = self._reload_after_write()
        return SshConfigMutationResult(
            config=fresh,
            connection_id=prepared.connection_id,
            touched_path=str(prepared.target_path),
        )

    def preview_prepared(
        self, prepared: PreparedSshMutation, *, reuse: bool = True
    ) -> LoadedSshConfiguration:
        """Load a prepared config through the authoritative loader overlay.

        The overlay keeps the real source paths and resolves the target
        Include graph against the real filesystem.  This is important for
        absolute/parent-relative includes and for detecting dependencies that
        exist only in the proposed target document.

        A full config parse is the expensive part of every mutation, so the
        view taken while preparing is handed back when ``reuse`` is true.
        Callers inside one locked mutation get the same answer either way;
        ``commit`` passes ``reuse=False`` because its recheck exists to see
        the filesystem as it is right before the write.
        """
        if type(prepared) is not PreparedSshMutation:
            raise TypeError("a PreparedSshMutation is required")
        if reuse and prepared.preview is not None:
            return self._overlay_generations(prepared.preview)
        return self._overlay_generations(
            load_ssh_configuration(
                self._root_path,
                isolated=self._isolated,
                _content_overrides={
                    self._root_path.resolve(): prepared.target_text.encode("utf-8")
                    if prepared.target_path.resolve() == self._root_path.resolve()
                    else self._root_path.read_bytes(),
                    prepared.target_path.resolve(): prepared.target_text.encode("utf-8"),
                },
            )
        )

    def _with_target_revision(self, prepared: PreparedSshMutation) -> PreparedSshMutation:
        """Fill a prepared mutation's revision from its target Include graph."""
        preview = self.preview_prepared(prepared, reuse=False)
        return replace(
            prepared,
            target_revision=preview.root_revision,
            preview=preview,
        )

    def _prepare_document_replacement(
        self,
        *,
        operation: str,
        target: Path,
        expected_revision: str,
        expected_bytes: Optional[bytes],
        target_text: str,
        connection_id: str = "",
        remove_connection_id: Optional[str] = None,
        remove_connection_ids: Tuple[str, ...] = (),
        connection_ids: Tuple[str, ...] = (),
    ) -> PreparedSshMutation:
        if not self._revision_matches(expected_revision):
            raise _stale_error()
        provisional = PreparedSshMutation(
            operation=operation,
            base_revision=expected_revision,
            target_revision="",
            target_path=target,
            expected_bytes=expected_bytes,
            target_text=target_text,
            connection_id=connection_id,
            remove_connection_id=remove_connection_id,
            remove_connection_ids=remove_connection_ids,
            connection_ids=connection_ids,
        )
        return self._with_target_revision(provisional)

    def prepare_create(self, data: Mapping[str, Any]) -> PreparedSshMutation:
        """Prepare a new Host block without touching the SSH config."""
        rendered = self.render_create(data)
        return self._prepare_document_replacement(
            operation="create", target=rendered.target,
            expected_revision=rendered.base_revision,
            expected_bytes=rendered.expected_bytes,
            target_text=rendered.text, connection_id=rendered.connection_id,
        )

    def render_create(self, data: Mapping[str, Any]) -> "RenderedSshEdit":
        """The root file as creating this Host block would write it.

        What :meth:`prepare_create` writes, checked the same way, but nothing
        is prepared for a commit: the editor asks OpenSSH about the text
        before the user saves.
        """
        config = self.load()
        payload = dict(data)
        payload.pop("uuid", None)
        nickname = str(payload.get("nickname") or "").strip()
        if not nickname:
            raise CoreError(ErrorCode.VALIDATION_ERROR, "A nickname is required")
        _refuse_host_pattern(nickname)
        if any(record.id == nickname for record in config.connections):
            raise _already_exists_error()
        self._ensure_authored_alias_available(nickname)
        expected = self._root_path.read_bytes() if self._root_path.exists() else None
        if self._root_path.exists():
            doc = SSHConfigDocument.parse_file(str(self._root_path))
            doc.nodes.append(
                RawSpan(lines=doc.render_lines(["\n"] + merged_block_lines(None, payload)))
            )
            text = doc.text()
        else:
            text = _SSH_CONFIG_HEADER + "".join(merged_block_lines(None, payload))
        return RenderedSshEdit(
            target=self._root_path, text=text, connection_id=nickname,
            base_revision=config.root_revision, expected_bytes=expected,
        )

    def prepare_create_many(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        reserved_ids: Iterable[str] = (),
    ) -> Tuple[Optional[PreparedSshMutation], Dict[int, CoreError]]:
        """Prepare one replacement that appends a Host block per item.

        The configuration is loaded, rendered and previewed once however
        many blocks are added, where :meth:`prepare_create` per item would
        do all of that per item.  An item that cannot be added is left out
        and its error returned under the item's position; the prepared
        mutation is ``None`` when nothing is left to add.  ``reserved_ids``
        are ids taken outside the SSH configuration.
        """
        config = self.load()
        taken = {
            record.id for record in config.connections
        } | self._authored_concrete_aliases() | set(reserved_ids)
        rejected: Dict[int, CoreError] = {}
        nicknames: List[str] = []
        blocks: List[List[str]] = []
        positions: List[int] = []
        for index, data in enumerate(items):
            payload = dict(data)
            payload.pop("uuid", None)
            try:
                nickname = validate_ssh_host_alias(str(payload.get("nickname") or ""))
                _refuse_host_pattern(nickname)
                if nickname in taken:
                    raise _already_exists_error()
                payload["nickname"] = nickname
                block = merged_block_lines(None, payload)
            except ValueError as error:
                rejected[index] = CoreError(ErrorCode.VALIDATION_ERROR, str(error))
                continue
            except CoreError as error:
                rejected[index] = error
                continue
            taken.add(nickname)
            nicknames.append(nickname)
            blocks.append(block)
            positions.append(index)
        if not blocks:
            return None, rejected
        try:
            return self._prepare_blocks(config, nicknames, blocks), rejected
        except CoreError as error:
            # The loader refuses a whole configuration for one bad block.
            # Find it by loading each block alone, so it costs its own item
            # only; when none is to blame the error stands for the batch.
            kept = []
            for index, nickname, block in zip(positions, nicknames, blocks):
                refused = self._block_refusal(block)
                if refused is not None:
                    rejected[index] = refused
                else:
                    kept.append((nickname, block))
            if len(kept) == len(blocks):
                raise error
        if not kept:
            return None, rejected
        return self._prepare_blocks(
            config, [name for name, _ in kept], [block for _, block in kept]
        ), rejected

    def _block_refusal(self, block: Sequence[str]) -> Optional[CoreError]:
        """Why the loader refuses a config of this one Host block, or ``None``."""
        try:
            load_ssh_configuration(
                self._root_path,
                isolated=self._isolated,
                _content_overrides={
                    self._root_path.resolve(): "".join(block).encode("utf-8")
                },
            )
        except CoreError as error:
            return error
        return None

    def _prepare_blocks(
        self,
        config: LoadedSshConfiguration,
        nicknames: Sequence[str],
        blocks: Sequence[List[str]],
    ) -> PreparedSshMutation:
        """Prepare the root file with *blocks* appended."""
        expected = self._root_path.read_bytes() if self._root_path.exists() else None
        if self._root_path.exists():
            doc = SSHConfigDocument.parse_file(str(self._root_path))
            for block in blocks:
                doc.nodes.append(RawSpan(lines=doc.render_lines(["\n"] + block)))
            text = doc.text()
        else:
            text = _SSH_CONFIG_HEADER + "\n".join("".join(block) for block in blocks)
        return self._prepare_document_replacement(
            operation="create_many", target=self._root_path,
            expected_revision=config.root_revision, expected_bytes=expected,
            target_text=text, connection_ids=tuple(nicknames),
        )

    def prepare_update(
        self,
        connection_id: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int],
        shared_block: bool = False,
    ) -> PreparedSshMutation:
        """Prepare an existing Host-block update without writing it.

        A block whose ``Host`` line holds other tokens too (more names, or
        patterns) is the declaration of every host that line matches. It is
        edited only when *shared_block* says the caller means all of them:
        the line is then kept as written, so the connection cannot be
        renamed this way (:meth:`prepare_split` gives it a block of its own).
        """
        rendered = self.render_update(
            connection_id, data,
            expected_generation=expected_generation, shared_block=shared_block,
        )
        return self._prepare_document_replacement(
            operation="update", target=rendered.target,
            expected_revision=rendered.base_revision,
            expected_bytes=rendered.expected_bytes,
            target_text=rendered.text, connection_id=rendered.connection_id,
            remove_connection_id=rendered.remove_connection_id,
        )

    def prepare_update_many(
        self, updates: Mapping[str, Mapping[str, Any]]
    ) -> Tuple[Optional[PreparedSshMutation], Dict[str, CoreError]]:
        """Prepare one replacement that updates several Host blocks of a file.

        What :meth:`prepare_update` writes for each, with the configuration
        loaded, rendered and previewed once.  Every connection must be
        declared in the same file and keeps its name.  One that cannot be
        edited is left as it is and its error returned under its id; the
        prepared mutation is ``None`` when nothing is left to update.
        """
        config = self.load()
        records = {record.id: record for record in config.connections}
        blocks, claimed = self._host_blocks_and_claims()
        rejected = self._declaration_refusals(
            updates, blocks, claimed, allow_shared=False
        )
        payloads: Dict[str, Dict[str, Any]] = {}
        sources = set()
        for connection_id, data in updates.items():
            if connection_id in rejected:
                continue
            record = records.get(connection_id)
            if record is None:
                rejected[connection_id] = _not_found_error()
                continue
            source = _source_of(record)
            if not source:
                rejected[connection_id] = _store_error(
                    "The connection has no recorded source file"
                )
                continue
            payload = dict(data)
            for key in ("uuid", "source", "source_config_path"):
                payload.pop(key, None)
            payload["id"] = payload["nickname"] = record.nickname
            _preserve_multivalue_on_update(record, payload)
            payloads[connection_id] = payload
            sources.add(Path(source))
        if not payloads:
            return None, rejected
        if len(sources) != 1:
            raise _store_error("A batch update must stay within one file")
        target = sources.pop()
        expected = target.read_bytes()
        doc = SSHConfigDocument.parse_file(str(target))
        original = list(doc.nodes)
        rendered: Dict[int, Tuple[str, List[str]]] = {}
        for position, node in enumerate(original):
            if not isinstance(node, HostBlock):
                continue
            for connection_id in payloads.keys() & set(
                literal_host_tokens(node, claimed)
            ):
                try:
                    lines = merged_block_lines(node, payloads[connection_id])
                except CoreError as error:
                    rejected[connection_id] = error
                    continue
                rendered[position] = (connection_id, doc.render_lines(lines))
        for connection_id in (
            payloads.keys() - rejected.keys() - {name for name, _ in rendered.values()}
        ):
            rejected[connection_id] = CoreError(
                ErrorCode.MUTATION_AMBIGUOUS,
                "The connection declaration changed before it could be edited",
                details={"refusal": "declaration_changed"},
            )

        def prepare() -> Optional[PreparedSshMutation]:
            if not rendered:
                return None
            doc.nodes = [
                RawSpan(lines=list(rendered[position][1]))
                if position in rendered else node
                for position, node in enumerate(original)
            ]
            return self._prepare_document_replacement(
                operation="update_many", target=target,
                expected_revision=config.root_revision, expected_bytes=expected,
                target_text=doc.text(),
                connection_ids=tuple(name for name, _ in rendered.values()),
            )

        try:
            return prepare(), rejected
        except CoreError:
            # As in prepare_create_many: one block the loader refuses must
            # not keep the others from being updated.
            refused = {
                position: error
                for position, (_, lines) in rendered.items()
                if (error := self._block_refusal(lines)) is not None
            }
            if not refused:
                raise
            for position, error in refused.items():
                rejected[rendered.pop(position)[0]] = error
        return prepare(), rejected

    def prepare_accepted_update_many(
        self,
        updates: Mapping[str, Mapping[str, Any]],
        check: Optional[Callable[[str, str, str], Mapping[int, str]]],
    ) -> Tuple[Optional[PreparedSshMutation], Dict[str, CoreError]]:
        """:meth:`prepare_update_many` without what OpenSSH would refuse.

        *check* is given the root file, the file to be written and its new
        text, and names the refused lines with their keywords. The hosts
        those lines belong to are left out, and refused with the keyword.
        """
        remaining = dict(updates)
        rejected: Dict[str, CoreError] = {}
        while True:
            prepared, refused = self.prepare_update_many(remaining)
            rejected.update(refused)
            if prepared is None or check is None:
                return prepared, rejected
            lines = check(
                str(self._root_path), str(prepared.target_path), prepared.target_text
            )
            if not lines:
                return prepared, rejected
            ids = set(prepared.connection_ids)
            bad: Dict[str, str] = {}
            first = 1
            for node in SSHConfigDocument.parse_text(prepared.target_text).nodes:
                after = first + len(node.lines)
                keyword = next(
                    (word for number, word in lines.items() if first <= number < after),
                    None,
                )
                first = after
                if keyword and isinstance(node, HostBlock):
                    bad.update(dict.fromkeys(ids.intersection(node.tokens), keyword))
            if not bad:
                # The refused line is elsewhere, but these updates cause it.
                bad = dict.fromkeys(ids, next(iter(lines.values())))
            for connection_id, keyword in bad.items():
                rejected[connection_id] = CoreError(
                    ErrorCode.VALIDATION_ERROR,
                    "OpenSSH does not accept the result",
                    details={"refusal": "option_rejected", "keyword": keyword},
                )
            remaining = {
                name: data for name, data in remaining.items() if name not in rejected
            }
            if not remaining:
                return None, rejected

    def render_update(
        self,
        connection_id: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int] = None,
        shared_block: bool = False,
    ) -> "RenderedSshEdit":
        """The file as :meth:`prepare_update` would write it; nothing is
        prepared for a commit (see :meth:`render_create`)."""
        config = self.load()
        record = self._find(config, connection_id)
        self._check_stale(connection_id, expected_generation)
        self._ensure_unique_managed_declaration(connection_id, allow_shared=shared_block)
        payload = dict(data)
        payload.pop("uuid", None)
        payload.pop("source", None)
        payload.pop("source_config_path", None)
        payload["id"] = payload.get("nickname") or record.nickname
        payload["nickname"] = payload.get("nickname") or record.nickname
        _preserve_multivalue_on_update(record, payload)
        source = _source_of(record)
        if not source:
            raise _store_error("The connection has no recorded source file")
        target = Path(source)
        new_name = str(payload.get("nickname") or "").strip() or connection_id
        if new_name != connection_id and any(item.id == new_name for item in config.connections):
            raise _already_exists_error()
        if new_name != connection_id:
            _refuse_host_pattern(new_name)
            self._ensure_authored_alias_available(new_name)
            self._refuse_covered_elsewhere((connection_id,), Path(source))
        expected = target.read_bytes()
        claimed = self._claimed_aliases()
        doc = SSHConfigDocument.parse_file(str(target))
        found = False
        nodes: List[Any] = []
        for node in doc.nodes:
            if (
                isinstance(node, HostBlock)
                and declares_host(node, connection_id, claimed)
            ):
                if not found:
                    lines = merged_block_lines(node, payload)
                    if len(node.tokens) > 1:
                        if new_name != connection_id:
                            raise CoreError(
                                ErrorCode.VALIDATION_ERROR,
                                "A connection that shares its Host declaration "
                                "cannot be renamed in place",
                            )
                        # The line names more than this host: it stays as
                        # written, patterns and all.
                        lines[0] = node.lines[0]
                    nodes.append(RawSpan(lines=doc.render_lines(lines)))
                found = True
                continue
            nodes.append(node)
        if not found:
            raise CoreError(
                ErrorCode.MUTATION_AMBIGUOUS,
                "The connection declaration changed before it could be edited",
                details={"refusal": "declaration_changed"},
            )
        doc.nodes = (
            _drop_covered_mentions(doc, nodes, (connection_id,))
            if new_name != connection_id else nodes
        )
        return RenderedSshEdit(
            target=target, text=doc.text(), connection_id=new_name,
            base_revision=config.root_revision, expected_bytes=expected,
            remove_connection_id=connection_id if new_name != connection_id else None,
        )

    def prepare_delete(self, connection_id: str) -> PreparedSshMutation:
        """Prepare deletion of one Host token without writing it."""
        return self.prepare_delete_many((connection_id,))

    def prepare_delete_many(self, connection_ids: Sequence[str]) -> PreparedSshMutation:
        """Prepare deletion of several Host tokens as one document replacement.

        Every alias must be declared in the same source file, so the whole
        batch is a single atomic write. Aliases that share a ``Host`` line
        lose only their own tokens; a block left with none is dropped.
        """
        ids = tuple(dict.fromkeys(str(item) for item in connection_ids))
        if not ids:
            raise CoreError(ErrorCode.VALIDATION_ERROR, "No connections to delete")
        config = self.load()
        sources = set()
        for connection_id in ids:
            source = _source_of(self._find(config, connection_id))
            if not source:
                raise _store_error("The connection has no recorded source file")
            sources.add(Path(source))
        if len(sources) != 1:
            raise _store_error("A batch delete must stay within one file")
        self._ensure_unique_managed_declarations(ids, allow_shared=True)
        target = sources.pop()
        self._refuse_covered_elsewhere(ids, target)
        expected = target.read_bytes()
        claimed = self._claimed_aliases()
        doc = SSHConfigDocument.parse_file(str(target))
        removing = set(ids)
        found = set()
        nodes: List[Any] = []
        for node in doc.nodes:
            if (
                isinstance(node, HostBlock)
                and removing.intersection(literal_host_tokens(node, claimed))
            ):
                found.update(removing.intersection(literal_host_tokens(node, claimed)))
                remaining = [token for token in node.tokens if token not in removing]
                if _still_matches(remaining):
                    node.tokens = remaining
                    node.lines[0] = doc.render_lines([f"Host {_join_host_tokens(remaining)}\n"])[0]
                    nodes.append(node)
                continue
            nodes.append(node)
        if found != removing:
            raise _not_found_error()
        nodes = _without_orphaned_tails(doc.nodes, nodes)
        doc.nodes = _drop_covered_mentions(doc, nodes, removing)
        return self._prepare_document_replacement(
            operation="delete", target=target,
            expected_revision=config.root_revision, expected_bytes=expected,
            target_text=doc.text(), remove_connection_id=ids[0],
            remove_connection_ids=ids[1:],
        )

    def prepare_duplicate(self, connection_id: str) -> PreparedSshMutation:
        """Prepare a duplicate Host block without writing it."""
        config = self.load()
        record = self._find(config, connection_id)
        source = _source_of(record)
        if not source:
            raise _store_error("The connection has no recorded source file")
        base = dict(copy.deepcopy(record.data or {}))
        for key in list(base):
            if key.startswith("__") or key in {"aliases", "password_changed"}:
                base.pop(key, None)
        base.pop("uuid", None)
        existing_ids = {
            item.id for item in config.connections
        } | self._authored_concrete_aliases()
        new_name = generate_duplicate_nickname(record.nickname, existing_ids)
        base["nickname"] = new_name
        base.setdefault("hostname", record.hostname or new_name)
        target = Path(source)
        expected = target.read_bytes()
        doc = SSHConfigDocument.parse_file(str(target))
        doc.nodes.append(RawSpan(lines=doc.render_lines(["\n"] + merged_block_lines(None, base))))
        return self._prepare_document_replacement(
            operation="duplicate", target=target,
            expected_revision=config.root_revision, expected_bytes=expected,
            target_text=doc.text(), connection_id=new_name,
        )

    def prepare_split(
        self,
        connection_id: str,
        original_host_token: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int],
    ) -> PreparedSshMutation:
        """Prepare a split without changing the real SSH tree."""
        config = self.load()
        record = self._find(config, connection_id)
        self._check_stale(connection_id, expected_generation)
        self._ensure_unique_managed_declaration(
            original_host_token, allow_shared=True
        )
        source = _source_of(record)
        if not source:
            raise _store_error("The connection has no recorded source file")
        payload = dict(data)
        payload.pop("uuid", None)
        payload.pop("source", None)
        payload.pop("source_config_path", None)
        new_name = str(payload.get("nickname") or "").strip()
        if not original_host_token or not new_name:
            raise CoreError(ErrorCode.VALIDATION_ERROR, "A split host token and destination name are required")
        _refuse_host_pattern(new_name)
        if new_name != connection_id and any(item.id == new_name for item in config.connections):
            raise _already_exists_error()
        self._ensure_split_destination_available(new_name, original_host_token)
        if new_name != original_host_token:
            self._refuse_covered_elsewhere((original_host_token,), Path(source))
        target = Path(source)
        expected = target.read_bytes()
        claimed = self._claimed_aliases()
        doc = SSHConfigDocument.parse_file(str(target))
        found = False
        nodes: List[Any] = []
        for node in doc.nodes:
            if (
                isinstance(node, HostBlock)
                and declares_host(node, original_host_token, claimed)
            ):
                found = True
                remaining = [token for token in node.tokens if token != original_host_token]
                if _still_matches(remaining):
                    node.tokens = remaining
                    node.lines[0] = doc.render_lines([f"Host {_join_host_tokens(remaining)}\n"])[0]
                    nodes.append(node)
                continue
            nodes.append(node)
        if not found:
            raise CoreError(ErrorCode.VALIDATION_ERROR, "The original host token was not found")
        nodes = _without_orphaned_tails(doc.nodes, nodes)
        if new_name != original_host_token:
            nodes = _drop_covered_mentions(doc, nodes, (original_host_token,))
        nodes.append(
            RawSpan(lines=doc.render_lines(["\n"] + merged_block_lines(None, payload)))
        )
        doc.nodes = nodes
        return self._prepare_document_replacement(
            operation="split", target=target, expected_revision=config.root_revision,
            expected_bytes=expected, target_text=doc.text(), connection_id=new_name,
            remove_connection_id=connection_id if new_name != connection_id else None,
        )

    # Both predicted revisions below MUST agree byte-for-byte with the
    # revision the loader computes after the write lands -- a prepared
    # ``target_revision`` is later checked against the committed
    # ``root_revision`` (see ``_verify_committed_target_locked``), so any
    # drift between the two implementations fails every mutation.  They
    # therefore delegate to the loader's ``_compute_revision`` with the
    # pending bytes supplied as a content override rather than re-deriving
    # the hash here.

    def _revision_for_root_bytes(self, root_bytes: bytes) -> str:
        """Compute the source-tree revision with the root bytes substituted."""
        files = _resolve_config_files(self._root_path)
        if not files and not self._root_path.exists():
            files = [self._root_path]
        return _compute_revision(files, {self._root_path: root_bytes})

    def _revision_for_path_bytes(self, target: Path, target_bytes: bytes) -> str:
        """Compute a source-tree revision with one participating file replaced."""
        files = _resolve_config_files(self._root_path)
        target_resolved = target.resolve()
        if target_resolved not in {Path(path).resolve() for path in files}:
            files = [*files, target]
        return _compute_revision(files, {target: target_bytes})

    # -- lookups -----------------------------------------------------------

    def _find(self, config: LoadedSshConfiguration, connection_id: str) -> ConnectionRecord:
        for record in config.connections:
            if record.id == connection_id:
                return record
        raise _not_found_error()

    def _ensure_unique_managed_declaration(
        self, connection_id: str, *, allow_shared: bool
    ) -> None:
        """Reject structured edits without unique Host declaration ownership."""
        self._ensure_unique_managed_declarations(
            (connection_id,), allow_shared=allow_shared
        )

    def _ensure_unique_managed_declarations(
        self, connection_ids: Sequence[str], *, allow_shared: bool
    ) -> None:
        """Check declaration ownership for several aliases in one tree scan."""
        blocks, claimed = self._host_blocks_and_claims()
        for error in self._declaration_refusals(
            connection_ids, blocks, claimed, allow_shared=allow_shared
        ).values():
            raise error

    @staticmethod
    def _declaration_refusals(
        connection_ids: Iterable[str],
        blocks: Sequence[HostBlock],
        claimed: set[str],
        *,
        allow_shared: bool,
    ) -> Dict[str, CoreError]:
        """The aliases a structured edit must refuse, each with the reason."""
        wanted = set(connection_ids)
        occurrences: Dict[str, List[HostBlock]] = {alias: [] for alias in wanted}
        refused: Dict[str, CoreError] = {}
        for block in blocks:
            for alias in wanted.intersection(literal_host_tokens(block, claimed)):
                occurrences[alias].append(block)
        for alias, declared in occurrences.items():
            if len(declared) > 1:
                refused[alias] = CoreError(
                    ErrorCode.MUTATION_AMBIGUOUS,
                    "The connection is defined by multiple Host declarations",
                    details={"refusal": "multiple_declarations"},
                )
            elif declared and not allow_shared and len(declared[0].tokens) > 1:
                refused[alias] = CoreError(
                    ErrorCode.MUTATION_AMBIGUOUS,
                    "The connection shares a Host declaration with other aliases",
                    details={"refusal": "shared_declaration"},
                )
        return refused

    def structured_edit_refusals(
        self, connection_ids: Iterable[str]
    ) -> Dict[str, CoreError]:
        """The hosts an edit of their own block is refused for: declared
        more than once, or on a ``Host`` line with other names."""
        blocks, claimed = self._host_blocks_and_claims()
        return self._declaration_refusals(
            connection_ids, blocks, claimed, allow_shared=False
        )

    def _concrete_host_blocks_for_alias(self, alias: str) -> List[HostBlock]:
        """Find authored concrete declarations for *alias* in the Include graph."""
        blocks, claimed = self._host_blocks_and_claims()
        return [block for block in blocks if declares_host(block, alias, claimed)]

    def _host_blocks_and_claims(self) -> Tuple[List[HostBlock], set[str]]:
        """Every Host block across the Include graph, and the names they
        declare without a wildcard covering them (see
        :func:`claimed_hosts`): what a ``Host old *`` line leaves to others."""
        blocks: List[HostBlock] = []
        for cfg_file in _resolve_config_files(self._root_path):
            doc = SSHConfigDocument.parse_file(str(cfg_file))
            blocks.extend(node for node in doc.nodes if isinstance(node, HostBlock))
        return blocks, claimed_hosts(block.tokens for block in blocks)

    def _refuse_covered_elsewhere(self, names, target: Path) -> None:
        """Refuse to take *names* away (delete, rename) when a ``Host`` line
        in a file other than *target* names one of them beside a wildcard
        that covers it (``Host old *``). Only *target* is written, so the
        name would stay on that line, and the host would come back from it."""
        names = set(names)
        target = target.resolve()
        for cfg_file in _resolve_config_files(self._root_path):
            if cfg_file.resolve() == target:
                continue
            doc = SSHConfigDocument.parse_file(str(cfg_file))
            for node in doc.nodes:
                if not isinstance(node, HostBlock):
                    continue
                plain = declared_hosts(node.tokens)
                if any(
                    token in names and is_literal_host_token(token) and token not in plain
                    for token in node.tokens
                ):
                    raise CoreError(
                        ErrorCode.MUTATION_AMBIGUOUS,
                        "The connection is defined by multiple Host declarations",
                        details={"refusal": "multiple_declarations"},
                    )

    def _claimed_aliases(self) -> set[str]:
        return self._host_blocks_and_claims()[1]

    def _authored_concrete_host_blocks(self) -> List[HostBlock]:
        """Enumerate the Host lines that spell out a host, across the Include
        graph: a line of plain names, one that mixes them with patterns, or
        ``Host old *`` when no other line declares ``old``."""
        blocks, claimed = self._host_blocks_and_claims()
        return [block for block in blocks if literal_host_tokens(block, claimed)]

    def _authored_concrete_aliases(self) -> set[str]:
        """Return every alias the reachable config tree declares."""
        blocks, claimed = self._host_blocks_and_claims()
        return {
            alias
            for block in blocks
            for alias in literal_host_tokens(block, claimed)
        }

    def _ensure_authored_alias_available(self, alias: str) -> None:
        """Reject aliases colliding with any authored concrete declaration."""
        if alias in self._authored_concrete_aliases():
            raise _already_exists_error()

    def _ensure_split_destination_available(
        self, destination: str, removed_token: str
    ) -> None:
        """Reject a split destination owned after removing its source token."""
        aliases = self._authored_concrete_aliases()
        if destination == removed_token:
            aliases.discard(removed_token)
        if destination in aliases:
            raise _already_exists_error()

    # -- writes ------------------------------------------------------------

    def _append_new_block(
        self,
        path: str,
        data: Mapping[str, Any],
        *,
        expected_bytes: Optional[bytes] = None,
    ) -> None:
        """Append a new standalone Host block to *path* (create/duplicate)."""
        target = Path(path)
        if target.exists():
            doc = SSHConfigDocument.parse_file(str(target))
            block_lines = merged_block_lines(None, dict(data))
            doc.nodes.append(
                RawSpan(lines=doc.render_lines(["\n"] + block_lines))
            )
            _atomic_write_text(
                target, doc.text(), expected_bytes=expected_bytes
            )
        else:
            block_lines = merged_block_lines(None, dict(data))
            text = _SSH_CONFIG_HEADER + "".join(block_lines)
            _atomic_write_text(target, text)

    def _check_stale(self, connection_id: str, expected_generation: Optional[int]) -> None:
        if expected_generation is None:
            return
        current = self._generations.get(connection_id, 0)
        if expected_generation != current:
            raise _stale_error()

    # -- mutations ---------------------------------------------------------

    def create(self, data: Mapping[str, Any]) -> SshConfigMutationResult:
        config = self.load()
        payload = dict(data)
        payload.pop("uuid", None)
        nickname = str(payload.get("nickname") or "").strip()
        if not nickname:
            raise CoreError(
                ErrorCode.VALIDATION_ERROR,
                "A nickname is required",
            )
        _refuse_host_pattern(nickname)
        if any(record.id == nickname for record in config.connections):
            raise _already_exists_error()
        self._ensure_authored_alias_available(nickname)

        expected_revision = config.root_revision
        expected_bytes = (
            self._root_path.read_bytes() if self._root_path.exists() else None
        )
        if not self._revision_matches(expected_revision):
            raise _stale_error()
        self._append_new_block(
            str(self._root_path), payload, expected_bytes=expected_bytes
        )

        self._generations[nickname] = 1
        fresh = self._reload_after_write()
        return SshConfigMutationResult(config=fresh, connection_id=nickname, touched_path=str(self._root_path))

    def update(
        self,
        connection_id: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int],
    ) -> SshConfigMutationResult:
        config = self.load()
        record = self._find(config, connection_id)
        self._check_stale(connection_id, expected_generation)
        self._ensure_unique_managed_declaration(connection_id, allow_shared=False)

        payload = dict(data)
        payload.pop("uuid", None)
        payload.pop("source", None)
        payload.pop("source_config_path", None)
        payload["id"] = payload.get("nickname") or record.nickname
        payload["nickname"] = payload.get("nickname") or record.nickname
        _preserve_multivalue_on_update(record, payload)

        source = _source_of(record)
        if not source:
            raise _store_error("The connection has no recorded source file")
        target = Path(source)
        new_name = str(payload.get("nickname") or "").strip() or connection_id
        if new_name != connection_id:
            _refuse_host_pattern(new_name)
            self._ensure_authored_alias_available(new_name)
            self._refuse_covered_elsewhere((connection_id,), Path(source))

        expected_revision = config.root_revision
        expected_bytes = target.read_bytes()
        claimed = self._claimed_aliases()
        doc = SSHConfigDocument.parse_file(str(target))
        host_found = False
        new_nodes: List[Any] = []
        for node in doc.nodes:
            if (
                isinstance(node, HostBlock)
                and declares_host(node, connection_id, claimed)
            ):
                if not host_found:
                    new_nodes.append(
                        RawSpan(
                            lines=doc.render_lines(
                                merged_block_lines(node, payload)
                            )
                        )
                    )
                host_found = True
                continue
            new_nodes.append(node)
        if not host_found:
            raise CoreError(
                ErrorCode.MUTATION_AMBIGUOUS,
                "The connection declaration changed before it could be edited",
                details={"refusal": "declaration_changed"},
            )
        doc.nodes = (
            _drop_covered_mentions(doc, new_nodes, (connection_id,))
            if new_name != connection_id else new_nodes
        )

        if not self._revision_matches(expected_revision):
            raise _stale_error()
        _atomic_write_text(target, doc.text(), expected_bytes=expected_bytes)

        old_generation = self._generations.get(connection_id, 0)
        if new_name != connection_id:
            self._generations.pop(connection_id, None)
        self._generations[new_name] = old_generation + 1
        fresh = self._reload_after_write()
        return SshConfigMutationResult(config=fresh, connection_id=new_name, touched_path=source)

    def delete(self, connection_id: str) -> SshConfigMutationResult:
        config = self.load()
        record = self._find(config, connection_id)
        self._ensure_unique_managed_declaration(connection_id, allow_shared=True)
        source = _source_of(record)
        if not source:
            raise _store_error("The connection has no recorded source file")
        target = Path(source)
        self._refuse_covered_elsewhere((connection_id,), target)

        expected_revision = config.root_revision
        expected_bytes = target.read_bytes()
        claimed = self._claimed_aliases()
        doc = SSHConfigDocument.parse_file(str(target))
        modified = False
        new_nodes: List[Any] = []
        for node in doc.nodes:
            if (
                isinstance(node, HostBlock)
                and declares_host(node, connection_id, claimed)
            ):
                modified = True
                remaining = [t for t in node.tokens if t != connection_id]
                if _still_matches(remaining):
                    header = node.lines[0]
                    indent = header[: len(header) - len(header.lstrip())]
                    node.tokens = remaining
                    node.lines[0] = doc.render_lines(
                        [f"{indent}Host {_join_host_tokens(remaining)}\n"]
                    )[0]
                    new_nodes.append(node)
                # else: drop the whole block
                continue
            new_nodes.append(node)
        new_nodes = _without_orphaned_tails(doc.nodes, new_nodes)
        doc.nodes = _drop_covered_mentions(doc, new_nodes, (connection_id,))

        if not modified:
            raise _not_found_error()
        if not self._revision_matches(expected_revision):
            raise _stale_error()
        _atomic_write_text(target, doc.text(), expected_bytes=expected_bytes)

        self._generations.pop(connection_id, None)
        fresh = self._reload_after_write()
        return SshConfigMutationResult(config=fresh, connection_id=connection_id, touched_path=source)

    def duplicate(self, connection_id: str) -> SshConfigMutationResult:
        config = self.load()
        record = self._find(config, connection_id)
        source = _source_of(record)
        if not source:
            raise _store_error("The connection has no recorded source file")

        base = dict(copy.deepcopy(record.data or {}))
        for key in list(base.keys()):
            if key.startswith("__") or key in {"aliases", "password_changed"}:
                base.pop(key, None)
        base.pop("uuid", None)

        existing_ids = {
            rec.id for rec in config.connections
        } | self._authored_concrete_aliases()
        new_nickname = generate_duplicate_nickname(record.nickname, existing_ids)
        base["nickname"] = new_nickname
        if "hostname" not in base or not str(base.get("hostname") or "").strip():
            base["hostname"] = record.hostname or new_nickname

        expected_revision = config.root_revision
        expected_bytes = (
            Path(source).read_bytes() if Path(source).exists() else None
        )
        if not self._revision_matches(expected_revision):
            raise _stale_error()
        self._append_new_block(
            source, base, expected_bytes=expected_bytes
        )

        self._generations[new_nickname] = 1
        fresh = self._reload_after_write()
        return SshConfigMutationResult(config=fresh, connection_id=new_nickname, touched_path=source)

    def split(
        self,
        connection_id: str,
        original_host_token: str,
        data: Mapping[str, Any],
        *,
        expected_generation: Optional[int],
    ) -> SshConfigMutationResult:
        config = self.load()
        record = self._find(config, connection_id)
        self._check_stale(connection_id, expected_generation)
        self._ensure_unique_managed_declaration(
            original_host_token, allow_shared=True
        )
        source = _source_of(record)
        if not source:
            raise _store_error("The connection has no recorded source file")

        # ``source_config_path`` / ``source`` is compatibility input only: it
        # must match the daemon-recorded source when nonempty, and is never
        # used to select a different file.
        client_source = str(
            data.get("source") or data.get("source_config_path") or ""
        ).strip()
        if client_source and os.path.normpath(client_source) != os.path.normpath(source):
            raise _store_error("The requested source file does not match the recorded one")

        payload = dict(data)
        payload.pop("uuid", None)
        payload.pop("source", None)
        payload.pop("source_config_path", None)
        payload["nickname"] = str(payload.get("nickname") or "").strip()
        new_name = str(payload.get("nickname") or "").strip()
        if not original_host_token or not new_name:
            raise CoreError(
                ErrorCode.VALIDATION_ERROR,
                "A split host token and destination name are required",
            )
        _refuse_host_pattern(new_name)
        if new_name != connection_id and any(
            item.id == new_name for item in config.connections
        ):
            raise _already_exists_error()
        self._ensure_split_destination_available(new_name, original_host_token)
        if new_name != original_host_token:
            self._refuse_covered_elsewhere((original_host_token,), Path(source))

        target = Path(source)
        expected_revision = config.root_revision
        expected_bytes = target.read_bytes()

        claimed = self._claimed_aliases()
        doc = SSHConfigDocument.parse_file(str(target))
        matching_blocks = [
            node
            for node in doc.nodes
            if (
                isinstance(node, HostBlock)
                and declares_host(node, original_host_token, claimed)
            )
        ]
        if not matching_blocks:
            raise CoreError(
                ErrorCode.VALIDATION_ERROR,
                "The original host token was not found",
            )
        new_nodes: List[Any] = []
        for node in doc.nodes:
            if (
                isinstance(node, HostBlock)
                and declares_host(node, original_host_token, claimed)
            ):
                remaining = [t for t in node.tokens if t != original_host_token]
                if _still_matches(remaining):
                    header = node.lines[0]
                    indent = header[: len(header) - len(header.lstrip())]
                    node.tokens = remaining
                    node.lines[0] = doc.render_lines(
                        [f"{indent}Host {_join_host_tokens(remaining)}\n"]
                    )[0]
                    new_nodes.append(node)
                continue
            new_nodes.append(node)
        new_nodes = _without_orphaned_tails(doc.nodes, new_nodes)
        if new_name != original_host_token:
            new_nodes = _drop_covered_mentions(doc, new_nodes, (original_host_token,))
        block_lines = merged_block_lines(None, payload)
        new_nodes.append(RawSpan(lines=doc.render_lines(["\n"] + block_lines)))
        doc.nodes = new_nodes

        if not self._revision_matches(expected_revision):
            raise _stale_error()
        _atomic_write_text(target, doc.text(), expected_bytes=expected_bytes)

        old_generation = self._generations.get(connection_id, 0)
        self._generations.pop(connection_id, None)
        self._generations[new_name] = old_generation + 1
        fresh = self._reload_after_write()
        if connection_id != new_name and connection_id in {c.id for c in fresh.connections}:
            # The original connection survived the split (a different alias
            # was split out): keep its generation counter intact.
            self._generations[connection_id] = old_generation
        return SshConfigMutationResult(config=fresh, connection_id=new_name, touched_path=source)
