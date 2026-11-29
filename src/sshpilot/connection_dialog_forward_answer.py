"""The forwarding rules OpenSSH opens for the connection being edited.

Local, remote and dynamic forwards accumulate: every matching ``Host`` or
``Match`` block, the top of the file, included files and Settings ▸ SSH
Options all add theirs, and ``ClearAllForwardings yes`` drops them all.
The Port Forwarding page edits only the rules of the host's own block, so
it also has to say which other rules OpenSSH opens, and where each is set:
deleting a rule here does not stop one inherited from ``Host *``.

``ssh -G`` (the evaluation's values) is the list OpenSSH opens. Each entry
is matched to the line of the edited file that supplies it, the way the
"Keys OpenSSH offers" list names a key's block; an entry no line of that
file supplies comes from an included file, the system-wide file or
Settings. ``ssh -G`` prints a phantom ``dynamicforward`` for every
``LocalForward`` whose destination is a Unix socket (OpenSSH 10.2); those
are dropped.

No GTK here: the rules are tested headless.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .connection_dialog_draft import _own_blocks
from .ssh_config_blocks import HOST, scan_blocks

FORWARD_KEYWORDS = ("localforward", "remoteforward", "dynamicforward")

#: The ssh_config spelling of each keyword, for a rule shown as written.
KEYWORD_SPELLING = {
    "localforward": "LocalForward",
    "remoteforward": "RemoteForward",
    "dynamicforward": "DynamicForward",
}

_PATH = "path"


@dataclass(frozen=True)
class EffectiveForward:
    """One forward OpenSSH opens for the host, in ``ssh -G``'s order.

    ``value`` is the line as written when a line of the edited file
    supplies it, else as ``ssh -G`` prints it. ``origin`` is ``"host"`` for
    the host's own block, ``"block"`` for another block of the file
    (``block`` is its header, empty for the top of the file), ``"forced"``
    for Settings ▸ SSH Options and ``""`` when no line of the edited file
    supplies it (an included or the system-wide file). ``line`` is its line
    number in the edited file (0 when unknown). ``editable`` is true for a
    rule of the host's own block that the rule list shows.
    """

    keyword: str
    value: str
    origin: str = ""
    block: str = ""
    line: int = 0
    editable: bool = False

    @property
    def directive(self) -> str:
        """The rule as an ssh_config line ("LocalForward 8080 web:80")."""
        return f"{KEYWORD_SPELLING.get(self.keyword, self.keyword)} {self.value}"


@dataclass(frozen=True)
class ForwardAnswer:
    """What the Port Forwarding page shows besides its own rules."""

    #: Every forward OpenSSH opens, in its order.
    forwards: Tuple[EffectiveForward, ...] = ()
    #: ``ClearAllForwardings yes`` is in force: OpenSSH opens none.
    cleared: bool = False

    @property
    def inherited(self) -> Tuple[EffectiveForward, ...]:
        """The forwards set outside the host's own block."""
        return tuple(item for item in self.forwards if item.origin != "host")

    @property
    def kept(self) -> Tuple[EffectiveForward, ...]:
        """The host's own forwards the rule list cannot edit (port 0, Unix
        sockets): shown read-only, kept as written on save."""
        return tuple(
            item for item in self.forwards if item.origin == "host" and not item.editable
        )


def _port(text: str):
    text = text.strip()
    return int(text) if text.isdigit() else text


def _endpoint(text: str):
    """``(host, port)`` of one side of a forward, as OpenSSH reads it:
    ``(None, port)`` for a bare port, ``("path", path)`` for a socket."""
    text = text.strip()
    if text.startswith("["):
        close = text.find("]")
        if close > 0 and text[close + 1:close + 2] == ":":
            return text[1:close], _port(text[close + 2:])
    if "/" in text:
        return _PATH, text
    if ":" in text:
        host, port = text.rsplit(":", 1)
        return host.strip("[]"), _port(port)
    return None, _port(text)


def canonical_forward(keyword: str, value: str) -> Optional[tuple]:
    """A forward as a comparable value: an authored line and ``ssh -G``'s
    spelling of it ("8080 localhost:80" / "8080 [localhost]:80") compare
    equal. None for an empty value."""
    tokens = str(value or "").split()
    if not tokens:
        return None
    listen = _endpoint(tokens[0])
    if keyword == "dynamicforward":
        return keyword, listen
    if len(tokens) > 1:
        dest = _endpoint(tokens[1])
    elif keyword == "remoteforward":
        dest = ("socks", 0)  # ssh -G: "RemoteForward 9000 [socks]:0"
    else:
        dest = None
    return keyword, listen, dest


