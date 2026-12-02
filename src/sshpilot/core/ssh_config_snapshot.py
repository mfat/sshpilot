"""One stable copy of everything OpenSSH reads for a configuration.

Whether a ``Match exec`` command may run is decided from the files'
text; OpenSSH then reads the files itself. Read twice, a file changed in
between (an included file, the system-wide one) would have OpenSSH run a
command nobody was asked about. So the files are read **once**, here:

* the draft (or, for the draft of an included file, the root, with the
  draft where that file stands),
* every file an ``Include`` reaches from it, and theirs,
* the system-wide file a launch reads after it, and its includes.

The commands are looked for in that text (:meth:`ConfigSnapshot.commands`),
and OpenSSH is given that text (:meth:`ConfigSnapshot.write`): private
copies whose every ``Include`` names the copies, in the order OpenSSH reads
them, so nothing outside the copy is read again. An ``Include`` that reads
no file becomes a comment, so a file created later is not read either.

Whatever cannot be copied faithfully (a file that cannot be read or is not
UTF-8 text, an ``Include`` that cannot be tokenized, a file OpenSSH would
refuse for its permissions) raises :class:`SnapshotError`: fail closed,
with the reason.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from ..platform.fs import makedirs_private
from ..platform.paths import openssh_user_dir
from ..ssh_config_document import include_patterns, split_config_lines

#: Files read at most; a configuration this large is refused, not cut short.
_MAX_FILES = 512


class SnapshotError(Exception):
    """The configuration could not be copied as OpenSSH would read it."""


def _include_line(line: str) -> Optional[List[str]]:
    """The patterns of an Include line, None for any other line."""
    try:
        return include_patterns(line)
    except ValueError:
        raise SnapshotError(
            f"this Include line cannot be read: {line.strip()}"
        ) from None


def _private_group(gid: int) -> bool:
    """Whether *gid* is the user's own group, shared with nobody: the one
    group-writable case Debian's OpenSSH accepts (``user-group-modes``)."""
    try:
        import grp
        import pwd

        me = pwd.getpwuid(os.getuid())
        group = grp.getgrgid(gid)
    except (ImportError, KeyError, OSError):
        return False
    return gid == me.pw_gid and all(member == me.pw_name for member in group.gr_mem)


def _check_permissions(path: str, stat_result: os.stat_result) -> None:
    """Refuse what OpenSSH refuses for an included file: one another user
    owns, or one others may write (readconf.c, ``SSHCONF_CHECKPERM``). The
    copy is the user's own and private, so it would pass.

    A file only the user's private group may write is accepted, as Debian
    and Ubuntu accept it; upstream OpenSSH refuses it, so elsewhere the
    copy is read where ssh would complain. That costs fidelity, not
    safety: whatever runs is in the text the commands were looked for in.
    """
    if os.name == "nt":
        return                  # Win32-OpenSSH checks ACLs, not modes
    owner_ok = stat_result.st_uid in (0, os.getuid())
    mode = stat_result.st_mode
    writable_by_others = bool(mode & 0o002) or (
        bool(mode & 0o020) and not _private_group(stat_result.st_gid)
    )
    if not owner_ok or writable_by_others:
        raise SnapshotError(f"Bad owner or permissions on {path}")


def _read(path: str, *, check: bool = True) -> Optional[str]:
    """A file's text, read once; None when it is gone (OpenSSH skips a
    file that no longer exists). *check*: refuse it as OpenSSH refuses an
    included file with unsafe permissions."""
    try:
        with open(path, "rb") as handle:
            if check:
                _check_permissions(path, os.fstat(handle.fileno()))
            data = handle.read()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise SnapshotError(f"{path} cannot be read: {error.strerror or error}") from None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise SnapshotError(f"{path} is not UTF-8 text") from None


