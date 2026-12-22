"""Who started a test container, and whether that run is still going.

Two test runs of one user share a container runtime, so a sweep that goes by
name alone removes the sshd another run is using. Each run (a pytest
invocation with all its xdist workers, or one script) has an owner id, put on
its containers as a label. An id names a process and its start time: a reused
PID is a different owner.
"""
from __future__ import annotations

import os
import subprocess
from typing import Optional

OWNER_ENV = "SSHPILOT_TEST_OWNER"


def _pid_namespace() -> str:
    try:
        return os.readlink("/proc/self/ns/pid").strip("pid:[]")
    except OSError:
        return "-"


class _Unknown(Exception):
    """The process could not be looked up, which says nothing about it."""


def _start_time(pid: int) -> Optional[str]:
    """When the process started, in any stable form; None when it is gone.

    Only a lookup that worked may say so: a container is removed on it.
    """
    if os.path.isdir("/proc/self"):
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as stat:
                # The name in brackets may hold spaces; field 22 is the start time.
                return str(int(stat.read().rpartition(")")[2].split()[19]))
        except (FileNotFoundError, ProcessLookupError):
            return None
        except (OSError, IndexError, ValueError) as exc:
            raise _Unknown(pid) from exc
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except OSError:
        pass  # there, but not ours to signal
    try:
        shown = subprocess.run(
            ("ps", "-o", "lstart=", "-p", str(pid)), capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise _Unknown(pid) from exc
    if not shown.stdout.strip():
        raise _Unknown(pid)
    return "_".join(shown.stdout.split())


def new_owner() -> str:
    pid = os.getpid()
    try:
        started = _start_time(pid)
    except _Unknown:
        started = None
    return "|".join((_pid_namespace(), str(pid), started or "-"))


def current_owner() -> str:
    """This run's id. Child processes, xdist workers included, inherit it."""
    return os.environ.setdefault(OWNER_ENV, new_owner())


def owner_is_alive(owner: str) -> Optional[bool]:
    """None when it cannot be told: another PID namespace, or a failed lookup."""
    namespace, _, rest = owner.partition("|")
    pid, _, started = rest.partition("|")
    if namespace != _pid_namespace() or not pid.isdigit() or started in ("", "-"):
        return None
    try:
        return _start_time(int(pid)) == started
    except _Unknown:
        return None
