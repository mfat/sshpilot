"""Count the round trips an SFTP operation takes, without a clock.

Whether requests are pipelined is a property of the order of sends and
waits, not of speed. Timing a delayed link to find out made mandatory tests
depend on how fast the runner was: on Windows CI local file work alone was
worth dozens of 30 ms "round trips".

Here the server's replies are held back. When the client has to wait for a
reply, everything it has sent so far is answered at once, and that is one
round trip. Requests sent together share one; a request that needs an earlier
reply costs another. The count is the same on any machine.
"""
from __future__ import annotations

import subprocess
import threading
from types import SimpleNamespace
from typing import List

from sshpilot.sftp import client as client_module
from sshpilot.sftp.client import OpenSSHSFTPClient

#: The round-trip time the adaptive request window is told about.
VIRTUAL_RTT = 0.05
#: Only ends a test that hangs; no result depends on it.
_HANG = 120


class _HeldReplies:
    """The server's output, readable only as far as replies were released."""

    def __init__(self, source) -> None:
        self._source = source
        self._cond = threading.Condition()
        self._packets: List[bytes] = []
        self._released = 1          # the VERSION packet answers no request
        self._buffer = b""
        self._eof = False
        self._pump = threading.Thread(target=self._read_packets, daemon=True)
        self._pump.start()

    def _read_packets(self) -> None:
        while True:
            try:
                head = self._source.read(4)
                body = self._source.read(int.from_bytes(head, "big")) if len(head) == 4 else b""
            except (OSError, ValueError):
                head = b""
            with self._cond:
                if len(head) < 4:
                    self._eof = True
                else:
                    self._packets.append(head + body)
                self._cond.notify_all()
                if self._eof:
                    return

    def release(self, count: int) -> None:
        with self._cond:
            self._released += count
            self._cond.notify_all()

    def read(self, size: int) -> bytes:
        with self._cond:
            while not self._buffer:
                if self._released and self._packets:
                    self._released -= 1
                    self._buffer = self._packets.pop(0)
                elif self._eof:
                    return b""
                else:
                    self._cond.wait()
            data, self._buffer = self._buffer[:size], self._buffer[size:]
            return data

    def join(self) -> None:
        self._pump.join(timeout=_HANG)


class RoundTripClient(OpenSSHSFTPClient):
    """``round_trips`` counts how often the client had to wait for the link."""

    def __init__(self, stdin, stdout, **kwargs) -> None:
        self._replies = _HeldReplies(stdout)
        self._turn = threading.RLock()
        self._unanswered: List = []
        self.round_trips = 0
        super().__init__(stdin, self._replies, **kwargs)

    def _send(self, ptype, payload):
        # One lock over the write and the bookkeeping: replies come in the
        # order the server got the requests.
        with self._turn:
            slot = super()._send(ptype, payload)
            self._unanswered.append(slot)
            return slot

    def _wait(self, slot):
        with self._turn:
            if not slot.event.is_set():
                answered, self._unanswered = self._unanswered, []
                self.round_trips += 1
                self._replies.release(len(answered))
                for sent in answered:
                    assert sent.event.wait(_HANG), "the SFTP server stopped answering"
        return super()._wait(slot)


class RoundTripSession:
    """A :class:`RoundTripClient` on a real ``sftp-server``."""

    def __init__(self, server: str, monkeypatch) -> None:
        self.process = subprocess.Popen(
            [server], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        self.client = RoundTripClient(
            self.process.stdin, self.process.stdout, on_close=self.process.terminate
        )
        # The request window adapts to the time a window takes to drain; it
        # sees the link's, not the machine's.
        monkeypatch.setattr(client_module, "time", SimpleNamespace(
            monotonic=lambda: self.client.round_trips * VIRTUAL_RTT))
        self.client.start()
        self.client.round_trips = 0

    @property
    def round_trips(self) -> int:
        return self.client.round_trips

    def __enter__(self) -> "RoundTripSession":
        return self

    def __exit__(self, *_exc) -> None:
        self.client.close()
        self.process.wait(timeout=_HANG)
        self.client._replies.join()
        self.process.stdout.close()
