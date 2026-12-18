"""One open SSH login per host for repeated commands, without multiplexing.

Host Info asks a host for new readings every couple of seconds.  Where OpenSSH
can share a connection, each reading is a cheap channel on the shared master.
Where it cannot (Windows, or a socket directory no master can listen in) each
one used to be a complete new login.

Here the daemon logs in once and leaves a plain ``/bin/sh`` reading its
standard input on the host.  A command is written to it when somebody asks for
one, between two random markers that tell its output and exit status apart.
Each command runs in a shell of its own, its text handed over as data, with
standard input from ``/dev/null``: exactly as ``ssh host command`` would run
it, so it can neither break the markers nor change what the next one sees.
Nothing runs on the host in between, and nothing can be left behind: when the
connection ends, for whatever reason, the shell reads end-of-file and exits.

A command is sent once.  If its answer is lost, it is not sent again: it may
have run.  Cancelling one ends the login, as cancelling ``ssh host command``
ends that ssh.

The caller opens the child (through the launch choke point,
:mod:`sshpilot.daemon.ssh_launch`); this module only owns it afterwards.
"""

from __future__ import annotations

import logging
import os
import queue
import re
import secrets
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from sshpilot.api.errors import ErrorCode, SshPilotError

from .operation_runtime import OperationCancelled
from .process_registry import forget_owned_process

logger = logging.getLogger(__name__)

#: What runs on the host: a shell that reads commands until end-of-file.
REMOTE_SHELL = "/bin/sh"

#: A login nobody has used for this long is closed.  Longer than the slowest
#: sampling interval (10 s, an unfocused window), short enough that closing a
#: Dashboard also ends its login soon.
IDLE_SECONDS = 60.0

#: A host that keeps dropping the connection must not be logged in to again
#: for every reading: background commands reopen it at most this often.
REOPEN_SECONDS = 30.0

_POLL = 0.05
_CHUNK_BYTES = 16_384
_STDERR_LIMIT = 65_536
#: Output waiting to be collected before the reader stops reading: an
#: abandoned command on a chatty host must not fill the daemon's memory.
_BACKLOG_LIMIT = 1_048_576
#: Longer than an end marker, which may arrive split over two reads.
_OVERLAP = 128
_TERMINATION_GRACE = 1.0

#: ``(exit_code, stdout, stderr, truncated, timed_out)``, as the one-shot
#: runner answers.
CommandResult = Tuple[int, str, str, bool, bool]


