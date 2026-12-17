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
"""

from __future__ import annotations

import logging
import posixpath
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

SETTING_KEY = "file_manager.locations"
LOCAL_KEY = "local"
MAX_RECENT = 8
MAX_SUGGESTIONS = 10

FAVORITE = "favorite"
RECENT = "recent"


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


def _normalize(path: str) -> str:
    # Spaces belong to the folder's name ("/srv/release " is not
    # "/srv/release"); only a path of nothing but spaces counts as none.
    path = path or ""
    if not path.strip():
        return ""
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    return path


class LocationBook:
    """Favorites and recent folders, read from and written to settings."""

    def __init__(self, settings: Any = None) -> None:
        self._settings_override = settings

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

    def _load(self) -> Dict[str, Dict[str, List[str]]]:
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

    # -- favorites -------------------------------------------------------------

    def favorites(self, key: str) -> List[str]:
        return list(self._load()[FAVORITE].get(key, []))

    def is_favorite(self, key: str, path: str) -> bool:
        path = _normalize(path)
        return bool(path) and path in self.favorites(key)

    def set_favorite(self, key: str, path: str, favorite: bool) -> bool:
        """Star or unstar *path* on *key*; returns whether it is now a favorite."""
        path = _normalize(path)
        if not path:
            return False
        data = self._load()
        paths = data[FAVORITE].setdefault(key, [])
        if favorite and path not in paths:
            paths.append(path)
        elif not favorite and path in paths:
            paths.remove(path)
        else:
            return favorite
        self._save(data)
        return favorite

    def toggle_favorite(self, key: str, path: str) -> bool:
        return self.set_favorite(key, path, not self.is_favorite(key, path))

    # -- recent ----------------------------------------------------------------

    def recent(self, key: str) -> List[str]:
        return list(self._load()[RECENT].get(key, []))

    def add_recent(self, key: str, path: str) -> None:
        """Put *path* first among *key*'s recent folders."""
        path = _normalize(path)
        if not path:
            return
        data = self._load()
        paths = data[RECENT].setdefault(key, [])
        if paths and paths[0] == path:
            return
        if path in paths:
            paths.remove(path)
        paths.insert(0, path)
        del paths[MAX_RECENT:]
        self._save(data)

    # -- suggestions -------------------------------------------------------------

    def suggestions(
        self,
        key: str,
        typed: str = "",
        *,
        current: Optional[str] = None,
    ) -> List[Tuple[str, str]]:
        """``(kind, path)`` pairs for the path bar's list: favorites first,
        then recent folders that are not favorites, each kept only when it
        starts with *typed* (or a path component starts with it)."""
        data = self._load()
        favorites = data[FAVORITE].get(key, [])
        recent = [p for p in data[RECENT].get(key, []) if p not in favorites]
        current = _normalize(current or "")
        matches = _matcher(typed, current)
        out: List[Tuple[str, str]] = []
        for kind, paths in ((FAVORITE, favorites), (RECENT, recent)):
            for path in paths:
                if kind == RECENT and path == current:
                    continue
                if matches(path):
                    out.append((kind, path))
        return out[:MAX_SUGGESTIONS]


def _matcher(typed: str, current: str) -> Callable[[str], bool]:
    typed = (typed or "").strip()
    # The bar opens with the current folder in it: that is no filter yet.
    if not typed or _normalize(typed) == current:
        return lambda _path: True
    lowered = typed.lower()
    if lowered.startswith(("/", "~")):
        return lambda path: path.lower().startswith(lowered.rstrip("/") if len(lowered) > 1 else lowered)
    return lambda path: any(
        part.lower().startswith(lowered) for part in path.split("/") if part
    ) or posixpath.basename(path).lower().startswith(lowered)


def matched_prefix(path: str, typed: str) -> int:
    """How many leading characters of *path* the typed text matched, for
    bolding in the list (0 when the match is not a prefix)."""
    typed = (typed or "").strip()
    if typed and path.lower().startswith(typed.lower()):
        return len(typed)
    return 0