@dataclass
class ConfigSnapshot:
    """The configuration's files as read once (see the module)."""

    #: The text the launch's ``-F`` file holds: the draft, or the root's.
    root_text: str
    #: The draft's file when it is an included one, and its text.
    target_path: Optional[str] = None
    target_text: str = ""
    #: Every included file read, by absolute path, in the order first met.
    files: Dict[str, str] = field(default_factory=dict)
    #: ``(base folder, Include line) -> the files it reads``, resolved once.
    includes: Dict[Tuple[str, str], Tuple[str, ...]] = field(default_factory=dict)
    #: The system-wide file a launch reads after the root, and its text.
    system_path: Optional[str] = None
    system_text: str = ""
    #: Whether the root reaches the target file (always, without one).
    reaches_target: bool = True
    #: The root's file when the draft is the root: an ``Include`` that
    #: reaches it reads the draft, as it will once the draft is saved.
    root_path: Optional[str] = None

    def is_of(self, text: str, target_path: Optional[str]) -> bool:
        """Whether this is the snapshot of the draft *text* of *target_path*
        (None: the root)."""
        if target_path is None:
            return self.target_path is None and self.root_text == text
        return self._is_target(target_path) and self.target_text == text

    def _is_target(self, path: str) -> bool:
        return self.target_path is not None and _same(path, self.target_path)

    def _is_root(self, path: str) -> bool:
        return self.root_path is not None and _same(path, self.root_path)

    def commands(self) -> Tuple[str, ...]:
        """Every ``Match exec`` command in the files OpenSSH would read,
        in the order it reads them, wherever it stands: whether its block
        applies is not decided here. It errs on the side of asking."""
        from .ssh_config_draft import exec_commands

        found: List[str] = []
        seen: Set[Tuple[str, str]] = set()

        def scan(text: str, base: str) -> None:
            for raw in split_config_lines(text, keepends=True):
                for command in exec_commands(raw):
                    if command not in found:
                        found.append(command)
                if not _include_line(raw):
                    continue
                for child in self.includes.get((base, raw.strip()), ()):
                    if (child, base) in seen:
                        continue
                    seen.add((child, base))
                    scan(self.target_text if self._is_target(child)
                         else self.root_text if self._is_root(child)
                         else self.files.get(child, ""), base)

        scan(self.root_text, str(openssh_user_dir()))
        if self.system_path:
            scan(self.system_text, os.path.dirname(os.path.abspath(self.system_path)))
        return tuple(found)

    def draft_commands(self) -> Tuple[str, ...]:
        """The ``Match exec`` commands of the draft and the files it
        includes (not the root's around it, nor the system-wide file's),
        as read in this snapshot."""
        from .ssh_config_draft import exec_commands

        found: List[str] = []
        seen: Set[str] = set()
        base = str(openssh_user_dir())

        def scan(text: str) -> None:
            for raw in split_config_lines(text, keepends=True):
                for command in exec_commands(raw):
                    if command not in found:
                        found.append(command)
                if not _include_line(raw):
                    continue
                for child in self.includes.get((base, raw.strip()), ()):
                    if child not in seen:
                        seen.add(child)
                        scan(self.target_text if self._is_target(child)
                             else self.root_text if self._is_root(child)
                             else self.files.get(child, ""))

        scan(self.target_text if self.target_path is not None else self.root_text)
        return tuple(found)

    def write(
        self, directory: str, root_text: Optional[str] = None,
        target_text: Optional[str] = None, probe_token: Optional[str] = None,
        root_path: Optional[str] = None,
    ) -> "WrittenSnapshot":
        """Write the copies into *directory* (created private) and return
        where the ``-F`` file is. *root_text*/*target_text* replace the
        draft's text by another spelling of it with the same Include lines
        (the evaluation's probed copy). Nothing is read from disk here.

        *probe_token*: also mark every block of every other file read (the
        included ones, the system-wide one, and the root, *root_path*, when
        the draft is an included file) with a ``SendEnv`` marker, as the
        evaluation marks the draft's: ``probes`` maps each marker to the
        real file and header line, so OpenSSH's answer says which of their
        blocks apply too."""
        makedirs_private(directory)
        root_given = root_text is not None
        root_text = self.root_text if root_text is None else root_text
        target_text = self.target_text if target_text is None else target_text
        copies: Dict[Tuple[str, str], str] = {}
        real_of: Dict[str, str] = {}
        probes: Dict[str, Tuple[str, int]] = {}

        def probed(text: str, real: Optional[str]) -> str:
            if probe_token is None or real is None:
                return text
            from .ssh_config_draft import _with_probes

            marked, markers = _with_probes(text, f"{probe_token}F{len(probes)}X")
            for marker, line in markers.items():
                probes[marker] = (real, line)
            return marked

        def copy_of(path: str, base: str) -> str:
            # One copy per file and folder its relative Includes resolve
            # in; named before it is written, so a file including itself
            # names its own copy (and OpenSSH stops it as it would).
            key = (path, base)
            if key not in copies:
                copy = copies[key] = os.path.join(directory, f"file{len(copies)}")
                real_of[os.path.abspath(copy)] = path
                if self._is_target(path):
                    text = target_text
                elif self._is_root(path):
                    text = root_text
                else:
                    text = probed(self.files[path], path)
                _write_private(copy, rewritten(text, base))
            return copies[key]

        def rewritten(text: str, base: str) -> str:
            lines: List[str] = []
            for raw in split_config_lines(text, keepends=True):
                body = raw.rstrip("\r\n")
                if not _include_line(body):
                    lines.append(raw)
                    continue
                key = (base, body.strip())
                if key not in self.includes:
                    raise SnapshotError(f"this Include line was not read: {body.strip()}")
                end = raw[len(body):]
                indent = body[: len(body) - len(body.lstrip())]
                children = self.includes[key]
                if children:
                    quoted = " ".join(
                        '"' + copy_of(child, base).replace('"', '\\"') + '"'
                        for child in children
                    )
                    lines.append(f"{indent}Include {quoted}{end}")
                else:
                    lines.append(f"{indent}# sshpilot: reads no file: {body.strip()}{end}")
            return "".join(lines)

        if self.target_path is not None and not root_given:
            root_text = probed(root_text, root_path)
        config_text = rewritten(root_text, str(openssh_user_dir()))
        system_copy = None
        if self.system_path:
            system_copy = os.path.join(directory, "system_ssh_config")
            _write_private(system_copy, rewritten(
                probed(self.system_text, self.system_path),
                os.path.dirname(os.path.abspath(self.system_path)),
            ))
            real_of[os.path.abspath(system_copy)] = self.system_path
        config = os.path.join(directory, "config")
        _write_private(config, launch_text(config_text, system_copy))
        target_copy = next(
            (copy for (path, _base), copy in copies.items() if self._is_target(path)), None
        )
        return WrittenSnapshot(config, real_of, target_copy, probes)


