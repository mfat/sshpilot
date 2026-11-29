"""Start libsecret's mock Secret Service for a test, on a private bus only.

The app's libsecret and ``keyring`` backends then run their real code over
D-Bus against a throwaway keyring, so tests exercise SSH Pilot's own storage
path without touching the developer's keyring and without a test-only backend
in the app. See ``mock/README.md`` for where the service comes from.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, Mapping, Optional

RUNNER = Path(__file__).resolve().parent / "run_mock_service.py"


class MockSecretServiceError(RuntimeError):
    pass


def _is_desktop_bus(address: str) -> bool:
    return f"/run/user/{os.getuid()}/bus" in address


def start_mock_secret_service(
    env: Mapping[str, str],
    *,
    state: str = "normal",
    seed: Iterable[Mapping] = (),
    timeout: float = 10.0,
) -> subprocess.Popen:
    """Run the mock on ``env``'s session bus and wait until it serves.

    Refuses the desktop's own bus. On any other bus that already has a Secret
    Service the mock exits instead of queueing, so it can never stand in for
    (or wait to take over from) a real keyring.
    """
    address = env.get("DBUS_SESSION_BUS_ADDRESS", "")
    if not address or _is_desktop_bus(address):
        raise MockSecretServiceError(
            f"refusing to start a mock Secret Service on bus {address!r}: "
            "it needs a private session bus"
        )
    process = subprocess.Popen(
        [sys.executable, str(RUNNER), "--state", state, "--seed", json.dumps(list(seed))],
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready, _, _ = select.select([process.stdout], [], [], 0.1)
        if ready:
            line = process.stdout.readline().strip()
            if line.startswith(":"):
                return process
            break
        if process.poll() is not None:
            break
    if process.poll() is None:
        process.kill()
    process.wait(5)
    detail = (process.stderr.read() or "").strip()
    stop_mock_secret_service(process)
    raise MockSecretServiceError(f"the mock Secret Service did not start: {detail}")


def stop_mock_secret_service(process: Optional[subprocess.Popen]) -> None:
    """Stop the recorded mock process (never anything found by name)."""
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(5)
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()
