"""Canonical GTK-free OpenSSH configuration resolution for the daemon core.

This module owns Include discovery, ``ssh -G`` execution, repeated-option
parsing, and authored/effective comparison.  The legacy top-level
``ssh_config_utils`` module is only a compatibility facade for these read
helpers plus its unrelated atomic editor/validation helpers.
"""

from __future__ import annotations

import atexit
import contextlib
import functools
import glob
import getpass
import hashlib
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union

from sshpilot.platform.process import hidden_console_kwargs

from ..platform.paths import (
    direct_f_workaround_for_unmapped_user_ssh_config,
    include_base_dir,
    is_openssh_user_config,
    openssh_user_dir,
)
from ..ssh_config_document import (
    SSHConfigDocument,
    _split_keyword,
    include_patterns,
    split_config_lines,
    split_host_tokens,
)

logger = logging.getLogger(__name__)

_PATH_DIRECTIVES = frozenset(
    {
        "identityfile",
        "certificatefile",
        "identityagent",
        "pkcs11provider",
        "securitykeyprovider",
        "controlpath",
        "userknownhostsfile",
        "globalknownhostsfile",
        "xauthlocation",
        "revokedhostkeys",
        "include",
    }
)
_TOKEN_RE = re.compile(r"%(.)")


def expand_ssh_tokens(value: str) -> str:
    """Expand host-independent OpenSSH tokens used by Include paths."""
    if not value or "%" not in value:
        return value
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = ""
    mapping = {
        "%": "%",
        "d": os.path.expanduser("~"),
        "u": user,
        "i": str(os.getuid()) if hasattr(os, "getuid") else "",
        "l": hostname,
        "L": hostname.split(".", 1)[0],
    }
    return _TOKEN_RE.sub(lambda match: mapping.get(match.group(1), match.group(0)), value)


@dataclass(frozen=True)
class SSHConfigPathDiscovery:
    """Resolved SSH inputs and filesystem paths needed to rediscover them."""

    files: tuple[str, ...]
    watch_paths: FrozenSet[str]
    unreadable_paths: FrozenSet[str]


def _watch_parent_for_pattern(pattern: str) -> str:
    candidate = pattern
    while glob.has_magic(candidate):
        parent = os.path.dirname(candidate)
        if parent == candidate:
            break
        candidate = parent
    if not candidate or glob.has_magic(candidate):
        candidate = os.path.dirname(pattern) or "."
    return os.path.abspath(candidate)


def discover_ssh_config_paths(
    main_path: str, *, max_depth: int = 32, as_openssh: bool = False
) -> SSHConfigPathDiscovery:
    """Resolve the Include graph and retain parents for future glob matches.

    A relative ``Include`` is resolved where the app looks for it (see
    :func:`sshpilot.platform.paths.include_base_dir`). With *as_openssh* it is
    resolved where OpenSSH looks, ``~/.ssh``, wherever the root file lives.
    """
    resolved: List[str] = []
    visited: Set[str] = set()
    watch_paths: Set[str] = set()
    unreadable_paths: Set[str] = set()
    root_absolute = os.path.abspath(os.path.expanduser(os.path.expandvars(main_path)))

    def resolve(path: str, depth: int, stack: List[str]) -> None:
        absolute = os.path.abspath(os.path.expanduser(os.path.expandvars(path)))
        watch_paths.add(absolute)
        if absolute in stack:
            logger.warning("Include cycle detected: %s -> %s", " -> ".join(stack), absolute)
            return
        if depth > max_depth:
            logger.warning("Maximum include depth (%d) exceeded at %s", max_depth, absolute)
            return
        if absolute in visited:
            return
        try:
            with open(absolute, encoding="utf-8", newline="") as handle:
                lines = split_config_lines(handle.read())
        except (OSError, UnicodeError) as exc:
            logger.warning("Cannot read SSH config include %s: %s", absolute, exc)
            if os.path.exists(absolute):
                unreadable_paths.add(absolute)
            return
        visited.add(absolute)
        resolved.append(absolute)
        if as_openssh:
            base_dir = str(openssh_user_dir())
        else:
            base_dir = include_base_dir(root_absolute, absolute)
        stack.append(absolute)
        for raw_line in lines:
            try:
                patterns = include_patterns(raw_line)
            except ValueError:
                continue
            if patterns is None:
                continue
            for pattern in patterns:
                expanded = os.path.expanduser(
                    os.path.expandvars(expand_ssh_tokens(pattern))
                )
                if not os.path.isabs(expanded):
                    expanded = os.path.abspath(os.path.join(base_dir, expanded))
                else:
                    expanded = os.path.abspath(expanded)
                if glob.has_magic(expanded):
                    watch_paths.add(_watch_parent_for_pattern(expanded))
                else:
                    watch_paths.add(expanded)
                    watch_paths.add(os.path.dirname(expanded) or ".")
                for matched in sorted(glob.glob(expanded)):
                    if os.path.isdir(matched):
                        watch_paths.add(os.path.abspath(matched))
                        for child in sorted(glob.glob(os.path.join(matched, "*"))):
                            resolve(child, depth + 1, stack)
                    else:
                        resolve(matched, depth + 1, stack)
        stack.pop()

    resolve(main_path, 1, [])
    return SSHConfigPathDiscovery(
        files=tuple(resolved),
        watch_paths=frozenset(watch_paths),
        unreadable_paths=frozenset(unreadable_paths),
    )


def openssh_reachable_files(root_path: str) -> FrozenSet[str]:
    """The files ``ssh -F <root_path>`` reads: the root and what it includes.

    Differs from what the app loads only for a root outside ``~/.ssh`` that
    uses a relative ``Include``: the app finds the file next to the root,
    OpenSSH looks in ``~/.ssh`` and does not. A host declared in such a file
    cannot be resolved through the root.
    """
    try:
        return frozenset(
            discover_ssh_config_paths(str(root_path), as_openssh=True).files
        )
    except Exception:
        logger.debug("Could not resolve what OpenSSH reads", exc_info=True)
        return frozenset()


def trusted_default_user_ssh_config_owner(config_path: str) -> bool:
    """Whether ``stat()`` shows a user or root owner for *config_path*.

    This checks **only** the owning user id (``st_uid``), not permission bits.
    OpenSSH also rejects group/world-writable configs; that policy is left to
    OpenSSH itself.  Flatpak and similar sandboxes can report root-owned host
    files as UID 65534 (``nfsnobody``), which makes plain ``ssh host`` reject
    the default ``~/.ssh/config`` path even though the file is readable.

    On Windows there is no POSIX UID model and ``os.geteuid`` is unavailable,
    so the default user config is always treated as trusted for launch-file
    selection (plain ``ssh host`` without ``-F``).
    """
    if not hasattr(os, "geteuid"):
        return True
    try:
        owner = os.stat(config_path).st_uid
    except OSError:
        return True
    return owner in (0, os.geteuid())


