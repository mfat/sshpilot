"""Shared, backend-agnostic primitives for the file manager.

Used by the daemon-backed file-manager adapter and the window/pane UI.
Importing this module pulls in no SSH library — it is just dataclasses and the
GLib main-thread dispatcher.
"""

from __future__ import annotations

import dataclasses
from typing import Callable, Optional

from gi.repository import GLib


@dataclasses.dataclass
class FileEntry:
    """Light weight description of a directory entry."""

    name: str
    is_dir: bool
    size: int
    modified: float
    item_count: Optional[int] = None  # Number of items in directory (for folders only)
    # A symbolic link keeps ``is_dir`` False even when it leads to a folder, so
    # deleting, copying and counting never go through it; ``links_to_dir`` only
    # makes it look and open like one.
    is_link: bool = False
    links_to_dir: bool = False
    # st_mode as the listing gave it (permission bits and type), or None
    # where the backend did not say. Shown as the Access column.
    mode: Optional[int] = None


def opens_as_folder(entry) -> bool:
    """Whether activating *entry* shows a folder: a real one or a link to one."""
    return bool(
        getattr(entry, "is_dir", False) or getattr(entry, "links_to_dir", False)
    )


class _MainThreadDispatcher:
    """Helper that marshals callbacks back to the GTK main loop."""

    @staticmethod
    def dispatch(func: Callable, *args, **kwargs) -> None:
        GLib.idle_add(lambda: func(*args, **kwargs))
