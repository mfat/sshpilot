"""Unsaved ("transient") connections the daemon can open but never stores.

``ssh root@203.0.113.7`` typed into the search box, ``mosh web.example`` or
``telnet 10.0.0.1 2323`` name a target that is not a saved connection. The
daemon opens sessions only by connection id, so such a target is registered
here first and then opened like any other connection: every lookup that goes
through :meth:`ConnectionRepository.get_record` -- the session runtime, the
launch provider, secret lookups -- finds it without knowing it is transient.

Nothing here touches the user's SSH config or ``connections.json``, and the
records never appear in snapshots or listings.

SSH targets keep native OpenSSH semantics. Their Host block is rendered by
the same formatter a saved connection uses and written to a private file
that ends with ``Host *`` and ``Include <the user's SSH config>``; the launch
passes that file with ``-F``. The block therefore wins for what the user
typed, and every ``Host *`` or ``Host *.corp`` block of the real config still
applies, exactly as it would for ``ssh <host>`` on the command line. The
Include sits under ``Host *`` because a ProxyJump hop re-reads the same file
for the jump host. The Host token is the destination itself, so patterns
match the host the user named.
"""

from __future__ import annotations

import os
import stat
import secrets
import shutil
import sys
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from ...platform.fs import makedirs_private
from ...ssh_config_formatter import merged_block_lines
from ...api.models.common import validate_ssh_host_alias
from ..errors import CoreError, ErrorCode
from ..ssh_config_effective import user_config_lines
from .models import ConnectionRecord
from .ssh_config_loader import load_ssh_configuration

#: Prefix of every transient connection id. The rest is random, so an id
#: cannot realistically name a saved Host as well.
TRANSIENT_ID_PREFIX = "adhoc-"

#: Transient records kept at once. Beyond it the oldest record that no live
#: session uses is dropped; records still in use are never dropped, so the
#: limit can be exceeded while that many sessions are open.
MAX_TRANSIENT_CONNECTIONS = 64


def is_transient_connection_id(connection_id: str) -> bool:
    return str(connection_id or "").startswith(TRANSIENT_ID_PREFIX)


def _host_token(hostname: str, fallback: str) -> str:
    """The Host token for an SSH block: the destination when it is usable."""
    try:
        validate_ssh_host_alias(hostname)
    except ValueError:
        return fallback
    return hostname


