"""Lossless per-file SSH config document model.

Parses one ssh_config file into an ordered list of nodes that keep every
byte of the source: ``HostBlock`` for editable ``Host`` stanzas, ``RawSpan``
for everything else (comments, blank lines, Match blocks, Include lines,
global directives). ``text()`` re-serializes byte-for-byte; that invariant is
asserted at parse time.

Block boundaries follow the long-standing scanner rule used across
connection_manager: a block starts at a line whose keyword is ``Host``
(any ssh_config(5) separator form) and runs until the next
``Host``/``Match``/``Include`` header — trailing comments/blank lines before
the next header belong to the preceding block's span.

``Host`` blocks are modeled because they are the only thing the app edits;
``Match`` blocks are modeled (lines only, never edited) because the loader
collects them as preservation rules. Everything else stays ``RawSpan``.
Multi-file resolution (Include) stays in ``ssh_config_utils`` — a document
is always a single file.
"""

import re
import shlex
import sys
from dataclasses import dataclass, field
from typing import AbstractSet, Iterable, List, Optional, Sequence, Set, Tuple, Union

# Per ssh_config(5): "Configuration options may be separated by whitespace or
# optional whitespace and exactly one '='". A keyword and its argument may be
# separated by any run of whitespace (spaces or tabs) or by a single '=' with
# optional surrounding whitespace.
_CONFIG_OPTION_RE = re.compile(r'^(\S+?)(?:\s*=\s*|\s+)(.*)$')

# Directives whose value OpenSSH keeps as the rest of the line, a trailing
# "# ..." included (it reaches the shell, which reads it as a comment).
RAW_LINE_DIRECTIVES = frozenset(
    ('proxycommand', 'remotecommand', 'localcommand', 'knownhostscommand')
)


def strip_inline_comment(key: Optional[str], value: Optional[str]) -> Optional[str]:
    """Drop a trailing comment from a directive's value, as OpenSSH does.

    OpenSSH's argv_split() ends the arguments at an unquoted, unescaped
    ``#`` that starts a word: ``Port 2222 # alternate`` is ``2222`` and
    ``AddKeysToAgent confirm 10m # x`` keeps both arguments. ``a#b``,
    ``"a # b"`` and ``\\#`` are not comments. Command directives are
    returned unchanged (:data:`RAW_LINE_DIRECTIVES`).
    """
    if not value or '#' not in value or (key or '').lower() in RAW_LINE_DIRECTIVES:
        return value
    quote = ''
    at_word_start = True
    i = 0
    while i < len(value):
        c = value[i]
        if c == '\\' and i + 1 < len(value):
            at_word_start = False
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ''
        elif c in '"\'':
            quote = c
        elif c in ' \t':
            at_word_start = True
            i += 1
            continue
        elif c == '#' and at_word_start:
            return value[:i].rstrip() or None
        at_word_start = False
        i += 1
    return value


_KEYWORD_END_RE = re.compile(r'[^ \t\r\n"=]*')


def _dequote_keyword(line: str, *, may_skip_empty: bool = True) -> Optional[str]:
    """*line* with a quoted keyword unquoted the way OpenSSH reads it.

    OpenSSH's ``strdelim`` drops quotes from the keyword: ``"Host" x``,
    ``"Host"x`` and ``Host"" x`` are all ``Host x`` and start a block. One
    empty leading ``""`` is skipped; a second, or an unmatched quote, makes
    ssh ignore the line, and ``None`` is returned. A line whose keyword has
    no quote comes back unchanged.
    """
    stripped = line.lstrip(" \t")
    if '"' not in line and stripped[:1] != "=":
        return line                     # nearly every line; this runs on each
    if stripped.startswith("="):
        # An empty first token, cut at one "=": skipped once, like "".
        rest = stripped[1:].lstrip(" \t\r\n")
        if not may_skip_empty or not rest:
            return None
        return _dequote_keyword(rest, may_skip_empty=False)
    end = _KEYWORD_END_RE.match(stripped).end()
    if end >= len(stripped) or stripped[end] != '"':
        return line
    after = stripped[end + 1:]
    close = after.find('"')
    if close < 0:
        return None
    keyword = stripped[:end] + after[:close]
    rest = after[close + 1:].lstrip(" \t\r\n")
    if not keyword:
        if not may_skip_empty or not rest:
            return None
        return _dequote_keyword(rest, may_skip_empty=False)
    return f"{keyword} {rest}" if rest else keyword


