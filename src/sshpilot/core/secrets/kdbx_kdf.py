"""KDBX 3/4 header KDF work-factor bounds check (pure stdlib, no pykeepass)."""

from __future__ import annotations

import io
import os
import stat
import struct
from typing import Dict, Optional

# KeePassXC and KeePass defaults are far below these; a file above them
# would keep the daemon deriving its key for years (the header cannot be
# authenticated before the derivation, so the caller has to bound it).
_KDBX_SIGNATURE = bytes.fromhex("03d9a29a67fb4bb5")
KDBX_MAX_AES_ROUNDS = 200_000_000
KDBX_MAX_ARGON2_ITERATIONS = 10_000
KDBX_MAX_ARGON2_MEMORY = 2 * 1024 * 1024 * 1024
KDBX_MAX_ARGON2_PARALLELISM = 256
# Argon2's time grows with passes times memory, so each being allowed is not
# enough: 10,000 passes over 2 GiB take hours. This much takes about a minute.
KDBX_MAX_ARGON2_WORK = 64 * 1024 * 1024 * 1024
_KDBX_MAX_HEADER_FIELDS = 1024
_KDBX_MAX_KDF_PARAMS_BYTES = 64 * 1024
_KDBX_VARIANT_INT_FORMATS = {
    0x04: ("<I", 4),   # UInt32
    0x05: ("<Q", 8),   # UInt64
    0x0C: ("<i", 4),   # Int32
    0x0D: ("<q", 8),   # Int64
}


def _read_exact(stream, n: int) -> bytes:
    data = stream.read(n)
    if len(data) != n:
        raise ValueError("truncated KeePass database header")
    return data


def _parse_kdbx4_kdf_dictionary(data: bytes) -> Dict[str, int]:
    if len(data) < 3:
        raise ValueError("truncated KeePass KDF parameters")
    at = 2                                                   # dictionary version
    params: Dict[str, int] = {}
    while at < len(data) and data[at] != 0:
        kind = data[at]
        if at + 5 > len(data):
            raise ValueError("truncated KeePass KDF parameter entry")
        key_len = struct.unpack_from("<I", data, at + 1)[0]
        at += 5
        if key_len > len(data) - at:
            raise ValueError("truncated KeePass KDF parameter key")
        key = data[at:at + key_len].decode("utf-8", "replace")
        at += key_len
        if at + 4 > len(data):
            raise ValueError("truncated KeePass KDF parameter value length")
        value_len = struct.unpack_from("<I", data, at)[0]
        at += 4
        if value_len > len(data) - at:
            raise ValueError("truncated KeePass KDF parameter value")
        value = data[at:at + value_len]
        at += value_len
        if key in ("R", "I", "M", "P"):
            spec = _KDBX_VARIANT_INT_FORMATS.get(kind)
            if spec is None or len(value) < spec[1]:
                raise ValueError("invalid KeePass KDF parameter encoding")
            params[key] = struct.unpack_from(spec[0], value, 0)[0]
    if at >= len(data) or data[at] != 0:
        raise ValueError("unterminated KeePass KDF parameters")
    return params


def _read_kdbx_kdf_params(stream) -> Optional[Dict[str, int]]:
    """Stream KDF work factors from a KDBX 3 or 4 header.

    Returns ``None`` for non-KDBX or unsupported major versions (leaving
    pykeepass to report the format error before any key derivation), and raises
    ``ValueError`` when a KDBX 3/4 header is malformed, truncated, or omits
    parseable KDF parameters.
    """
    stream.seek(0, os.SEEK_END)
    total_size = stream.tell()
    stream.seek(0)
    prefix = stream.read(12)
    if len(prefix) < 12 or prefix[:8] != _KDBX_SIGNATURE:
        return None
    major = struct.unpack_from("<H", prefix, 10)[0]
    if major not in (3, 4):
        return None

    params: Dict[str, int] = {}
    saw_end = False
    for _ in range(_KDBX_MAX_HEADER_FIELDS):
        if major == 4:
            hdr = _read_exact(stream, 5)
            field, size = struct.unpack("<BI", hdr)
        else:
            hdr = _read_exact(stream, 3)
            field, size = struct.unpack("<BH", hdr)
        remaining = total_size - stream.tell()
        if size > remaining:
            raise ValueError("truncated KeePass database header")
        if field == 0:
            saw_end = True
            break
        if major == 3 and field == 6:                            # TransformRounds
            if size < 8:
                raise ValueError("invalid KeePass TransformRounds field")
            rounds_bytes = _read_exact(stream, 8)
            if size > 8:
                stream.seek(size - 8, os.SEEK_CUR)
            params["R"] = struct.unpack("<Q", rounds_bytes)[0]
        elif major == 4 and field == 11:                         # KdfParameters
            if size > _KDBX_MAX_KDF_PARAMS_BYTES:
                raise ValueError("KeePass KDF parameters field is too large")
            params = _parse_kdbx4_kdf_dictionary(_read_exact(stream, size))
        else:
            stream.seek(size, os.SEEK_CUR)

    if not saw_end or not params:
        raise ValueError("The KeePass database's header could not be verified")
    return params


def kdbx_kdf_params(header: bytes) -> Dict[str, int]:
    """KDF work factors from a KDBX 3 or 4 header byte buffer."""
    params = _read_kdbx_kdf_params(io.BytesIO(header))
    if params is None:
        raise ValueError("not a KeePass database")
    return params


def check_kdbx_kdf_bounds(path: str) -> None:
    """Refuse a database whose KDF work factors no real vault uses."""
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ValueError("The KeePass database must be a regular file")
    with open(path, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("The KeePass database must be a regular file")
        params = _read_kdbx_kdf_params(handle)
    if params is None:
        return  # pykeepass reports a non-KDBX file before running any KDF
    limits = {
        "R": KDBX_MAX_AES_ROUNDS,
        "I": KDBX_MAX_ARGON2_ITERATIONS,
        "M": KDBX_MAX_ARGON2_MEMORY,
        "P": KDBX_MAX_ARGON2_PARALLELISM,
    }
    for key, value in params.items():
        if value < 0 or value > limits[key]:
            raise ValueError("The KeePass database's key derivation settings are too costly")
    if params.get("I", 0) * params.get("M", 0) > KDBX_MAX_ARGON2_WORK:
        raise ValueError("The KeePass database's key derivation settings are too costly")
