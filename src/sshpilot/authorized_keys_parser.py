"""Round-trippable parser/serialiser for OpenSSH ``authorized_keys`` files.

The parser preserves the original line text for any untouched entry so that an
unmodified parse → serialise cycle is byte-identical, including unknown
options (security-critical: a silently dropped option is a regression).
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import List, Optional, Tuple, Union


# Known SSH public key type prefixes. Anything not in this set is treated as an
# option token rather than a keytype during line parsing.
KEYTYPE_PREFIXES = (
    "ssh-rsa",
    "ssh-dss",
    "ssh-ed25519",
    "ssh-ed448",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ecdsa-sha2-nistp256@openssh.com",
    "sk-ssh-ed25519@openssh.com",
    # Signature names sshd also reads as an RSA key type.
    "rsa-sha2-256",
    "rsa-sha2-512",
)

# Cert variants: same prefixes with -cert-v01@openssh.com suffix.
CERT_SUFFIX = "-cert-v01@openssh.com"


def _is_keytype(token: str) -> bool:
    if token in KEYTYPE_PREFIXES:
        return True
    if token.endswith(CERT_SUFFIX):
        base = token[: -len(CERT_SUFFIX)]
        return base in KEYTYPE_PREFIXES or base in (
            "ssh-rsa",
            "ssh-dss",
            "ssh-ed25519",
            "ecdsa-sha2-nistp256",
            "ecdsa-sha2-nistp384",
            "ecdsa-sha2-nistp521",
        )
    return False


# Known option names. Flag options have no '=' value. Value options take a
# quoted string. Repeatable options may appear more than once on a line.
FLAG_OPTIONS = {
    "cert-authority",
    "no-agent-forwarding",
    "no-port-forwarding",
    "no-pty",
    "no-user-rc",
    "no-X11-forwarding",
    "no-x11-forwarding",
    "restrict",
    "agent-forwarding",
    "port-forwarding",
    "pty",
    "user-rc",
    "X11-forwarding",
    "x11-forwarding",
    "verify-required",
    "no-touch-required",
    "touch-required",
}

VALUE_OPTIONS = {
    "command",
    "environment",
    "expiry-time",
    "from",
    "permitlisten",
    "permitopen",
    "principals",
    "tunnel",
}

REPEATABLE_OPTIONS = {"environment", "permitopen", "permitlisten"}

KNOWN_OPTIONS = FLAG_OPTIONS | VALUE_OPTIONS


OptionValue = Union[str, bool]
OptionTuple = Tuple[str, OptionValue]


@dataclass
class AuthorizedKeyEntry:
    """One parsed entry from an authorized_keys file.

    ``raw_line`` is the original input line (without trailing newline). It is
    used to emit byte-identical output when the entry has not been mutated.
    """

    raw_line: str
    disabled: bool
    options: List[OptionTuple]
    unknown_options: List[str]
    keytype: str
    key_b64: str
    comment: str
    fingerprint_sha256: str = ""
    dirty: bool = False

    def mark_dirty(self) -> None:
        self.dirty = True

    def get_option(self, name: str) -> Optional[OptionValue]:
        for n, v in self.options:
            if n == name:
                return v
        return None

    def get_options(self, name: str) -> List[OptionValue]:
        return [v for n, v in self.options if n == name]

    def set_flag(self, name: str, on: bool) -> None:
        self.options = [(n, v) for n, v in self.options if n != name]
        if on:
            self.options.append((name, True))
        self.mark_dirty()

    def set_value(self, name: str, value: Optional[str]) -> None:
        self.options = [(n, v) for n, v in self.options if n != name]
        if value is not None and value != "":
            self.options.append((name, value))
        self.mark_dirty()

    def set_repeatable(self, name: str, values: List[str]) -> None:
        self.options = [(n, v) for n, v in self.options if n != name]
        for v in values:
            if v:
                self.options.append((name, v))
        self.mark_dirty()


PassthroughLine = str
Item = Union[AuthorizedKeyEntry, PassthroughLine]


# This file is parsed the way sshd parses it (auth2-pubkeyfile.c and
# auth-options.c), because what the editor shows and writes back must be what
# sshd authorizes: lines end at LF only, fields end at a space or a tab, the
# key sits at the start of the line or right after one options field, and
# inside a quoted option value only \" is an escape.
_FIELD_SEPARATORS = (" ", "\t")


def _tokenize_options(s: str) -> List[OptionTuple]:
    """Split a comma-separated option list as sshd does.

    In a quoted value only ``\"`` is an escape (for ``"``); any other
    backslash is part of the value, as sshd's ``opt_dequote()`` keeps it.
    """
    out: List[OptionTuple] = []
    i = 0
    n = len(s)
    while i < n:
        # name
        j = i
        while j < n and s[j] not in (",", "="):
            j += 1
        name = s[i:j]
        if j < n and s[j] == "=":
            # quoted value
            j += 1
            if j < n and s[j] == '"':
                j += 1
                buf = []
                while j < n:
                    c = s[j]
                    if c == "\\" and j + 1 < n and s[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    if c == '"':
                        break
                    buf.append(c)
                    j += 1
                value = "".join(buf)
                # skip closing quote
                if j < n and s[j] == '"':
                    j += 1
            else:
                start = j
                while j < n and s[j] != ",":
                    j += 1
                value = s[start:j]
            out.append((name, value))
        else:
            out.append((name, True))
        # consume optional comma + whitespace
        while j < n and s[j] in (",", " ", "\t"):
            j += 1
        i = j
    return out


def _next_field(text: str, start: int) -> Tuple[str, int]:
    """The field at *start* (ended by a space or tab) and the index after it."""
    end = start
    while end < len(text) and text[end] not in _FIELD_SEPARATORS:
        end += 1
    return text[start:end], end


def _skip_separators(text: str, start: int) -> int:
    while start < len(text) and text[start] in _FIELD_SEPARATORS:
        start += 1
    return start


def _read_key(text: str, start: int) -> Optional[Tuple[str, str, str]]:
    """(keytype, key_b64, comment) when a key starts at *start*, as sshkey_read reads it."""
    keytype, end = _next_field(text, start)
    if not _is_keytype(keytype):
        return None
    begin = _skip_separators(text, end)
    key_b64, end = _next_field(text, begin)
    try:
        # sshd ignores a line whose key does not decode.
        if not key_b64 or not base64.b64decode(key_b64, validate=True):
            return None
    except ValueError:
        return None
    return keytype, key_b64, text[_skip_separators(text, end):]


def _end_of_options(text: str) -> int:
    """Where sshd's ``sshkey_advance_past_options()`` stops: the first space or
    tab outside quotes, where ``\"`` does not toggle quoting."""
    quoted = False
    i = 0
    while i < len(text) and (quoted or text[i] not in _FIELD_SEPARATORS):
        if text[i] == "\\" and i + 1 < len(text) and text[i + 1] == '"':
            i += 2
            continue
        if text[i] == '"':
            quoted = not quoted
        i += 1
    return i


