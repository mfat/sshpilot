"""What a terminal's banner says of port forwards ssh could not open.

ssh's own lines, as they are: the user knows them, and can search for them.
"""

from __future__ import annotations

import re
from typing import Tuple

from ..api.models.operations import TerminalForwardsFailed


def forwards_failed_lines(notice: TerminalForwardsFailed) -> Tuple[str, ...]:
    """The line of each failure that says most: the first about its port or file."""

    written = notice.output.splitlines()
    found = []
    for failure in notice.failures:
        listen = re.escape(failure.listen)
        about = re.compile(
            rf"^unix_listener: .*{listen}|getaddrinfo\({listen}\)|path too long: {listen}$"
            rf"|remote port forwarding failed for listen path {listen}$" if failure.listen
            else rf"remote port forwarding failed for listen port {failure.port}$" if failure.remote
            else rf"^bind \[.*\]:{failure.port}: |cannot listen to port: {failure.port}$")
        line = next((line for line in written if about.search(line)), None)
        if line is not None and line not in found:
            found.append(line)
    return tuple(found)
