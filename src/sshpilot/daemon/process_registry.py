"""Durable record of the processes this daemon owns.

The daemon reaps its own children when it shuts down cleanly, and while it is
alive its ``subprocess.Popen`` handles are the authoritative ownership record.
Neither survives the case this module exists for: a daemon that had to be
killed, whose children are now orphans that no in-memory structure describes.

So every long-lived child is also written here, next to the daemon socket, and
removed when it is reaped. After the daemon is gone the file is what lets the
application prove — rather than guess — which processes it is still
responsible for, without ever matching on process names or scanning the
process table.

A bare PID cannot carry that proof: PIDs are recycled, and acting on a
recycled one means signalling a stranger. Every entry therefore records the
process creation time alongside the PID, and an entry is only ever treated as
ours when both still match. A PID that has been reused fails the comparison
and is reported as gone, which is the safe direction: the worst outcome is
that we decline to kill something.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Tuple

from sshpilot.platform.process import pid_alive, windows_process_exited

logger = logging.getLogger(__name__)

REGISTRY_FILE_PREFIX = "sshpilotd-processes"
_REGISTRY_VERSION = 1

# Process kinds. Stable strings: they are written to disk by one build and
# read back by another after an upgrade.
KIND_SESSION = "session"
KIND_FORWARD = "forward"
KIND_SFTP = "sftp"
KIND_TRANSFER = "transfer"
KIND_HELPER = "helper"


def registry_path_for(socket_path: os.PathLike) -> Path:
    """Return the registry file belonging to one daemon endpoint.

    The name is tied to the socket path, not just its directory: daemons are
    per-socket while the directory is per-user, so two instances on explicit
    ``--socket`` paths in one directory would otherwise share a registry and
    each read the other's children as its own.
    """

    resolved = Path(socket_path)
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    return resolved.parent / f"{REGISTRY_FILE_PREFIX}-{digest}.json"


@dataclass(frozen=True)
class ProcessIdentity:
    """A PID plus the fingerprint that makes it unambiguous.

    ``create_time`` is the process start time as reported by the OS. It is the
    standard defence against PID reuse: a recycled PID belongs to a process
    that started later, so the pair never matches by accident.
    """

    pid: int
    create_time: float

    def matches_live_process(self) -> bool:
        """True when this exact process is still running.

        A zombie counts as gone. It has already exited — its connections are
        closed and it holds nothing — and it lingers only until whoever
        started it calls ``wait()``. Counting one as a survivor would block
        quit forever on a process that is, for every purpose this code cares
        about, dead.
        """

        if self.pid <= 1:
            return False
        current = _create_time(self.pid)
        if current is None:
            # Either the process is gone, or we could not read its start time.
            # Only the first is proof of absence, so an existing PID we cannot
            # fingerprint counts as alive.
            return _pid_exists(self.pid) and not windows_process_exited(self.pid)
        # Creation times are floats from the same source; compare with a
        # tolerance well under any plausible PID-recycle interval.
        if abs(current - self.create_time) >= 0.05:
            return False
        return not _is_zombie(self.pid)


def identify_process(pid: int) -> Optional[ProcessIdentity]:
    """Fingerprint a live PID, or ``None`` when it is not (or no longer) there.

    PID 0 and 1 are never identified: neither can be a process this
    application created, and both are catastrophic to signal.
    """

    if type(pid) is not int or pid <= 1:
        return None
    create_time = _create_time(pid)
    if create_time is None:
        return None
    return ProcessIdentity(pid=pid, create_time=create_time)


def _create_time(pid: int) -> Optional[float]:
    try:
        import psutil

        return float(psutil.Process(pid).create_time())
    except Exception:
        return _create_time_from_proc(pid)


def _pid_exists(pid: int) -> bool:
    """Whether any process holds ``pid`` — identity unknown."""

    # Unknown reads as alive: callers forget a PID only on positive evidence.
    return pid_alive(pid, on_error=True)


def pid_exists(pid: int) -> bool:
    """Whether any process holds ``pid``, identity unknown.

    ``True`` when that cannot be determined, so callers treat a PID as gone
    only on positive evidence.
    """

    return _pid_exists(pid)


def _is_zombie(pid: int) -> bool:
    """Whether ``pid`` has exited but not yet been waited for."""

    if windows_process_exited(pid):
        return True
    try:
        import psutil

        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except Exception:
        pass
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
    except OSError:
        return False
    close = data.rfind(b")")
    if close < 0:
        return False
    fields = data[close + 2 :].split()
    return bool(fields) and fields[0] == b"Z"


def _create_time_from_proc(pid: int) -> Optional[float]:
    """Fallback for a Linux host without psutil (``/proc/<pid>/stat``)."""

    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
    except (OSError, ValueError):
        return None
    # The comm field is parenthesised and may itself contain spaces, so the
    # fields after it are located from the last ')'.
    close = data.rfind(b")")
    if close < 0:
        return None
    fields = data[close + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        return float(fields[19])  # starttime, in clock ticks since boot
    except ValueError:
        return None


@dataclass(frozen=True)
class RegisteredProcess:
    """One owned process as recorded on disk."""

    identity: ProcessIdentity
    kind: str
    label: str
    process_group: bool

    @property
    def pid(self) -> int:
        return self.identity.pid

    def is_alive(self) -> bool:
        return self.identity.matches_live_process()

    def to_wire(self) -> dict:
        return {
            "pid": self.identity.pid,
            "create_time": self.identity.create_time,
            "kind": self.kind,
            "label": self.label,
            "process_group": self.process_group,
        }

    @classmethod
    def from_wire(cls, value: object) -> Optional["RegisteredProcess"]:
        if type(value) is not dict:
            return None
        try:
            pid = int(value["pid"])
            create_time = float(value["create_time"])
            kind = str(value["kind"])
            label = str(value.get("label", ""))
            process_group = bool(value.get("process_group", False))
        except (KeyError, TypeError, ValueError):
            return None
        if pid <= 1:
            return None
        return cls(
            identity=ProcessIdentity(pid=pid, create_time=create_time),
            kind=kind,
            label=label,
            process_group=process_group,
        )


class RegistryUnreadable(RuntimeError):
    """The registry exists (or may exist) but its contents cannot be trusted.

    Deliberately distinct from "read successfully and empty". For shutdown
    verification the two are opposites: one proves there is nothing left to
    clean up, the other proves nothing at all. Corrupt JSON, an unsupported
    version, and an I/O or permission failure all raise this so the caller
    must decide explicitly rather than inherit an empty tuple.
    """


class RegistryCorrupt(RegistryUnreadable):
    """The registry file exists but its bytes do not decode as a document.

    A subset of :class:`RegistryUnreadable` with one property the others
    lack: it describes no process at all. Typically it is a write that never
    reached the disk before a power loss, which NTFS and ext4 can leave as a
    file of the right length filled with zeros. Nothing in it can ever be
    proven ours, so a starting daemon may set it aside rather than inherit a
    registry that blocks every quit for good. An unsupported version or an
    unusable entry is *not* this: those may be another build's valid record.
    """


class OwnedProcessRegistry:
    """File-backed set of the processes this daemon is responsible for.

    Writes are whole-file, flushed to disk, then atomic (``os.replace``), which is sufficient
    because exactly one daemon owns a given socket at a time — the same
    single-instance guarantee the socket bind provides.

    A *missing* file counts as empty. That is the one absence this design can
    prove: the registry is created on the first child a daemon spawns, in the
    directory it already owns, so "no file" means "this endpoint never had a
    tracked child". Every other failure to read raises
    :class:`RegistryUnreadable`.
    """

    def __init__(self, path: os.PathLike) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def register(
        self,
        pid: int,
        *,
        kind: str,
        label: str = "",
        process_group: bool = False,
    ) -> Optional[RegisteredProcess]:
        """Record a child. Returns the entry, or ``None`` if it already exited.

        Fingerprinting happens here, as close to the spawn as possible, so the
        recorded creation time belongs to the process we actually started.
        """

        identity = identify_process(pid)
        # An exited child still has a start time while it lingers: unreaped
        # on POSIX, or on Windows while any handle to it (its Popen's) is
        # open. matches_live_process already counts that as gone.
        if identity is None or _is_zombie(pid):
            return None
        entry = RegisteredProcess(
            identity=identity,
            kind=kind,
            label=label,
            process_group=bool(process_group),
        )
        with self._lock:
            entries = [item for item in self._read() if item.pid != pid]
            entries.append(entry)
            self._write(entries)
        return entry

    def unregister(self, pid: int) -> None:
        """Drop a reaped child."""

        with self._lock:
            entries = self._read()
            remaining = [item for item in entries if item.pid != pid]
            if len(remaining) != len(entries):
                self._write(remaining)

    def entries(self) -> Tuple[RegisteredProcess, ...]:
        """All recorded entries. Raises :class:`RegistryUnreadable` if unsure."""

        with self._lock:
            return tuple(self._read())

    def live_entries(self) -> Tuple[RegisteredProcess, ...]:
        """Only the entries whose exact process is still running."""

        return tuple(entry for entry in self.entries() if entry.is_alive())

    def prune(self) -> Tuple[RegisteredProcess, ...]:
        """Drop entries whose process is gone. Returns what is still alive."""

        with self._lock:
            entries = self._read()
            alive = [entry for entry in entries if entry.is_alive()]
            if len(alive) != len(entries):
                self._write(alive)
            return tuple(alive)

    def quarantine_if_corrupt(self) -> Optional[Path]:
        """Move an undecodable registry aside. Returns where it went, or ``None``.

        Only for a daemon taking over its endpoint: a corrupt file names no
        process, so keeping it cannot protect any child — it only makes every
        later shutdown check fail with no way for the user to recover. The
        file is renamed, not deleted, so the evidence stays on disk.
        """

        with self._lock:
            try:
                self._read()
            except RegistryCorrupt:
                pass
            except RegistryUnreadable:
                return None
            else:
                return None
            target = self._path.with_name(self._path.name + ".corrupt")
            os.replace(self._path, target)
            return target

    def clear(self) -> None:
        with self._lock:
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.debug("Could not remove the process registry", exc_info=True)

    # -- storage ---------------------------------------------------------
    def _read(self) -> list:
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            # The only provable absence: no daemon ever recorded a child here.
            return []
        except OSError as error:
            raise RegistryUnreadable(
                "the owned-process registry could not be read"
            ) from error
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RegistryCorrupt(
                "the owned-process registry is corrupt"
            ) from error
        if type(document) is not dict:
            raise RegistryUnreadable("the owned-process registry is malformed")
        if document.get("version") != _REGISTRY_VERSION:
            raise RegistryUnreadable(
                "the owned-process registry uses an unsupported format"
            )
        raw_entries = document.get("entries")
        if type(raw_entries) is not list:
            raise RegistryUnreadable("the owned-process registry is malformed")
        entries = []
        for item in raw_entries:
            entry = RegisteredProcess.from_wire(item)
            if entry is None:
                raise RegistryUnreadable(
                    "the owned-process registry contains an unusable entry"
                )
            entries.append(entry)
        return entries

    def _write(self, entries: Iterable[RegisteredProcess]) -> None:
        """Persist atomically. Raises ``OSError`` when ownership is not recorded."""

        document = {
            "version": _REGISTRY_VERSION,
            "entries": [entry.to_wire() for entry in entries],
        }
        payload = json.dumps(document).encode("utf-8")
        temporary = self._path.with_name(self._path.name + ".tmp")
        try:
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
            )
            try:
                view = memoryview(payload)
                while view:
                    view = view[os.write(descriptor, view):]
                # Without this, a power loss after the rename can leave the
                # registry as the right number of zero bytes: the rename is
                # journaled, the data is not.
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temporary, self._path)
            _fsync_directory(self._path.parent)
        except OSError:
            try:
                temporary.unlink()
            except OSError:
                pass
            # Never swallowed: an unrecorded child is one nothing could prove
            # ownership of afterwards, so the caller has to fail the launch.
            raise


def _fsync_directory(directory: Path) -> None:
    """Make a rename in ``directory`` durable, where the platform allows it."""

    if os.name == "nt":
        # Directories cannot be opened for fsync on Windows; NTFS journals
        # the rename itself.
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


# The daemon process installs its registry here so the runtimes that spawn
# children can reach it without threading it through every constructor. It
# stays ``None`` in the GTK process and in unit tests that never spawn.
_active_registry: Optional[OwnedProcessRegistry] = None
_active_lock = threading.Lock()


def set_active_registry(registry: Optional[OwnedProcessRegistry]) -> None:
    global _active_registry
    with _active_lock:
        _active_registry = registry


def active_registry() -> Optional[OwnedProcessRegistry]:
    with _active_lock:
        return _active_registry


class OwnershipNotRecorded(RuntimeError):
    """A child could not be recorded, so its ownership cannot be proven later."""


def record_owned_process(
    pid: int, *, kind: str, label: str = "", process_group: bool = False
) -> None:
    """Register a child with the active registry, if one is installed.

    Raises :class:`OwnershipNotRecorded` when the registry exists but the
    child could not be persisted. Callers must then abandon the launch: a
    child nobody can prove we own is one nothing will reap if this daemon is
    killed, which is precisely the orphan the registry exists to prevent.
    """

    registry = active_registry()
    if registry is None:
        return
    try:
        registry.register(pid, kind=kind, label=label, process_group=process_group)
    except Exception as error:
        raise OwnershipNotRecorded(
            "the child process could not be recorded as owned"
        ) from error


def forget_owned_process(pid: int) -> None:
    registry = active_registry()
    if registry is None:
        return
    try:
        registry.unregister(pid)
    except Exception:
        logger.debug("Could not forget an owned process", exc_info=True)


def _parent_pid(pid: int) -> Optional[int]:
    """The parent of *pid*, or ``None`` when it cannot be read."""

    try:
        import psutil

        return int(psutil.Process(pid).ppid())
    except Exception:
        pass
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
    except (OSError, ValueError):
        return None
    fields = data[data.rfind(b")") + 2 :].split()
    try:
        return int(fields[1])
    except (IndexError, ValueError):
        return None


# How far up to look for the child we own. An askpass helper is at most a
# launcher script, a jump-host ssh and a transfer tool away from it.
_ANCESTOR_LIMIT = 8


# The environment variable that carries a launch's askpass token: set by the
# broker on every daemon-owned OpenSSH child, inherited by its helper.
ASKPASS_TOKEN_VARIABLE = "SSHPILOT_DAEMON_ASKPASS_TOKEN"


def terminate_owned_ancestor(pid: int, *, token: str) -> Optional[int]:
    """End the owned child that *pid* descends from; returns its PID.

    *pid* is a process started on behalf of one of our children (an askpass
    helper), as the helper reported it. It is never trusted: the process
    signalled must be recorded in the registry with a matching creation time
    *and* have been launched with *token*, the askpass token of the prompt
    being cancelled. Owning a process is not enough: a wrong, recycled or
    forged *pid* could otherwise lead to another connection's child. When
    the token cannot be read the process is left alone. ``None`` when no
    such ancestor is found; the caller then leaves the child to end by itself.
    """

    registry = active_registry()
    if registry is None or type(pid) is not int or pid <= 1:
        return None
    if type(token) is not str or not token:
        return None
    try:
        owned = {entry.pid: entry for entry in registry.live_entries()}
    except Exception:
        return None
    current: Optional[int] = pid
    for _step in range(_ANCESTOR_LIMIT):
        if current is None or current <= 1:
            return None
        entry = owned.get(current)
        if entry is not None:
            # The first owned ancestor is the only candidate: it is the child
            # the helper's chain started from, or the chain is not ours.
            if not _launched_with_token(current, token):
                return None
            return current if _terminate_registered(entry) else None
        current = _parent_pid(current)
    return None


def asked_for_a_hop(pid: Optional[int]) -> bool:
    """Whether the askpass helper *pid* was started by a jump host's ``ssh``.

    The target's ``ssh`` is a child of the app. One that another ``ssh``
    started is its ``ProxyJump`` or ``ProxyCommand``, however that is written.
    ``False`` when it cannot be told.
    """
    if pid is None:
        return False
    found = 0
    try:
        import psutil

        for process in psutil.Process(pid).parents()[:_ANCESTOR_LIMIT]:
            if process.pid == os.getpid():
                break
            command = process.cmdline()
            program = command[0].replace("\\", "/").rpartition("/")[2] if command else ""
            found += program.lower() in ("ssh", "ssh.exe")
    except Exception:
        logger.debug("Could not tell which ssh asked", exc_info=True)
    return found > 1


def _launched_with_token(pid: int, token: str) -> bool:
    """True when *pid* was started with this askpass *token*.

    False whenever its environment cannot be read: proving the process
    belongs to the prompt is the condition for signalling it.
    """
    import hmac

    value = _environment_value(pid, ASKPASS_TOKEN_VARIABLE)
    if value is None:
        # Not a mismatch: the proof itself is unavailable (a platform or a
        # sandbox that hides a child's environment). Say so, or a Cancel
        # that leaves the connection running has no trace of why.
        logger.warning(
            "Cannot read the askpass token of owned child %s; "
            "leaving it to end by itself", pid,
        )
    return value is not None and hmac.compare_digest(
        value.encode("utf-8", "surrogateescape"),
        token.encode("utf-8", "surrogateescape"),
    )


def _environment_value(pid: int, name: str) -> Optional[str]:
    """*name* in the environment *pid* started with, or ``None``."""
    try:
        import psutil

        return psutil.Process(pid).environ().get(name)
    except Exception:
        pass
    try:
        with open(f"/proc/{pid}/environ", "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    prefix = name.encode() + b"="
    for item in data.split(b"\0"):
        if item.startswith(prefix):
            return item[len(prefix):].decode("utf-8", "surrogateescape")
    return None


def _terminate_registered(entry: RegisteredProcess) -> bool:
    import signal

    try:
        if entry.process_group and hasattr(os, "killpg"):
            os.killpg(entry.pid, signal.SIGTERM)
        else:
            os.kill(entry.pid, signal.SIGTERM)
    except OSError:
        return False
    return True


def record_owned_process_or_abandon(
    process, *, kind: str, label: str = "", process_group: bool = False
) -> None:
    """Record a freshly spawned child, or kill it and raise.

    The only safe response to "we cannot record this child" is to not have
    the child: a live process nothing can prove we own would outlive a killed
    daemon with nothing left to reap it.
    """

    try:
        record_owned_process(
            process.pid, kind=kind, label=label, process_group=process_group
        )
    except OwnershipNotRecorded:
        logger.error(
            "Abandoning a %s child that could not be recorded as owned", kind
        )
        try:
            process.kill()
            process.wait(timeout=5)
        except Exception:
            logger.debug("Could not stop an unrecorded child", exc_info=True)
        raise