@contextlib.contextmanager
def _check_folder() -> Iterator[str]:
    """A private folder for configurations OpenSSH is only asked about."""
    with tempfile.TemporaryDirectory(
        prefix="sshpilot-check-", ignore_cleanup_errors=True
    ) as folder:
        if sys.platform == "win32":
            # Python 3.13+ gives the folder an OWNER RIGHTS entry its files
            # inherit. OpenSSH for Windows refuses to read such a file, and
            # every configuration would look free of errors.
            from ..platform.windows.acl import drop_owner_rights

            drop_owner_rights(folder)
        yield folder


def rejected_host_option(entry: str, root_config: Optional[str] = None) -> str:
    """The keyword of the first line of *entry* OpenSSH refuses, or ``""``.

    *entry* is the text of one ``Host`` block that is not in any file yet.
    An option only newer or patched versions of OpenSSH know is accepted when
    *root_config* says so (``IgnoreUnknown``), so a refusal is confirmed with
    that file read first. Empty also when OpenSSH could not be asked.
    """
    with _check_folder() as folder:
        path = os.path.join(folder, "config")

        def refusals(text: str) -> List[Dict[str, object]]:
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            return openssh_config_errors(path)

        lines = entry.split("\n")
        for error in refusals(entry + "\n"):
            index = int(str(error["line"])) - 1
            if not 0 <= index < len(lines):
                continue
            root = os.path.abspath(os.path.expanduser(str(root_config or "")))
            if root_config and os.path.isfile(root):
                include = root.replace("\\", "/")
                if not refusals(f'Include "{include}"\n{entry}\n'):
                    return ""
            words = re.split(r"[\s=]", lines[index].strip(), maxsplit=1)
            return words[0].strip('"')
    return ""


def newly_rejected_lines(root_config: str, target: str, text: str) -> Dict[int, str]:
    """The lines OpenSSH would refuse once *target* held *text*.

    ``{line number in text: keyword}`` (negative numbers for lines of other
    files), empty when OpenSSH accepts the result
    or could not be asked. What is accepted depends on what comes before a
    line (``IgnoreUnknown``), so the whole configuration is read as it would
    be, from *root_config* down, with copies standing in for *target* and for
    the files that include it. Nothing in place is touched.

    A configuration OpenSSH already refuses must stay editable, or a bad
    line could not be corrected: then only lines *text* adds count.
    """
    target = os.path.abspath(os.path.expanduser(str(target)))
    root = launch_config_file(root_config, target) or os.path.abspath(
        os.path.expanduser(str(root_config))
    )
    wanted = os.path.realpath(target)
    base_dir = openssh_user_dir()
    lines = split_config_lines(text)

    with _check_folder() as folder:
        copies: Dict[str, str] = {}      # real path -> its copy
        unchanged: Set[str] = set()      # files that do not lead to target

        def write(content: str) -> str:
            path = os.path.join(folder, f"config{len(copies)}")
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
            return path

        def stand_in(path: str, parents: Tuple[str, ...]) -> str:
            """The file to read for *path*: a copy if it leads to target."""
            real = os.path.realpath(path)
            if real in copies:
                return copies[real]
            if real in unchanged or real in parents or len(parents) > 32:
                return path
            if real == wanted:
                content = text
            else:
                try:
                    with open(path, encoding="utf-8", newline="") as handle:
                        content = handle.read()
                except (OSError, UnicodeError):
                    return path
            changed = real == wanted
            out = []
            for raw in split_config_lines(content):
                line = raw.strip()
                if line and _split_keyword(line)[0] == "include":
                    children = _include_children(base_dir, line)
                    read = [stand_in(child, (*parents, real)) for child in children]
                    if read != children:
                        changed = True
                        names = " ".join(
                            '"' + glob.escape(name).replace("\\", "/") + '"'
                            for name in read
                        )
                        raw = f"Include {names}"
                out.append(raw.rstrip("\r\n"))
            if not changed:
                unchanged.add(real)
                return path
            copies[real] = write("\n".join(out) + "\n")
            return copies[real]

        root_copy = stand_in(root, ())
        if wanted not in copies:
            root_copy = copies[wanted] = write(text)
        copy = os.path.realpath(copies[wanted])
        errors = openssh_config_errors(root_copy)
        if not errors:
            return {}
        found: Dict[int, str] = {}
        elsewhere: Dict[int, str] = {}
        for error in errors:
            path, number = str(error["file"]), int(str(error["line"]))
            if os.path.realpath(path) == copy and number <= len(lines):
                found[number] = lines[number - 1].strip()
                continue
            try:
                with open(path, encoding="utf-8", newline="") as handle:
                    line = split_config_lines(handle.read())[number - 1].strip()
            except (OSError, UnicodeError, IndexError):
                line = ""
            elsewhere[-len(elsewhere) - 1] = line
    if openssh_config_errors(root):
        try:
            with open(target, encoding="utf-8", newline="") as handle:
                present = [line.strip() for line in split_config_lines(handle.read())]
        except (OSError, UnicodeError):
            present = []
        added = {}
        for number, line in found.items():
            if line in present:
                present.remove(line)
            else:
                added[number] = line
        found = added
    elif not found:
        # *text* takes away what made a line of another file acceptable.
        found = elsewhere
    return {
        number: re.split(r"[\s=]", line, maxsplit=1)[0].strip('"')
        for number, line in found.items()
    }


