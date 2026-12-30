"""
Backup and Restore Manager for sshPilot
Handles import/export of SSH and application configuration
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import ntpath
import os
import tempfile
import posixpath
import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Any, Optional, Tuple, List
from .ssh_config_document import _wildcard_covers, split_config_lines
from .ssh_config_formatter import decode_ssh_config_token, ssh_config_token

from .api.models.common import validate_ssh_host_alias
from .api.models.secrets import (
    SecretTransferMessage,
    SecretTransferMessageCode,
)
from .platform.paths import get_config_dir, get_ssh_dir, known_hosts_path_for
from .core.settings import CONFIG_VERSION
from .platform.locking import settings_transaction_lock
from .platform.detect import is_flatpak
from .platform.windows.acl import chmod_private
from .ssh_config_document import split_include_args

if TYPE_CHECKING:
    from .config import Config


logger = logging.getLogger(__name__)

BACKUP_VERSION = 1
BACKUP_OPTION_KEYS = (
    'app_settings',
    'ssh_config',
    'known_hosts',
    'private_keys',
    'secrets',
)
DEFAULT_BACKUP_OPTIONS = {
    'app_settings': True,
    'ssh_config': True,
    'known_hosts': True,
    'secrets': True,
    'private_keys': False,
}


def _transfer_message(
    code: SecretTransferMessageCode,
    *,
    parameters: Optional[Dict[str, object]] = None,
    diagnostic: str = "",
) -> SecretTransferMessage:
    return SecretTransferMessage(
        code=code,
        parameters=dict(parameters or {}),
        diagnostic=diagnostic,
    )

# Settings that record what this machine is *doing*, not what the user has
# chosen. They are dropped on the way into a backup and kept local on the way
# out (a backup written before this still carries them).
#
# ``terminal.daemon_session_restore_state`` is no longer written, but older
# configs still carry it: the list of live daemon sessions to reattach —
# session ids, the daemon instance id that owns them, and each
# session's replay sequence number. Every entry is dead the moment that daemon
# exits, let alone on another machine, so restoring it can only point the app
# at sessions that do not exist. It is also, by a wide margin, the largest
# thing in a real config (13,871 of 34,783 characters in the one that made a
# Bitwarden note overflow), so backing it up is pure cost.
MACHINE_LOCAL_SETTINGS = (
    ('terminal', 'daemon_session_restore_state'),
)


def _without_machine_local_settings(config: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of *config* with this machine's runtime state removed."""
    trimmed = dict(config)
    for section, key in MACHINE_LOCAL_SETTINGS:
        subtree = trimmed.get(section)
        if isinstance(subtree, dict) and key in subtree:
            subtree = dict(subtree)
            subtree.pop(key, None)
            trimmed[section] = subtree
    return trimmed
DEFAULT_RESTORE_OPTIONS = dict(DEFAULT_BACKUP_OPTIONS)


# Real settings nest a handful of levels and hold a few thousand values.
# Key files are a few KB; certificates and PKCS#8 keys stay well under this.
_MAX_KEY_FILE_BYTES = 1024 * 1024

_APP_CONFIG_MAX_DEPTH = 32
_APP_CONFIG_MAX_NODES = 200_000


def _app_config_bounds_problem(config: Any) -> Optional[str]:
    """Why ``config`` is too deep or too large to adopt, or ``None``."""
    stack = [(config, 1)]
    nodes = 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > _APP_CONFIG_MAX_NODES:
            return "The backup's settings hold too many values"
        if depth > _APP_CONFIG_MAX_DEPTH:
            return "The backup's settings are nested too deeply"
        if isinstance(value, dict):
            stack.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)
    return None


def _split_known_hosts_fields(line: str) -> List[str]:
    """Split a known_hosts line on space and tab only, as OpenSSH does."""
    return [part for part in re.split(r'[ \t]+', line) if part]


def _known_hosts_pattern(pattern: str) -> 're.Pattern[str]':
    """A known_hosts host pattern: only ``*`` and ``?`` are special, so the
    brackets of ``[host]:port`` are literal."""
    pattern = re.sub(r'\*+', '*', pattern)
    return re.compile(
        ''.join({'*': '.*', '?': '.'}.get(ch, re.escape(ch)) for ch in pattern),
        re.DOTALL,
    )


class _KnownHostNames:
    """The host names a known_hosts file has keys for, plain and hashed."""

    def __init__(self, lines) -> None:
        self.plain: set = set()
        self.hashed: list = []
        self.patterns: list = []    # one (matching, excluded) pair per line
        for line in lines:
            if line.lstrip(' \t').startswith('#'):
                continue
            fields = _split_known_hosts_fields(line)
            if fields and fields[0].startswith('@'):
                fields = fields[1:]
            if not fields:
                continue
            names = fields[0].split(',')
            if any(ch in fields[0] for ch in '*?'):
                self.patterns.append((
                    [_known_hosts_pattern(n.lower()) for n in names
                     if n and not n.startswith(('!', '|'))],
                    [_known_hosts_pattern(n[1:]) for n in names if n.startswith('!')],
                ))
            for name in names:
                if name.startswith('|1|'):
                    parts = name.split('|')
                    if len(parts) == 4:
                        try:
                            self.hashed.append((base64.b64decode(parts[2]),
                                                base64.b64decode(parts[3])))
                        except ValueError:
                            pass
                elif name:
                    self.plain.add(name.lower())

    def _hashed_match(self, name: str) -> bool:
        import hashlib
        import hmac
        return any(
            hmac.compare_digest(hmac.new(salt, name.encode(), hashlib.sha1).digest(), digest)
            for salt, digest in self.hashed
        )

    def _pattern_match(self, name: str) -> bool:
        return any(
            any(p.fullmatch(name) for p in matching)
            and not any(p.fullmatch(name) for p in excluded)
            for matching, excluded in self.patterns
        )

    def covers(self, field: str) -> bool:
        """Whether any name in an entry's host field already has a key here."""
        for name in field.split(','):
            if name.startswith('|1|'):
                parts = name.split('|')
                if self.hashed or self.patterns or len(parts) != 4:
                    return True      # a hashed name cannot be compared with these
                try:
                    salt, digest = base64.b64decode(parts[2]), base64.b64decode(parts[3])
                except ValueError:
                    return True
                import hashlib
                import hmac
                if any(hmac.compare_digest(hmac.new(salt, plain.encode(), hashlib.sha1)
                                       .digest(), digest)
                       for plain in self.plain):
                    return True
            elif (name.lower() in self.plain or self._hashed_match(name.lower())
                  or self._pattern_match(name.lower())):
                return True
        return False


def _current_home() -> str:
    return os.path.abspath(os.path.expanduser('~'))


def _is_windows_style_path(text: str) -> bool:
    """True when *text* is a Windows path, whatever OS is reading it."""
    return bool(ntpath.splitdrive(text)[0]) or "\\" in text


def _join_rebased_home(target_home: str, relative: str) -> str:
    """Join *relative* onto *target_home* using the target's own separators."""
    relative_posix = relative.replace("\\", "/").strip("/")
    if _is_windows_style_path(target_home):
        root = ntpath.normpath(target_home).rstrip("\\")
        if not relative_posix:
            return root
        return root + "\\" + relative_posix.replace("/", "\\")
    root = posixpath.normpath(target_home).rstrip("/")
    if not relative_posix:
        return root
    return root + "/" + relative_posix


def _rebase_home_path(path: str, source_home: Optional[str], target_home: str) -> str:
    """Map an absolute path that lived under the backup's *source* home onto the *current*
    home, so a key backed up as ``/home/alice/.ssh/id`` restores to ``/home/bob/.ssh/id``.

    Paths outside the source home (e.g. ``/etc/ssh/…``), or backups that predate the recorded
    ``source_home``, are returned unchanged — no guessing. The source path is parsed in its
    own flavour: ``os.path.abspath`` would turn ``/home/alice`` into ``C:\\home\\alice`` on
    Windows and would fail to recognise ``C:\\Users\\alice`` on Linux."""
    if not path or not source_home:
        return path
    raw = os.path.expanduser(str(path)) if str(path).startswith("~") else str(path)
    flavour = ntpath if _is_windows_style_path(raw) else posixpath
    normalized = flavour.normpath(raw)
    # Windows paths are case-insensitive: ``c:\users\alice`` is the same
    # home as a recorded ``C:\Users\alice``.
    if _is_windows_style_path(str(source_home)):
        def same(a: str, b: str) -> bool:
            return a.lower() == b.lower()
    else:
        def same(a: str, b: str) -> bool:
            return a == b
    for prefix, _separator in _home_prefixes(str(source_home)):
        root = prefix[:-1]
        for candidate in (raw, normalized):
            if same(candidate, root):
                return _join_rebased_home(str(target_home), "")
            if same(candidate[:len(prefix)], prefix):
                return _join_rebased_home(str(target_home), candidate[len(prefix):])
    return path


# Files in the SSH directory that OpenSSH reads as something other than a key or client config.
# No path in a backup may name one: ``rc`` is run by sshd at login, ``authorized_keys`` grants
# logins.
_RESERVED_SSH_FILENAMES = frozenset({
    'known_hosts', 'known_hosts2', 'authorized_keys', 'authorized_keys2', 'rc', 'environment',
})

# Every line a key file is made of: PEM/RFC4716 armour, a ``Name: value`` header (encrypted
# PEM, PuTTY), base64, or a public-key line. ``=`` only as trailing padding and no bare ``\r``:
# both separate a keyword from its argument in ssh_config, and a file restored into ``~/.ssh``
# may match the user's own ``Include`` glob.
_KEY_FILE_LINE = re.compile(
    rb'(?:-{4,5} ?(?:BEGIN|END) [A-Z0-9 ]+ ?-{4,5}'
    rb'|[A-Za-z0-9-]+: .*'
    rb'|[A-Za-z0-9+/]*={0,2}'
    rb'|(?:ssh|ecdsa|sk)-[a-z0-9@.-]+ [A-Za-z0-9+/]+={0,2}(?: .*)?'
    rb')\r?')


def _is_key_material(data: bytes) -> bool:
    """True if *data* consists of key-file lines only, so that whatever else may read the file
    (ssh via ``Include``, the app's own JSON loaders) finds nothing in it to act on."""
    return all(_KEY_FILE_LINE.fullmatch(line) for line in data.split(b'\n'))


# SSH directives whose argument is a path on the LOCAL filesystem — the only lines where a
# home-prefix rewrite is meaningful. Anything else (RemoteCommand/RemoteForward target the
# REMOTE host; comments and hostnames are free text) must be left byte-for-byte alone.
_LOCAL_PATH_DIRECTIVES = frozenset({
    'identityfile', 'certificatefile', 'identityagent', 'controlpath',
    'userknownhostsfile', 'globalknownhostsfile', 'include',
    'pkcs11provider', 'securitykeyprovider', 'xauthlocation', 'revokedhostkeys',
})


def _home_prefixes(home: str) -> List[Tuple[str, str]]:
    r"""``(prefix, separator)`` spellings of a home directory as a config spells it.

    The backup may come from another OS, so *home* is parsed in its own flavour:
    ``os.path.abspath("/home/alice")`` on Windows is ``C:\home\alice``, which a Linux
    config never contains. A Windows home may appear with either separator."""
    text = str(home)
    if ntpath.splitdrive(text)[0] or "\\" in text:
        text = ntpath.normpath(text).rstrip("\\")
        return [(text + "\\", "\\"), (text.replace("\\", "/") + "/", "/")]
    return [(posixpath.normpath(text).rstrip("/") + "/", "/")]


def _rebase_home_in_text(text: str, source_home: Optional[str], target_home: str) -> str:
    """Rewrite home-prefixed absolute paths onto the current home, but ONLY on lines whose
    directive names a local-filesystem path (``IdentityFile``, ``ControlPath``, ``Include`` …).

    A blind text replace would also corrupt ``RemoteCommand``/``RemoteForward`` arguments (which
    live on the remote host) and comments that merely mention the old home — so we scope the
    rewrite per directive."""
    if not text or not source_home:
        return text
    th = os.path.abspath(str(target_home))
    # Keep the separator the line already uses after the home: OpenSSH for
    # Windows reads ``C:/Users/bob/.ssh/id`` as well as backslashes.
    rewrites = [
        (needle, th.replace(os.sep, sep).rstrip(sep) + sep)
        for needle, sep in _home_prefixes(str(source_home))
    ]
    rewrites = [(needle, repl) for needle, repl in rewrites if needle != repl]
    if not rewrites:
        return text
    out = []
    for line in split_config_lines(text, keepends=True):
        if _ssh_keyword(line) in _LOCAL_PATH_DIRECTIVES:
            for needle, repl in rewrites:
                line = line.replace(needle, repl)
        out.append(line)
    return ''.join(out)


# Directives that name a key file, so a key restored somewhere else must be renamed in them.
_KEY_PATH_DIRECTIVES = frozenset({'identityfile', 'certificatefile'})


def _same_path_key(path: str) -> str:
    """A comparison key under which two spellings of one local path are equal: ``~``, either
    separator, and (on Windows) letter case."""
    return os.path.normcase(os.path.normpath(os.path.expanduser(str(path))))


def _relocate_key_paths_in_text(text: str, relocations: Dict[str, str]) -> str:
    """Point ``IdentityFile``/``CertificateFile`` lines at the new home of a key that restore
    placed elsewhere. *relocations* maps :func:`_same_path_key` of the old path to the new
    path. Lines naming any other file are left byte-for-byte alone."""
    if not text or not relocations:
        return text
    out = []
    for line in split_config_lines(text, keepends=True):
        keyword, rest = _split_directive(line)
        if keyword in _KEY_PATH_DIRECTIVES:
            argument, tail = _strdelim(rest)
            new_path = relocations.get(_same_path_key(argument)) if argument else None
            if new_path and not tail.strip():
                body = line.rstrip('\r\n')
                indent = body[:len(body) - len(body.lstrip())]
                spelled = body.lstrip()[:len(keyword)]
                quoted = f'"{new_path}"' if any(ch.isspace() for ch in new_path) else new_path
                line = f"{indent}{spelled} {quoted}{line[len(body):]}"
        out.append(line)
    return ''.join(out)