def forward_rule(item: EffectiveForward) -> Optional[Dict]:
    """*item* as a rule dict the rule rows can draw; None for a socket or
    a form they do not know (it is shown as written)."""
    canon = canonical_forward(item.keyword, item.value)
    if canon is None:
        return None
    (bind, port) = canon[1]
    if bind == _PATH or not isinstance(port, int) or not port:
        return None
    rule = {"listen_addr": "*" if bind == "" else (bind or ""), "listen_port": port}
    if item.keyword == "dynamicforward":
        return dict(rule, type="dynamic")
    dest = canon[2]
    if dest is None or dest[0] == _PATH or not isinstance(dest[1], int):
        return None
    if item.keyword == "localforward":
        return dict(rule, type="local", remote_host=dest[0] or "", remote_port=dest[1])
    if dest == ("socks", 0):
        return dict(rule, type="remote", socks=True)
    return dict(rule, type="remote", local_host=dest[0] or "", local_port=dest[1])


def _effective_values(evaluation) -> List[Tuple[str, str]]:
    found = [
        (str(pair.key).lower(), str(pair.value))
        for pair in (getattr(evaluation, "values", None) or ())
        if str(pair.key).lower() in FORWARD_KEYWORDS
    ]
    # OpenSSH 10.2's ssh -G prints each LocalForward to a Unix socket a
    # second time, as a dynamicforward of the same listener: drop it.
    for key, value in list(found):
        canon = canonical_forward(key, value)
        if key != "localforward" or canon is None or not canon[2] or canon[2][0] != _PATH:
            continue
        phantom = next(
            (
                entry for entry in found
                if entry[0] == "dynamicforward"
                and canonical_forward(*entry) == ("dynamicforward", canon[1])
            ),
            None,
        )
        if phantom is not None:
            found.remove(phantom)
    return found


def read_forwards(evaluation, draft_text: str, host: str) -> Optional[ForwardAnswer]:
    """The forwards OpenSSH opens for *host*; None without an answer (no
    evaluation, a rejected draft, a command waiting for consent)."""
    from .core.connections.ssh_config_loader import forward_spec_is_editable

    if evaluation is None or not getattr(evaluation, "evaluated", True):
        return None
    if getattr(evaluation, "errors", None) or getattr(evaluation, "pending_exec", None):
        return None
    pairs = getattr(evaluation, "values", None) or ()
    if not pairs:
        return None
    cleared = any(
        str(pair.key).lower() == "clearallforwardings"
        and str(pair.value).strip().lower() == "yes"
        for pair in pairs
    )
    applying = {
        int(line.line)
        for line in getattr(evaluation, "lines", ()) or ()
        if getattr(getattr(line, "state", None), "value", "") == "accumulated"
    }
    own = {
        item.line for block in _own_blocks(draft_text, host) for item in block.lines
    }
    candidates = []  # [canonical, line, value, origin, header, used]
    for block in scan_blocks(draft_text):
        header = "" if not block.line else (
            ("Host " if block.kind == HOST else "Match ") + block.patterns
        )
        for item in block.lines:
            if item.keyword not in FORWARD_KEYWORDS or item.line not in applying:
                continue
            candidates.append([
                canonical_forward(item.keyword, item.value), item.line, item.value,
                "host" if item.line in own else "block", header, False,
            ])
    forced = {
        canonical_forward(str(pair.key).lower(), str(pair.value))
        for pair in getattr(evaluation, "forced", ()) or ()
        if str(pair.key).lower() in FORWARD_KEYWORDS
    }
    forwards: List[EffectiveForward] = []
    for key, value in _effective_values(evaluation):
        canon = canonical_forward(key, value)
        match = next((c for c in candidates if not c[5] and c[0] == canon), None)
        if match is None:
            forwards.append(
                EffectiveForward(key, value, "forced" if canon in forced else "")
            )
            continue
        match[5] = True
        _canon, line, authored, origin, header, _used = match
        forwards.append(EffectiveForward(
            key, authored, origin, header, line,
            editable=origin == "host" and forward_spec_is_editable(key, authored),
        ))
    return ForwardAnswer(tuple(forwards), cleared)