def launch_config_file(
    root_path, source_path=None, *, cache: Optional["ConfigScanCache"] = None
) -> Optional[str]:
    """The ``-F`` argument for resolving a saved host, or ``None`` for no ``-F``.

    ``None`` when the root is the user's own ``~/.ssh/config`` and ``stat()``
    shows a trusted owner (the user or root): plain ``ssh host`` reads that
    file and then ``/etc/ssh/ssh_config``.  When
    :func:`direct_f_workaround_for_unmapped_user_ssh_config` applies (overflow
    UID on a ``/nix/store/`` configuration inside Flatpak), the resolved path is
    returned
    for ``-F`` instead.  OpenSSH does
    not apply the default ``~/.ssh/config`` ownership check to the ``-F`` file
    itself, but it **does** check every file reached through ``Include`` — so
    the launch must pass the store-backed file directly, never wrap it in
    another config that ``Include``s it.  That workaround skips the
    system-wide ``/etc/ssh/ssh_config`` file (same tradeoff as ``ssh -F`` in a
    terminal).  Any other root is passed whole, so its
    ``Host *`` and ``Match`` blocks apply to hosts declared in included
    files too.

    *source_path* is the file that declared the host. It is passed instead
    of the root only when OpenSSH cannot reach it from the root (see
    :func:`openssh_reachable_files`); the root's own blocks then do not
    apply to that host, which is logged.
    """
    root = os.path.abspath(os.path.expanduser(str(root_path))) if root_path else ""
    source = os.path.abspath(os.path.expanduser(str(source_path))) if source_path else ""
    if root and is_openssh_user_config(root):
        if trusted_default_user_ssh_config_owner(root):
            return None
        if direct_f_workaround_for_unmapped_user_ssh_config(root):
            forced = os.path.realpath(root)
            logger.info(
                "Default ~/.ssh/config shows sandbox overflow ownership on %s; "
                "launching with -F %s (no system ssh_config)",
                root,
                forced,
            )
            return forced
        return None
    if root and os.path.isfile(root):
        reachable = (
            cache.reachable_files(root) if cache is not None
            else openssh_reachable_files(root)
        ) if source and source != root else frozenset()
        if not source or source == root or source in reachable:
            return root
        logger.warning(
            "SSH config %s is not reachable by OpenSSH from %s (a relative "
            "Include is resolved in ~/.ssh); resolving its hosts from that "
            "file alone",
            source,
            root,
        )
    if source and os.path.isfile(source):
        return source
    return None


def resolve_ssh_config_files(main_path: str, *, max_depth: int = 32) -> List[str]:
    return list(discover_ssh_config_paths(main_path, max_depth=max_depth).files)


def _resolve_ssh_config_files(main_path: str, *, max_depth: int = 32) -> List[str]:
    """Private compatibility name used by older core tests."""
    return resolve_ssh_config_files(main_path, max_depth=max_depth)


def _safe_host_identifier(host: str) -> str:
    value = (host or "").strip()
    if not value or "\x00" in value or value.startswith("-"):
        return ""
    return value


class ConfigScanCache:
    """Each file of one configuration, read and parsed once.

    A scan over every saved host (``list_config_conflicts``) asks the same
    questions of the same files once per host; without this it re-reads and
    re-parses the whole include tree each time, which grows with the square
    of the number of hosts. Valid for one scan only: it never notices a file
    changing.
    """

    def __init__(self) -> None:
        self._files: Dict[str, List[str]] = {}
        self._documents: Dict[str, Optional[SSHConfigDocument]] = {}
        self._lines: Dict[str, Optional[list]] = {}
        self._includes: Dict[tuple, List[str]] = {}
        self._blocks: Dict[str, Dict[str, list]] = {}
        self._base_dirs: Dict[tuple, str] = {}
        self._reachable: Dict[str, FrozenSet[str]] = {}

    def reachable_files(self, root: str) -> FrozenSet[str]:
        """:func:`openssh_reachable_files`, walked once per scan."""
        if root not in self._reachable:
            self._reachable[root] = openssh_reachable_files(root)
        return self._reachable[root]

    def include_base(self, root: str, path: str) -> str:
        key = (root, path)
        if key not in self._base_dirs:
            self._base_dirs[key] = include_base_dir(root, path)
        return self._base_dirs[key]

    def config_files(self, root: str) -> List[str]:
        if root not in self._files:
            try:
                self._files[root] = resolve_ssh_config_files(root)
            except Exception:
                self._files[root] = [root]
        return self._files[root]

    def document(self, path: str) -> Optional[SSHConfigDocument]:
        if path not in self._documents:
            try:
                self._documents[path] = (
                    SSHConfigDocument.parse_file(path) if os.path.exists(path) else None
                )
            except (OSError, UnicodeDecodeError):
                self._documents[path] = None
        return self._documents[path]

    def host_blocks(self, path: str, token: str) -> list:
        """``document(path).host_blocks(token)``, from an index built once."""
        if path not in self._blocks:
            index: Dict[str, list] = {}
            document = self.document(path)
            for block in (document.host_blocks() if document is not None else ()):
                for name in dict.fromkeys(block.tokens):
                    index.setdefault(name, []).append(block)
            self._blocks[path] = index
        return self._blocks[path].get(token, [])

    def parsed_lines(self, path: str) -> Optional[list]:
        if path not in self._lines:
            self._lines[path] = _parse_walk_lines(path)
        return self._lines[path]

    def include_children(self, base_dir: str, line: str) -> List[str]:
        key = (base_dir, line)
        if key not in self._includes:
            self._includes[key] = _include_children(base_dir, line)
        return self._includes[key]


def collect_host_block_lines(
    host_identifier: str,
    ssh_config_path: Optional[str] = None,
    *,
    cache: Optional["ConfigScanCache"] = None,
) -> List[str]:
    host_identifier = _safe_host_identifier(host_identifier)
    if not host_identifier:
        return []
    config_path = ssh_config_path or os.path.expanduser("~/.ssh/config")
    if cache is not None:
        files = cache.config_files(config_path)
    else:
        try:
            files = resolve_ssh_config_files(config_path)
        except Exception:
            files = [config_path]
    combined: List[str] = []
    for path in files:
        if cache is not None:
            if not path:
                continue
            for block in cache.host_blocks(path, host_identifier):
                combined.extend(line.rstrip("\r\n") for line in block.lines)
            continue
        else:
            try:
                if not path or not os.path.exists(path):
                    continue
                document = SSHConfigDocument.parse_file(path)
            except (OSError, UnicodeDecodeError):
                continue
        for block in document.host_blocks(host_identifier):
            combined.extend(line.rstrip("\r\n") for line in block.lines)
    return combined


def user_config_lines(host: str, user: str) -> Optional[str]:
    """Lines that, put before a configuration, log in to *host* as *user*.

    ``None`` when the name or the host cannot be written literally there.
    """
    from ..ssh_config_formatter import ssh_config_token

    if (
        # OpenSSH expands these in a User line, and then refuses the result.
        "%" in user or "${" in user
        or any(ord(char) < 0x20 for char in user + host)
        or any(char in "*?!,\"'\\#" or char.isspace() for char in host)
    ):
        return None
    return f"Host {host}\n    User {ssh_config_token(user)}\nHost *\n"