# --- SSH config as an Include-aware file tree --------------------------------
#
# The app READS ~/.ssh/config as a tree (Include-resolved) and WRITES it surgically per host,
# so backups must treat it as a tree too — not one opaque blob. These helpers gather/split it
# using the same header rules ssh uses, and they never invent a second semantic parser: the
# splitter only needs to find stanza boundaries (Host/Match headers), exactly the boundary the
# loader's own edit/delete scanners use.

# A single sshPilot-owned file that merge-imported hosts are written to, referenced by one
# Include. Deliberately not inside a common ``*.d`` glob dir, so we can add an explicit Include
# without risking double-inclusion.
_IMPORT_FRAGMENT_NAME = "sshpilot-imported.conf"
_IMPORT_INCLUDE_COMMENT = "# Added by sshPilot import"


def _ssh_config_root(main_path: str) -> str:
    """Directory that owns the SSH config (``~/.ssh`` default, the app config dir isolated)."""
    return os.path.dirname(os.path.abspath(os.path.expanduser(main_path))) or os.path.expanduser('~')


def _is_under(path: str, root: str) -> bool:
    ap = os.path.abspath(path)
    rp = os.path.abspath(root)
    return ap == rp or ap.startswith(rp + os.sep)


def _strdelim(s: str) -> Tuple[Optional[str], str]:
    """``(token, rest)`` the way OpenSSH's ``strdelim()`` cuts the keyword off a line: the token
    ends at a blank or at ONE ``=``, or at the closing quote of a ``"quoted"`` part (``None`` if it
    is never closed)."""
    for i, ch in enumerate(s):
        if ch == '"':
            end = s.find('"', i + 1)
            if end < 0:
                return None, ''
            return s[:i] + s[i + 1:end], s[end + 1:].lstrip()
        if ch.isspace() or ch == '=':
            rest = s[i + 1:].lstrip()
            if ch != '=' and rest.startswith('='):
                rest = rest[1:].lstrip()
            return s[:i], rest
    return s, ''


def _split_directive(line: str) -> Tuple[str, str]:
    """``(lowercase keyword, argument text)`` of a line, honoring every spelling OpenSSH reads as
    that keyword: ``Key value``, ``Key=value``, ``Key = value``, ``"Key" value``, ``=Key value``.
    Blank/comment lines return ``('', '')``."""
    s = line.split('\0', 1)[0].strip()      # OpenSSH reads a C string
    keyword, rest = _strdelim(s)
    if keyword == '':                       # it skips one empty leading token (`=`, `""`)
        keyword, rest = _strdelim(rest)
    if not keyword or keyword.startswith('#'):
        return '', ''
    return keyword.lower(), rest


def _ssh_keyword(line: str) -> str:
    """The lowercase SSH directive keyword of a line (see :func:`_split_directive`)."""
    return _split_directive(line)[0]


def _host_patterns(line: str) -> List[str]:
    """Patterns from a ``Host a b c`` header line. Like OpenSSH, stop at a token that starts a
    ``# comment`` — what follows names no host."""
    rest = _split_directive(line)[1]
    try:
        patterns = shlex.split(rest)
    except ValueError:
        patterns = rest.split()
    for i, pattern in enumerate(patterns):
        if pattern.startswith('#'):
            return patterns[:i]
    return patterns


def _iter_config_stanzas(text: str, keepends: bool = False):
    """Yield ``(kind, patterns, block_lines)`` for each top-level stanza. ``kind`` is
    ``'host'``/``'match'``/``'global'`` (the preamble before the first Host/Match). A stanza runs
    from its header to the next Host/Match header — boundary detection only, never option
    interpretation, so unusual-but-valid layouts (unindented options, tabs, ``Host=x``) are kept
    whole instead of being truncated."""
    cur_kind = 'global'
    cur_patterns: Optional[List[str]] = None
    buf: List[str] = []
    for line in split_config_lines(text, keepends):
        kw = _ssh_keyword(line)
        if kw in ('host', 'match'):
            if buf:
                yield (cur_kind, cur_patterns, buf)
            buf = [line]
            cur_kind = kw
            cur_patterns = _host_patterns(line) if kw == 'host' else None
        else:
            buf.append(line)
    if buf:
        yield (cur_kind, cur_patterns, buf)


def _is_fragment_include(line: str, fragment_path: str) -> bool:
    """Whether *line* is an ``Include`` of the file *fragment_path* alone. One that names other
    files too, or a file of the same name elsewhere, is the user's own line, never moved or
    removed. A relative path is taken from the fragment's folder: that is what earlier releases
    wrote, also under a root outside ``~/.ssh``."""
    keyword, rest = _split_directive(line)
    if keyword != 'include':
        return False
    try:
        patterns = split_include_args(rest)
    except ValueError:
        return False
    if len(patterns) != 1:
        return False
    named = os.path.join(os.path.dirname(os.path.abspath(fragment_path)),
                         os.path.expanduser(patterns[0]))
    return _same_path(named, fragment_path)


def _same_path(first: str, second: str) -> bool:
    try:
        return os.path.samefile(first, second)
    except (OSError, ValueError):       # one does not exist (yet)
        try:
            return (os.path.normcase(os.path.realpath(first))
                    == os.path.normcase(os.path.realpath(second)))
        except (OSError, ValueError):
            return False


def _is_match_all(header: str) -> bool:
    keyword, rest = _split_directive(header)
    return keyword == 'match' and rest.strip().lower() == 'all'


def _applies_to_every_host(kind: str, patterns: Optional[List[str]], header: str) -> bool:
    if kind == 'host':
        return '*' in (patterns or []) and not any(p.startswith('!') for p in patterns or [])
    return _is_match_all(header)


def _is_wildcard_pattern(pattern: str) -> bool:
    """A Host pattern that isn't a single concrete name (``*``/``?`` wildcards, ``!`` negation)."""
    return any(ch in pattern for ch in '*?!')


def _importable_alias(pattern: str) -> Optional[str]:
    """``pattern`` as a concrete Host alias that merge may write, else ``None``: a wildcard or
    negation is a rule, not a host, and the rest is what the app refuses as an alias everywhere
    else (empty, leading ``-``, control characters)."""
    if _is_wildcard_pattern(pattern):
        return None
    try:
        return validate_ssh_host_alias(pattern)
    except ValueError:
        return None


_PLAIN_PATTERN_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_:@%+*?!")


def _quote_pattern(pattern: str) -> str:
    """A Host pattern written so that OpenSSH reads back exactly this ONE pattern: anything its
    tokenizer could treat specially (blanks, quotes, backslash, a leading ``=`` or ``#``) goes
    inside double quotes, with ``\\`` and ``"`` escaped."""
    if all(ch in _PLAIN_PATTERN_CHARS for ch in pattern):
        return pattern
    return '"' + pattern.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _owned_and_readable(path: str) -> bool:
    """True if we own ``path`` and can read it. Ownership (not writability) is the right test for
    "a file the user controls" — a defensively read-only (chmod 400) config is still theirs and
    must be backed up, while a root-owned system file must not be."""
    try:
        if not os.access(path, os.R_OK):
            return False
        getuid = getattr(os, 'getuid', None)
        if getuid is None:            # non-POSIX: no ownership concept, fall back to readability
            return True
        return os.stat(path).st_uid == getuid()
    except OSError:
        return False


def _looks_like_private_key(path: str) -> bool:
    """Header sniff for a private key (OpenSSH/PEM or PuTTY): first bytes only."""
    try:
        with open(path, 'rb') as fh:
            head = fh.read(256).decode('utf-8', 'ignore')
    except OSError:
        return False
    if 'PuTTY-User-Key-File-' in head:
        return True
    return '-----BEGIN' in head and 'PRIVATE KEY-----' in head


def _is_owned_config_file(path: str) -> bool:
    """A file of the config tree a backup may carry or a Replace may prune.

    An ``Include`` can reach any file, private keys among them; a key must
    travel only through the private-key option, never as plain text in the
    config section with "Private keys: Not included" reported.
    """
    return _owned_and_readable(path) and not _looks_like_private_key(path)


def _gather_ssh_config_tree(main_path: str) -> Tuple[Dict[str, str], List[str]]:
    """Return ``({relpath_from_root: content}, [skipped_abspaths])`` for every file reachable from
    ``main_path`` via Include that is **under the config root and owned by the user**.

    Files outside the root or not owned by us (``/etc/ssh/…``, team-shared, root-owned) are
    reported as skipped and never bundled — a backup must not ship content the user doesn't own.
    Owned-but-read-only files ARE bundled (readability, not writability, is the test)."""
    from .ssh_config_utils import resolve_ssh_config_files
    root = _ssh_config_root(main_path)
    tree: Dict[str, str] = {}
    skipped: List[str] = []
    try:
        files = resolve_ssh_config_files(main_path)
    except Exception:
        files = [main_path] if os.path.exists(main_path) else []
    for f in files:
        af = os.path.abspath(f)
        if not _is_under(af, root) or not _is_owned_config_file(af):
            if af not in skipped:
                skipped.append(af)
            continue
        try:
            with open(af, encoding='utf-8') as fh:
                # Keyed with '/' whatever the OS, so a restore elsewhere splits it into dirs.
                tree[os.path.relpath(af, root).replace(os.sep, '/')] = fh.read()
        except OSError:
            if af not in skipped:
                skipped.append(af)
    return tree, skipped


def _existing_host_stanzas(main_path: str):
    """``(patterns, block_lines)`` of every Host stanza across the live config tree
    (Include-aware), in the order OpenSSH reads them."""
    from .ssh_config_utils import resolve_ssh_config_files
    try:
        files = resolve_ssh_config_files(main_path)
    except Exception:
        files = [main_path]
    for f in files:
        try:
            with open(f, encoding='utf-8') as fh:
                txt = fh.read()
        except OSError:
            continue
        for kind, patterns, blk in _iter_config_stanzas(txt):
            if kind == 'host' and patterns:
                yield patterns, blk


def _is_catch_all(pattern: str) -> bool:
    """A pattern every host name matches: ``*`` (or ``**``, ``?*``). ``???`` is not one: each
    ``?`` takes exactly one character, so it picks names by their length."""
    return '*' in pattern and pattern.count('?') <= 1 and not set(pattern) - set('*?')


def _targets(patterns: List[str], name: str) -> bool:
    """Whether a pattern list singles out *name*: it matches as OpenSSH matches it, exclusions
    included, by more than a catch-all such as ``*``. (Case is ignored for a match, not for an
    exclusion: when in doubt the user's rule counts.)"""
    if any(p.startswith('!') and _wildcard_covers(p[1:], name) for p in patterns):
        return False
    return any(
        not _is_catch_all(p) and _wildcard_covers(p.lower(), name.lower())
        for p in patterns if p and not p.startswith('!'))


def _match_targets(header: str, alias: str, hostname: str) -> bool:
    """Whether a ``Match`` line singles out the host *alias* (whose ``HostName`` is *hostname*)
    by ``host`` or ``originalhost``. Its other conditions are taken as met."""
    rest = _split_directive(header)[1]
    try:
        words = split_include_args(rest)
    except ValueError:
        words = rest.split()
    # "originalhost=web" is one word with the value inside it.
    words = [part for word in words for part in (
        word.split('=', 1) if re.match(r'!?(original)?host=', word, re.IGNORECASE) else [word])]
    targeted = False
    index = 0
    while index < len(words):
        criterion = words[index].lower()
        if criterion.lstrip('!') in ('all', 'canonical', 'final'):
            index += 1
            continue
        patterns = [p.strip() for p in (words[index + 1] if index + 1 < len(words) else '').split(',')]
        index += 2
        if criterion.lstrip('!') not in ('host', 'originalhost'):
            continue
        names = [alias] if criterion.endswith('originalhost') else [alias, hostname or alias]
        if criterion.startswith('!'):
            if all(_targets(patterns, name) for name in names):
                return False
        elif any(_targets(patterns, name) for name in names):
            targeted = True
        elif not any(map(_is_catch_all, patterns)) or all(
            any(p.startswith('!') and _wildcard_covers(p[1:], name) for p in patterns)
            for name in names
        ):
            return False
    return targeted


def _stanzas_beside_fragment(main_path: str, fragment_path: str):
    """``(file, kind, patterns, block_lines)`` of every stanza of the live config tree except
    those of the import fragment itself."""
    from .ssh_config_utils import resolve_ssh_config_files
    try:
        files = resolve_ssh_config_files(main_path)
    except Exception:
        files = [main_path]
    for f in files:
        if _same_path(f, fragment_path):
            continue
        try:
            with open(f, encoding='utf-8', newline='') as fh:
                txt = fh.read()
        except (OSError, UnicodeError):
            continue
        for kind, patterns, blk in _iter_config_stanzas(txt):
            yield f, kind, patterns, blk


def _existing_host_names(main_path: str) -> set:
    """All Host patterns already present across the live config tree (Include-aware), so merge
    dedup sees hosts that live in fragments, not just the main file."""
    names: set = set()
    for patterns, _blk in _existing_host_stanzas(main_path):
        names.update(patterns)
    return names


def _stanza_settings(block_lines: List[str]) -> Tuple[str, ...]:
    """A Host stanza's directives without its header, blank lines and comments, with the
    keyword lower-cased and runs of blanks collapsed, so layout alone never tells two apart."""
    settings = []
    for line in block_lines[1:]:
        keyword, rest = _split_directive(line)
        if keyword:
            settings.append(f"{keyword} {' '.join(rest.split())}")
    return tuple(settings)