def _split_config_option(line: str) -> Tuple[Optional[str], Optional[str]]:
    """Split a config line into (key, value) honouring whitespace and '=' separators.

    Returns ``(None, None)`` for lines that carry no value (a bare keyword).
    """
    line = _dequote_keyword(line)
    if line is None:
        return None, None
    match = _CONFIG_OPTION_RE.match(line)
    if not match:
        return None, None
    key, value = match.group(1), match.group(2).strip()
    if not value:
        return None, None
    return key, value


def _split_keyword(line: str) -> Tuple[str, str]:
    """Return ``(lowercased keyword, remainder)`` for a config line.

    Honours every ssh_config(5) separator, so ``Host x``, ``Host=x``,
    ``Host = x`` and tab-separated forms all yield ``('host', 'x')``. A bare
    keyword with no argument yields ``('host', '')``.
    """
    line = _dequote_keyword(line)
    if line is None:
        return '', ''
    match = _CONFIG_OPTION_RE.match(line)
    if match:
        return match.group(1).lower(), match.group(2).strip()
    return line.strip().lower(), ''


def split_host_tokens(remainder: str) -> List[str]:
    """Tokenize a Host header's argument, falling back to whitespace split
    when quoting is unbalanced (the same tolerance the scanners had).

    An unquoted ``#`` starting a word ends the line, as in OpenSSH:
    ``Host t # prod`` declares ``t`` only.
    """
    remainder = _without_header_comment(remainder or '')
    if not remainder:
        return []
    try:
        return shlex.split(remainder)
    except ValueError:
        return [t for t in remainder.split() if t]


def _without_header_comment(text: str) -> str:
    """*text* up to an unquoted ``#`` that starts a word."""
    quote = ''
    index = 0
    while index < len(text):
        char = text[index]
        if char == '\\' and index + 1 < len(text):
            index += 2
            continue
        if quote:
            if char == quote:
                quote = ''
        elif char in '"\'':
            quote = char
        elif char == '#' and (index == 0 or text[index - 1] in ' \t'):
            return text[:index].rstrip()
        index += 1
    return text


def _openssh_argv_split(text: str, comments: bool = False) -> List[str]:
    """OpenSSH's ``argv_split`` (misc.c): how ssh itself splits arguments.

    A backslash escapes only a quote, a backslash, or (outside quotes) a
    space; any other backslash is kept, so ``C:\\Users\\me\\x`` survives.
    With *comments*, an unquoted ``#`` starting a word ends the line, as it
    does for every directive but the command ones (``Host a #b`` names ``a``).
    """
    args: List[str] = []
    index, length = 0, len(text)
    while index < length:
        while index < length and text[index] in ' \t':
            index += 1
        if index >= length:
            break
        if comments and text[index] == '#':
            break
        token: List[str] = []
        quote = ''
        while index < length:
            char = text[index]
            following = text[index + 1] if index + 1 < length else ''
            if char == '\\':
                if following in ('\'', '"', '\\') or (not quote and following == ' '):
                    index += 1
                    token.append(following)
                else:
                    token.append(char)
            elif not quote and char in ' \t':
                break
            elif not quote and char in '"\'':
                quote = char
            elif quote and char == quote:
                quote = ''
            else:
                token.append(char)
            index += 1
        if quote:
            raise ValueError("unterminated quoted argument")
        args.append(''.join(token))
    return args


def split_include_args(remainder: str) -> List[str]:
    """Tokenize an ``Include`` line's argument the way ssh will read it.

    On Windows paths carry backslashes, which ``shlex`` would strip
    (``C:\\Users\\me\\x`` became ``C:Usersmex``), so OpenSSH's own rules
    apply there. Elsewhere ``shlex.split`` is kept as it was.
    """
    if sys.platform == 'win32':
        return _openssh_argv_split(remainder)
    return shlex.split(remainder)


