"""How saved passwords are keyed (pure helpers, no backend access)."""

from __future__ import annotations

import re
from typing import Any, Tuple


_KEY_RE = re.compile(r"\[(.+)\]:(\d+)")


def password_key_host(host: str, port: Any = None) -> str:
    """The host part of a saved password's key: ``[host]:port``.

    Two servers on one address (NAT port forwards, containers, VMs, local
    tunnels to ``localhost:<port>``) are different machines; keyed on the
    host alone, the password saved for one was typed into the other. The
    form is the one ``known_hosts`` uses, with port 22 written out too: a
    key without a port is one saved before the port was part of it, by
    whichever connection to that host saved last.
    """
    host = (host or "").strip()
    if not host:
        return ""
    try:
        number = int(str(port).strip()) if port not in (None, "") else 22
    except (TypeError, ValueError):
        number = 22
    if not 0 < number < 65536:
        number = 22
    return f"[{host}]:{number}"


def split_password_key_host(key_host: str) -> Tuple[str, int]:
    """The host and port of a key; an old, port-less key reads as port 22."""
    match = _KEY_RE.fullmatch(key_host or "")
    if match is None:
        return key_host or "", 22
    return match.group(1), int(match.group(2))


def password_key_uri_host(key_host: str) -> str:
    """``host`` or ``host:port`` of a key, as an ``ssh://`` address has it."""
    host, port = split_password_key_host(key_host)
    if ":" in host:
        host = f"[{host}]"
    return host if port == 22 else f"{host}:{port}"
