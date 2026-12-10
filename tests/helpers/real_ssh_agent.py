"""A throwaway ssh-agent holding generated keys, for agent-key tests.

The agent is started with ``-a`` on a socket in the test's temp folder and
killed by its recorded pid, so the user's own agent is never touched.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class RealAgent:
    socket: str
    keys: dict  # comment -> (public line, SHA256 fingerprint)

    @property
    def environ(self):
        return {"PATH": os.environ.get("PATH", "/usr/bin"), "SSH_AUTH_SOCK": self.socket}


def start_real_agent(folder: Path, comments=("work laptop key",)):
    """Start an agent and load one generated ed25519 key per comment.

    Returns ``(agent, stop)``; returns ``(None, None)`` when OpenSSH's
    agent tools are not installed.
    """
    if sys.platform == "win32":
        # Windows OpenSSH runs one agent as a system service; no -a socket.
        return None, None
    if not all(shutil.which(tool) for tool in ("ssh-agent", "ssh-add", "ssh-keygen")):
        return None, None
    folder.mkdir(parents=True, exist_ok=True)
    # Unix socket paths are short (108 bytes); pytest's tmp_path can be longer.
    socket_dir = tempfile.mkdtemp(prefix="sp-agent-")
    socket = os.path.join(socket_dir, "s")
    started = subprocess.run(
        ["ssh-agent", "-s", "-a", socket], capture_output=True, text=True, check=True
    )
    pid = int(started.stdout.split("SSH_AGENT_PID=")[1].split(";")[0])

    def stop():
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        shutil.rmtree(socket_dir, ignore_errors=True)

    env = {**os.environ, "SSH_AUTH_SOCK": socket}
    keys = {}
    try:
        for index, comment in enumerate(comments):
            path = folder / f"key{index}"
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)],
                check=True,
            )
            subprocess.run(["ssh-add", "-q", str(path)], env=env, check=True,
                           capture_output=True)
            fingerprint = subprocess.run(
                ["ssh-keygen", "-lf", f"{path}.pub"], capture_output=True, text=True,
                check=True,
            ).stdout.split()[1]
            keys[comment] = (Path(f"{path}.pub").read_text().strip(), fingerprint)
            # Only the agent has the key now, as with 1Password.
            path.unlink()
            Path(f"{path}.pub").unlink()
    except BaseException:
        stop()
        raise
    return RealAgent(socket=socket, keys=keys), stop