class _Channel:
    """One child whose remote end is a shell reading standard input."""

    def __init__(self, process: Any, identity: object) -> None:
        self.process = process
        self.identity = identity
        #: The host has answered, so the login worked.
        self.established = False
        #: Ended by :meth:`ProbeChannels.close_all`, not by the host.
        self.retired = False
        self.last_used = time.monotonic()
        self._changed = threading.Condition()
        self._out = bytearray()
        self._err = bytearray()
        self._out_ended = False
        self._closed = False
        self._input: "queue.SimpleQueue[Optional[bytes]]" = queue.SimpleQueue()
        self._readers = [
            threading.Thread(target=target, daemon=True, name=f"sshpilot-probe-{name}")
            for name, target in (
                ("stdout", self._read_stdout), ("stderr", self._read_stderr),
            )
        ]
        # Writing has its own thread: ssh does not read its input before the
        # login is through, and a full pipe would block a cancel until then.
        self._writer = threading.Thread(
            target=self._write, daemon=True, name="sshpilot-probe-stdin"
        )
        for thread in (*self._readers, self._writer):
            thread.start()

    # -- pipes ----------------------------------------------------------

    def _read_stdout(self) -> None:
        try:
            while True:
                chunk = self.process.stdout.read(_CHUNK_BYTES)
                if not chunk:
                    break
                with self._changed:
                    while len(self._out) >= _BACKLOG_LIMIT and not self._closed:
                        self._changed.wait()
                    if self._closed:
                        break
                    self._out.extend(chunk)
                    self._changed.notify_all()
        except (OSError, ValueError):
            pass
        with self._changed:
            self._out_ended = True
            self._changed.notify_all()

    def _read_stderr(self) -> None:
        try:
            while True:
                chunk = self.process.stderr.read(_CHUNK_BYTES)
                if not chunk:
                    return
                with self._changed:
                    self._err.extend(chunk)
                    del self._err[:-_STDERR_LIMIT]
        except (OSError, ValueError):
            pass

    def _write(self) -> None:
        stdin = self.process.stdin
        try:
            while True:
                data = self._input.get()
                if data is None:
                    break
                view = memoryview(data)
                while view:
                    view = view[stdin.write(view) or 0:]
        except (OSError, ValueError):
            pass
        try:
            stdin.close()
        except (OSError, ValueError):
            pass

    # -- commands -------------------------------------------------------

    @property
    def alive(self) -> bool:
        return not self._closed and not self._out_ended and self.process.poll() is None

    def run(self, command: str, *, timeout: Optional[float], limit: int,
            cancel_event: threading.Event) -> CommandResult:
        """Run one command; the channel stays open unless it broke.

        Raises :class:`OperationCancelled` at once when cancelled; the caller
        then ends the login, which is what stops the command.
        """

        mark = secrets.token_hex(16)
        begin = f"==begin-{mark}==\n".encode("ascii")
        end = re.compile(rf"\n==end-{mark}== (\d+)\r?\n".encode("ascii"))
        with self._changed:
            if self.established:
                self._err.clear()
        if not command.endswith("\n"):
            command += "\n"
        # The quoted here-document hands the text over untouched: nothing in
        # it is expanded, and only a line equal to the random delimiter ends it.
        self._input.put(
            (
                f'echo "==begin-{mark}=="\n'
                f"__sshpilot_command=$(cat <<'==command-{mark}=='\n"
                f"{command}==command-{mark}==\n)\n"
                f'{REMOTE_SHELL} -c "$__sshpilot_command" </dev/null; '
                f'printf "\\n==end-{mark}== %s\\n" "$?"\n'
            ).encode()
        )
        started = time.monotonic()
        body = bytearray()
        begun = truncated = False
        while True:
            if cancel_event.is_set():
                raise OperationCancelled()
            if timeout is not None and time.monotonic() - started >= float(timeout):
                self.close()
                return (
                    self._exit_code(), bytes(body[:limit]).decode("utf-8", "replace"),
                    self._stderr(), truncated, True,
                )
            with self._changed:
                if not self._out and not self._out_ended:
                    self._changed.wait(_POLL)
                chunk = bytes(self._out)
                self._out.clear()
                ended = self._out_ended
                self._changed.notify_all()
            if chunk:
                body.extend(chunk)
                if not begun:
                    position = body.find(begin)
                    if position >= 0:
                        # Anything before it is a login script's greeting or
                        # the answer to an abandoned command.
                        del body[:position + len(begin)]
                        begun = self.established = True
                if begun:
                    match = end.search(body, max(0, len(body) - len(chunk) - _OVERLAP))
                    if match:
                        self.last_used = time.monotonic()
                        stdout = bytes(body[:match.start()])
                        return (
                            int(match.group(1)),
                            stdout[:limit].decode("utf-8", "replace"),
                            self._stderr(),
                            truncated or len(stdout) > limit,
                            False,
                        )
                if len(body) > limit + _OVERLAP:
                    # Keep what may be returned and the tail a marker can span.
                    truncated = truncated or begun
                    del body[limit:-_OVERLAP]
                continue
            if ended or self.process.poll() is not None:
                if not ended:
                    # ssh is gone; its last output may still be on the way. A
                    # helper that inherited the pipe can hold it open forever.
                    self._readers[0].join(timeout=0.5)
                    with self._changed:
                        if self._out:
                            continue
                return self._ended(body, limit, truncated)

    def _ended(self, body: bytearray, limit: int, truncated: bool) -> CommandResult:
        """The connection closed before the command answered."""

        try:
            self.process.wait(timeout=_TERMINATION_GRACE)
        except subprocess.TimeoutExpired:
            pass
        self._readers[1].join(timeout=0.5)
        self.close()
        return (
            self._exit_code(), bytes(body[:limit]).decode("utf-8", "replace"),
            self._stderr(), truncated, False,
        )

    def _exit_code(self) -> int:
        code = self.process.poll()
        return 255 if code is None else int(code)

    def _stderr(self) -> str:
        with self._changed:
            return bytes(self._err).decode("utf-8", "replace")

    # -- end ------------------------------------------------------------

    def close(self) -> None:
        """End the login.  Safe to call from any thread, more than once."""

        with self._changed:
            if self._closed:
                return
            self._closed = True
            self._changed.notify_all()
        self._input.put(None)
        process = self.process
        if process.poll() is None:
            self._signal(getattr(signal, "SIGTERM", None), process.terminate)
            try:
                process.wait(timeout=_TERMINATION_GRACE)
            except subprocess.TimeoutExpired:
                self._signal(getattr(signal, "SIGKILL", None), process.kill)
                process.wait()
        forget_owned_process(process.pid)
        for reader, pipe in zip(self._readers, (process.stdout, process.stderr)):
            if reader is threading.current_thread():
                continue
            reader.join(timeout=0.5)
            # A pipe some helper still holds stays with its reader: closing it
            # under a blocked read can hang on Windows.
            if not reader.is_alive():
                try:
                    pipe.close()
                except OSError:
                    pass

    def _signal(self, number, fallback: Callable[[], None]) -> None:
        """Signal the child's own group, so a ProxyCommand goes with it."""

        if getattr(self.process, "_sshpilot_process_group", False) and number:
            try:
                os.killpg(self.process.pid, number)
                return
            except OSError:
                pass
        try:
            fallback()
        except OSError:
            pass


class _Slot:
    """What is known about one connection; ``lock`` is held while it is used."""

    __slots__ = ("lock", "channel", "dropped_at")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.channel: Optional[_Channel] = None
        #: When a working login last ended on its own.
        self.dropped_at: Optional[float] = None


