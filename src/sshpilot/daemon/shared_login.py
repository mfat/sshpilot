"""Which processes are connected to a shared connection's master.

OpenSSH has no command that lists them. But each ``ssh`` that shares a login
stays connected to the master's control socket for as long as it runs, one
started outside the app included, and the kernel knows both ends.
"""

from __future__ import annotations

import logging
import os
import re
import socket
import struct
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_NETLINK_SOCK_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_REQUEST_DUMP = 0x301
_SHOW_NAME, _SHOW_PEER = 0x1, 0x4
_ATTR_NAME, _ATTR_PEER = 0, 2
_ERROR, _DONE = 2, 3


def _unix_sockets() -> List[Tuple[str, int]]:
    """(name, inode of the other end) of every connected Unix socket with a
    name. Needs no privileges. Raises OSError."""

    found: List[Tuple[str, int]] = []
    with socket.socket(
        socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC, _NETLINK_SOCK_DIAG
    ) as link:
        link.settimeout(5)
        body = struct.pack(
            "=BBHIIIII", socket.AF_UNIX, 0, 0, 0xFFFFFFFF, 0, _SHOW_NAME | _SHOW_PEER, 0, 0)
        link.sendto(struct.pack(
            "=IHHII", 16 + len(body), _SOCK_DIAG_BY_FAMILY, _REQUEST_DUMP, 1, 0) + body, (0, 0))
        while True:
            data = link.recv(1 << 18)
            if not data:
                raise OSError("the kernel closed the socket listing")
            while len(data) >= 16:
                length, kind = struct.unpack_from("=IH", data)
                if kind == _DONE:
                    return found
                if kind == _ERROR or length < 16:
                    raise OSError("the kernel refused to list sockets")
                name, peer, rest = "", 0, data[32:length]
                while len(rest) >= 4:
                    size, attribute = struct.unpack_from("=HH", rest)
                    if size < 4:
                        break
                    value = rest[4:size]
                    if attribute == _ATTR_NAME:
                        name = value.split(b"\0")[0].decode("utf-8", "surrogateescape")
                    elif attribute == _ATTR_PEER and len(value) >= 4:
                        (peer,) = struct.unpack_from("=I", value)
                    rest = rest[(size + 3) & ~3:]
                if name and peer:
                    found.append((name, peer))
                data = data[(length + 3) & ~3:]


def _owners(inodes: Set[int]) -> Dict[int, Set[int]]:
    """The processes that hold these sockets, as far as /proc shows them."""

    wanted = {f"socket:[{inode}]": inode for inode in inodes}
    found: Dict[int, Set[int]] = {}
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            names = os.listdir(process / "fd")
        except OSError:
            continue                        # gone, or another user's
        for name in names:
            try:
                inode = wanted.get(os.readlink(process / "fd" / name))
            except OSError:
                continue
            if inode is not None:
                found.setdefault(inode, set()).add(int(process.name))
    return found


def connected_processes(path: Path) -> Optional[Tuple[Set[int], int]]:
    """The processes connected to the master at *path*, and how many more are
    connected that this process cannot see (another sandbox or user).

    None when it cannot be told on this system.
    """

    if not sys.platform.startswith("linux"):
        return None
    # ssh binds the socket as "<path>.<16 characters>" and then links it to
    # *path*; the kernel keeps the first name.
    ours = re.compile(re.escape(str(path)) + r"(?:\.[A-Za-z0-9]{16})?")
    try:
        ends = {peer for name, peer in _unix_sockets() if ours.fullmatch(name)}
        owners = _owners(ends)
    except (OSError, struct.error):
        logger.debug("Could not list the clients of %s", path.name, exc_info=True)
        return None
    pids = {pid for found in owners.values() for pid in found}
    return pids, len(ends - owners.keys())
