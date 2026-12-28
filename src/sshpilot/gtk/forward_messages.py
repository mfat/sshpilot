"""What to say about port forwards that outlive the rule that opened them."""

from __future__ import annotations

from gettext import gettext as _, ngettext
from typing import Iterable, Optional

from ..api.models.operations import TerminalForward, TerminalForwardState


def leftover_forwards_message(
    forwards: Iterable[TerminalForward], terminals: int
) -> Optional[str]:
    """For a saved connection with *terminals* open: which forwards it no
    longer has are still on, and until when. None when there are none."""

    left = [item for item in forwards
            if not item.configured and item.state is not TerminalForwardState.OFF]
    ports = sorted({item.bind_port for item in left if item.bind_port})
    if not ports:
        return None
    if any(item.state is not TerminalForwardState.ON for item in left):
        return _("Port forwarding you changed may stay on until you close all "
                 "terminals to this server.")
    if terminals > 1:
        text = ngettext(
            "Port {ports} stays forwarded until you close all terminals to this server.",
            "Ports {ports} stay forwarded until you close all terminals to this server.",
            len(ports),
        )
    else:
        text = ngettext(
            "Port {ports} stays forwarded until you reconnect or close this terminal.",
            "Ports {ports} stay forwarded until you reconnect or close this terminal.",
            len(ports),
        )
    return text.format(ports=", ".join(map(str, ports)))
