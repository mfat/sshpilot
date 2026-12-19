"""Favorite and recent folders for the file manager's path bar.

Each pane's path bar offers the folders starred on the host it shows, then
the folders visited there lately, filtered by what is typed. Both lists are
kept per host under ``file_manager.locations`` in the settings file:

    {"favorites": {"<host key>": ["/path", ...]},
     "recent":    {"<host key>": ["/path", ...]}}

A host key is ``"local"`` for this computer and ``user@host:port`` for a
server, so two saved connections to one server share their folders. Host
names hold dots, so the keys live inside one setting rather than in the
dotted setting path.

This computer's folders on Windows are Windows paths (``C:\\Users\\me``):
either slash separates their folders, case does not matter, and a trailing
separator is not part of the name. Servers' folders are POSIX paths.

Recent folders change on every visit; :meth:`LocationBook.add_recent` with
``defer=True`` keeps them in memory until :meth:`LocationBook.flush`, so a
walk through folders does not write the settings file at each step.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

SETTING_KEY = "file_manager.locations"
LOCAL_KEY = "local"
MAX_RECENT = 8
MAX_SUGGESTIONS = 10

FAVORITE = "favorite"
RECENT = "recent"

# Whether this computer's paths are Windows paths (patched by tests).
_LOCAL_WINDOWS = os.name == "nt"
_DRIVE = re.compile(r"^[A-Za-z]:")


def _windows_style(key: Optional[str]) -> bool:
    return key == LOCAL_KEY and _LOCAL_WINDOWS


def host_key(username: Optional[str], host: Optional[str], port: Any = 22) -> str:
    """The key a server's folders are kept under."""
    host = (host or "").strip()
    if not host:
        return LOCAL_KEY
    try:
        port = int(port or 22)
    except (TypeError, ValueError):
        port = 22
    user = (username or "").strip()
    prefix = f"{user}@" if user else ""
    return f"{prefix}{host}:{port}"


def _normalize(path: str, windows: bool = False) -> str:
    # Spaces belong to the folder's name ("/srv/release " is not
    # "/srv/release"); only a path of nothing but spaces counts as none.
    path = path or ""
    if not path.strip():
        return ""
    if windows:
        path = path.replace("/", "\\")
        if _DRIVE.match(path) and len(path.rstrip("\\")) == 2:
            return path[:2] + "\\"  # a drive's root
        stripped = path.rstrip("\\")
        return stripped or "\\"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    return path


def _same(a: str, b: str, windows: bool) -> bool:
    return a.casefold() == b.casefold() if windows else a == b


def _index(paths: List[str], path: str, windows: bool) -> int:
    for index, item in enumerate(paths):
        if _same(item, path, windows):
            return index
    return -1


