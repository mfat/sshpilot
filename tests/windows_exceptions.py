"""Reads tests/windows_posix_only.txt, for conftest and the test of the list."""
import os


def load_windows_posix_only():
    """``tests/windows_posix_only.txt``: ``({nodeid: (kind, reason)}, {path: reason})``.

    These tests assume POSIX (Unix sockets, ``/home`` paths, file modes,
    fork). The file's header says what each kind of entry does; ``kind`` is
    ``""``, ``"maybe"`` or ``"symlink"``.
    """
    listing = os.path.join(os.path.dirname(__file__), "windows_posix_only.txt")
    nodes, modules = {}, {}
    try:
        lines = open(listing, encoding="utf-8").read().splitlines()
    except OSError:
        return nodes, modules
    for line in lines:
        entry, _, why = line.partition("#")
        entry = entry.strip()
        if not entry:
            continue
        why = why.strip() or "assumes POSIX"
        if entry.startswith("collect:"):
            modules[entry[len("collect:"):].replace("\\", "/")] = why
        else:
            kind = next((k for k in ("maybe", "symlink") if entry.startswith(k + ":")), "")
            nodes[entry[len(kind) + 1:] if kind else entry] = (kind, why)
    return nodes, modules