def user_config_text(
    host: str, user: str, config_file: Optional[str] = None, *, include: bool = False
) -> Optional[str]:
    """A configuration that logs in to *host* as *user*, then reads *config_file*.

    OpenSSH 10.6 refuses a username with a backslash or a dollar sign
    (``DOMAIN\\user``, ``svc$``) from ``-l`` or ``-o User=``, but takes the same
    name from a configuration file. ``None`` when the command line will do, or
    when the name, host or file cannot be written literally there.

    *config_file* (an ``-F`` argument) is copied, not included: OpenSSH checks
    the owner and mode of an included file but not of the ``-F`` one (see
    :func:`launch_config_file`), and reads an Include path as a pattern.
    *include* asks for the Include anyway, for a private copy whose line
    numbers matter. Without *config_file* the files a plain ``ssh`` reads
    follow; those it checks itself, so they are included.

    The name stands under the host's own ``Host`` line, so a ProxyJump hop,
    which reads the same file, does not log in with it.
    """
    if not any(char in user for char in "\\$"):
        return None
    head = user_config_lines(host, user)
    if head is None:
        return None
    if config_file and config_file.lower() == "none":      # ssh -F none
        return head
    if config_file and not include:
        try:
            with open(
                config_file, encoding="utf-8", errors="surrogateescape", newline=""
            ) as handle:
                return head + handle.read()
        except OSError:
            return None
    files = [config_file] if config_file else [
        str(openssh_user_dir() / "config"), openssh_system_config(),
    ]
    for path in files:
        if not path:
            continue
        path = os.path.abspath(path)
        if any(char in path for char in '"\n%') or "${" in path:
            return None
        if os.name != "nt":
            path = re.sub(r"([*?\[\]\\])", r"\\\1", path)
        head += f'    Include "{path}"\n'
    return head


#: ``ssh`` options that take a value, in the same argument or the next one.
_SSH_VALUE_OPTIONS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")


def take_config_option(args: Sequence[str]) -> Tuple[List[str], Optional[str]]:
    """*args* without any ``-F``, and the file ``ssh`` would use: the last one."""
    kept: List[str] = []
    config: Optional[str] = None
    items = iter(args)
    for arg in items:
        if arg == "--":
            kept += [arg, *items]
            break
        position = next(
            (i for i, char in enumerate(arg) if i and char in _SSH_VALUE_OPTIONS), None
        ) if arg.startswith("-") else None
        if position is None:
            kept.append(arg)
            continue
        attached = arg[position + 1:]
        value = None if attached else next(items, None)
        if arg[position] != "F" or not (attached or value):
            kept.append(arg)
            if value is not None:
                kept.append(value)
            continue
        config = attached or value
        if position > 1:
            kept.append(arg[:position])       # -CF file: keep the -C
    return kept, config


@contextlib.contextmanager
def temporary_config(text: str) -> Iterator[str]:
    """*text* in a private file ``ssh -F`` accepts, for one question."""
    with tempfile.TemporaryDirectory(
        prefix="sshpilot-user-", ignore_cleanup_errors=True
    ) as folder:
        if sys.platform == "win32":
            # OpenSSH for Windows refuses configs under mkdtemp's ACL.
            from ..platform.windows.acl import drop_owner_rights

            drop_owner_rights(folder)
        path = os.path.join(folder, "config")
        with open(
            path, "w", encoding="utf-8", errors="surrogateescape", newline=""
        ) as handle:
            handle.write(text)
        yield path


#: The process's folder of configurations written by :func:`user_config_file`.
_user_config_dir = ""


def user_config_file(host: str, user: str, config_file: Optional[str] = None) -> str:
    """:func:`user_config_text` in a file that stays until the process ends.

    For a program that starts ``ssh`` later (mosh). The name comes from the
    content, so connecting again does not add another file.
    """
    from .connections.transient import _private_directory

    global _user_config_dir
    text = user_config_text(host, user, config_file)
    if text is None:
        raise ValueError("this username cannot be written in an ssh configuration")
    if not _user_config_dir or not _private_directory(Path(_user_config_dir)):
        _user_config_dir = tempfile.mkdtemp(prefix="sshpilot-user-")
        atexit.register(shutil.rmtree, _user_config_dir, ignore_errors=True)
    digest = hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    path = os.path.join(_user_config_dir, f"{digest}.conf")
    if not os.path.exists(path):
        partial = f"{path}.{os.urandom(4).hex()}"
        with open(
            partial, "w", encoding="utf-8", errors="surrogateescape", newline=""
        ) as handle:
            handle.write(text)
        os.replace(partial, path)
    return path


def get_effective_ssh_config(
    host: str,
    config_file: Optional[str] = None,
    *,
    user: Optional[str] = None,
    port: Optional[int] = None,
    proxy_jump: Optional[str] = None,
    overrides: Optional[Sequence[str]] = None,
) -> Dict[str, Union[str, List[str]]]:
    """Resolve *host* through OpenSSH without allowing option confusion.

    *overrides* is the composed Settings ▸ SSH Options fragment
    (``ssh.ssh_overrides``). A launch puts it ahead of the connection's own
    options, so a query that wants what the launch will really use (which
    account, which port, which jump host) has to pass it too. Only its
    ``-o Keyword=value`` pairs are used.
    """
    host = _safe_host_identifier(host)
    if not host:
        return {}
    command = ["ssh"]
    if config_file:
        expanded = os.path.abspath(os.path.expanduser(os.path.expandvars(config_file)))
        if not os.path.isfile(expanded):
            logger.warning("Requested SSH config override %s does not exist", expanded)
            return {}
        command.extend(["-F", expanded])
    text = user_config_text(host, user, config_file and expanded) if user else None
    if text is not None:
        with temporary_config(text) as wrapper:
            return get_effective_ssh_config(
                host, wrapper, port=port, proxy_jump=proxy_jump, overrides=overrides
            )
    if overrides:
        from .settings.ssh_overrides import select_override_args

        command.extend(select_override_args(list(overrides), flags=False))
    if user:
        command.extend(["-o", f"User={user}"])
    if port is not None:
        command.extend(["-p", str(port)])
    if proxy_jump:
        command.extend(["-o", f"ProxyJump={proxy_jump}"])
    command.extend(["-G", host])
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            **hidden_console_kwargs(),
        )
    except Exception:
        return {}
    config: Dict[str, Union[str, List[str]]] = {}
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, _, value = line.partition(" ")
        key = key.lower()
        value = value.strip()
        previous = config.get(key)
        if previous is None:
            config[key] = value
        elif isinstance(previous, list):
            previous.append(value)
        else:
            config[key] = [previous, value]
    return config


