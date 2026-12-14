"""Image update checks against the image's registry (no pull, no download).

For a tag such as ``nginx:alpine`` the registry is asked which manifest the
tag points to now (``HEAD /v2/<repo>/manifests/<tag>``, the
``Docker-Content-Digest`` header). An image is up to date when that digest is
one of the local image's ``RepoDigests``: both Docker and Podman record the
digest they pulled, whether that was a multi-platform index or a single
manifest.

Anonymous bearer tokens are fetched as the registry's ``WWW-Authenticate``
challenge asks (Docker Hub, GHCR, Quay, lscr.io, …). A registry that wants
credentials, or one that cannot be reached, gives ``unknown`` — never a
false "update available". HEAD requests do not count against Docker Hub's
pull limit.

The check runs from this machine, so a registry only the remote host can
reach also gives ``unknown``. This module is GTK-free and takes an injected
``request(method, url, headers) -> (status, headers)`` for tests.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

UP_TO_DATE = "current"
UPDATE = "update"
UNKNOWN = "unknown"

_DOCKER_HUB = "registry-1.docker.io"
_HUB_ALIASES = {"docker.io", "index.docker.io", "registry-1.docker.io"}

_ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))

Request = Callable[[str, str, Dict[str, str]], Tuple[int, Dict[str, str], bytes]]


def normalize_reference(ref: str) -> Optional[Tuple[str, str, str]]:
    """``(registry_host, repository, tag)`` for any tagged image reference,
    local registries included, so two spellings of one name compare equal
    (``nginx:alpine`` = ``docker.io/library/nginx:alpine``). None for
    untagged (``<none>``) or digest-pinned references."""
    ref = (ref or "").strip()
    if not ref or "<none>" in ref or "@" in ref:
        return None
    name, tag = ref, "latest"
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        name, tag = ref.rsplit(":", 1)
    first, _sep, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, repo = first, rest
    else:
        registry, repo = "docker.io", name
    if registry in _HUB_ALIASES:
        registry = _DOCKER_HUB
        if "/" not in repo:
            repo = f"library/{repo}"
    return registry, repo, tag


def parse_reference(ref: str) -> Optional[Tuple[str, str, str]]:
    """Like :func:`normalize_reference`, but only for references whose
    registry can be checked for updates: None also for local-only names
    (``localhost/…``, ``localhost:5000/…``)."""
    parsed = normalize_reference(ref)
    if parsed is None:
        return None
    if parsed[0] == "localhost" or parsed[0].startswith("localhost:"):
        return None
    return parsed


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]"}


def is_server_local_registry(ref: str) -> bool:
    """Whether *ref* names a registry on the Docker host's own loopback
    (``localhost:5000/app:1``, ``127.0.0.1:5000/app``). Such an image did come
    from a registry, but this machine cannot ask it: its ``localhost`` is not
    the server's. Bare ``localhost/…`` (Podman's name for local builds) is not
    a registry."""
    ref = (ref or "").strip()
    first, sep, _rest = ref.partition("/")
    if not sep or "<none>" in ref:
        return False
    host, colon, port = first.rpartition(":")
    return bool(colon) and port.isdigit() and host in _LOOPBACK_HOSTS


def _default_request(method: str, url: str,
                     headers: Dict[str, str]) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - https only
            body = resp.read() if method != "HEAD" else b""
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, b""


_CHALLENGE_RE = re.compile(r'(\w+)="([^"]*)"')


def _token(challenge: str, request: Request) -> Optional[str]:
    """An anonymous bearer token for a ``WWW-Authenticate: Bearer …`` challenge."""
    if not challenge.lower().startswith("bearer "):
        return None
    params = dict(_CHALLENGE_RE.findall(challenge))
    realm = params.pop("realm", "")
    if not realm.startswith("https://"):
        return None
    url = realm + "?" + urllib.parse.urlencode(params)
    status, _headers, body = request("GET", url, {})
    if status != 200:
        return None
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None
    return data.get("token") or data.get("access_token")


def remote_digest(ref: str, request: Optional[Request] = None) -> Optional[str]:
    """The digest the registry serves for *ref* now, or None if unknown."""
    parsed = parse_reference(ref)
    if parsed is None:
        return None
    registry, repo, tag = parsed
    request = request or _default_request
    url = f"https://{registry}/v2/{repo}/manifests/{tag}"
    headers = {"Accept": _ACCEPT}
    try:
        status, resp_headers, _body = request("HEAD", url, headers)
        if status == 401:
            token = _token(resp_headers.get("www-authenticate", ""), request)
            if not token:
                return None
            headers["Authorization"] = f"Bearer {token}"
            status, resp_headers, _body = request("HEAD", url, headers)
    except Exception:  # noqa: BLE001 — offline, DNS, TLS: the answer is "unknown"
        logger.debug("registry check for %s failed", ref, exc_info=True)
        return None
    if status != 200:
        logger.debug("registry check for %s: HTTP %s", ref, status)
        return None
    return resp_headers.get("docker-content-digest") or None


def local_digests(repo_digests: Iterable[str]) -> List[str]:
    """``sha256:…`` parts of an image's ``RepoDigests``."""
    return [d.rsplit("@", 1)[1] for d in (repo_digests or []) if "@" in str(d)]


def check(ref: str, repo_digests: Iterable[str],
          request: Optional[Request] = None) -> str:
    """``current`` / ``update`` / ``unknown`` for a local image *ref*."""
    local = local_digests(repo_digests)
    if not local:
        return UNKNOWN  # built locally or loaded: nothing to compare against
    remote = remote_digest(ref, request)
    if remote is None:
        return UNKNOWN
    return UP_TO_DATE if remote in local else UPDATE