def _split_line(line: str) -> Optional[Tuple[str, str, str, str]]:
    """Return (options_str, keytype, key_b64, comment) or None if not a key line."""
    stripped = line.lstrip(" \t")
    if not stripped:
        return None
    key = _read_key(stripped, 0)
    if key is not None:
        return ("", *key)
    # Not a key: one options field, then the key. Nothing further along the
    # line is a key to sshd, even if it looks like one.
    end = _end_of_options(stripped)
    if end >= len(stripped):
        return None
    key = _read_key(stripped, _skip_separators(stripped, end))
    if key is None:
        return None
    return (stripped[:end], *key)


def compute_fingerprint(keytype: str, key_b64: str) -> str:
    """Return the OpenSSH SHA256 fingerprint of a public key.

    Output format matches ``ssh-keygen -lf``: ``SHA256:<base64-no-padding>``.
    Returns an empty string if the key data is not decodable.
    """
    try:
        raw = base64.b64decode(key_b64, validate=False)
    except Exception:
        return ""
    digest = hashlib.sha256(raw).digest()
    b64 = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"SHA256:{b64}"


def _classify_options(
    tokens: List[OptionTuple],
) -> Tuple[List[OptionTuple], List[str]]:
    """Split tokens into (known, unknown_raw).

    Unknown options are preserved verbatim as their original token text so
    they can be re-emitted unchanged.
    """
    known: List[OptionTuple] = []
    unknown: List[str] = []
    for name, value in tokens:
        if name in KNOWN_OPTIONS:
            known.append((name, value))
        else:
            try:
                tok = _serialize_option(name, value)
            except ValueError:
                tok = f'{name}="{value}"'
            if tok:
                unknown.append(tok)
    return known, unknown