def include_patterns(line: str):
    """The path patterns of an ``Include`` line, or ``None`` for any other line.

    The keyword is read the way OpenSSH reads every keyword: case-insensitive
    and separated from its argument by blanks, tabs or ``=``. Raises
    ``ValueError`` for an argument that cannot be tokenized.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith('#'):
        return None
    keyword, remainder = _split_keyword(stripped)
    if keyword != 'include':
        return None
    return split_include_args(remainder)


_BLOCK_HEADERS = ('host', 'match', 'include')

_CONFIG_LINE_RE = re.compile(r'[^\n]*\n|[^\n]+')


def split_config_lines(text: str, keepends: bool = False) -> List[str]:
    """``str.splitlines()`` for ssh_config text: only LF ends a line.

    ``str.splitlines()`` also breaks on a lone CR, VT, FF, FS/GS/RS, NEL,
    U+2028 and U+2029. OpenSSH does not, so the tail of what it reads as one
    comment or value would be parsed here as a directive of its own -- and a
    ``ProxyCommand`` runs locally. Read the text with ``newline=''``: universal
    newlines turn a lone CR into LF before this sees it.
    """
    lines = _CONFIG_LINE_RE.findall(text)
    if keepends:
        return lines
    return [line.rstrip('\r\n') for line in lines]


@dataclass
class HostBlock:
    """One editable ``Host`` stanza, lines kept verbatim (header included)."""
    tokens: List[str]
    lines: List[str] = field(default_factory=list)

    def text(self) -> str:
        return ''.join(self.lines)


def is_concrete_host_block(block: HostBlock) -> bool:
    """Return whether a Host stanza contains only literal alias tokens.

    Wildcard and negated Host stanzas are OpenSSH matching rules, not
    authoring declarations for one saved connection.
    """
    return bool(block.tokens) and all(
        "*" not in token and "?" not in token and not token.startswith("!")
        for token in block.tokens
    )


def is_literal_host_token(token: str) -> bool:
    """A ``Host`` token that names one host: no wildcard, no negation."""
    return bool(token) and "*" not in token and "?" not in token and not token.startswith("!")


def _wildcard_covers(pattern: str, name: str) -> bool:
    """ssh_config(5) pattern matching: ``*`` any run, ``?`` one character."""
    expression = "".join(
        ".*" if char == "*" else "." if char == "?" else re.escape(char)
        for char in pattern
    )
    return re.fullmatch(expression, name) is not None


def declared_hosts(tokens, claimed: Optional[AbstractSet[str]] = None) -> List[str]:
    """The hosts a ``Host`` line declares, whatever else is on the line.

    ``Host *.prod edge`` is a matching rule *and* declares ``edge``:
    ``ssh edge`` uses the block, and would not without the name there.

    In ``Host old *`` the name adds nothing to OpenSSH, the wildcard beside
    it already matches it: the line is a rule, and ``old`` is declared where
    it stands without one. When it stands nowhere else, though, this line
    is the only place the name is written, and it declares it: pass
    *claimed*, the names the configuration declares the first way
    (:func:`claimed_hosts`), to count those. Without it, only the first way
    counts. A name a negation on the line matches is never declared by it,
    either way: ``ssh`` that name skips the block.
    """
    wildcards = [
        token for token in tokens
        if not token.startswith("!") and ("*" in token or "?" in token)
    ]
    negations = [token[1:] for token in tokens if token.startswith("!")]
    declared = []
    for token in tokens:
        if not is_literal_host_token(token):
            continue
        if any(_wildcard_covers(pattern, token) for pattern in negations):
            continue                    # ``Host old !old``: ssh old skips it
        if not any(_wildcard_covers(pattern, token) for pattern in wildcards):
            declared.append(token)
        elif claimed is not None and token not in claimed:
            declared.append(token)
    return declared


def claimed_hosts(token_lines: Iterable[Sequence[str]]) -> Set[str]:
    """The names *token_lines* (``Host`` lines' tokens, across the whole
    configuration) declare without a wildcard beside them covering them:
    the names a ``Host old *`` line leaves to those lines."""
    return {name for tokens in token_lines for name in declared_hosts(tokens)}


def literal_host_tokens(
    block: HostBlock, claimed: Optional[AbstractSet[str]] = None
) -> List[str]:
    """The hosts *block*'s ``Host`` line declares: see :func:`declared_hosts`."""
    return declared_hosts(block.tokens, claimed)