def _jump_host_names(block_lines: List[str]) -> List[str]:
    """Host names a stanza connects through: each ``ProxyJump`` hop (``[user@]host[:port]``,
    ``ssh://`` form included) and each word of ``ProxyCommand``."""
    names: List[str] = []
    for line in block_lines[1:]:
        keyword, rest = _split_directive(line)
        if keyword == 'proxyjump':
            for hop in rest.split(','):
                hop = hop.strip()
                if hop.startswith('ssh://'):
                    hop = hop[len('ssh://'):].rstrip('/')
                hop = hop.rsplit('@', 1)[-1]
                hop = hop[1:].split(']', 1)[0] if hop.startswith('[') else hop.split(':', 1)[0]
                if hop:
                    names.append(hop)
        elif keyword == 'proxycommand':
            names.extend(rest.split())
    return names


def _merge_differences(imported_texts: List[str], existing: Dict[str, Tuple[str, ...]]
                       ) -> Tuple[List[str], List[Tuple[str, str]]]:
    """What a merge leaves to the target's own hosts, beyond the stanzas it drops.

    Returns ``(kept, routed)``: ``kept`` are backup hosts that were not imported because this
    machine has a host of that name **set up differently** (an identical one, as when restoring
    your own backup, is not a difference); ``routed`` pairs each imported host with a kept host
    its ``ProxyJump``/``ProxyCommand`` goes through, which is now this machine's version."""
    kept: List[str] = []
    imported_blocks: List[Tuple[List[str], List[str]]] = []
    for txt in imported_texts:
        for kind, patterns, blk in _iter_config_stanzas(txt or ''):
            if kind != 'host' or not patterns:
                continue
            concrete = [a for a in map(_importable_alias, patterns) if a]
            new_names = []
            for name in concrete:
                if name not in existing:
                    new_names.append(name)
                elif existing[name] != _stanza_settings(blk) and name not in kept:
                    kept.append(name)
            if new_names:
                imported_blocks.append((new_names, blk))
    routed: List[Tuple[str, str]] = []
    for new_names, blk in imported_blocks:
        for via in _jump_host_names(blk):
            if via in kept and (new_names[0], via) not in routed:
                routed.append((new_names[0], via))
    return kept, routed


def _select_new_host_blocks(imported_texts: List[str], existing_names: set,
                            accept=None) -> Tuple[str, int, List[List[str]]]:
    """From imported config text(s), pick the concrete Host stanzas that are genuinely new.

    Returns ``(new_block_text, dropped_nonhost, partial_collisions)``:
    - wildcard/negated ``Host`` stanzas, ``Match`` blocks and top-level globals are dropped
      (counted) — merge must never inject machine-wide SSH behavior from a backup;
    - a wildcard next to a concrete name (``Host web *``) is dropped (counted) the same way and
      the stanza is imported for the concrete name only;
    - a stanza whose names are all already present is skipped silently;
    - a stanza where only SOME names collide is imported for the new names and reported."""
    kept: List[str] = []
    dropped = 0
    collisions: List[List[str]] = []
    for txt in imported_texts:
        if not txt:
            continue
        for kind, patterns, blk in _iter_config_stanzas(txt):
            has_content = any(l.strip() and not l.strip().startswith('#') for l in blk)
            if kind != 'host' or not patterns:
                if has_content:
                    dropped += 1
                continue
            # Import a stanza for the concrete hosts it names, and only for those. A negation can
            # only narrow it (`Host prod !prod-db` keeps both); a wildcard widens it to hosts the
            # backup does not define — alone (Host *, Host prod-*, Host * !x) or next to a
            # concrete name (Host prod *) — so it is global-ish and never written.
            concrete = [a for a in map(_importable_alias, patterns) if a]
            negated = [p for p in patterns if p.startswith('!')]
            if not concrete or len(concrete) + len(negated) < len(patterns):
                dropped += 1
            present = [p for p in concrete if p in existing_names]
            new_names = [p for p in concrete if p not in existing_names]
            if new_names:
                # Always rebuild the Host header from the names that were checked (keep the body),
                # never copy it: shlex and OpenSSH do not tokenize alike (`x\<TAB>web`, `=web`),
                # so the original text may name hosts this check did not see.
                header = ' '.join(_quote_pattern(p) for p in new_names + negated)
                # Merge writes no fragment files, so an Include in the body can
                # only name files already on this machine (keys among them).
                body = [l for l in blk[1:] if _ssh_keyword(l) != 'include']
                stanza = '\n'.join([f"Host {header}"] + body).rstrip()
                if accept is not None and not accept(stanza):
                    dropped += 1
                    continue
                kept.append(stanza)
                if present:
                    # Partial collision: only the non-colliding names are imported — report it
                    # so the user knows some names were left to the existing hosts.
                    collisions.append(patterns)
            # else: every concrete name already exists -> skip silently (a full duplicate,
            # e.g. re-importing your own backup, is not a reportable collision)
    return ('\n\n'.join(kept), dropped, collisions)


def _loads_as_ssh_config(stanza: str) -> bool:
    """Whether the app's SSH config loader reads *stanza*.

    The loader is all-or-nothing: one block it refuses (``Host web x\\``,
    ``Host -x``, a NUL in a path) leaves the whole config unreadable, with
    every host gone from the app. A merged block must load like the others.
    """
    from .core.connections.ssh_config_loader import load_ssh_configuration
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(stanza + "\n")
            load_ssh_configuration(Path(path), isolated=False)
        return True
    except Exception as exc:
        logger.warning("Merge skipped a Host block the config loader refuses: %s", exc)
        return False


def _rewrite_include_line(line: str, source_root: Optional[str]) -> str:
    """Make one ``Include`` line portable for restore onto another machine/mode.

    - relative includes are kept (they resolve under the target config root, where the bundled
      fragments now live);
    - absolute includes UNDER the backup's source root become relative (fixes cross-mode restore,
      where the target root is not the home dir);
    - absolute includes OUTSIDE the source root were never bundled, so the line is commented out
      with a note instead of silently re-pointing at the target machine's system files."""
    keyword, rest = _split_directive(line)
    if keyword != 'include':
        return line
    try:
        patterns = split_include_args(rest)
    except ValueError:
        patterns = rest.split()
    if not patterns:
        return line
    new_patterns: List[str] = []
    foreign = False
    for p in patterns:
        pe = os.path.expanduser(os.path.expandvars(p))
        if not os.path.isabs(pe):
            new_patterns.append(p)
        elif source_root and _is_under(pe, source_root):
            new_patterns.append(os.path.relpath(pe, source_root).replace("\\", "/"))
        else:
            foreign = True
    indent = line[:len(line) - len(line.lstrip())]
    tail = '\n' if line.endswith('\n') else ''
    if foreign:
        return f"{indent}# sshPilot: Include not included in backup: {line.strip()}{tail}"
    return f"{indent}Include {' '.join(new_patterns)}{tail}"


def _rewrite_includes(text: str, source_root: Optional[str]) -> str:
    """Apply :func:`_rewrite_include_line` to every line of an imported config file."""
    return ''.join(_rewrite_include_line(line, source_root)
                   for line in split_config_lines(text, keepends=True))


def _without_port(cred, spec):
    """*spec* under the key used before saved passwords had a port, or ``None``."""
    from dataclasses import replace

    from .core.secrets.keys import split_password_key_host
    from .credential_model import credential_to_spec

    host, _port = split_password_key_host(cred.host or "")
    if cred.type == 'key' or not host or host == cred.host:
        return None
    return credential_to_spec(replace(cred, host=host))


