"""Show the daemon prompts of one operation that has no view of its own.

A plugin's command (``ctx.run_command``) raises host-key, password and OTP
prompts like a terminal does, but nothing presents them unless a
:class:`DaemonInteractionDialogs` is bound to its operation. The plugin host
is shared with the daemon's import closure and must not import UI code, so it
asks the main window, which calls this.
"""

from __future__ import annotations

from typing import Any, Optional


def bind_operation_prompts(window: Any, operation_id: Any) -> Optional[Any]:
    """Return a presenter bound to ``operation_id`` (call ``close()`` on it
    when the operation ends), or ``None`` when the window has no daemon
    client or bridge yet."""
    client = getattr(window, "client", None)
    bridge = getattr(window, "client_bridge", None)
    if client is None or bridge is None or not operation_id:
        return None
    from sshpilot.api.models.common import SessionId
    from sshpilot.daemon_interaction_dialogs import DaemonInteractionDialogs

    dialogs = DaemonInteractionDialogs(client, bridge, window)
    dialogs.set_session(SessionId(str(operation_id)))
    return dialogs