def _private_directory(path: Path) -> bool:
    """Whether *path* is still our own private directory (not a link)."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if sys.platform == "win32":
        return True
    return info.st_uid == os.getuid() and not (info.st_mode & 0o077)


class TransientConnections:
    """Thread-safe registry of transient connection records."""

    def __init__(
        self,
        ssh_root: Callable[[], Path],
        *,
        isolated: "bool | Callable[[], bool]",
        directory: Optional[Path] = None,
        id_factory: Optional[Callable[[], str]] = None,
    ) -> None:
        self._ssh_root = ssh_root
        # Read live, like the root: a mode switch on a running daemon left
        # quick connects checking the other mode's known_hosts.
        self._isolated_source: Callable[[], bool] = (
            isolated if callable(isolated) else (lambda value=bool(isolated): value)
        )
        self._directory = Path(directory) if directory is not None else None
        self._owns_directory = directory is None
        self._id_factory = id_factory or (
            lambda: TRANSIENT_ID_PREFIX + secrets.token_hex(6)
        )
        self._records: "OrderedDict[str, ConnectionRecord]" = OrderedDict()
        self._lock = threading.RLock()

    # -- public API ----------------------------------------------------------

    def create(
        self, data: Mapping[str, Any], *, in_use: Iterable[str] = ()
    ) -> ConnectionRecord:
        payload = dict(data or {})
        protocol = str(payload.get("protocol") or "ssh").strip() or "ssh"
        hostname = str(payload.get("hostname") or payload.get("host") or "").strip()
        with self._lock:
            connection_id = self._new_id_locked()
            if protocol == "ssh":
                if not hostname:
                    raise CoreError(
                        ErrorCode.VALIDATION_ERROR, "An SSH destination is required"
                    )
                record = self._create_ssh_locked(connection_id, hostname, payload)
            else:
                payload.update(id=connection_id, nickname=connection_id)
                payload["protocol"] = protocol
                record = ConnectionRecord.from_dict(
                    payload, connection_id=connection_id
                )
            self._records[connection_id] = record
            self._evict_locked(frozenset(in_use) | {connection_id})
            return record

    def create_from_draft(
        self,
        write: Callable[[Path], Optional[str]],
        host: str,
        user: Optional[str] = None,
        *,
        in_use: Iterable[str] = (),
    ) -> Optional[ConnectionRecord]:
        """A target that resolves *host* through a configuration draft.

        *write* writes the draft into the folder it is given and returns the
        file a launch passes with ``-F`` (None: the draft cannot be read as
        a launch would; nothing is registered). The record is the Host block
        the draft gives *host* when it names it, else a bare destination;
        either way the launch reads the draft for everything, as ``ssh -F
        draft host`` would. *user* is written before the draft, so whatever
        reads it (the login, ``Match user``, the pre-connect step, a saved
        password) has the one account. Removed with its folder when discarded.
        """
        with self._lock:
            connection_id = self._new_id_locked()
            folder = self._directory_locked() / connection_id
            makedirs_private(folder)
            try:
                path = write(folder)
                if not path:
                    shutil.rmtree(folder, ignore_errors=True)
                    return None
                loaded = load_ssh_configuration(Path(path), isolated=self._isolated)
                # Read first: the Host block is the draft's own.
                if user:
                    lines = user_config_lines(host, user)
                    if lines is None:
                        raise CoreError(
                            ErrorCode.VALIDATION_ERROR, "The username cannot be used",
                            diagnostic_reason="draft_test_user",
                        )
                    text = Path(path).read_text(encoding="utf-8", errors="surrogateescape")
                    Path(path).write_text(
                        lines + text, encoding="utf-8", errors="surrogateescape")
            except Exception:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            record = next((item for item in loaded.connections if item.id == host), None)
            if record is None:
                data = {"nickname": host, "id": host, "hostname": host,
                        "__host_tokens": [host]}
                record = ConnectionRecord.from_dict(data, connection_id=host)
                record.host = host
            # The launch reads the whole draft (-F), whichever file of it
            # declared the host.
            record.source = str(path)
            if user:
                record.username = user
            record.id = connection_id
            record.nickname = connection_id
            self._records[connection_id] = record
            self._evict_locked(frozenset(in_use) | {connection_id})
            return record

    @property
    def _isolated(self) -> bool:
        return bool(self._isolated_source())

    def get(self, connection_id: str) -> Optional[ConnectionRecord]:
        with self._lock:
            return self._records.get(str(connection_id or ""))

    def discard(self, connection_id: str) -> bool:
        with self._lock:
            record = self._records.pop(str(connection_id or ""), None)
            if record is None:
                return False
            self._remove_file(record)
            return True

    def close(self) -> None:
        with self._lock:
            self._records.clear()
            directory, self._directory = self._directory, None
            if directory is not None and self._owns_directory:
                shutil.rmtree(directory, ignore_errors=True)

    # -- internals -----------------------------------------------------------

    def _new_id_locked(self) -> str:
        for _attempt in range(16):
            candidate = self._id_factory()
            if candidate not in self._records:
                return candidate
        raise CoreError(ErrorCode.INTERNAL_ERROR, "No transient id is available")

    def _directory_locked(self) -> Path:
        if (
            self._directory is not None
            and self._owns_directory
            and not _private_directory(self._directory)
        ):
            # Gone, or replaced: the path is public (it is on every ssh -F
            # command line), and another user who recreated it could swap
            # the next config before ssh reads it. Start a fresh one.
            self._directory = None
        if self._directory is None:
            # Resolved, because the loader records each Host block's source
            # resolved: on Windows TEMP can be an 8.3 short path (RUNNER~1),
            # and the record lookup and file cleanup compare against it.
            self._directory = Path(
                tempfile.mkdtemp(prefix="sshpilot-adhoc-")
            ).resolve()
            if sys.platform == "win32":
                # OpenSSH for Windows refuses configs under mkdtemp's ACL.
                from sshpilot.platform.windows.acl import drop_owner_rights

                drop_owner_rights(self._directory)
        makedirs_private(self._directory)
        return self._directory

    def _create_ssh_locked(
        self, connection_id: str, hostname: str, payload: Dict[str, Any]
    ) -> ConnectionRecord:
        token = _host_token(hostname, connection_id)
        block = dict(payload)
        block.pop("display_name", None)
        block.update(nickname=token, id=token, hostname=hostname)
        root = Path(self._ssh_root())
        try:
            lines = list(merged_block_lines(None, block))
        except ValueError as error:
            raise CoreError(ErrorCode.VALIDATION_ERROR, str(error)) from error
        if root.exists():
            # ``Host *`` closes the destination block: an Include inside it is
            # read only for that host, and a ProxyJump hop re-reads this same
            # -F file for the jump host, which then never sees its own block.
            lines.append(f"\nHost *\nInclude {_quote(str(root))}\n")
        path = self._directory_locked() / f"{connection_id}.conf"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("".join(lines))
        try:
            loaded = load_ssh_configuration(path, isolated=self._isolated)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        record = next(
            (item for item in loaded.connections
             if item.source and Path(item.source) == path and item.id == token),
            None,
        )
        if record is None:
            # A bare destination renders a Host line with no directives, which
            # the loader does not list. Adding ``HostName`` to force it would
            # override the user's own HostName for that alias, so build the
            # record directly: same file, same destination, nothing authored.
            data = dict(block)
            data["__host_tokens"] = [token]
            if self._isolated:
                # The loader stamps this on every record of the isolated
                # root; it selects that root's known_hosts at launch.
                data["isolated_mode"] = True
            record = ConnectionRecord.from_dict(data, connection_id=token)
            record.source = str(path)
            record.host = token
        # The id is what every later lookup uses; the Host token stays the
        # destination (``__host_tokens``), which is what the launch connects to.
        record.id = connection_id
        record.nickname = connection_id
        return record

    def _evict_locked(self, keep: frozenset) -> None:
        excess = len(self._records) - MAX_TRANSIENT_CONNECTIONS
        if excess <= 0:
            return
        idle = [cid for cid in self._records if cid not in keep][:excess]
        for connection_id in idle:
            self._remove_file(self._records.pop(connection_id))

    def _remove_file(self, record: ConnectionRecord) -> None:
        directory = self._directory
        source = Path(record.source) if record.source else None
        if directory is None or source is None:
            return
        if source.parent.parent == directory and source.parent.name == record.id:
            # A draft's folder (create_from_draft): the whole of it.
            shutil.rmtree(source.parent, ignore_errors=True)
        elif source.parent == directory:
            source.unlink(missing_ok=True)


def _quote(value: str) -> str:
    return f'"{value}"' if any(ch.isspace() for ch in value) else value