@dataclass(frozen=True)
class WrittenSnapshot:
    """A snapshot on disk: the ``-F`` file, ``copy -> real file`` for every
    copy, the copy of the draft's file when it is an included one, and the
    markers of the other files' blocks (see :meth:`ConfigSnapshot.write`)."""

    config: str
    real_of: Dict[str, str]
    target_copy: Optional[str]
    probes: Dict[str, Tuple[str, int]] = field(default_factory=dict)


def _same(first: str, second: str) -> bool:
    return os.path.abspath(first) == os.path.abspath(second)


def _write_private(path: str, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
        stream.write(text)


def launch_text(draft_text: str, system_copy: Optional[str]) -> str:
    """The ``-F`` file's text: the root, then the system-wide file, which
    ``-F`` would skip (read last and unconditionally)."""
    if not system_copy:
        return draft_text
    text = draft_text
    if text and not text.endswith(("\n", "\r")):
        text += "\n"
    quoted = system_copy.replace('"', '\\"')
    return (
        text
        + "\n# sshpilot: the system-wide file, which -F would skip\n"
        + f'Match all\nInclude "{quoted}"\n'
    )


def take_snapshot(
    text: str,
    root_path: str,
    target_path: Optional[str] = None,
    system_path: Optional[str] = None,
) -> ConfigSnapshot:
    """Read, once, every file OpenSSH would read for the draft *text*: of
    the root at *root_path*, or of the included file *target_path*; then
    the system-wide file at *system_path*, if a launch reads one. Raises
    :class:`SnapshotError` for what cannot be copied faithfully."""
    from .ssh_config_effective import _include_children

    if target_path is None:
        snapshot = ConfigSnapshot(root_text=text, root_path=os.path.abspath(root_path))
    else:
        try:
            root = _read(root_path, check=False)
        except SnapshotError:
            root = None
        snapshot = ConfigSnapshot(
            root_text=root or "", target_path=os.path.abspath(target_path),
            target_text=text, reaches_target=False,
        )
    visited: Set[Tuple[str, str]] = set()

    def read_tree(body: str, base: str) -> None:
        queue: List[Tuple[str, str]] = [("", body)]
        while queue:
            path, here_text = queue.pop(0)
            for raw in split_config_lines(here_text or ""):
                if not _include_line(raw):
                    continue
                key = (base, raw.strip())
                if key not in snapshot.includes:
                    children = []
                    for child in _include_children(base, raw):
                        child = os.path.abspath(child)
                        if (child, base) in visited:
                            children.append(child)
                            continue
                        if snapshot._is_target(child):
                            snapshot.reaches_target = True
                            child_text: Optional[str] = snapshot.target_text
                        elif snapshot._is_root(child):
                            child_text = snapshot.root_text
                        elif child in snapshot.files:
                            child_text = snapshot.files[child]
                        else:
                            if len(snapshot.files) >= _MAX_FILES:
                                raise SnapshotError("the configuration includes too many files")
                            child_text = _read(child)
                            if child_text is None:
                                continue        # gone since it was listed: no file
                            snapshot.files[child] = child_text
                        visited.add((child, base))
                        children.append(child)
                        queue.append((child, child_text))
                    snapshot.includes[key] = tuple(children)

    read_tree(snapshot.root_text, str(openssh_user_dir()))
    if system_path:
        try:
            system_text = _read(system_path, check=False)
        except SnapshotError:
            if os.access(system_path, os.R_OK):
                raise                   # readable, but not as text
            system_text = None          # OpenSSH skips one it cannot open
        if system_text is not None:
            snapshot.system_path = system_path
            snapshot.system_text = system_text
            read_tree(system_text, os.path.dirname(os.path.abspath(system_path)))
    return snapshot