#: The probe name: OpenSSH parses every line of every file it reads whatever
#: host is asked about, so no saved host has to be involved.
_SYNTAX_PROBE_HOST = "sshpilot-config-check"
#: ``<file>: line 5: Bad configuration option: x`` and, for a bad argument,
#: ``<file> line 5: Bad port 'x'.``
_SYNTAX_ERROR_RE = re.compile(r"^(?P<file>.+?):? line (?P<line>\d+): (?P<text>.+)$")


def parse_openssh_config_errors(stderr: str) -> List[Dict[str, object]]:
    """The configuration lines OpenSSH names as invalid in *stderr*.

    One entry per line it rejects, ``{"file", "line", "diagnostic"}``, in the
    order reported. ``diagnostic`` is OpenSSH's own text for the line. A
    complaint about an option given on the command line is not about the
    configuration and is left out.
    """
    found: List[Dict[str, object]] = []
    for raw_line in str(stderr or "").splitlines():
        match = _SYNTAX_ERROR_RE.match(raw_line.strip())
        if match is None:
            continue
        line = int(match.group("line"))
        path = match.group("file").strip()
        if os.name == "nt":
            # Win32-OpenSSH escapes the separators in the file it names
            # (``C:\\Users\\me\\.ssh\\config``); a Windows path never
            # holds a doubled one.
            path = path.replace("\\\\", "\\")
        if line < 1 or not path or path == "command-line":
            continue
        found.append(
            {"file": path, "line": line, "diagnostic": match.group("text").strip()}
        )
    return found


def openssh_config_errors(config_file: Optional[str] = None) -> List[Dict[str, object]]:
    """Lines that make OpenSSH refuse the configuration a launch reads.

    OpenSSH stops at a line it cannot parse, in any block of any file it
    reads, and then connects to nothing. *config_file* is the file a launch
    names with ``-F`` (None for the user's own configuration, when OpenSSH
    also reads the system-wide one). Empty when OpenSSH accepts the
    configuration, and when it could not be asked.
    """
    command = ["ssh"]
    if config_file:
        expanded = os.path.abspath(os.path.expanduser(os.path.expandvars(config_file)))
        if not os.path.isfile(expanded):
            return []
        command.extend(["-F", expanded])
    command.extend(["-G", _SYNTAX_PROBE_HOST])
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            **hidden_console_kwargs(),
        )
    except Exception:
        return []
    if result.returncode == 0:
        return []
    errors = parse_openssh_config_errors(result.stderr)
    if not errors:
        # Not an answer about any line, so nothing can be reported; without
        # a trace this reads as an accepted configuration.
        logger.warning(
            "OpenSSH could not check an SSH configuration (exit %s): %s",
            result.returncode, (result.stderr or "").strip()[:300],
        )
    return errors


def _effective_config_lines(config: Dict[str, Union[str, List[str]]]) -> List[str]:
    lines: List[str] = []
    for key in sorted(config):
        values = config[key]
        if isinstance(values, list):
            lines.extend(f"{key} {value}" for value in values)
        else:
            lines.append(f"{key} {values}")
    return lines


def _authored_directives(block_text: str) -> Set[str]:
    names: Set[str] = set()
    for raw_line in split_config_lines(block_text):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        token = re.split(r"[\s=]", line, maxsplit=1)[0].lower()
        if token not in {"host", "match"}:
            names.add(token)
    return names


def diff_effective_config(
    host: str,
    config_file: Optional[str],
    own_block_text: str,
    *,
    include_system_defaults_in_display: Optional[bool] = None,
    overrides: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, object]]:
    """Compare an authored block against the daemon-selected OpenSSH config.

    ``config_file`` anchors both sides of the *diff* (own vs. full) to a
    specific root, e.g. the daemon-selected SSH root, so accumulated globals
    from an unrelated file never leak in as spurious changes. Whether the
    *displayed* full side additionally reflects system-wide config
    (``/etc/ssh/ssh_config``) is controlled separately by
    ``include_system_defaults_in_display`` (defaults to ``config_file is
    None`` for callers that don't care) — real ``ssh -G`` invocations made
    without ``-F`` pick up the system-wide config, so the display should
    match that whenever the app itself launches sessions without ``-F``.

    *overrides* is what a launch sends ahead of the connection's own options
    (Settings ▸ SSH Options). It is applied to the effective sides only, never
    to the authored block, so an option forced there shows up as a difference
    from what the Host block says.
    """
    if not _safe_host_identifier(host):
        return None
    if include_system_defaults_in_display is None:
        include_system_defaults_in_display = config_file is None
    fd, temporary_path = tempfile.mkstemp(prefix=".sshpilot-own-", suffix=".conf")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(own_block_text)
        own = get_effective_ssh_config(host, config_file=temporary_path)
        if config_file is None:
            config_file = os.path.expanduser("~/.ssh/config")
        compare_file = config_file if os.path.isfile(config_file) else temporary_path
        full = get_effective_ssh_config(
            host, config_file=compare_file, overrides=overrides
        )
        display = (
            get_effective_ssh_config(host, overrides=overrides)
            if include_system_defaults_in_display
            else full
        )
    finally:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
    if not own or not full:
        return None
    display = display or full

    def expand_paths(config):
        result = {}
        for key, value in config.items():
            if key not in _PATH_DIRECTIVES:
                result[key] = value
            elif isinstance(value, list):
                result[key] = [os.path.expanduser(item) for item in value]
            elif isinstance(value, str):
                result[key] = os.path.expanduser(value)
            else:
                result[key] = value
        return result

    full, own, display = map(expand_paths, (full, own, display))

    def as_list(value) -> List[str]:
        if value is None:
            return []
        return list(value) if isinstance(value, list) else [value]

    authored = _authored_directives(own_block_text)
    changes: List[Dict[str, object]] = []
    for key in sorted(set(full) | set(own)):
        own_values = as_list(own.get(key))
        full_values = as_list(full.get(key))
        if own_values == full_values:
            continue
        if key not in authored:
            changes.append(
                {
                    "key": key,
                    "own": [],
                    "effective": full_values,
                    "added": full_values,
                    "removed": [],
                    "kind": "added",
                }
            )
            continue
        own_counts = Counter(own_values)
        full_counts = Counter(full_values)
        added = list((full_counts - own_counts).elements())
        removed = list((own_counts - full_counts).elements())
        kind = (
            "overridden"
            if added and removed
            else "added"
            if added
            else "removed"
            if removed
            else "overridden"
        )
        changes.append(
            {
                "key": key,
                "own": own_values,
                "effective": full_values,
                "added": added,
                "removed": removed,
                "kind": kind,
            }
        )
    return {
        "has_diff": bool(changes),
        "changes": changes,
        "own": _effective_config_lines(own),
        "full": _effective_config_lines(display),
    }