class BackupManager:
    """Manages configuration backup and restore operations"""

    def __init__(self, config: Config, connection_manager=None, connection_store=None):
        self.config = config
        self.connection_manager = connection_manager
        # Optional daemon-owned connection-store port: an object exposing
        # ``snapshot_for_backup()``/``restore_connection_store(section, mode=...)``
        # (see ``ConnectionRepository``). Mirrors the ``connection_manager``
        # precedent above — decoupled and optional so non-daemon callers are
        # unaffected.
        self.connection_store = connection_store
        self.backup_dir = Path(get_config_dir()) / 'backups'
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.last_export_counts = {'credentials': 0, 'private_keys': 0}
        self.last_import_skipped_keys = 0   # existing keys left untouched on the last import
        self.last_import_skipped_credentials = 0  # secrets already present, left untouched
        # Non-fatal diagnostics from the last connection-store restore, if any.
        self.last_connection_store_warnings: List[SecretTransferMessage] = []
        # Structured presentation for the most recent failed transfer. Legacy
        # callers still receive their historical string tuple; daemon RPC uses
        # this value and never transports that rendered string.
        self.last_transfer_message: Optional[SecretTransferMessage] = None
        # False when the last restore targeted a backend that does not persist secrets
        # (the "agent"/don't-store backend), so the UI can say so instead of claiming success.
        self.last_import_secrets_persisted = True
        # SSH-config files skipped on the last export (outside the config root / not writable).
        self.last_export_skipped_config_files: List[str] = []
        # Referenced private-key files that didn't exist at export time (omitted from the backup).
        self.last_export_missing_key_files: List[str] = []
        # Credentials present in a legacy JSON import that this path does not restore (.spbk only).
        self.last_import_ignored_secrets = 0
        # Merge diagnostics: wildcard/Match/global stanzas dropped, and partial-name collisions.
        self.last_merge_dropped_globals = 0
        self.last_merge_collisions: List[List[str]] = []
        # Backup hosts left to this machine's differently-defined host of the same name, and
        # (imported host, kept host) pairs where an imported host now jumps through ours.
        self.last_merge_kept_hosts: List[str] = []
        self.last_merge_routed_hosts: List[Tuple[str, str]] = []
        # {'mirrored': n, 'failed': n} after an export that also mirrored secrets, else None.
        self.last_mirror_counts: Optional[Dict[str, int]] = None
        # Keys the restore in progress places in the key directory instead of their original
        # location: {_same_path_key(rebased original): new path}. Set per restore.
        self._key_relocations: Dict[str, str] = {}

    def get_ssh_config_path(self) -> str:
        """Get the current SSH config path based on mode"""
        if self.connection_manager:
            return getattr(self.connection_manager, 'ssh_config_path', '')
        
        # Fallback: determine from config
        use_isolated = self.config.get_setting('ssh.use_isolated_config', False)
        if use_isolated:
            return str(Path(get_config_dir()) / 'ssh_config')
        else:
            return str(Path(get_ssh_dir()) / 'config')

    def get_known_hosts_path(self) -> Optional[str]:
        """known_hosts path — **isolated mode only** (sshPilot's own file).

        In default mode this returns ``None`` so the user's GLOBAL ``~/.ssh/known_hosts`` is
        never backed up, replaced, merged, or otherwise touched: it is shared TOFU state used
        by all of the user's SSH tooling, not something sshPilot owns."""
        if self.connection_manager:
            if getattr(self.connection_manager, 'isolated_mode', False):
                return getattr(self.connection_manager, 'known_hosts_path', None)
            return None

        use_isolated = self.config.get_setting('ssh.use_isolated_config', False)
        if use_isolated:
            return str(known_hosts_path_for(True))
        return None

    def _current_isolated_mode(self) -> bool:
        """Return the mode that restore targets should keep using after import."""
        if self.connection_manager:
            return bool(getattr(self.connection_manager, 'isolated_mode', False))
        return bool(self.config.get_setting('ssh.use_isolated_config', False))

    def _app_config_for_restore(self, app_config: Dict[str, Any]) -> Dict[str, Any]:
        """Copy imported app settings while preserving machine-specific local settings: the SSH
        operation mode and the secret-storage backend selection.

        The ``secrets`` subtree (backend choice + absolute vault paths like
        ``keepassxc.database`` / ``bitwarden.profile``) is specific to *this* machine. Importing
        the source machine's values would point the selected backend at a file that doesn't exist
        here, silently disabling all secret save/autofill — so we always keep the local values."""
        restored = dict(app_config)
        ssh_settings = restored.get('ssh')
        if isinstance(ssh_settings, dict):
            ssh_settings = dict(ssh_settings)
        else:
            ssh_settings = {}
        ssh_settings['use_isolated_config'] = self._current_isolated_mode()
        restored['ssh'] = ssh_settings

        # Keep the local secret-storage selection; never import the source machine's.
        local_secrets = None
        try:
            local_secrets = self.config.config_data.get('secrets')
        except Exception:
            local_secrets = None
        if isinstance(local_secrets, dict):
            restored['secrets'] = dict(local_secrets)
        else:
            restored.pop('secrets', None)   # revert to defaults rather than the source's paths

        # Same rule for this machine's runtime state: never take the source's
        # (its sessions died with its daemon), never lose the local one — a
        # full-file restore writes this dict out whole, so the running app's
        # own session list has to survive it. Backups written before the export
        # side started dropping these still carry the source's values.
        restored = _without_machine_local_settings(restored)
        try:
            local_config = self.config.config_data
        except Exception:
            local_config = None
        if isinstance(local_config, dict):
            for section, key in MACHINE_LOCAL_SETTINGS:
                local_section = local_config.get(section)
                if not isinstance(local_section, dict) or key not in local_section:
                    continue
                merged = dict(restored.get(section) or {})
                merged[key] = local_section[key]
                restored[section] = merged
        return restored

    @staticmethod
    def normalize_backup_options(options: Optional[Dict[str, Any]] = None) -> Dict[str, bool]:
        """Return a complete, boolean option map for export/restore categories."""
        merged = dict(DEFAULT_BACKUP_OPTIONS)
        if options:
            for key in BACKUP_OPTION_KEYS:
                if key in options:
                    merged[key] = bool(options[key])
        return merged

    def _build_export_data(self, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The config payload (ssh_config + known_hosts + app_config + metadata) shared by the
        legacy JSON export and the ``.spbk`` backup."""
        options = self.normalize_backup_options(options)
        export_data = {
            'version': BACKUP_VERSION,
            'export_date': datetime.now().isoformat(),
            'platform': 'flatpak' if is_flatpak() else os.name,
            'config_version': CONFIG_VERSION,
            'backup_options': options,
            # Home dir at export time, so restore can rebase key/config paths onto this machine.
            'source_home': _current_home(),
        }

        # Export SSH configuration mode
        use_isolated = self.config.get_setting('ssh.use_isolated_config', False)
        export_data['isolated_mode'] = bool(use_isolated)

        # Export SSH config file
        ssh_config_path = self.get_ssh_config_path()
        if not options['ssh_config']:
            export_data['ssh_config'] = ''
        elif ssh_config_path and os.path.exists(ssh_config_path):
            try:
                with open(ssh_config_path, encoding='utf-8') as f:
                    export_data['ssh_config'] = f.read()
                logger.info(f"Exported SSH config from {ssh_config_path}")
            except Exception as e:
                logger.warning(f"Could not read SSH config: {e}")
                export_data['ssh_config'] = ''
        else:
            export_data['ssh_config'] = ''
            logger.warning(f"SSH config not found at {ssh_config_path}")

        # Capture the whole Include-resolved tree (main + user-owned fragments), so hosts that
        # live in Include'd files are backed up too — not silently dropped. Keyed relative to the
        # config root, so restore can rebase onto a different machine. ``ssh_config`` (main text)
        # stays for readers that predate this field.
        export_data['ssh_config_files'] = {}
        export_data['ssh_config_main_rel'] = ''
        export_data['ssh_config_root'] = ''
        self.last_export_skipped_config_files = []
        if options['ssh_config'] and ssh_config_path and os.path.exists(ssh_config_path):
            tree, skipped = _gather_ssh_config_tree(ssh_config_path)
            export_data['ssh_config_files'] = tree
            export_data['ssh_config_main_rel'] = os.path.relpath(
                os.path.abspath(ssh_config_path), _ssh_config_root(ssh_config_path)
            ).replace(os.sep, '/')
            # Absolute source root, so restore can make absolute Include lines relative.
            export_data['ssh_config_root'] = _ssh_config_root(ssh_config_path)
            self.last_export_skipped_config_files = skipped
            if skipped:
                logger.warning("Excluded %d SSH config file(s) outside your control from the "
                               "backup: %s", len(skipped), ", ".join(skipped))

        # Export known_hosts — isolated mode only. get_known_hosts_path() returns None in
        # default mode, so the user's global ~/.ssh/known_hosts is never put into a backup.
        known_hosts_path = self.get_known_hosts_path()
        if not options['known_hosts']:
            export_data['known_hosts'] = None
        elif known_hosts_path and os.path.exists(known_hosts_path):
            try:
                with open(known_hosts_path, encoding='utf-8') as f:
                    export_data['known_hosts'] = f.read()
                logger.info(f"Exported known_hosts from {known_hosts_path}")
            except Exception as e:
                logger.warning(f"Could not read known_hosts: {e}")
                export_data['known_hosts'] = None
        else:
            export_data['known_hosts'] = None

        # Export app configuration
        config_file = Path(get_config_dir()) / 'config.json'
        if not options['app_settings']:
            export_data['app_config'] = {}
        elif config_file.exists():
            try:
                with open(config_file, encoding='utf-8') as f:
                    export_data['app_config'] = _without_machine_local_settings(
                        json.load(f))
                logger.info(f"Exported app config from {config_file}")
            except Exception as e:
                logger.warning(f"Could not read app config: {e}")
                export_data['app_config'] = self.config.get_default_config()
        else:
            export_data['app_config'] = self.config.get_default_config()
            logger.warning("App config not found, using defaults")

        # Export the authoritative, portable connection-store state (non-SSH
        # connections, groups, membership, root order, safe metadata) — never
        # a raw copy of connections.json, and gated by the same option that
        # already controls the (now-stale, post-migration) app_config groups/
        # metadata sections.
        #
        # Unlike the SSH-config/known_hosts/app_config reads above, a failure
        # here is NOT caught-and-continued: this is the authoritative record
        # of non-SSH connections/groups/membership, and a backup that quietly
        # omits it would report success while silently missing that state.
        # Every caller of this method (export_configuration, export_backup,
        # export_to_backend) already wraps it in a try/except that converts
        # an exception into a clean (False, error) / FAILED result.
        if options['app_settings'] and self.connection_store is not None:
            export_data['connection_store'] = self.connection_store.snapshot_for_backup()

        return export_data

    def export_configuration(self, export_path: str) -> Tuple[bool, Optional[str]]:
        """Export all configuration to a plain JSON file (legacy format; no secrets)."""
        try:
            from sshpilot.core.import_export import atomic_write_json

            export_data = self._build_export_data()
            export_path = os.path.expanduser(export_path)
            atomic_write_json(export_path, export_data)
            logger.info(f"Configuration exported successfully to {export_path}")
            return True, None
        except Exception as e:
            error_msg = f"Failed to export configuration: {e}"
            logger.error(error_msg)
            return False, error_msg

    def plan_configuration_import(self, import_data: Dict[str, Any], *, mode: str = 'merge'):
        """Dry-run import plan via core.import_export (no GTK, no mutation)."""
        from sshpilot.core.import_export import MergeStrategy, plan_import

        strategy = {
            'replace': MergeStrategy.REPLACE,
            'merge': MergeStrategy.MERGE,
            'skip': MergeStrategy.SKIP,
        }.get(mode, MergeStrategy.MERGE)
        return plan_import(import_data, strategy=strategy, include_secrets=False)

    def _gather_credentials(self, connections) -> List[Dict[str, Any]]:
        """Serialized credentials (password/sudo/key passphrase) for the given connections —
        only their secrets, no enumerated orphans."""
        out: List[Dict[str, Any]] = []
        # Secrets not tied to one connection (login profiles) come from the
        # connection store, which owns them.
        extra = getattr(self.connection_store, 'backup_credentials', None)
        if callable(extra):
            try:
                out.extend(extra())
            except Exception:
                logger.warning("Gathering login profile credentials for backup failed",
                               exc_info=True)
        if not connections:
            return out
        try:
            from .credential_manager import CredentialManager
            creds = CredentialManager(list(connections)).list_credentials(include_orphans=False)
        except Exception:
            logger.warning("Gathering credentials for backup failed", exc_info=True)
            return out
        for c in creds:
            if c.secret is None:
                continue
            out.append({'id': c.id, 'type': c.type, 'host': c.host,
                        'username': c.username, 'secret': c.secret, 'metadata': c.metadata})
        return out

    def _connection_key_paths(self, connections) -> List[str]:
        paths: List[str] = []
        seen: set = set()
        for conn in connections or []:
            for attr in ('keyfile', 'identity_files', 'resolved_identity_files'):
                value = getattr(conn, attr, None)
                if isinstance(value, (list, tuple)):
                    candidates = value
                else:
                    candidates = [value]
                for candidate in candidates:
                    if not candidate:
                        continue
                    path = os.path.expanduser(str(candidate))
                    # ``C:/Users/me/.ssh/id`` and ``~\.ssh\id`` are one file on Windows.
                    if path and _same_path_key(path) not in seen:
                        seen.add(_same_path_key(path))
                        paths.append(path)
        return paths

    def _gather_private_keys(self, connections) -> List[Dict[str, Any]]:
        """Serialize selected connections' private key files and matching .pub files."""
        out: List[Dict[str, Any]] = []
        missing: List[str] = []
        for key_path in self._connection_key_paths(connections):
            try:
                if not os.path.isfile(key_path):
                    # A referenced key file is gone — record it so export can warn rather than
                    # silently ship a backup with fewer keys than the user expects.
                    missing.append(key_path)
                    continue
                # Bounded: an IdentityFile can name any file (a merged
                # backup's host can point at a huge one), read whole before.
                with open(key_path, 'rb') as f:
                    private_raw = f.read(_MAX_KEY_FILE_BYTES + 1)
                if len(private_raw) > _MAX_KEY_FILE_BYTES:
                    logger.warning("Not backing up %s: too large to be a key", key_path)
                    continue
                stat = os.stat(key_path)
                item: Dict[str, Any] = {
                    'path': key_path,
                    'mode': stat.st_mode & 0o777,
                    'content_b64': base64.b64encode(private_raw).decode('ascii'),
                }
                public_path = f"{key_path}.pub"
                if os.path.isfile(public_path):
                    with open(public_path, 'rb') as f:
                        public_raw = f.read(_MAX_KEY_FILE_BYTES + 1)
                    if len(public_raw) <= _MAX_KEY_FILE_BYTES:
                        item['public_path'] = public_path
                        item['public_content_b64'] = base64.b64encode(public_raw).decode('ascii')
                        item['public_mode'] = os.stat(public_path).st_mode & 0o777
                out.append(item)
            except Exception:
                logger.warning("Failed to include private key in backup: %s", key_path,
                               exc_info=True)
        self.last_export_missing_key_files = missing
        if missing:
            logger.warning("Export: %d referenced key file(s) not found and omitted: %s",
                           len(missing), ", ".join(missing))
        return out

    def _build_manifest(self, connections, options: Optional[Dict[str, Any]] = None
                        ) -> Dict[str, Any]:
        """The full backup manifest (config + selected credentials + private keys) — the transport-
        independent payload shared by the ``.spbk`` file and the Bitwarden-note destinations. Also
        updates ``last_export_counts``."""
        options = self.normalize_backup_options(options)
        manifest = self._build_export_data(options)
        manifest['format'] = 'spbk'
        manifest['credentials'] = (
            self._gather_credentials(connections) if options['secrets'] else [])
        manifest['private_keys'] = (
            self._gather_private_keys(connections) if options['private_keys'] else [])
        self.last_export_counts = {
            'credentials': len(manifest['credentials']),
            'private_keys': len(manifest['private_keys']),
        }
        return manifest

    def export_backup(self, export_path: str, *, connections=None,
                      passphrase: Optional[str] = None,
                      options: Optional[Dict[str, Any]] = None) -> Tuple[bool, Optional[str]]:
        """Export a ``.spbk`` backup with user-selected config and secret categories."""
        self.last_transfer_message = None
        try:
            from .backup_archive import write_spbk
            manifest = self._build_manifest(connections, options)
            write_spbk(os.path.expanduser(export_path), manifest, passphrase or None)
            logger.info("Backup exported to %s (%d credential(s), %d private key(s), encrypted=%s)",
                        export_path, len(manifest['credentials']),
                        len(manifest['private_keys']), bool(passphrase))
            return True, None
        except Exception as e:
            error_msg = f"Failed to export backup: {e}"
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.BACKUP_EXPORT_FAILED,
                diagnostic=str(e),
            )
            logger.error(error_msg)
            return False, error_msg

    def export_to_backend(self, backend, *, connections=None,
                          passphrase: Optional[str] = None,
                          options: Optional[Dict[str, Any]] = None,
                          mirror_to=None, mirror_scope=contextlib.nullcontext):
        """Build the manifest and hand it to a ``BackupBackend`` (file or Bitwarden). Returns the
        backend's ``BackupEntry``; the backend raises on failure (e.g. ``BackupTooLargeForNote``),
        which the caller surfaces.

        When ``mirror_to`` (a secret ``SecretBackend``) is given and secrets are included, the
        manifest's credentials are ALSO copied into it as normal entries (login items), recorded
        in ``last_mirror_counts`` — the "mirror secrets" option for a Bitwarden export. The
        copying runs inside ``mirror_scope()``: it takes seconds per credential, so the daemon
        uses this to let go of its lock meanwhile."""
        self.last_mirror_counts = None
        manifest = self._build_manifest(connections, options)
        entry = backend.export(manifest, passphrase=passphrase or None)
        logger.info("Backup exported via %s backend (%d credential(s), %d private key(s))",
                    getattr(backend, 'name', '?'),
                    len(manifest.get('credentials') or []),
                    len(manifest.get('private_keys') or []))
        if mirror_to is not None and self.normalize_backup_options(options)['secrets']:
            with mirror_scope():
                mirrored, failed = self.mirror_credentials_to_backend(manifest, mirror_to)
            self.last_mirror_counts = {'mirrored': mirrored, 'failed': failed}
        return entry

    def mirror_credentials_to_backend(self, manifest: Dict[str, Any], backend
                                      ) -> Tuple[int, int]:
        """Copy the manifest's credentials into ``backend`` as normal entries (updates existing) —
        the same ``Credential`` → ``credential_to_spec`` → ``store`` path as
        :meth:`_restore_credentials`, but targeting a specific backend. Returns
        ``(mirrored, failed)``."""
        from .credential_model import Credential, credential_to_spec
        mirrored = failed = 0
        for c in manifest.get('credentials') or []:
            secret = c.get('secret')
            if secret is None:
                continue
            try:
                cred = Credential(
                    id=c.get('id', ''), type=c.get('type', ''),
                    host=c.get('host'), username=c.get('username'),
                    secret=secret, metadata=dict(c.get('metadata') or {}))
                if backend.store(credential_to_spec(cred), secret):
                    mirrored += 1
                else:
                    failed += 1
            except Exception:
                logger.warning("Failed to mirror a credential to the target backend",
                               exc_info=True)
                failed += 1
        return mirrored, failed

    def import_from_backend(self, backend, entry, *, mode: str = 'replace',
                            create_backup: bool = True,
                            restore_options: Optional[Dict[str, Any]] = None,
                            passphrase: Optional[str] = None
                            ) -> Tuple[bool, Optional[str], int, int]:
        """Read a manifest from a ``BackupBackend`` and apply it via ``apply_imported_manifest``."""
        manifest = backend.read(entry, passphrase=passphrase or None)
        return self.apply_imported_manifest(
            manifest, mode=mode, create_backup=create_backup, restore_options=restore_options)

    def import_configuration(
        self, 
        import_path: str, 
        mode: str = 'replace',
        create_backup: bool = True
    ) -> Tuple[bool, Optional[str]]:
        """
        Import configuration from a JSON file
        
        Args:
            import_path: Path to the import file
            mode: 'replace' or 'merge'
            create_backup: Whether to create a backup before importing
            
        Returns:
            Tuple of (success, error_message)
        """
        self.last_transfer_message = None
        try:
            # Validate import file
            import_path = os.path.expanduser(import_path)
            if not os.path.exists(import_path):
                self.last_transfer_message = _transfer_message(
                    SecretTransferMessageCode.BACKUP_FILE_NOT_FOUND,
                    parameters={"source": import_path},
                )
                return False, f"Import file not found: {import_path}"

            # Load import data
            try:
                with open(import_path, encoding='utf-8') as f:
                    import_data = json.load(f)
            except json.JSONDecodeError as e:
                self.last_transfer_message = _transfer_message(
                    SecretTransferMessageCode.INVALID_JSON_FILE,
                    diagnostic=str(e),
                )
                return False, f"Invalid JSON file: {e}"

            # The legacy JSON path restores config only. Record any embedded secrets/keys it will
            # NOT restore, so the UI can tell the user to use an encrypted .spbk backup instead of
            # silently dropping them.
            if isinstance(import_data, dict):
                self.last_import_ignored_secrets = (
                    len(import_data.get('credentials') or [])
                    + len(import_data.get('private_keys') or []))
                if self.last_import_ignored_secrets:
                    logger.warning(
                        "Legacy JSON import contains %d secret/key entr(ies) that this format "
                        "does not restore; use an encrypted .spbk backup to include them",
                        self.last_import_ignored_secrets)

            return self._apply_parsed(import_data, mode, create_backup)

        except Exception as e:
            error_msg = f"Failed to import configuration: {e}"
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.CONFIGURATION_IMPORT_FAILED,
                diagnostic=str(e),
            )
            logger.error(error_msg)
            return False, error_msg

    def _restore_options_for_manifest(
        self,
        manifest: Dict[str, Any],
        restore_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, bool]:
        included = self.normalize_backup_options(manifest.get('backup_options'))
        # Legacy JSON/SPBK files predate option metadata; their config sections mean "included".
        if 'backup_options' not in manifest:
            included['app_settings'] = 'app_config' in manifest
            included['ssh_config'] = bool(manifest.get('ssh_config'))
            included['known_hosts'] = bool(manifest.get('known_hosts'))
            included['secrets'] = bool(manifest.get('credentials'))
            included['private_keys'] = bool(manifest.get('private_keys'))
        requested = dict(DEFAULT_RESTORE_OPTIONS)
        if restore_options:
            for key in BACKUP_OPTION_KEYS:
                if key in restore_options:
                    requested[key] = bool(restore_options[key])
        return {key: included[key] and requested[key] for key in BACKUP_OPTION_KEYS}

    def _apply_parsed(self, import_data: Dict[str, Any], mode: str,
                      create_backup: bool,
                      restore_options: Optional[Dict[str, Any]] = None) -> Tuple[bool, Optional[str]]:
        """Validate, auto-backup, then apply a parsed config payload (replace/merge) and reload.
        Shared by JSON import and ``.spbk`` restore."""
        is_valid, validation_error = self._validate_import_data(import_data)
        if not is_valid:
            return False, validation_error
        effective_options = self._restore_options_for_manifest(import_data, restore_options)

        if create_backup:
            backup_path = self._create_auto_backup()
            if backup_path:
                logger.info(f"Created automatic backup at {backup_path}")

        # What the store held before this import: a merge leaves all of it
        # as it is. Taken before the SSH config is written, because the
        # store reloads that config when it restores.
        preexisting = None
        if mode == 'merge' and self.connection_store is not None:
            try:
                preexisting = self.connection_store.snapshot_for_backup() or None
            except Exception as e:
                logger.error(f"Could not read the connection store before merging: {e}")
                if (
                    effective_options['app_settings']
                    and import_data.get('connection_store') is not None
                ):
                    self.last_transfer_message = _transfer_message(
                        SecretTransferMessageCode.CONNECTION_STORE_RESTORE_FAILED,
                        diagnostic=str(e),
                    )
                    return False, f"Could not read the current connections: {e}"

        if mode == 'replace':
            success, error = self._import_replace(import_data, effective_options)
        elif mode == 'merge':
            success, error = self._import_merge(
                import_data, effective_options, preexisting=preexisting)
        else:
            return False, f"Invalid import mode: {mode}"

        self.last_connection_store_warnings = []
        if (
            success
            and effective_options['app_settings']
            and self.connection_store is not None
        ):
            section = import_data.get('connection_store')
            if section is not None:
                section = self._rebase_login_profiles(
                    section, import_data,
                    config_restored=bool(effective_options['ssh_config']),
                )
                try:
                    if preexisting is not None:
                        result = self.connection_store.restore_connection_store(
                            section, mode=mode, preexisting=preexisting
                        )
                    else:
                        result = self.connection_store.restore_connection_store(
                            section, mode=mode
                        )
                    self.last_connection_store_warnings = list(result.warnings)
                except Exception as e:
                    # A *present, valid-shaped* connection_store section that
                    # fails to restore is an operational failure, not a
                    # compatibility no-op — this is the authoritative record
                    # of non-SSH connections/groups/membership, so the import
                    # must not report ordinary success while silently
                    # dropping it. (An unsupported-version section is not an
                    # exception at all: restore_connection_store() returns a
                    # normal result with a warning for that case, handled
                    # above like any other non-fatal warning — this branch is
                    # only reached for a genuine restore failure.)
                    logger.error(f"Failed to restore connection store: {e}")
                    success = False
                    error = f"Could not restore non-SSH connections/groups/metadata: {e}"
                    self.last_transfer_message = _transfer_message(
                        SecretTransferMessageCode.CONNECTION_STORE_RESTORE_FAILED,
                        diagnostic=str(e),
                    )
                    self.last_connection_store_warnings = []

        if success and self.connection_manager:
            try:
                self.connection_manager.load_ssh_config()
            except Exception as e:
                logger.warning(f"Failed to reload SSH config: {e}")
        return success, error

    def _restore_credentials(self, manifest: Dict[str, Any]) -> int:
        """Re-store the manifest's credentials into the selected secret backend. Returns the
        number newly stored. Each is written via the same path normal saves use.

        **Non-destructive, like private-key restore:** a secret that already exists in the
        selected backend is left untouched (never clobbered) and counted in
        ``last_import_skipped_credentials`` — so re-importing an old backup can't silently
        revert a password the user has since rotated."""
        self.last_import_skipped_credentials = 0
        creds = manifest.get('credentials') or []
        if not creds:
            return 0
        try:
            from .secret_storage import (
                get_secret_manager,
                key_path_lookup_candidates,
                normalize_key_path_for_storage,
                passphrase_spec,
            )
            from .credential_model import Credential, credential_to_spec
        except Exception:
            logger.warning("Credential restore unavailable", exc_info=True)
            return 0
        mgr = get_secret_manager()
        # The "agent" backend's store() returns True but writes nothing. Don't call it and then
        # report phantom successes — surface the truth so the user can pick a real backend.
        try:
            persists = mgr.persists_secrets()
        except Exception:
            persists = True
        self.last_import_secrets_persisted = persists
        if not persists:
            logger.warning(
                "Selected secret backend does not persist secrets (agent); "
                "%d credential(s) were NOT restored", len(creds))
            return 0
        restored = 0
        skipped = 0
        stored_now: set = set()
        source_home = manifest.get('source_home')
        target_home = _current_home()
        for c in creds:
            try:
                secret = c.get('secret')
                if secret is None:
                    continue
                cred = Credential(
                    id=c.get('id', ''), type=c.get('type', ''),
                    host=c.get('host'), username=c.get('username'),
                    secret=secret, metadata=dict(c.get('metadata') or {}))
                # A key passphrase is filed under the key's absolute path — rebase it onto this
                # machine's home so it matches the re-homed key file (and how connections look it
                # up). Password/sudo creds key on host+user and are left alone.
                if cred.type == 'key':
                    old_path = cred.metadata.get('key_path') or cred.id
                    new_path = _rebase_home_path(old_path, source_home, target_home)
                    new_path = self._key_relocations.get(_same_path_key(new_path), new_path)
                    if new_path != old_path:
                        cred.metadata['key_path'] = new_path
                        cred.id = new_path
                    if any(
                        self._secret_already_present(mgr, passphrase_spec(account))
                        for account in key_path_lookup_candidates(new_path)
                    ):
                        skipped += 1
                        continue
                    # Filed as the app files it ("~/.ssh/id"): under the full
                    # path it was a second copy of one already saved.
                    cred.metadata['key_path'] = normalize_key_path_for_storage(new_path)
                spec = credential_to_spec(cred)
                # Never overwrite a secret that already exists in the selected backend.
                # Nor one saved under its old key, without the port: the new
                # key is read first, so it would replace that password.
                old_spec = _without_port(cred, spec)
                if self._secret_already_present(mgr, spec) or (
                    old_spec is not None
                    and old_spec.keyring_account not in stored_now
                    and self._secret_already_present(mgr, old_spec)
                ):
                    skipped += 1
                    continue
                if mgr.store(spec, secret):
                    restored += 1
                    stored_now.add(spec.keyring_account)
            except Exception:
                logger.warning("Failed to restore a credential", exc_info=True)
        self.last_import_skipped_credentials = skipped
        return restored

    @staticmethod
    def _secret_already_present(mgr, spec) -> bool:
        """True if the selected backend already holds a secret for ``spec`` (so restore leaves
        it alone). Best-effort: if the manager has no per-selection ``lookup`` we treat it as
        absent and let the store proceed."""
        lookup = getattr(mgr, 'lookup', None)
        if not callable(lookup):
            return False
        try:
            return lookup(spec) is not None
        except Exception:
            return False

    def _key_roots(self) -> List[str]:
        """The key stores sshPilot manages: ``~/.ssh``, and in isolated mode the app config dir."""
        roots = [str(get_ssh_dir())]
        if self._current_isolated_mode():
            roots.append(str(get_config_dir()))
        return roots

    def _is_key_restore_target(self, path: str) -> bool:
        """True if a backup may create a key file at *path*: inside a key store sshPilot manages
        (``~/.ssh``; in isolated mode also the app config dir), symlinks resolved, and not under
        a name OpenSSH or the app reserves for something else."""
        roots = self._key_roots()
        real = os.path.realpath(path)
        # The client config (default and isolated main file) restores through its own path.
        if os.path.basename(real).lower() in _RESERVED_SSH_FILENAMES | {'config', 'ssh_config'}:
            return False
        return any(
            real != root and _is_under(real, root)
            for root in (os.path.realpath(str(r)) for r in roots)
        )

    @staticmethod
    def _rebased_key_path(item: Dict[str, Any], source_home: Optional[str],
                          target_home: str) -> str:
        """Where a backed-up key lived, mapped onto this machine's home."""
        return _rebase_home_path(
            os.path.expanduser(str(item.get('path') or '')), source_home, target_home)

    def _plan_key_relocations(self, manifest: Dict[str, Any]) -> Dict[str, str]:
        """Choose a place in the key directory for each backed-up key whose own location restore
        may not write to (``~/keys/id`` from another machine, ``D:\\keys\\id`` on Linux).

        Such a key keeps its file name; a different file already using that name gets the key a
        numbered name instead, and an identical copy is reused. A key that already exists at its
        original location is left there and keeps being used. Returns
        ``{_same_path_key(original): new path}``."""
        relocations: Dict[str, str] = {}
        claimed: set = set()
        key_dir = str(get_ssh_dir())
        source_home = manifest.get('source_home')
        target_home = _current_home()
        for item in manifest.get('private_keys') or []:
            try:
                path = self._rebased_key_path(item, source_home, target_home)
                raw = item.get('content_b64')
                # Only a key from outside every key store moves; one inside that is refused (a
                # reserved name, a symlink out) stays refused.
                if not path or not raw or os.path.lexists(path) or any(
                        _is_under(os.path.abspath(path), os.path.abspath(root))
                        for root in self._key_roots()):
                    continue
                content = base64.b64decode(raw.encode('ascii'))
                if not _is_key_material(content):
                    continue
                # The source's own separator, whichever OS wrote the backup.
                name = path.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
                stem = name if name and not name.startswith('.') else 'restored_key'
                if stem.lower() in _RESERVED_SSH_FILENAMES | {'config', 'ssh_config'}:
                    stem = f'restored_{stem}'
                for n in range(1, 100):
                    candidate = os.path.join(key_dir, stem if n == 1 else f'{stem}-{n}')
                    if _same_path_key(candidate) in claimed:
                        continue
                    if os.path.exists(candidate) or os.path.exists(f'{candidate}.pub'):
                        try:
                            with open(candidate, 'rb') as f:
                                if f.read() != content:
                                    continue
                        except OSError:
                            continue
                    if not self._is_key_restore_target(candidate):
                        break
                    relocations[_same_path_key(path)] = candidate
                    claimed.add(_same_path_key(candidate))
                    logger.info("Restoring key %s to %s (its own location is outside the key "
                                "directory)", path, candidate)
                    break
            except Exception:
                logger.warning("Could not place a backed-up key", exc_info=True)
        return relocations

    def _rebase_config_text(self, text: str, source_home: Optional[str],
                            target_home: str) -> str:
        """Home-rebase restored SSH config text and point it at relocated keys."""
        return _relocate_key_paths_in_text(
            _rebase_home_in_text(text, source_home, target_home), self._key_relocations)

    def _rebase_login_profiles(
        self, section: Any, import_data: Dict[str, Any], *, config_restored: bool
    ) -> Any:
        """*section* with its login profiles' paths moved like the SSH config's.

        A profile and the hosts linked to it name the same files, so both
        go through the same rewrite. A link's record of its Host block was
        taken under the source home; with *config_restored* that block came
        along, rewritten, and the record is dropped so that the profile is
        applied afresh instead of the rewrite being read as a manual edit."""
        profiles = section.get('login_profiles') if isinstance(section, dict) else None
        entries = profiles.get('profiles') if isinstance(profiles, dict) else None
        source_home = import_data.get('source_home')
        target_home = _current_home()
        if not isinstance(entries, dict) or not (
            self._key_relocations or (source_home and source_home != target_home)
        ):
            return section

        def moved(directive: str, value: Any) -> Any:
            if not isinstance(value, str) or not value or '\n' in value:
                return value
            line = self._rebase_config_text(
                f'{directive} {ssh_config_token(value)}', source_home, target_home)
            return decode_ssh_config_token(line.split(' ', 1)[1])

        def moved_profile(profile: Any) -> Any:
            if not isinstance(profile, dict):
                return profile
            out = dict(profile)
            for field, directive in (('identity_files', 'IdentityFile'),
                                     ('certificate_files', 'CertificateFile')):
                if isinstance(out.get(field), list):
                    out[field] = [moved(directive, path) for path in out[field]]
            for field, directive in (('identity_agent', 'IdentityAgent'),
                                     ('pkcs11_provider', 'PKCS11Provider'),
                                     ('security_key_provider', 'SecurityKeyProvider')):
                if field in out:
                    out[field] = moved(directive, out[field])
            if isinstance(out.get('extra_ssh_config'), str):
                out['extra_ssh_config'] = self._rebase_config_text(
                    out['extra_ssh_config'], source_home, target_home)
            return out

        def fresh_link(entry: Any) -> Any:
            values = entry.get('values') if isinstance(entry, dict) else None
            link = values.get('login_profile') if isinstance(values, dict) else None
            if not isinstance(link, dict):
                return entry
            return {**entry, 'values': {**values, 'login_profile': {**link, 'applied': ''}}}

        section = {**section, 'login_profiles': {
            **profiles, 'profiles': {k: moved_profile(v) for k, v in entries.items()},
        }}
        if config_restored and isinstance(section.get('metadata'), list):
            section['metadata'] = [fresh_link(entry) for entry in section['metadata']]
        return section

    def _restore_private_keys(self, manifest: Dict[str, Any]) -> Tuple[int, int]:
        """Restore private keys embedded in a backup to their original paths.

        **Data loss is the red line:** an existing private (or public) key file at the target
        path is NEVER overwritten — regardless of replace/merge mode. We prefer a partial
        import over destroying a key the user already has. Returns
        ``(written, skipped_existing)`` — ``written`` new keys placed, ``skipped_existing``
        left untouched because a file was already there.

        The paths and bytes are backup data, so they only decide *which key* is restored: an
        entry that points outside the key directories or is not key material is refused —
        anywhere else a new file is a startup script, a plugin, an autostart entry.
        """
        written = 0
        skipped = 0
        source_home = manifest.get('source_home')
        target_home = _current_home()
        for item in manifest.get('private_keys') or []:
            try:
                # Rebase the source machine's home onto this one so a laptop backup lands in
                # /home/<me>/.ssh instead of a non-existent /home/<them>/.ssh.
                path = self._rebased_key_path(item, source_home, target_home)
                raw = item.get('content_b64')
                if not path or not raw:
                    continue
                # A key whose own location is out of bounds goes where the plan put it.
                path = self._key_relocations.get(_same_path_key(path), path)
                # NEVER overwrite an existing private key — leave it exactly as it is.
                if os.path.exists(path):
                    logger.info("Private key already exists; leaving it untouched: %s", path)
                    skipped += 1
                    continue
                content = base64.b64decode(raw.encode('ascii'))
                if not self._is_key_restore_target(path) or not _is_key_material(content):
                    logger.warning("Skipping unsafe private key restore: %s", path)
                    continue
                os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
                # Owner-only from creation: written under the umask and
                # tightened afterwards, another user could open it in between
                # and keep reading through that descriptor. O_EXCL keeps the
                # never-overwrite rule even if the file appeared meanwhile.
                fd = os.open(
                    path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0),
                    0o600,
                )
                with os.fdopen(fd, 'wb') as f:
                    f.write(content)
                private_mode = int(item.get('mode') or 0o600) & 0o777
                # Private keys must never be restored with group/other access.
                # On Windows OpenSSH checks the ACL, not mode bits.
                chmod_private(path, (private_mode & 0o600) or 0o600)

                # The matching .pub: also never overwrite an existing file. It sits next to its
                # key (where export read it), whatever the backup's 'public_path' says, and is
                # never executable.
                public_path = f"{path}.pub"
                public_raw = item.get('public_content_b64')
                if public_raw and not os.path.exists(public_path):
                    public_content = base64.b64decode(public_raw.encode('ascii'))
                    if self._is_key_restore_target(public_path) \
                            and _is_key_material(public_content):
                        with open(public_path, 'wb') as f:
                            f.write(public_content)
                        public_mode = int(item.get('public_mode') or 0o644)
                        os.chmod(public_path, (public_mode & 0o644) or 0o644)
                    else:
                        logger.warning("Skipping unsafe public key restore: %s", public_path)
                written += 1
            except Exception:
                logger.warning("Failed to restore a private key", exc_info=True)
        return written, skipped

    def apply_imported_manifest(self, manifest: Dict[str, Any], mode: str = 'replace',
                                create_backup: bool = True,
                                restore_options: Optional[Dict[str, Any]] = None
                                ) -> Tuple[bool, Optional[str], int, int]:
        """Apply a decrypted ``.spbk`` manifest: config (replace/merge) **and** restore its
        credentials/private keys. The caller owns passphrase and option prompts."""
        self.last_transfer_message = None
        effective_options = self._restore_options_for_manifest(manifest, restore_options)
        # Decided before the config is written, so its IdentityFile lines follow the keys.
        self._key_relocations = (
            self._plan_key_relocations(manifest) if effective_options['private_keys'] else {})
        try:
            return self._apply_manifest(manifest, mode, create_backup, effective_options)
        finally:
            self._key_relocations = {}

    def _apply_manifest(self, manifest: Dict[str, Any], mode: str, create_backup: bool,
                        effective_options: Dict[str, bool]
                        ) -> Tuple[bool, Optional[str], int, int]:
        success, error = self._apply_parsed(
            manifest, mode, create_backup, restore_options=effective_options)
        restored = (
            self._restore_credentials(manifest)
            if success and effective_options['secrets'] else 0
        )
        restored_keys, skipped_keys = (
            self._restore_private_keys(manifest)
            if success and effective_options['private_keys'] else (0, 0)
        )
        # Existing keys we declined to overwrite — surfaced via an attribute to keep the
        # return shape stable (the import never overwrites a private key).
        self.last_import_skipped_keys = skipped_keys
        return success, error, restored, restored_keys

    def _validate_import_data(self, data: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """Validate import data structure via core import/export policy."""
        if not isinstance(data, dict):
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.IMPORT_DATA_NOT_OBJECT
            )
            return False, "Import data must be a JSON object"

        # The version has to be read from the payload itself, before migration.
        # ``migrate_payload`` defaults a missing version to the current schema
        # and stamps it into its copy, so asking the migrated copy can never
        # answer None: this guard passed anything, and any JSON file carrying an
        # ``app_config`` object became a valid backup that import then merged
        # into — or replaced — the user's real configuration.
        # ``schema_version`` is honoured as the same alias migration accepts.
        version = data.get('version', data.get('schema_version'))
        if version is None:
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.IMPORT_VERSION_MISSING
            )
            return False, "Missing 'version' field in import data"
        if not isinstance(version, int) or version > BACKUP_VERSION:
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.BACKUP_VERSION_UNSUPPORTED,
                parameters={"version": str(version)},
            )
            return False, f"Unsupported backup version: {version}"

        try:
            from sshpilot.core.import_export import migrate_payload, plan_import
            from sshpilot.core.errors import CoreError

            migrate_payload(data)
        except CoreError as exc:
            reason_codes = {
                "payload_not_mapping": SecretTransferMessageCode.IMPORT_DATA_NOT_OBJECT,
                "schema_version_unsupported": (
                    SecretTransferMessageCode.SCHEMA_VERSION_UNSUPPORTED
                ),
            }
            reason = str(exc.details.get("reason") or "")
            code = reason_codes.get(reason)
            if code is not None:
                parameters = (
                    {"version": str(exc.details.get("version"))}
                    if "version" in exc.details
                    else {}
                )
                self.last_transfer_message = _transfer_message(
                    code, parameters=parameters
                )
            else:
                self.last_transfer_message = _transfer_message(
                    SecretTransferMessageCode.CONFIGURATION_IMPORT_FAILED,
                    diagnostic=str(exc.message or exc),
                )
            return False, str(exc.message or exc)
        except Exception as exc:
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.CONFIGURATION_IMPORT_FAILED,
                diagnostic=str(exc),
            )
            return False, str(exc)

        # Check required fields. New .spbk files may intentionally omit settings,
        # but legacy JSON imports still require an app config section.
        if 'app_config' not in data:
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.APP_CONFIG_MISSING
            )
            return False, "Missing 'app_config' field in import data"

        if not isinstance(data['app_config'], dict):
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.APP_CONFIG_NOT_OBJECT
            )
            return False, "'app_config' must be a JSON object"

        # Settings are adopted into config.json and deep-copied at every
        # start: a few KB nested hundreds deep left the GUI unable to start
        # (RecursionError) and, written with indent, grew to gigabytes.
        problem = _app_config_bounds_problem(data['app_config'])
        if problem:
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.CONFIGURATION_IMPORT_FAILED,
                diagnostic=problem,
            )
            return False, problem

        # Structural connection checks (when present) via core planner.
        if data.get('connections') is not None or data.get('hosts') is not None:
            plan = plan_import(data)
            if not plan.ok and plan.errors:
                reason_codes = {
                    "connections_not_list": (
                        SecretTransferMessageCode.CONNECTIONS_NOT_LIST
                    ),
                    "connection_entry_not_mapping": (
                        SecretTransferMessageCode.CONNECTION_ENTRY_NOT_OBJECT
                    ),
                    "connection_nickname_required": (
                        SecretTransferMessageCode.CONNECTION_NICKNAME_REQUIRED
                    ),
                    "connection_nickname_whitespace": (
                        SecretTransferMessageCode.CONNECTION_NICKNAME_WHITESPACE
                    ),
                }
                code = reason_codes.get(plan.errors[0].reason)
                self.last_transfer_message = _transfer_message(
                    code or SecretTransferMessageCode.CONFIGURATION_IMPORT_FAILED,
                    diagnostic=("" if code is not None else plan.errors[0].message),
                )
                return False, plan.errors[0].message

        # Warn about platform/mode differences (but don't fail)
        current_isolated = self.config.get_setting('ssh.use_isolated_config', False)
        import_isolated = data.get('isolated_mode', False)
        if current_isolated != import_isolated:
            logger.warning(
                f"Import isolated mode ({import_isolated}) differs from current mode ({current_isolated})"
            )

        return True, None

    @staticmethod
    def _atomic_write_text(path: str, text: str, mode: int = 0o600) -> None:
        """Write ``text`` via the shared tmp+fsync+rename helper so a crash mid-restore can't
        leave a half-written SSH/app config on disk."""
        from .backup_archive import _atomic_write_bytes
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        _atomic_write_bytes(path, text.encode('utf-8'), mode)

    def _imported_ssh_texts(self, import_data: Dict[str, Any]) -> List[str]:
        """All imported SSH-config text: every bundled tree file, or the single main blob for a
        legacy backup. Used by merge so hosts that lived in the source's Include fragments are
        considered too."""
        tree = import_data.get('ssh_config_files')
        if isinstance(tree, dict) and tree:
            return [v for v in tree.values() if v]
        main = import_data.get('ssh_config')
        return [main] if main else []

    def _restore_ssh_tree(self, import_data: Dict[str, Any],
                          source_home: Optional[str], target_home: str) -> bool:
        """Restore a bundled Include tree under the target's config root. The source's main file
        is written to *this* machine's main path (so a default↔isolated difference maps
        correctly); fragments keep their relative locations.

        Each file's ``Include`` lines are made portable (absolute-under-source-root → relative,
        unbundled/foreign → commented) and its local-path directives are home-rebased. Because
        this is a full *replace*, config files still reachable under the root afterwards that were
        NOT part of the backup are removed — otherwise leftover Include'd fragments would silently
        survive. The pre-import auto-backup captures those files first, so this is reversible.

        Returns False for a legacy backup with no tree (caller writes the single blob)."""
        tree = import_data.get('ssh_config_files')
        if not isinstance(tree, dict) or not tree:
            return False
        main_path = self.get_ssh_config_path()
        root = _ssh_config_root(main_path)
        main_rel = import_data.get('ssh_config_main_rel') or ''
        source_root = import_data.get('ssh_config_root') or None
        # Backups written on Windows before export settled on '/' key fragments with '\'.
        # Only there is it a separator: on POSIX it is a legal file-name character.
        if import_data.get('platform') == 'nt':
            tree = {rel.replace('\\', '/'): content for rel, content in tree.items()}
            main_rel = main_rel.replace('\\', '/')
        written: set = set()
        # The config files this machine has now: a Replace may overwrite and
        # prune those, never other files under ~/.ssh (keys above all) that
        # the backup's own map or a restored "Include *" happens to name.
        before = self._current_config_files(main_path)
        for rel, content in tree.items():
            if rel == main_rel:
                dest = os.path.abspath(main_path)
            else:
                dest = os.path.normpath(os.path.join(root, rel))
                if not _is_under(dest, root) \
                        or os.path.basename(dest).lower() in _RESERVED_SSH_FILENAMES \
                        or (os.path.lexists(dest) and os.path.abspath(dest) not in before):
                    logger.warning("Skipping unsafe SSH config restore path: %s", rel)
                    continue
            text = _rewrite_includes(content or '', source_root)
            text = self._rebase_config_text(text, source_home, target_home)
            self._atomic_write_text(dest, text, 0o600)
            written.add(dest)
        logger.info("Restored %d SSH config file(s) under %s", len(written), root)
        self._prune_orphaned_config_files(main_path, root, written, before)
        return True

    @staticmethod
    def _current_config_files(main_path: str) -> set:
        from .ssh_config_utils import resolve_ssh_config_files
        try:
            return {os.path.abspath(f) for f in resolve_ssh_config_files(main_path)}
        except Exception:
            return {os.path.abspath(main_path)}

    def _prune_orphaned_config_files(self, main_path: str, root: str, written: set,
                                     before: Optional[set] = None) -> None:
        """Remove config files still Include-resolved under ``root`` that this backup did not
        write — so a Replace doesn't keep the target's pre-existing fragments. Never touches the
        main file, files outside the root, or files we don't own."""
        from .ssh_config_utils import resolve_ssh_config_files
        try:
            resolved = resolve_ssh_config_files(main_path)
        except Exception:
            return
        main_abs = os.path.abspath(main_path)
        for f in resolved:
            af = os.path.abspath(f)
            if af == main_abs or af in written or not _is_under(af, root):
                continue
            # Only a file that was a config fragment before the restore: the
            # restored config's own Include lines may reach keys and the rest.
            if before is not None and af not in before:
                continue
            if os.path.basename(af).lower() in _RESERVED_SSH_FILENAMES:
                continue
            if not _is_owned_config_file(af):
                continue
            try:
                os.remove(af)
                logger.info("Replace removed orphaned config fragment not in backup: %s", af)
            except OSError as exc:
                logger.warning("Could not remove orphaned config fragment %s: %s", af, exc)

    def _import_replace(
        self,
        import_data: Dict[str, Any],
        options: Optional[Dict[str, bool]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Replace all configuration with imported data"""
        try:
            options = self.normalize_backup_options(options)
            source_home = import_data.get('source_home')
            target_home = _current_home()
            # Import SSH config. Prefer the full Include tree (restores the modular layout);
            # fall back to the single main-file blob for legacy backups. Home-prefixed paths are
            # rebased onto this machine and every file is written atomically.
            if options['ssh_config']:
                if not self._restore_ssh_tree(import_data, source_home, target_home) \
                        and import_data.get('ssh_config'):
                    ssh_config_path = self.get_ssh_config_path()
                    ssh_text = self._rebase_config_text(
                        import_data['ssh_config'], source_home, target_home)
                    self._atomic_write_text(ssh_config_path, ssh_text, 0o600)
                    logger.info(f"Replaced SSH config at {ssh_config_path}")

            # Import known_hosts if present
            if options['known_hosts'] and import_data.get('known_hosts'):
                known_hosts_path = self.get_known_hosts_path()
                if known_hosts_path:
                    self._atomic_write_text(
                        known_hosts_path, import_data['known_hosts'], 0o600)
                    logger.info(f"Replaced known_hosts at {known_hosts_path}")

            # Import app config
            if options['app_settings']:
                app_config = self._app_config_for_restore(import_data['app_config'])
                # As merge does: the backup's own (older, missing or junk)
                # version made the next read move the file aside, dropping
                # the local Isolated Mode and secrets settings it keeps.
                app_config['config_version'] = CONFIG_VERSION
                config_file = Path(get_config_dir()) / 'config.json'
                self._atomic_write_text(
                    str(config_file), json.dumps(app_config, indent=2), 0o600)
                logger.info(f"Replaced app config at {config_file}")

                # Reload config in memory
                reload_cache = getattr(self.config, 'reload_json_cache_strict', None)
                if callable(reload_cache):
                    reload_cache()

            logger.info("Configuration replaced successfully")
            return True, None

        except Exception as e:
            error_msg = f"Failed to replace configuration: {e}"
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.CONFIGURATION_REPLACE_FAILED,
                diagnostic=str(e),
            )
            logger.error(error_msg)
            return False, error_msg

    def _import_merge(
        self,
        import_data: Dict[str, Any],
        options: Optional[Dict[str, bool]] = None,
        *,
        preexisting: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Merge imported configuration with existing"""
        try:
            options = self.normalize_backup_options(options)
            source_home = import_data.get('source_home')
            target_home = _current_home()
            # For SSH config: add only genuinely-new hosts, into a sshPilot-owned Include
            # fragment — reusing the app's real Include-aware view instead of a second parser.
            if options['ssh_config']:
                imported_texts = [
                    self._rebase_config_text(t, source_home, target_home)
                    for t in self._imported_ssh_texts(import_data)
                ]
                if imported_texts:
                    # Non-SSH connections share the alias namespace: a Host
                    # block named like one would take it over.
                    taken = {
                        str(entry.get('id'))
                        for entry in ((preexisting or {}).get('connections') or [])
                        if isinstance(entry, dict)
                        and str(entry.get('protocol') or 'ssh') != 'ssh'
                    }
                    self._merge_ssh_config_fragment(
                        self.get_ssh_config_path(), imported_texts, taken_names=taken)

            # For known_hosts, append if in isolated mode
            if options['known_hosts'] and import_data.get('known_hosts'):
                known_hosts_path = self.get_known_hosts_path()
                if known_hosts_path:
                    self._merge_known_hosts(known_hosts_path, import_data['known_hosts'])

            # Merge app config
            if options['app_settings']:
                app_config = self._app_config_for_restore(import_data['app_config'])
                self._merge_app_config(app_config)

                # Reload config in memory
                reload_cache = getattr(self.config, 'reload_json_cache_strict', None)
                if callable(reload_cache):
                    reload_cache()

            logger.info("Configuration merged successfully")
            return True, None

        except Exception as e:
            error_msg = f"Failed to merge configuration: {e}"
            self.last_transfer_message = _transfer_message(
                SecretTransferMessageCode.CONFIGURATION_MERGE_FAILED,
                diagnostic=str(e),
            )
            logger.error(error_msg)
            return False, error_msg

    def _merge_ssh_config_fragment(self, main_path: str, imported_texts: List[str],
                                   taken_names: Optional[set] = None) -> None:
        """Add only genuinely-new hosts from ``imported_texts`` into a sshPilot-owned Include
        fragment, then ensure a single ``Include`` references it.

        Dedup is against the fully Include-resolved set of existing Host names (so hosts already
        living in a fragment are seen). Wildcard/Match/global stanzas are dropped, partial-name
        collisions are reported. Idempotent: the fragment is itself Include-resolved, so re-import
        finds its hosts already present and adds nothing."""
        existing = _existing_host_names(main_path) | set(taken_names or ())
        new_text, dropped, collisions = _select_new_host_blocks(
            imported_texts, existing, accept=_loads_as_ssh_config)
        self.last_merge_dropped_globals = dropped
        self.last_merge_collisions = collisions
        existing_settings: Dict[str, Tuple[str, ...]] = {}
        for patterns, blk in _existing_host_stanzas(main_path):
            for name in patterns:
                existing_settings.setdefault(name, _stanza_settings(blk))   # first one wins
        self.last_merge_kept_hosts, self.last_merge_routed_hosts = _merge_differences(
            imported_texts, existing_settings)
        if self.last_merge_kept_hosts:
            logger.info("Merge kept this machine's own definition of: %s",
                        ", ".join(self.last_merge_kept_hosts))
        if dropped:
            logger.info("Merge dropped %d wildcard/Match/global stanza(s) from the import "
                        "(never injected into your config)", dropped)
        if collisions:
            logger.warning("Merge skipped %d multi-name host(s) that partially collide with "
                           "existing entries: %s", len(collisions),
                           "; ".join(" ".join(p) for p in collisions))
        if not new_text.strip():
            logger.info("SSH config merge: no new hosts to add")
            self._repair_fragment_include(main_path)
            return

        root = _ssh_config_root(main_path)
        fragment = os.path.join(root, _IMPORT_FRAGMENT_NAME)

        # Hosts that must not be read before the user's own rules go to the main file. So do all
        # of them when the fragment has to stay inactive.
        stanzas = ['\n'.join(block).rstrip()
                   for _kind, _patterns, block in _iter_config_stanzas(new_text)]
        inactive = self._must_stay_inactive(main_path, fragment)
        names = [{p.lower() for p in _host_patterns(stanza.split('\n', 1)[0])
                  if not p.startswith('!')} for stanza in stanzas]
        in_main = [inactive or bool(self._fragment_overlaps(main_path, fragment, stanza))
                   for stanza in stanzas]
        # Blocks that share a host, directly or through another block, stay in one file: split
        # up, a later one could be read before the first, whose values must win.
        main_names: set = set().union(*(n for n, main in zip(names, in_main) if main))
        moved = True
        while moved:
            moved = False
            for index, block_names in enumerate(names):
                if not in_main[index] and block_names & main_names:
                    in_main[index] = moved = True
                    main_names |= block_names
        for_main = [stanza for stanza, main in zip(stanzas, in_main) if main]
        for_fragment = [stanza for stanza, main in zip(stanzas, in_main) if not main]
        if for_main:
            self._append_hosts_to_main(main_path, for_main)
            logger.info("Merged %d SSH host(s) into the main config", len(for_main))
        new_text = '\n\n'.join(for_fragment)
        if not new_text:
            self._repair_fragment_include(main_path)
            return

        existing_fragment = ''
        if os.path.exists(fragment):
            try:
                with open(fragment, encoding='utf-8') as f:
                    existing_fragment = f.read()
            except OSError:
                existing_fragment = ''
        if existing_fragment:
            body = existing_fragment
            if not body.endswith('\n'):
                body += '\n'
            body += '\n' + new_text + '\n'
        else:
            body = "# SSH hosts imported by sshPilot\n\n" + new_text + '\n'
        self._atomic_write_text(fragment, body, 0o600)
        self._ensure_include(main_path, fragment)
        logger.info("Merged SSH hosts into fragment %s", fragment)

    def _fragment_include_place(self, text: str, fragment_path: str) -> Optional[str]:
        """Where sshPilot's own ``Include`` of the fragment sits in *text*, ``None`` without one.

        ``'top'``: above every block. ``'guarded'``: under ``Match all`` (v5.8.5 to v6.6.10),
        read for every host, but after any ``Host *`` above it, whose values then win.
        ``'block'``: in another block (up to v5.8.4), read for that block's hosts only."""
        place = None
        for kind, _patterns, block in _iter_config_stanzas(text):
            if any(_is_fragment_include(line, fragment_path) for line in block):
                if kind == 'global':
                    return 'top'
                place = place or ('guarded' if _is_match_all(block[0]) else 'block')
        return place

    def _fragment_overlaps(self, main_path: str, fragment_path: str,
                           text: Optional[str] = None) -> List[str]:
        """What in the fragment (or in *text*, meant for it) would change hosts the user
        configures elsewhere if it were read first: a host that a Host or Match line outside it
        singles out, by name or by a pattern such as ``prod-*``, and any rule in it that is not
        for named hosts only (an import writes none, but the file can be edited).

        A catch-all such as ``Host *`` holds defaults, which imported settings may override."""
        if text is None:
            try:
                with open(fragment_path, encoding='utf-8', newline='') as f:
                    text = f.read()
            except (OSError, UnicodeError):
                return []
        hosts: List[Tuple[str, str]] = []
        overlaps: List[str] = []
        for kind, patterns, block in _iter_config_stanzas(text):
            wanted = [p for p in patterns or [] if not p.startswith('!')]
            if kind == 'host' and not any(map(_is_wildcard_pattern, wanted)):
                hostname = next((value.strip().strip('"') for keyword, value in
                                 map(_split_directive, block) if keyword == 'hostname'), '')
                hosts.extend((p, hostname.replace('%h', p)) for p in wanted)
            elif any(_ssh_keyword(line) for line in block):
                overlaps.append(block[0].strip() if kind != 'global' else 'global options')
        rules = [(kind, patterns, block[0]) for _file, kind, patterns, block
                 in _stanzas_beside_fragment(main_path, fragment_path)]
        for alias, hostname in hosts:
            if alias not in overlaps and any(
                _targets(patterns or [], alias) if kind == 'host'
                else kind == 'match' and _match_targets(header, alias, hostname)
                for kind, patterns, header in rules
            ):
                overlaps.append(alias)
        return overlaps

    def _must_stay_inactive(self, main_path: str, fragment_path: str) -> bool:
        """Whether OpenSSH does not read the fragment for every host now, and making it do so
        would bring back hosts that must not come back.

        Without an ``Include`` nothing in the fragment is in use and its owner may have removed
        the line on purpose, so any host left in it counts. With one in another host's block
        (up to v5.8.4) the hosts were meant to work, so only conflicting ones do."""
        from .ssh_config_utils import resolve_ssh_config_files
        try:
            with open(fragment_path, encoding='utf-8', newline='') as f:
                in_use = any(_ssh_keyword(line) for line in split_config_lines(f.read()))
        except FileNotFoundError:
            return False
        except (OSError, UnicodeError):
            return True
        if not in_use:
            return False
        try:
            with open(main_path, encoding='utf-8', newline='') as f:
                place = self._fragment_include_place(f.read(), fragment_path)
            if place is None:
                return not any(_same_path(p, fragment_path)
                               for p in resolve_ssh_config_files(main_path))
        except Exception:
            return True
        return place == 'block' and bool(self._fragment_overlaps(main_path, fragment_path))

    def _append_hosts_to_main(self, main_path: str, stanzas: List[str]) -> None:
        """Add imported hosts at the end of the main file, as the app adds a new connection:
        everything the user already configured for them is read first."""
        text = ''
        if os.path.exists(main_path):
            with open(main_path, encoding='utf-8', newline='') as f:
                text = f.read()
        if text and not text.endswith('\n'):
            text += '\n'
        self._atomic_write_text(
            main_path, text + ('\n' if text else '') + '\n\n'.join(stanzas) + '\n', 0o600)

    def _ignore_unknown_for_top(
        self, main_path: str, fragment_path: str
    ) -> Tuple[bool, Optional[str]]:
        """``(possible, line)``: whether the fragment can be read first as far as
        ``IgnoreUnknown`` goes, and the line to repeat above it, if any.

        OpenSSH refuses the whole configuration over an option it does not know unless an
        ``IgnoreUnknown`` read before names it, and only the first list it reads counts. One
        above every block of the main file stays first. One set for every host can be repeated
        at the top, but only if no other list exists that it would replace."""
        lists: set = set()
        for_every_host: Optional[str] = None
        for file, kind, patterns, block in _stanzas_beside_fragment(main_path, fragment_path):
            in_main = _same_path(file, main_path)
            for line in block:
                keyword, rest = _split_directive(line)
                if keyword != 'ignoreunknown':
                    continue
                if in_main and kind == 'global':
                    return True, None
                lists.add(rest.strip())
                if in_main and _applies_to_every_host(kind, patterns, block[0]):
                    for_every_host = for_every_host or line.strip()
        if not lists:
            return True, None
        return (len(lists) == 1 and for_every_host is not None), for_every_host

    def _normalize_fragment_include(
        self, text: str, fragment_path: str, rel: str, *,
        at_top: bool = True, ignore_unknown: Optional[str] = None,
    ) -> str:
        """Return *text* with any sshPilot-managed fragment ``Include`` removed and a single one
        added: above every ``Host``/``Match`` block (below a global ``IgnoreUnknown``, or with
        *ignore_unknown* repeated above it), or else under ``Match all`` at the end."""
        out: List[str] = []
        insert_at = 0
        for kind, _patterns, original in _iter_config_stanzas(text, keepends=True):
            block: List[str] = []
            removed = False
            for line in original:
                if _is_fragment_include(line, fragment_path):
                    removed = True
                    if block and block[-1].strip() == _IMPORT_INCLUDE_COMMENT:
                        block.pop()
                    continue
                block.append(line)
            if (removed and _is_match_all(original[0])
                    and not any(_ssh_keyword(line) for line in block[1:])):
                # The guard existed only for this Include.
                block = block[1:]
                if out and out[-1].strip() == _IMPORT_INCLUDE_COMMENT:
                    out.pop()
            if kind == 'global':
                for index, line in enumerate(block):
                    if _ssh_keyword(line) == 'ignoreunknown':
                        insert_at = len(out) + index + 1
                        break
            out.extend(block)
        if not at_top:
            body = ''.join(out)
            if body and not body.endswith('\n'):
                body += '\n'
            return (body + ('\n' if body else '')
                    + f"{_IMPORT_INCLUDE_COMMENT}\nMatch all\n    Include {rel}\n")
        head = f"{_IMPORT_INCLUDE_COMMENT}\n"
        if insert_at:
            if not out[insert_at - 1].endswith('\n'):
                out[insert_at - 1] += '\n'
        elif ignore_unknown:
            head += f"{ignore_unknown}\n"
        head += f"Include {rel}\n"
        rest = ''.join(out[insert_at:])
        if rest and not rest.startswith(('\n', '\r\n')):
            head += '\n'
        return ''.join(out[:insert_at]) + head + rest

    def _repair_fragment_include(self, main_path: str) -> None:
        """Move an old fragment ``Include`` although the import adds no host. Left alone: a
        config that does not name the fragment (its owner may have removed the line), and one
        whose own hosts the fragment also defines, which would start to resolve differently."""
        fragment = os.path.join(_ssh_config_root(main_path), _IMPORT_FRAGMENT_NAME)
        if not os.path.exists(fragment):
            return
        try:
            with open(main_path, encoding='utf-8', newline='') as f:
                place = self._fragment_include_place(f.read(), fragment)
            if place not in ('guarded', 'block'):
                return
            overlaps = self._fragment_overlaps(main_path, fragment)
            if overlaps:
                logger.warning("Include of imported hosts left in place; also defined "
                               "elsewhere: %s", ", ".join(overlaps))
                return
            self._ensure_include(main_path, fragment)
        except (OSError, UnicodeError) as exc:
            logger.warning("Could not move the Include of imported hosts: %s", exc)

    def _ensure_include(self, main_path: str, fragment_path: str) -> None:
        """Add one ``Include`` for ``fragment_path`` to the main config — unless it is already
        resolved (via an explicit Include or a glob that already covers it), which avoids
        double-inclusion (and the duplicate stanzas that would produce).

        It goes above every block, where the imported settings are read before those of a
        ``Host *``, and one an older release wrote lower is moved there. When reading the
        fragment first would change or break the user's own hosts, it goes under ``Match all``
        at the end instead, where whatever the user wrote wins."""
        from .ssh_config_utils import resolve_ssh_config_files
        frag_abs = os.path.abspath(fragment_path)
        existing = ''
        if os.path.exists(main_path):
            try:
                with open(main_path, encoding='utf-8', newline='') as f:
                    existing = f.read()
            except OSError:
                existing = ''
        try:
            resolved = {os.path.abspath(p) for p in resolve_ssh_config_files(main_path)}
        except Exception:
            resolved = set()
        place = self._fragment_include_place(existing, frag_abs)
        if frag_abs in resolved and place in (None, 'top'):
            return
        overlaps = self._fragment_overlaps(main_path, frag_abs)
        possible, ignore_unknown = self._ignore_unknown_for_top(main_path, frag_abs)
        at_top = possible and not overlaps
        if not at_top:
            logger.info("Imported hosts are included last, so existing settings win (%s)",
                        ", ".join(overlaps) or "IgnoreUnknown")
            if frag_abs in resolved and place == 'guarded':
                return
        # OpenSSH looks for a relative Include in ~/.ssh, wherever the file
        # holding it lives. Under any other root (Isolated Mode, a custom SSH
        # folder) a relative path would point `ssh -F <root>` at nothing.
        from .platform.paths import is_openssh_user_config

        if is_openssh_user_config(main_path):
            rel = os.path.relpath(frag_abs, _ssh_config_root(main_path)).replace("\\", "/")
        else:
            rel = frag_abs.replace("\\", "/")
            if " " in rel:
                rel = '"' + rel + '"'
        self._atomic_write_text(
            main_path,
            self._normalize_fragment_include(
                existing, frag_abs, rel, at_top=at_top, ignore_unknown=ignore_unknown),
            0o600,
        )

    def _merge_known_hosts(self, target_path: str, imported_hosts: str):
        """Merge known_hosts by appending unique entries"""
        try:
            existing_lines = set()
            existing_text = ''
            if os.path.exists(target_path):
                with open(target_path, encoding='utf-8', newline='') as f:
                    existing_text = f.read()
                    existing_lines = {
                        stripped
                        for raw in existing_text.split('\n')
                        if (stripped := raw.rstrip('\r').strip(' \t'))
                    }

            # Only hosts this file has no key for: a second key for a pinned
            # host would be accepted beside it (OpenSSH takes any matching
            # line), so a merge could vouch for another server. CA lines
            # would vouch for every host and are never merged.
            known = _KnownHostNames(existing_lines)
            imported_lines = [
                stripped
                for raw in imported_hosts.split('\n')
                if (stripped := raw.removesuffix('\r').strip(' \t'))
            ]
            new_lines = []
            for line in imported_lines:
                if line in existing_lines or line.startswith('#'):
                    continue
                fields = _split_known_hosts_fields(line)
                if fields and fields[0].startswith('@'):
                    if fields[0] != '@revoked':
                        continue
                    fields = fields[1:]
                # A pattern ("*") would vouch for hosts already pinned here. A
                # NUL ends the host field for OpenSSH but not for split(), so
                # the name compared was not the one ssh reads.
                if any(ch in line for ch in '\0\r') or (
                    fields and any(ch in fields[0] for ch in '*?!')
                ):
                    continue
                if not fields or known.covers(fields[0]):
                    continue
                new_lines.append(line)
                # One line per host: repeating lines (4.5 million copies of
                # one compress to 13 KB) made a huge file to list later.
                known.plain.update(n.lower() for n in fields[0].split(',')
                                   if n and not n.startswith('|'))

            if new_lines:
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                with open(target_path, 'a', encoding='utf-8') as f:
                    # Appending to an unfinished last line would corrupt its key.
                    if existing_text and not existing_text.endswith('\n'):
                        f.write('\n')
                    for line in new_lines:
                        f.write(line + '\n')
                os.chmod(target_path, 0o600)
                logger.info(f"Merged known_hosts - added {len(new_lines)} new entries")

        except Exception as e:
            logger.error(f"Failed to merge known_hosts: {e}")
            raise

    def _merge_app_config(self, imported_config: Dict[str, Any]):
        """Merge app configuration with existing"""
        config_file = Path(get_config_dir()) / 'config.json'
        transaction = settings_transaction_lock(config_file)
        transaction.acquire()
        try:
            invalidate = getattr(self.config, '_invalidate', None)
            if callable(invalidate):
                invalidate()
            reload_cache = getattr(self.config, 'reload_json_cache_strict', None)
            if callable(reload_cache):
                reload_cache()
            current_config = self.config.config_data.copy()

            # Merge groups
            if 'connection_groups' in imported_config:
                self._merge_groups(
                    current_config.get('connection_groups', {}),
                    imported_config['connection_groups']
                )

            # Merge connections metadata
            if 'connections_meta' in imported_config:
                current_meta = current_config.get('connections_meta', {})
                imported_meta = imported_config['connections_meta']
                # Only add new connection metadata, don't overwrite existing
                for conn_key, meta in imported_meta.items():
                    if conn_key not in current_meta:
                        current_meta[conn_key] = meta
                current_config['connections_meta'] = current_meta

            # Merge shortcuts (keep existing, add new)
            if 'shortcuts' in imported_config:
                current_shortcuts = current_config.get('shortcuts', {})
                imported_shortcuts = imported_config['shortcuts']
                for action, keys in imported_shortcuts.items():
                    if action not in current_shortcuts:
                        current_shortcuts[action] = keys
                current_config['shortcuts'] = current_shortcuts

            # For other settings, we can be more conservative and keep existing values
            # But we can add new keys that don't exist
            for key, value in imported_config.items():
                if key not in ['connection_groups', 'connections_meta', 'shortcuts', 'config_version']:
                    if key not in current_config:
                        current_config[key] = value

            # Update config version to current
            current_config = self._app_config_for_restore(current_config)
            current_config['config_version'] = CONFIG_VERSION

            # Save merged config
            self._atomic_write_text(
                str(config_file), json.dumps(current_config, indent=2), 0o600
            )
            transaction.release()

            logger.info("Merged app configuration")

        except Exception as e:
            transaction.release()
            logger.error(f"Failed to merge app config: {e}")
            raise

    def _merge_groups(self, current_groups: Dict[str, Any], imported_groups: Dict[str, Any]):
        """Merge group data, preserving existing groups and adding new ones"""
        try:
            current_group_data = current_groups.get('groups', {})
            imported_group_data = imported_groups.get('groups', {})

            # Build mapping of group names to IDs for existing groups
            existing_names = {
                info['name'].lower(): group_id 
                for group_id, info in current_group_data.items()
            }

            # Import groups that don't exist by name
            from .core.connections.models import generate_group_slug
            # One key set, and names recorded as they are added: rebuilding
            # the set per group, and adding every "lab" of a backup again
            # under a new slug, made a merge quadratic in the group count.
            taken_ids = set(current_group_data.keys())
            for imported_id, imported_info in imported_group_data.items():
                group_name = imported_info.get('name', '')
                if group_name.lower() not in existing_names:
                    # Create new group with stable slug to avoid conflicts
                    new_id = generate_group_slug(group_name, taken_ids)
                    taken_ids.add(new_id)
                    existing_names[group_name.lower()] = new_id
                    new_info = imported_info.copy()
                    new_info['id'] = new_id
                    new_info['order'] = len(current_group_data)
                    # Preserve imported color
                    current_group_data[new_id] = new_info
                    logger.info(f"Added new group: {group_name}")

            # Update the groups in current config
            if 'groups' not in current_groups:
                current_groups['groups'] = {}
            current_groups['groups'] = current_group_data

        except Exception as e:
            logger.error(f"Failed to merge groups: {e}")
            raise

    def _create_auto_backup(self) -> Optional[str]:
        """Create automatic backup before import"""
        try:
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            backup_filename = f"auto_backup_{timestamp}.json"
            backup_path = self.backup_dir / backup_filename
            
            success, error = self.export_configuration(str(backup_path))
            if success:
                return str(backup_path)
            else:
                logger.error(f"Failed to create auto backup: {error}")
                return None

        except Exception as e:
            logger.error(f"Failed to create auto backup: {e}")
            return None

    def list_backups(self) -> List[Dict[str, Any]]:
        """List all available backups"""
        backups = []
        try:
            if not self.backup_dir.exists():
                return backups

            candidates = sorted(set(self.backup_dir.glob('*.json'))
                                | set(self.backup_dir.glob('*.spbk')))
            for backup_file in candidates:
                try:
                    stat = backup_file.stat()
                    backups.append({
                        'path': str(backup_file),
                        'name': backup_file.name,
                        'size': stat.st_size,
                        'modified': datetime.fromtimestamp(stat.st_mtime),
                    })
                except Exception as e:
                    logger.warning(f"Failed to stat backup file {backup_file}: {e}")

            # Sort by modification time, newest first
            backups.sort(key=lambda x: x['modified'], reverse=True)

        except Exception as e:
            logger.error(f"Failed to list backups: {e}")

        return backups