def _serialize_option(name: str, value: OptionValue) -> str:
    if value is True:
        return name
    if value is False:
        # A False flag means the option is *not* set; emitting the bare name
        # would silently re-enable it. Return empty and let the caller filter.
        return ""
    text = str(value)
    # sshd un-escapes only \" and keeps every other backslash, so only the
    # quote is escaped. A value ending in a backslash cannot be written: its
    # closing quote would read as an escaped one.
    if text.endswith("\\"):
        raise ValueError(f"The {name} option cannot end with a backslash")
    escaped = text.replace('"', '\\"')
    return f'{name}="{escaped}"'


def parse_file(text: str) -> List[Item]:
    """Parse an authorized_keys file. Returns a list of entries / passthrough lines."""
    items: List[Item] = []
    # LF only: sshd ends a line nowhere else, so splitting at CR, U+2028 and
    # the like would read a key hidden in a comment as a line of its own, and
    # Save would then write it out as one, unrestricted.
    lines = text.split("\n") if text else []
    if text.endswith("\n"):
        lines.pop()
    for raw in lines:
        line = raw
        stripped = line.strip()
        if not stripped:
            items.append(line)
            continue

        disabled = False
        body = line
        if stripped.startswith("#"):
            # Could be a disabled key entry or just a comment line.
            # Heuristic: try to parse the line with the leading '#' (and any
            # whitespace after it) removed; if we recover a keytype, it's a
            # disabled entry. Otherwise treat as passthrough.
            after_hash = stripped[1:].lstrip()
            candidate = after_hash
            split = _split_line(candidate)
            if split is None:
                items.append(line)
                continue
            disabled = True
            body = candidate

        split = _split_line(body)
        if split is None:
            items.append(line)
            continue

        options_str, keytype, key_b64, comment = split
        if options_str:
            tokens = _tokenize_options(options_str)
            known, unknown = _classify_options(tokens)
        else:
            known, unknown = [], []

        entry = AuthorizedKeyEntry(
            raw_line=line,
            disabled=disabled,
            options=known,
            unknown_options=unknown,
            keytype=keytype,
            key_b64=key_b64,
            comment=comment,
            fingerprint_sha256=compute_fingerprint(keytype, key_b64),
            dirty=False,
        )
        items.append(entry)
    # Preserve trailing newline behavior in serialize via marker.
    if text.endswith("\n"):
        items.append("")  # trailing blank to produce trailing newline
    return items


_LINE_BREAKING = ("\n", "\r", "\0")


def _serialize_entry(entry: AuthorizedKeyEntry) -> str:
    if not entry.dirty:
        return entry.raw_line
    # A line break in any field would end the entry there: whatever follows
    # it would be a key of its own, with no options.
    fields = [entry.keytype, entry.key_b64, entry.comment, *entry.unknown_options]
    fields += [str(v) for _n, v in entry.options if not isinstance(v, bool)]
    if any(ch in field for field in fields for ch in _LINE_BREAKING):
        raise ValueError("An authorized_keys entry cannot contain a line break")
    # Options: known first (in stored order), then unknown verbatim.
    opt_pieces: List[str] = []
    for name, value in entry.options:
        tok = _serialize_option(name, value)
        if tok:
            opt_pieces.append(tok)
    opt_pieces.extend(entry.unknown_options)
    line_parts: List[str] = []
    if opt_pieces:
        line_parts.append(",".join(opt_pieces))
    line_parts.append(entry.keytype)
    line_parts.append(entry.key_b64)
    if entry.comment:
        line_parts.append(entry.comment)
    body = " ".join(line_parts)
    if entry.disabled:
        body = "# " + body
    return body


def serialize(items: List[Item]) -> str:
    """Serialize parsed items back to text. Round-trips clean parses byte-identically."""
    lines: List[str] = []
    for item in items:
        if isinstance(item, AuthorizedKeyEntry):
            lines.append(_serialize_entry(item))
        else:
            lines.append(item)
    if not lines:
        return ""
    # If the last item is a passthrough empty string, treat it as trailing newline marker.
    if lines and lines[-1] == "":
        return "\n".join(lines[:-1]) + "\n"
    return "\n".join(lines)
