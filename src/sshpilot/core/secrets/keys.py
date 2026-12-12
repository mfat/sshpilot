"""How saved passwords are keyed (pure helpers, no backend access)."""

from __future__ import annotations

from typing import Any


def password_key_host(host: str, port: Any = None) -> str:
    """The host part of a saved password's key: ``host``, or ``[host]:port``.

    Two servers on one address (NAT port forwards, containers, VMs, local
    tunnels to ``localhost:<port>``) are different machines; keyed on the
    host alone, the password saved for one was typed into the other. Port
    22 keeps the bare host, so every entry saved for it stays as it was.
    The bracket form is the one ``known_hosts`` uses.
    """
    host = (host or "").strip()
    try:
        number = int(str(port).strip()) if port not in (None, "") else 22
    except (TypeError, ValueError):
        number = 22
    if not host or number == 22 or not 0 < number < 65536:
        return host
    return f"[{host}]:{number}"
