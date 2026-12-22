"""The Alpine image the test SSH servers start from, with OpenSSH installed.

Installing the packages in every container took 5-12 s of each test and needed
the network each time. The image is built once per machine and kept; the tag
names its recipe, so changing the recipe builds a new one. It holds packages
only: accounts, passwords and host keys are made when a container starts.
"""
from __future__ import annotations

import hashlib
import logging
import subprocess
from typing import Callable

logger = logging.getLogger(__name__)

BASE_IMAGE = "docker.io/library/alpine:3.20"
_PACKAGES = "openssh openssh-server busybox-extras"
_RECIPE = f"FROM {BASE_IMAGE}\nRUN apk add --no-cache {_PACKAGES}\n"
IMAGE = f"localhost/sshpilot-test-sshd:{hashlib.sha256(_RECIPE.encode()).hexdigest()[:12]}"

#: First line of a server's boot script: installs only in the bare image.
INSTALL = f"apk info -e {_PACKAGES} >/dev/null || apk add --no-cache {_PACKAGES} >/dev/null"

_READY: dict[str, str] = {}


def openssh_image(runtime: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                  **run_kwargs) -> str:
    """The image to start a server from, built on first use.

    Falls back to the bare image, where ``INSTALL`` does the work, so a failed
    build never fails a test. Parallel builds of one tag are harmless: both
    give the same image. ``run`` and ``run_kwargs`` are how the caller starts
    ``runtime`` (its environment decides which image store is used).
    """
    if runtime in _READY:
        return _READY[runtime]

    def call(args, **kwargs):
        return run((runtime, *args), capture_output=True, text=True, check=False,
                   **run_kwargs, **kwargs)

    image = BASE_IMAGE
    try:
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
    _READY[runtime] = image
    return image
