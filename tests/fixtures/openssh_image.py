"""The Alpine image the test SSH servers start from, with OpenSSH installed.

Installing the packages in every container took 5-12 s of each test and needed
the network each time. The image is built once per machine and kept; the tag
names its recipe, so changing the recipe builds a new one. It holds packages
only: accounts, passwords and host keys are made when a container starts.
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

BASE_IMAGE = "docker.io/library/alpine:3.20"
_PACKAGES = "openssh openssh-server busybox-extras"
_RECIPE = f"FROM {BASE_IMAGE}\nRUN apk add --no-cache {_PACKAGES}\n"
IMAGE = f"localhost/sshpilot-test-sshd:{hashlib.sha256(_RECIPE.encode()).hexdigest()[:12]}"

#: First line of a server's boot script: installs only in the bare image.
INSTALL = f"apk info -e {_PACKAGES} >/dev/null || apk add --no-cache {_PACKAGES} >/dev/null"

#: By runtime and image store: podman keeps its store under these folders.
_READY: dict[tuple, str] = {}


def openssh_image(runtime: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                  **run_kwargs) -> str:
    """The image to start a server from, built on first use.

    Falls back to the bare image, where ``INSTALL`` does the work, so a failed
    build never fails a test. One process builds at a time and the others wait:
    a second build of the tag takes the image away from under a container that
    is starting. ``run`` and ``run_kwargs`` are how the caller starts
    ``runtime`` (its environment decides which image store is used).
    """
    env = run_kwargs.get("env") or os.environ
    store = (runtime, env.get("HOME"), env.get("XDG_DATA_HOME"))
    if store in _READY:
        return _READY[store]

    def call(args, **kwargs):
        return run((runtime, *args), capture_output=True, text=True, check=False,
                   **run_kwargs, **kwargs)

    # Not at the top: Windows collects files that import this module.
    import fcntl

    image = BASE_IMAGE
    lock = open(Path(tempfile.gettempdir()) / f"sshpilot-test-sshd-{os.getuid()}.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if call(("image", "inspect", IMAGE), stdin=subprocess.DEVNULL, timeout=60).returncode == 0:
            image = IMAGE
        else:
            built = call(("build", "-t", IMAGE, "-"), input=_RECIPE, timeout=180)
            if built.returncode == 0:
                image = IMAGE
            else:
                logger.warning("test sshd image not built: %s", built.stderr.strip()[-400:])
    except (OSError, subprocess.TimeoutExpired):
        logger.warning("test sshd image not built", exc_info=True)
    finally:
        lock.close()
    _READY[store] = image
    return image
