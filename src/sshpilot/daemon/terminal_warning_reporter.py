"""Tell the clients what ssh warned about for a terminal that works.

ssh writes several lines about one thing, and a server answers for remote
forwards later, so they are gathered for a moment first. By then a terminal
that ends because of them has ended, with the reason in its own failure, and
is not reported here. What ssh says before the login (about a key, about the
host's identity) is kept until the terminal runs.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, Optional, Set, Tuple

from sshpilot.api.events import EventType
from sshpilot.api.models.operations import (
    TerminalForwardFailure,
    TerminalForwardsFailed,
    TerminalSshWarnings,
)

logger = logging.getLogger(__name__)

GATHER_SECONDS = 0.5


class TerminalWarningReporter:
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
        self._forwards: Dict[str, Tuple[Tuple[TerminalForwardFailure, ...], str]] = {}
        self._warnings: Dict[str, Tuple[Tuple[str, ...], Callable[[], str]]] = {}
        self._waiting: Set[str] = set()

    # None of these blocks. Each takes all there is of the session so far.

    def forwards_failed(
        self, session_id: str, failures: Tuple[TerminalForwardFailure, ...], output: str
    ) -> None:
        with self._lock:
            self._forwards[session_id] = (failures, output)
        self.running(session_id)

    def warned(
        self, session_id: str, messages: Tuple[str, ...], output: Callable[[], str]
    ) -> None:
        """``output`` is asked when reporting: more lines follow a first one."""
        with self._lock:
            self._warnings[session_id] = (messages, output)
        self.running(session_id)

    def running(self, session_id: str) -> None:
        """Report what is there, if the session runs by then."""
        with self._lock:
            if session_id in self._waiting or not (
                session_id in self._forwards or session_id in self._warnings
            ):
                return
            self._waiting.add(session_id)
        timer = threading.Timer(self._gather_seconds, self._report, args=(session_id,))
        timer.daemon = True
        timer.start()

    def closed(self, session_id: str) -> None:
        with self._lock:
            self._forwards.pop(session_id, None)
            self._warnings.pop(session_id, None)

    def _report(self, session_id: str) -> None:
        with self._lock:
            self._waiting.discard(session_id)
        try:
            connection_id = self._connection_of(session_id)
            if connection_id is None:
                return
            with self._lock:
                forwards = self._forwards.pop(session_id, None)
                warnings = self._warnings.pop(session_id, None)
            ids = {"connection_id": connection_id, "session_id": session_id}
            if warnings is not None:
                messages, text = warnings
                self._publish(
                    EventType.SESSION_SSH_WARNINGS,
                    TerminalSshWarnings(connection_id, session_id, messages, text()), **ids)
            if forwards is None:
                return
            failures, output = forwards
            # A second terminal to a host cannot open what the first one has
            # open already: nothing is missing.
            missing = tuple(
                item for item in failures
                if not self._opened_elsewhere(session_id, item.port, item.remote))
            if missing:
                self._publish(
                    EventType.SESSION_FORWARDS_FAILED,
                    TerminalForwardsFailed(connection_id, session_id, missing, output), **ids)
        except Exception:
            logger.debug("Could not report ssh's warnings", exc_info=True)