# ---------------------------------------------------------------------------
# What OpenSSH reads before a host's own block
# ---------------------------------------------------------------------------

#: Options OpenSSH collects instead of keeping the first one: an earlier block
#: adds to these and takes nothing away from the host's own lines.
#: Not ``SetEnv``: since OpenSSH 8.7 its first line is used whole and every
#: later one ignored (``SetEnv A=1`` then ``SetEnv B=2`` sets only A). Nor
#: ``PermitRemoteOpen``, the same.
ACCUMULATING_DIRECTIVES = frozenset(
    {
        "identityfile",
        "certificatefile",
        "localforward",
        "remoteforward",
        "dynamicforward",
        "sendenv",
    }
)


@functools.lru_cache(maxsize=4096)
def _host_pattern_regex(pattern: str) -> "re.Pattern[str]":
    expression = "".join(
        ".*" if char == "*" else "." if char == "?" else re.escape(char)
        for char in pattern
    )
    return re.compile(expression, flags=re.IGNORECASE)


def _host_pattern_matches(pattern: str, host: str) -> bool:
    """OpenSSH ``match_pattern``: only ``*`` and ``?`` are special."""
    return _host_pattern_regex(pattern).fullmatch(host) is not None


def _host_header_matches(tokens: Sequence[str], host: str) -> bool:
    """Whether a ``Host`` line applies to *host* (a negated match vetoes)."""
    matched = False
    for token in tokens:
        if token.startswith("!"):
            if _host_pattern_matches(token[1:], host):
                return False
        elif _host_pattern_matches(token, host):
            matched = True
    return matched


def _match_header_state(remainder: str, host: str) -> Optional[bool]:
    """``True``/``False`` when a ``Match`` line can be decided here, else ``None``.

    Only ``all`` and ``originalhost`` depend on nothing but the name given to
    ``ssh``. Every other criterion (``host``, ``user``, ``exec``, ``final``,
    ...) needs what OpenSSH resolves or runs, so the block stays undecided.
    """
    try:
        tokens = split_host_tokens(remainder)
    except Exception:
        return None
    lowered = [token.lower() for token in tokens]
    if lowered == ["all"]:
        return True
    if len(tokens) == 2 and lowered[0] == "originalhost":
        return _host_header_matches(tokens[1].split(","), host)
    return None


