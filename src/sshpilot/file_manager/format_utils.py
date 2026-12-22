"""Small formatting helpers used by the file-manager UI (sizes, times, mode)."""

from __future__ import annotations

import stat
from datetime import datetime
from gettext import ngettext
from typing import Optional

from ..api.models.operations import RemoteFileType


def _item_count_text(count: int) -> str:
    """Return a localized item count for a file-manager folder."""

    return ngettext(
        "{count} item",
        "{count} items",
        count,
    ).format(count=count)


def _type_char(mode: int, file_type: Optional[RemoteFileType]) -> str:
    """Leading ``ls -l`` style type character.

    Remote entries carry permission bits only (``mode & 0o7777``), so their
    file type must come from ``RemoteFileEntry.file_type`` rather than the
    stat bits.
    """
    if file_type is RemoteFileType.DIRECTORY:
        return "d"
    if file_type is RemoteFileType.SYMLINK:
        return "l"
    if file_type is RemoteFileType.BLOCK:
        return "b"
    if file_type is RemoteFileType.CHARACTER:
        return "c"
    if file_type is RemoteFileType.SOCKET:
        return "s"
    if file_type is RemoteFileType.FIFO:
        return "p"
    if file_type is not None:
        return "-"
    return "d" if stat.S_ISDIR(mode) else "-"


def _human_size(n: int) -> str:
    """Convert bytes to human readable format."""
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or unit == "PB":
            return f"{n:.0f} {unit}" if n >= 10 or unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "0 B"


def _human_time(ts: float) -> str:
    """Convert timestamp to human readable format."""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "—"


def _mode_to_str(mode: int, file_type: Optional[RemoteFileType] = None) -> str:
    """Convert file mode to string representation like -rw-r--r--."""
    type_char = _type_char(mode, file_type)
    perm = ""
    for who, shift in (("USR", 6), ("GRP", 3), ("OTH", 0)):
        r = "r" if mode & (4 << shift) else "-"
        w = "w" if mode & (2 << shift) else "-"
        x = "x" if mode & (1 << shift) else "-"
        perm += r + w + x
    return type_char + perm


def _mode_to_octal(mode: int) -> str:
    """Convert file mode to octal representation like 755."""
    # Extract only the permission bits (last 9 bits)
    perm_bits = mode & 0o777
    return oct(perm_bits)[2:]  # Remove '0o' prefix


def unsavable_names_text(count: int) -> str:
    """What to say about *count* items ``is_safe_local_name`` refused."""
    return ngettext(
        "{count} item can't be saved on this computer because of its name",
        "{count} items can't be saved on this computer because of their names",
        count,
    ).format(count=count)


def safe_display_text(value: str) -> str:
    """Return *value* with un-encodable lone surrogates replaced by U+FFFD.

    Names read from the local filesystem come back surrogate-escaped when their
    bytes are not valid UTF-8 (``os.scandir`` decodes with ``surrogateescape``).
    PyGObject encodes every Python string to UTF-8 for the C call and raises
    ``UnicodeEncodeError`` on surrogates, so a single badly-encoded filename
    would otherwise take down a whole directory listing.  Every string handed to
    GTK/Pango must pass through here; callers keep the original value for
    filesystem operations.
    """

    if not isinstance(value, str):
        return value
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        pass
    try:
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except UnicodeEncodeError:
        # Surrogates outside the 0xDC80-0xDCFF range the escape handler covers.
        return "".join(
            "�" if 0xD800 <= ord(char) <= 0xDFFF else char for char in value
        )


def filename_extension_offset(name: str) -> int:
    """Where *name*'s extension starts, or its length if it has none.

    Mirrors Nautilus's nautilus_filename_get_extension(): the first
    character never starts an extension (".bashrc" has none), an extension
    holding whitespace is not one, and ".tar.*" counts as one extension.
    """
    if not name:
        return 0
    dot = name.rfind(".", 1)
    if dot == -1 or dot == len(name) - 1:
        return len(name)
    if any(char.isspace() for char in name[dot:]):
        return len(name)
    if dot > len(".tar") and name[dot - len(".tar"):dot] == ".tar":
        return dot - len(".tar")
    return dot