class ProbeChannels:
    """The open logins, one per connection, closed when nobody uses them."""

    def __init__(
        self,
        *,
        idle_seconds: float = IDLE_SECONDS,
        reopen_seconds: float = REOPEN_SECONDS,
    ) -> None:
        self._idle_seconds = idle_seconds
        self._reopen_seconds = reopen_seconds
        self._changed = threading.Condition()
        self._slots: Dict[object, _Slot] = {}
        self._reaper: Optional[threading.Thread] = None
        self._generation = 0
        self._closed = False

    def run(
        self,
        key: object,
        identity: object,
        command: str,
        policy: Any,
        *,
        cancel_event: threading.Event,
        background: bool,
        open_process: Callable[[], Any],
    ) -> CommandResult:
        """Run ``command`` on the login for ``key``, opening it when needed.

        ``identity`` is where the connection leads now; a login that leads
        somewhere else (the connection was edited) is replaced.
        ``open_process`` starts the child with :data:`REMOTE_SHELL` as its
        remote command and all three pipes unbuffered.
        """

        with self._changed:
            slot = self._slots.setdefault(key, _Slot())
        while not slot.lock.acquire(timeout=_POLL):
            if cancel_event.is_set():
                raise OperationCancelled()
        try:
            channel = slot.channel
            if channel is not None and channel.identity != identity:
                self._drop(slot)
            elif channel is not None and not channel.alive:
                self._drop(slot, broke=self._broke(channel))
            channel = slot.channel or self._open(slot, identity, background, open_process)
            try:
                result = channel.run(
                    command,
                    timeout=policy.timeout_seconds,
                    limit=policy.output_limit_bytes,
                    cancel_event=cancel_event,
                )
            except OperationCancelled:
                # Logging in (perhaps at a prompt) or running: ending the
                # login stops both, and nothing waits behind the command.
                self._drop(slot)
                raise
            if channel.alive:
                return result
            # Not sent again: it may have run before the answer was lost.
            self._drop(slot, broke=self._broke(channel, result[0]))
            return result
        finally:
            slot.lock.release()

    def _broke(self, channel: _Channel, exit_code: Optional[int] = None) -> bool:
        """Whether the host ended a login it had let in, so the next waits.

        255 before any answer is ssh failing to connect or log in, which
        callers already pace.  A login that ended long after its last answer
        (an idle timeout, a network change) says nothing about the host; one
        that ends right after answering, every time, would mean a login for
        every reading.
        """

        if channel.retired:
            return False
        if not channel.established:
            return exit_code is not None and exit_code != 255
        return time.monotonic() - channel.last_used < self._reopen_seconds

    def _check_reopen(self, slot: _Slot, background: bool) -> None:
        if not background or slot.dropped_at is None:
            return
        if time.monotonic() - slot.dropped_at < self._reopen_seconds:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The host closed the connection; waiting before logging in again",
            )

    def _open(self, slot, identity, background, open_process) -> _Channel:
        self._check_reopen(slot, background)
        with self._changed:
            if self._closed:
                raise OperationCancelled()
            generation = self._generation
        channel = _Channel(open_process(), identity)
        with self._changed:
            if self._closed or generation != self._generation:
                stale = True
            else:
                stale = False
                slot.channel = channel
                if self._reaper is None:
                    self._reaper = threading.Thread(
                        target=self._reap, daemon=True, name="sshpilot-probe-reaper"
                    )
                    self._reaper.start()
        if stale:
            channel.close()
            raise OperationCancelled()
        return channel

    @staticmethod
    def _drop(slot: _Slot, *, broke: bool = False) -> None:
        channel, slot.channel = slot.channel, None
        slot.dropped_at = time.monotonic() if broke else None
        if channel is not None:
            channel.close()

    def _reap(self) -> None:
        """Close unused logins; ends with the last one."""

        while True:
            with self._changed:
                self._changed.wait(min(5.0, self._idle_seconds))
                slots = list(self._slots.items())
                if not any(slot.channel is not None for _key, slot in slots):
                    self._reaper = None
                    return
            for _key, slot in slots:
                if not slot.lock.acquire(blocking=False):
                    continue
                try:
                    channel = slot.channel
                    if channel is not None and (
                        time.monotonic() - channel.last_used >= self._idle_seconds
                    ):
                        self._drop(slot)
                finally:
                    slot.lock.release()

    def close_all(self, *, final: bool = False) -> None:
        """End every login now; with ``final`` no new one is opened either."""

        with self._changed:
            self._generation += 1
            self._closed = self._closed or final
            channels = [
                slot.channel for slot in self._slots.values()
                if slot.channel is not None
            ]
            for channel in channels:
                channel.retired = True
            self._changed.notify_all()
        # Not waiting for a slot that is in use: its command sees the end.
        for channel in channels:
            channel.close()


__all__ = ["IDLE_SECONDS", "REMOTE_SHELL", "REOPEN_SECONDS", "ProbeChannels"]
