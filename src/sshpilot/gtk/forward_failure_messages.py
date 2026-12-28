"""The words for port forwards a terminal has to do without.

The reason is ssh's own and stays as it is; the full text is in Details.
"""

from __future__ import annotations

from gettext import gettext as _

from ..api.models.operations import TerminalForwardsFailed


def forwards_failed_message(notice: TerminalForwardsFailed) -> str:
    """One line for the terminal's banner."""

    if len(notice.failures) > 1:
        ports = sorted({item.port for item in notice.failures})
        return _("Some ports weren't forwarded: {ports}").format(
            ports=", ".join(map(str, ports)))
    (failure,) = notice.failures
    if failure.remote:
        return _("Port {port} on the server wasn't forwarded").format(port=failure.port)
    if failure.partial:
        template = _("Port {port} is only partly forwarded: {reason}")
    elif failure.reason:
        template = _("Port {port} wasn't forwarded: {reason}")
    else:
        template = _("Port {port} wasn't forwarded")
    return template.format(port=failure.port, reason=failure.reason)