def _unquoted(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _parse_walk_lines(path: str) -> Optional[list]:
    """One tuple per line: ``(number, keyword, remainder, tokens, line,
    names, block_end)``.

    For a ``Host`` line, *tokens* are its patterns and *names* their
    lower-case set when every one is a literal name (no ``*``, ``?``, ``!``),
    else None; *block_end* is the index of the next ``Host``/``Match`` line.
    A literal-only block applies to the hosts it names and to no other, so
    a walk for another host can jump straight to *block_end*. Blank lines
    and comments are dropped. None when the file cannot be read.
    """
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            lines = split_config_lines(handle.read())
    except (OSError, UnicodeError):
        return None
    parsed = []
    for number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        keyword, remainder = _split_keyword(line)
        tokens = None
        names = None
        if keyword == "host":
            try:
                tokens = tuple(split_host_tokens(remainder))
            except Exception:
                tokens = tuple(remainder.split())
            if not any(char in token for token in tokens for char in "*?!"):
                names = frozenset(token.lower() for token in tokens)
        parsed.append([number, keyword, remainder, tokens, line, names, 0])
    block_end = len(parsed)
    for index in range(len(parsed) - 1, -1, -1):
        parsed[index][6] = block_end
        if parsed[index][1] in ("host", "match"):
            block_end = index
    return [tuple(item) for item in parsed]


def _include_children(base_dir: str, line: str) -> List[str]:
    """The files an ``Include`` line reads, in the order OpenSSH reads them."""
    try:
        patterns = include_patterns(line) or []
    except ValueError:
        return []
    children: List[str] = []
    for pattern in patterns:
        expanded = os.path.expanduser(os.path.expandvars(expand_ssh_tokens(pattern)))
        if not os.path.isabs(expanded):
            expanded = os.path.join(base_dir, expanded)
        for matched in sorted(glob.glob(os.path.abspath(expanded))):
            if os.path.isdir(matched):
                children.extend(sorted(glob.glob(os.path.join(matched, "*"))))
            else:
                children.append(matched)
    return children


def earlier_directives(
    host: str,
    root_path: str,
    effective: Optional[Dict[str, Union[str, List[str]]]] = None,
    *,
    max_depth: int = 32,
    new_host: bool = False,
    _whole: bool = False,
    _undecided: Optional[Set[str]] = None,
    cache: Optional[ConfigScanCache] = None,
    _without_own: bool = False,
    _applied: Optional[Dict[str, Set[int]]] = None,
    _real_of: Optional[Dict[str, str]] = None,
) -> List[Dict[str, object]]:
    """Options OpenSSH obtains for *host* before it reaches the host's own block.

    OpenSSH keeps the first value it obtains for an option. A block that
    applies to *host* and comes before the host's own ``Host`` block therefore
    decides every option it sets, whatever the own block says. This walks the
    configuration in the order OpenSSH reads it (an ``Include`` is read where
    it stands) and returns, for each such option, the first line that sets
    it::

        {"key": "user", "value": "deploy", "block": "Host *",
         "file": "/home/me/.ssh/config", "line": 3}

    ``block`` is empty for a line above every ``Host``/``Match`` line. The
    host's own blocks are those whose ``Host`` line names *host* literally;
    when there is none, nothing is "earlier" and the result is empty.

    A host may have several own blocks. Every applicable line before the
    first one is reported. A line after it, in a block that is not the
    host's (``Host *``), is reported only when a later own block sets the
    same option: OpenSSH has then already taken that line's value.

    *new_host* asks about a host that has no block yet. The app appends a
    new block at the end of the root file, so every applicable line of the
    whole configuration comes before it.

    A ``Match`` block whose criteria cannot be judged here is reported only
    when *effective* (``ssh -G`` for the host) shows the value its line sets,
    which is the evidence that it applied. Options OpenSSH accumulates are
    never reported.

    *_applied* is OpenSSH's own answer, when there is one (a draft
    evaluation's markers): real file -> header lines of its blocks that
    apply. A block of a file listed there applies exactly when its line is
    listed, whatever its header says to this walk. *_real_of* names the
    real file of a copy the walk reads.
    """
    host = _safe_host_identifier(host)
    if not host or not root_path:
        return []
    root = os.path.abspath(os.path.expanduser(str(root_path)))
    host_lower = host.lower()
    found: Dict[str, Dict[str, object]] = {}
    seen_keys: Set[str] = set()
    reached_own = False
    # After the first own block: the first non-own line per option, kept in
    # case a later own block sets that option too.
    pending: Dict[str, Dict[str, object]] = {}
    own_keys: Set[str] = set()

    from .connections.auth_preferences import canonical_keyword

    def effective_value(key: str) -> str:
        value = (effective or {}).get(key)
        if isinstance(value, list):
            value = value[0] if value else ""
        return str(value or "").strip()

    def verdict(absolute: str, number: int) -> Optional[bool]:
        """OpenSSH's answer for the block at *number*, if it gave one."""
        if _applied is None:
            return None
        real = os.path.abspath((_real_of or {}).get(absolute, absolute))
        lines = _applied.get(real)
        return None if lines is None else number in lines

    def walk(
        path: str, active: Optional[bool], block: str, own: bool, depth: int, stack
    ) -> None:
        nonlocal reached_own
        absolute = os.path.abspath(path)
        if depth > max_depth or absolute in stack:
            return
        lines = (
            cache.parsed_lines(absolute) if cache is not None
            else _parse_walk_lines(absolute)
        )
        if lines is None:
            return
        base_dir = (
            cache.include_base(root, absolute) if cache is not None
            else include_base_dir(root, absolute)
        )
        stack = stack + [absolute]
        index = 0
        while index < len(lines):
            number, keyword, remainder, tokens, line, names, block_end = lines[index]
            index += 1
            if keyword == "host":
                if names is not None and host_lower not in names:
                    # Names other hosts only: nothing in it applies.
                    # (No label: the next header replaces it before any use.)
                    own = False
                    active = False
                    index = block_end
                    continue
                own = (not _whole or _without_own) and any(
                    token.lower() == host_lower for token in tokens
                )
                if own:
                    reached_own = True
                answer = verdict(absolute, number)
                active = True if own else (
                    answer if answer is not None else _host_header_matches(tokens, host)
                )
                block = "Host " + remainder.strip()
                continue
            if keyword == "match":
                own = False
                answer = verdict(absolute, number)
                active = answer if answer is not None else _match_header_state(remainder, host)
                block = "Match " + remainder.strip()
                continue
            if active is False:
                continue
            if keyword == "include":
                children = (
                    cache.include_children(base_dir, line) if cache is not None
                    else _include_children(base_dir, line)
                )
                for child in children:
                    walk(child, active, block, own, depth + 1, stack)
                continue
            if keyword in ACCUMULATING_DIRECTIVES:
                continue
            if not keyword.isalnum():
                # Not an option name (a stray "*"): OpenSSH rejects the line.
                continue
            value = _unquoted(remainder)
            if not value:
                continue
            if own and _without_own:
                continue  # as if the host's own blocks set nothing
            # Spellings OpenSSH reads as one setting are one setting here:
            # the first line wins whatever it is called. The entry keeps the
            # keyword as written.
            setting = canonical_keyword(keyword)
            if own:
                if setting in seen_keys:
                    # Something before this line set it first. When that was
                    # a line after the first own block, it beats this one.
                    if setting in pending and setting not in own_keys:
                        found[setting] = pending.pop(setting)
                    continue
                seen_keys.add(setting)
                own_keys.add(setting)
                continue
            if setting in seen_keys:
                continue
            if active is None:
                # Undecided Match block: believed only on OpenSSH's evidence
                # (ssh -G prints the current spelling).
                if effective_value(setting).lower() != value.lower():
                    continue
                if _undecided is not None:
                    _undecided.add(keyword)
            seen_keys.add(setting)
            entry = {
                "key": keyword,
                "value": value,
                "block": block,
                "file": absolute,
                "line": number,
            }
            if reached_own and not _without_own:
                pending[setting] = entry
            else:
                found[setting] = entry

    walk(root, True, "", False, 1, [])
    if not reached_own and not new_host and not _whole:
        return []
    return [found[key] for key in sorted(found)]


def configured_directives(
    host: str,
    root_path: str,
    effective: Optional[Dict[str, Union[str, List[str]]]] = None,
    *,
    _undecided: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, object]]:
    """The first line of the configuration that sets each option for *host*.

    Like :func:`earlier_directives`, over the whole file: the host's own
    block and everything after it count too. This is the only way to tell an
    option the configuration sets to its default from one it does not set at
    all -- ``ssh -G`` prints both the same (``serveraliveinterval 0``).
    Options OpenSSH accumulates are not reported.

    A line in a ``Match`` block this walk cannot judge (``exec``, ``host``,
    ``user``, ...) is believed when ``ssh -G`` shows its value, and its key is
    added to *_undecided*: for a default value that evidence proves nothing.
    :func:`launch_configured_directives` settles those keys with OpenSSH.
    """
    return {
        str(item["key"]): item
        for item in earlier_directives(
            host, root_path, effective, _whole=True, _undecided=_undecided
        )
    }


_YES_NO_LIKE = frozenset({"yes", "no", "ask", "confirm", "none"})


def normalized_directive_value(keyword: str, value: str) -> str:
    """*value* in the form two spellings of one setting share.

    Host names and yes/no-like words are case-insensitive to OpenSSH, and a
    jump list may be separated by commas or blanks. Anything else is compared
    as written.
    """
    value = str(value).strip()
    if keyword.lower() == "proxyjump":
        return ",".join(part for part in re.split(r"[\s,]+", value) if part)
    if keyword.lower() == "hostname" or value.lower() in _YES_NO_LIKE:
        return value.lower()
    return value


def own_block_values(own_lines: Sequence[str]) -> Dict[str, str]:
    """The first value each option gets in a host's own block lines.

    *own_lines* is what :func:`collect_host_block_lines` returns: the
    ``Host`` header lines are skipped, and so are the options OpenSSH
    collects, since an earlier block cannot take those away.
    """
    values: Dict[str, str] = {}
    for raw_line in own_lines:
        line = str(raw_line).strip()
        if not line or line.startswith("#"):
            continue
        keyword, remainder = _split_keyword(line)
        if keyword in {"host", "match"} or keyword in ACCUMULATING_DIRECTIVES:
            continue
        value = _unquoted(remainder)
        if keyword and value and keyword not in values:
            values[keyword] = value
    return values