class LocationBook:
    """Favorites and recent folders, read from and written to settings."""

    def __init__(self, settings: Any = None) -> None:
        self._settings_override = settings
        # Visits not written yet, oldest first, per host key.
        self._pending_recent: Dict[str, List[str]] = {}

    # -- storage -------------------------------------------------------------

    def _settings(self):
        if self._settings_override is not None:
            return self._settings_override
        try:
            from ..config import Config
            return Config()
        except Exception:
            logger.debug("Settings unavailable for file manager locations", exc_info=True)
            return None

    def _load_stored(self) -> Dict[str, Dict[str, List[str]]]:
        settings = self._settings()
        data: Any = None
        getter = getattr(settings, "get_setting", None)
        if callable(getter):
            try:
                data = getter(SETTING_KEY, None)
            except Exception:
                data = None
        result: Dict[str, Dict[str, List[str]]] = {FAVORITE: {}, RECENT: {}}
        if not isinstance(data, dict):
            return result
        for kind, stored in ((FAVORITE, data.get("favorites")), (RECENT, data.get("recent"))):
            if not isinstance(stored, dict):
                continue
            for key, paths in stored.items():
                if isinstance(key, str) and isinstance(paths, list):
                    result[kind][key] = [p for p in paths if isinstance(p, str) and p]
        return result

    def _load(self) -> Dict[str, Dict[str, List[str]]]:
        """What is stored, with the visits not written yet applied."""
        data = self._load_stored()
        for key, visits in self._pending_recent.items():
            paths = data[RECENT].setdefault(key, [])
            for path in visits:
                _put_first(paths, path, _windows_style(key))
        return data

    def _save(self, data: Dict[str, Dict[str, List[str]]]) -> None:
        settings = self._settings()
        setter = getattr(settings, "set_setting", None)
        if not callable(setter):
            return
        payload = {
            "favorites": {k: v for k, v in data[FAVORITE].items() if v},
            "recent": {k: v for k, v in data[RECENT].items() if v},
        }
        try:
            setter(SETTING_KEY, payload)
        except Exception:
            logger.debug("Could not save file manager locations", exc_info=True)
            return
        # Written: the visits are in the file now.
        self._pending_recent.clear()

    def has_pending(self) -> bool:
        return bool(self._pending_recent)

    def flush(self) -> None:
        """Write the visits kept in memory. Another book (another pane) may
        have written meanwhile: they go on top of what is stored now."""
        if self._pending_recent:
            self._save(self._load())

    # -- favorites -------------------------------------------------------------

    def favorites(self, key: str) -> List[str]:
        return list(self._load()[FAVORITE].get(key, []))

    def is_favorite(self, key: str, path: str) -> bool:
        windows = _windows_style(key)
        path = _normalize(path, windows)
        return bool(path) and _index(self.favorites(key), path, windows) >= 0

    def set_favorite(self, key: str, path: str, favorite: bool) -> bool:
        """Star or unstar *path* on *key*; returns whether it is now a favorite."""
        windows = _windows_style(key)
        path = _normalize(path, windows)
        if not path:
            return False
        data = self._load()
        paths = data[FAVORITE].setdefault(key, [])
        index = _index(paths, path, windows)
        if favorite and index < 0:
            paths.append(path)
        elif not favorite and index >= 0:
            del paths[index]
        else:
            return favorite
        self._save(data)
        return favorite

    def toggle_favorite(self, key: str, path: str) -> bool:
        return self.set_favorite(key, path, not self.is_favorite(key, path))

    # -- recent ----------------------------------------------------------------

    def recent(self, key: str) -> List[str]:
        return list(self._load()[RECENT].get(key, []))

    def add_recent(self, key: str, path: str, *, defer: bool = False) -> None:
        """Put *path* first among *key*'s recent folders. With *defer* it is
        kept in memory until :meth:`flush` (or the next favorite change)."""
        windows = _windows_style(key)
        path = _normalize(path, windows)
        if not path:
            return
        data = self._load()
        paths = data[RECENT].get(key, [])
        if paths and _same(paths[0], path, windows):
            return
        if defer:
            self._pending_recent.setdefault(key, []).append(path)
            return
        _put_first(data[RECENT].setdefault(key, []), path, windows)
        self._save(data)

    # -- suggestions -------------------------------------------------------------

    def suggestions(
        self,
        key: str,
        typed: str = "",
        *,
        current: Optional[str] = None,
        home: Optional[str] = None,
    ) -> List[Tuple[str, str]]:
        """``(kind, path)`` pairs for the path bar's list: favorites first,
        then recent folders that are not favorites, each kept only when it
        starts with *typed* (or a path component starts with it). A typed
        ``~`` stands for *home* when it is known."""
        windows = _windows_style(key)
        data = self._load()
        favorites = data[FAVORITE].get(key, [])
        recent = [p for p in data[RECENT].get(key, []) if _index(favorites, p, windows) < 0]
        current = _normalize(current or "", windows)
        matches = _matcher(typed, current, windows=windows, home=home)
        out: List[Tuple[str, str]] = []
        for kind, paths in ((FAVORITE, favorites), (RECENT, recent)):
            for path in paths:
                if kind == RECENT and _same(path, current, windows):
                    continue
                if matches(path):
                    out.append((kind, path))
        return out[:MAX_SUGGESTIONS]


def _put_first(paths: List[str], path: str, windows: bool) -> None:
    index = _index(paths, path, windows)
    if index >= 0:
        del paths[index]
    paths.insert(0, path)
    del paths[MAX_RECENT:]


def _matcher(
    typed: str,
    current: str,
    *,
    windows: bool = False,
    home: Optional[str] = None,
) -> Callable[[str], bool]:
    typed = (typed or "").strip()
    sep = "\\" if windows else "/"
    if windows:
        typed = typed.replace("/", "\\")
    if home and typed.startswith("~") and (len(typed) == 1 or typed[1] in "/\\"):
        typed = home.rstrip("/\\") + typed[1:]
    # The bar opens with the current folder in it: that is no filter yet.
    if not typed or _same(_normalize(typed, windows), current, windows):
        return lambda _path: True
    lowered = typed.lower()
    absolute = lowered.startswith(sep) or (windows and bool(_DRIVE.match(lowered)))
    if absolute:
        if lowered.endswith(sep) and len(lowered) > 1:
            # "/srv/" is the folder /srv or what is inside it, not /srvx.
            folder = lowered.rstrip(sep)
            return lambda path: path.lower() == folder or path.lower().startswith(folder + sep)
        return lambda path: path.lower().startswith(lowered)
    if lowered.startswith("~"):
        # Home unknown (a server's): match what follows it anywhere.
        lowered = lowered[1:]
    lowered = lowered.strip(sep)
    if not lowered:
        return lambda _path: True
    # Typed text matches where a folder name begins: "www" and "www/ht"
    # both find /var/www/html.
    needle = sep + lowered
    return lambda path: needle in sep + path.lower()


def matched_prefix(path: str, typed: str) -> int:
    """How many leading characters of *path* the typed text matched, for
    bolding in the list (0 when the match is not a prefix)."""
    typed = (typed or "").strip()
    if typed and path.lower().startswith(typed.lower()):
        return len(typed)
    return 0
