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


def _start_time(pid: int) -> Optional[str]:
    """When the process started, in any stable form; None when it is gone."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as stat:
            # The name in brackets may hold spaces; field 22 is the start time.
            return stat.read().rpartition(")")[2].split()[19]
    except FileNotFoundError:
        if os.path.isdir("/proc/self"):
            return None
    except (OSError, IndexError):
        return None
    shown = subprocess.run(
        ("ps", "-o", "lstart=", "-p", str(pid)), capture_output=True, text=True, check=False
    )
    return "_".join(shown.stdout.split()) or None


def new_owner() -> str:
    pid = os.getpid()
    return "|".join((_pid_namespace(), str(pid), _start_time(pid) or "-"))


def current_owner() -> str:
    """This run's id. Child processes, xdist workers included, inherit it."""
    return os.environ.setdefault(OWNER_ENV, new_owner())


def owner_is_alive(owner: str) -> Optional[bool]:
    """None when it cannot be told from here (another PID namespace)."""
    namespace, _, rest = owner.partition("|")
    pid, _, started = rest.partition("|")
    if namespace != _pid_namespace() or not pid.isdigit() or started in ("", "-"):
        return None
    return _start_time(int(pid)) == started
