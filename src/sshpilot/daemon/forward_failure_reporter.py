"""Tell the clients which forwards a running terminal could not open.

ssh writes the lines about one forward one after another, and a server answers
for remote ones later, so they are gathered for a moment first. By then a
terminal that ends because of them (``ExitOnForwardFailure``) has ended, with
the reason in its own failure, and is not reported here.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, Optional, Tuple

from sshpilot.api.events import EventType
from sshpilot.api.models.operations import TerminalForwardFailure, TerminalForwardsFailed

logger = logging.getLogger(__name__)

GATHER_SECONDS = 0.5


class ForwardFailureReporter:
    def __init__(
        self,
        *,
        connection_of: Callable[[str], Optional[str]],
        opened_elsewhere: Callable[[str, int, bool], bool],
        publish: Callable[..., Any],
        gather_seconds: float = GATHER_SECONDS,
    ) -> None:
        """``connection_of`` answers only for a session that is running."""
        self._connection_of = connection_of
        self._opened_elsewhere = opened_elsewhere
        self._publish = publish
        self._gather_seconds = gather_seconds
        self._lock = threading.Lock()
        self._found: Dict[str, Tuple[Tuple[TerminalForwardFailure, ...], str]] = {}

    def failed(
        self, session_id: str, failures: Tuple[TerminalForwardFailure, ...], output: str
    ) -> None:
        """All failures of the session so far. Does not block."""

        with self._lock:
            waiting = session_id in self._found
            self._found[session_id] = (failures, output)
        if not waiting:
            timer = threading.Timer(self._gather_seconds, self._report, args=(session_id,))
            timer.daemon = True
            timer.start()

    def _report(self, session_id: str) -> None:
        with self._lock:
            failures, output = self._found.pop(session_id)
        try:
            connection_id = self._connection_of(session_id)
            if connection_id is None:
                return
            # A second terminal to a host cannot open what the first one has
            # open already: nothing is missing.
            missing = tuple(
                item for item in failures
                if not self._opened_elsewhere(session_id, item.port, item.remote))
            if not missing:
                return
            self._publish(
                EventType.SESSION_FORWARDS_FAILED,
                TerminalForwardsFailed(connection_id, session_id, missing, output),
                connection_id=connection_id, session_id=session_id,
            )
        except Exception:
            logger.debug("Could not report failed forwards", exc_info=True)