def losing_directives(
    host: str,
    root_path: str,
    own_lines: Sequence[str],
    *,
    cache: Optional[ConfigScanCache] = None,
) -> List[Dict[str, object]]:
    """Options the host's own block sets but an earlier block decides.

    One entry per option, as :func:`earlier_directives` reports it plus
    ``own``, the value the host's block gives that is never used. Equal
    values are not a loss. No ``ssh -G`` is run: a ``Match`` block whose
    criteria cannot be judged from the file is left out, so every entry is
    certain.
    """
    own = own_block_values(own_lines)
    if not own:
        return []
    found = []
    for item in earlier_directives(host, root_path, cache=cache):
        key = str(item["key"])
        mine = own.get(key)
        if mine is None:
            continue
        if normalized_directive_value(key, mine) == normalized_directive_value(
            key, str(item["value"])
        ):
            continue
        found.append(dict(item, own=mine))
    return found


#: A value no one configures, per option :func:`launch_configured_directives`
#: can ask OpenSSH about. Only the keepalive pair needs asking: it is what the
#: app fills in when the configuration sets nothing.
_UNSET_PROBE_SENTINELS = {
    "serveraliveinterval": "86399",
    "serveralivecountmax": "86399",
}


def launch_configured_directives(
    host: str,
    launch_file: Optional[str],
    effective: Optional[Dict[str, Union[str, List[str]]]] = None,
) -> Dict[str, Dict[str, object]]:
    """What the files a launch makes OpenSSH read set for *host*.

    *launch_file* is the ``-F`` file of the launch (see
    :func:`launch_config_file`); ``None`` means no ``-F``, so OpenSSH reads
    ``~/.ssh/config`` and then the system-wide file.

    A key only an undecided ``Match`` block sets, with the value ``ssh -G``
    shows anyway, is put to OpenSSH: the host is resolved through a wrapper
    that includes those files and then sets a sentinel. OpenSSH keeps the
    first value it obtains, so the sentinel comes out exactly when no line of
    the configuration applied -- whatever ``Match exec`` or ``Match host``
    decided. This costs one more ``ssh -G`` (which runs ``Match exec``
    commands again), so it runs only for such a key.
    """
    from ..platform.paths import openssh_user_dir

    files = [launch_file] if launch_file else [
        str(openssh_user_dir() / "config"), openssh_system_config(),
    ]
    files = [os.path.abspath(os.path.expanduser(str(f))) for f in files if f]
    found: Dict[str, Dict[str, object]] = {}
    undecided: Set[str] = set()
    for path in files:
        for key, item in configured_directives(
            host, path, effective, _undecided=undecided
        ).items():
            found.setdefault(key, item)
    ask = sorted(key for key in undecided if key in found and key in _UNSET_PROBE_SENTINELS)
    if ask:
        for key in _keys_openssh_leaves_unset(host, files, ask):
            found.pop(key, None)
    return found


def _keys_openssh_leaves_unset(
    host: str, files: Sequence[str], keys: Sequence[str]
) -> List[str]:
    """Which of *keys* no line of *files* sets for *host*, as OpenSSH decides.

    The wrapper is read with ``-F``, so OpenSSH resolves a relative
    ``Include`` in it under ``~/.ssh`` -- as it does for the user's own
    configuration. On any failure nothing is reported unset, which keeps the
    walk's answer.
    """
    lines = [f'Include "{path}"' for path in files if os.path.isfile(path)]
    if not lines:
        return []
    lines.append("Match all")
    lines += [f"    {key} {_UNSET_PROBE_SENTINELS[key]}" for key in keys]
    try:
        with tempfile.TemporaryDirectory(prefix="sshpilot-probe-") as folder:
            wrapper = os.path.join(folder, "config")
            with open(wrapper, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
            resolved = get_effective_ssh_config(host, config_file=wrapper)
    except Exception:
        logger.debug("Could not ask OpenSSH which options are unset", exc_info=True)
        return []
    if not resolved:
        return []
    unset = []
    for key in keys:
        value = resolved.get(key)
        if isinstance(value, list):
            value = value[0] if value else ""
        if str(value or "").strip() == _UNSET_PROBE_SENTINELS[key]:
            unset.append(key)
    return unset


def inherited_directives(
    host: str,
    launch_file: Optional[str],
    keys: Iterable[str],
) -> Dict[str, Dict[str, object]]:
    """What *host* would get for *keys* if its own blocks set none of them.

    The first line of the files a launch reads (see
    :func:`launch_configured_directives`) that sets each key for *host*,
    outside the host's own ``Host`` blocks; a key no line sets is absent and
    OpenSSH's default applies. For a host with no block yet this is what a
    new block would inherit. A ``Match`` block this walk cannot judge is not
    believed: without the host's own lines there is no ``ssh -G`` evidence.
    """
    from ..platform.paths import openssh_user_dir

    from .connections.auth_preferences import canonical_keyword

    wanted = {str(k).lower() for k in keys}
    files = [launch_file] if launch_file else [
        str(openssh_user_dir() / "config"), openssh_system_config(),
    ]
    files = [os.path.abspath(os.path.expanduser(str(f))) for f in files if f]
    found: Dict[str, Dict[str, object]] = {}
    for path in files:
        for item in earlier_directives(
            host, path, None, _whole=True, _without_own=True
        ):
            key = str(item["key"])
            if key in wanted:
                # One answer per setting, whatever each file calls it.
                found.setdefault(canonical_keyword(key), item)
    return found


def openssh_system_config() -> Optional[str]:
    """The system-wide file ``ssh`` reads after the user's, if it exists.

    ``-F`` makes OpenSSH skip it, so a launch that has to pass ``-F`` (a
    rewritten copy of the user's configuration) appends it by hand. The file
    sits in the ``etc/ssh`` of the prefix the ``ssh`` binary was built for:
    ``/etc/ssh`` for a system ``/usr/bin/ssh``, ``/opt/homebrew/etc/ssh``
    for Homebrew, ``/app/etc/ssh`` inside the Flatpak, and
    ``%PROGRAMDATA%\\ssh`` on Windows.
    """
    import shutil

    candidates: List[str] = []
    if os.name == "nt":
        program_data = os.environ.get("PROGRAMDATA")
        if program_data:
            candidates.append(os.path.join(program_data, "ssh", "ssh_config"))
    else:
        binary = shutil.which("ssh")
        if binary:
            prefix = os.path.dirname(os.path.dirname(os.path.realpath(binary)))
            if prefix not in ("/", "/usr"):
                candidates.append(os.path.join(prefix, "etc", "ssh", "ssh_config"))
        candidates.append("/etc/ssh/ssh_config")
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None
