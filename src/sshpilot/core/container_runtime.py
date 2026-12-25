"""Docker/Podman CLI helpers shared by every container feature (GTK-free).

Pure functions only: argument vectors in, CLI output parsed. Running the
command, quoting it for a shell, sudo and logging stay with the caller, so the
same helpers serve the Docker Console's remote shell commands and code that
runs a local argv without a shell.
"""

from __future__ import annotations

import json
import re
from typing import List, Optional, Tuple

DOCKER = "docker"
PODMAN = "podman"
RUNTIMES = (DOCKER, PODMAN)

# One published-port entry in a `docker ps` Ports string, e.g.
# "0.0.0.0:8080->80/tcp" / ":::8080->80/tcp" / "8080->80/tcp". The greedy
# optional prefix swallows any host address, IPv6 included.
PUBLISHED_PORT_RE = re.compile(r"(?:.*:)?(\d+)->(\d+)/tcp\s*$")


def normalize_runtime(value: Optional[str]) -> str:
    """*value* if it names a supported runtime, else :data:`DOCKER`. The
    result leads a command line, so nothing else may pass."""
    return value if value in RUNTIMES else DOCKER


def detected_runtime(output: Optional[str]) -> Optional[str]:
    """The runtime named at the end of a detection probe's *output*, or None.

    Only the end counts: a login banner or shell notice may come first."""
    text = (output or "").strip().lower()
    for runtime in (PODMAN, DOCKER):
        if text.endswith(runtime):
            return runtime
    return None


def normalize_docker_host(value: Optional[str]) -> str:
    """A user-entered daemon address as a ``-H``/``--url`` value: blank stays
    blank, a bare path becomes ``unix://<path>``, anything with a scheme
    (``unix://``, ``tcp://``, ``ssh://``, ``npipe://``) is kept as-is."""
    text = (value or "").strip()
    if text.startswith("/"):
        return f"unix://{text}"
    return text


def runtime_argv(runtime: str, docker_host: str = "") -> List[str]:
    """The arguments every command starts with: the runtime, plus its
    daemon-address flag (``-H`` for docker, ``--url`` for podman) when
    *docker_host* is set. Not shell-quoted."""
    if not docker_host:
        return [runtime]
    return [runtime, "--url" if runtime == PODMAN else "-H", docker_host]


def parse_json_rows(text: Optional[str]) -> Tuple[List[dict], List[str]]:
    """``(rows, skipped_lines)`` from newline-delimited JSON objects
    (Docker/Podman ``{{json .}}``).

    Also tolerates a single JSON array (some Podman versions), so callers get
    a consistent list of objects either way. Lines that are not JSON are
    returned rather than logged: the caller decides how much of the output it
    may record."""
    text = (text or "").strip()
    if not text:
        return [], []
    # Whole-payload array first (Podman ``--format json``).
    if text[0] == "[":
        try:
            return [d for d in json.loads(text) if isinstance(d, dict)], []
        except json.JSONDecodeError:
            pass  # fall back to line-by-line
    rows: List[dict] = []
    skipped: List[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            skipped.append(line)
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows, skipped


def parse_published_ports(ports: Optional[str]) -> List[Tuple[int, int, str]]:
    """``[(host_port, container_port, scheme)]`` from a ``docker ps`` Ports
    string such as ``0.0.0.0:8080->80/tcp, :::8080->80/tcp``. TCP only,
    published entries only, IPv4/IPv6 duplicates collapsed, sorted by host
    port; scheme is ``https`` for the conventional TLS ports (443/8443),
    else ``http``. Tolerant of empty/odd input — returns ``[]``."""
    found: dict = {}
    for entry in str(ports or "").split(","):
        m = PUBLISHED_PORT_RE.match(entry.strip())
        if not m:
            continue
        host_port, container_port = int(m.group(1)), int(m.group(2))
        scheme = "https" if {host_port, container_port} & {443, 8443} else "http"
        found.setdefault((host_port, container_port), scheme)
    return sorted((hp, cp, s) for (hp, cp), s in found.items())