def declares_host(
    block: HostBlock, alias: str, claimed: Optional[AbstractSet[str]] = None
) -> bool:
    """Whether *block*'s ``Host`` line declares *alias*."""
    return alias in declared_hosts(block.tokens, claimed)


@dataclass
class MatchBlock:
    """One ``Match`` stanza, lines verbatim. Never edited; the loader keeps
    these as preservation rules."""
    lines: List[str] = field(default_factory=list)

    def text(self) -> str:
        return ''.join(self.lines)


@dataclass
class RawSpan:
    """Any run of lines the app never edits — preserved byte-for-byte."""
    lines: List[str] = field(default_factory=list)

    def text(self) -> str:
        return ''.join(self.lines)


Node = Union[HostBlock, MatchBlock, RawSpan]


class SSHConfigDocument:
    """Ordered, lossless view of one ssh_config file."""

    def __init__(self, nodes: List[Node], path: Optional[str] = None,
                 newline: str = '\n'):
        self.nodes = nodes
        self.path = path
        # The file's line-ending style; generated lines are converted to it
        # via render_lines() so an edit never mixes endings.
        self.newline = newline

    @classmethod
    def parse_text(cls, text: str, path: Optional[str] = None) -> 'SSHConfigDocument':
        lines = split_config_lines(text, keepends=True)
        nodes: List[Node] = []
        raw: List[str] = []

        def flush_raw():
            if raw:
                nodes.append(RawSpan(lines=list(raw)))
                raw.clear()

        i = 0
        while i < len(lines):
            keyword, remainder = _split_keyword(lines[i].lstrip())
            if keyword in ('host', 'match'):
                flush_raw()
                if keyword == 'host':
                    block: Node = HostBlock(tokens=split_host_tokens(remainder),
                                            lines=[lines[i]])
                else:
                    block = MatchBlock(lines=[lines[i]])
                i += 1
                while i < len(lines) and \
                        _split_keyword(lines[i].strip())[0] not in _BLOCK_HEADERS:
                    block.lines.append(lines[i])
                    i += 1
                nodes.append(block)
                continue
            raw.append(lines[i])
            i += 1
        flush_raw()

        doc = cls(nodes, path=path,
                  newline='\r\n' if '\r\n' in text else '\n')
        # Losslessness is the whole point — fail loudly, not subtly.
        assert doc.text() == text, "SSHConfigDocument lost bytes while parsing"
        return doc

    @classmethod
    def parse_file(cls, path: str) -> 'SSHConfigDocument':
        # newline='' disables universal-newline translation so CRLF configs
        # are seen (and re-serialized) byte-for-byte.
        with open(path, encoding='utf-8', newline='') as f:
            return cls.parse_text(f.read(), path=path)

    def text(self) -> str:
        return ''.join(node.text() for node in self.nodes)

    def render_lines(self, lines: List[str]) -> List[str]:
        """Convert lines to this document's newline style so edits never mix
        endings. Idempotent: input may mix generated LF lines with preserved
        lines that already carry the document's CRLF (a bare replace would
        double-convert those to CR CR LF)."""
        if self.newline == '\n':
            return list(lines)
        return [line.replace('\r\n', '\n').replace('\n', self.newline)
                for line in lines]

    def host_blocks(self, token: Optional[str] = None) -> List[HostBlock]:
        """All Host blocks, or only those whose token list contains *token*
        (exact membership — no pattern matching, same as the scanners)."""
        blocks = [n for n in self.nodes if isinstance(n, HostBlock)]
        if token is None:
            return blocks
        return [b for b in blocks if token in b.tokens]
