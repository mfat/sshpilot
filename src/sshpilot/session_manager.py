"""Session management for sshPilot.

This module provides :class:`SessionManager`, which stores named "sessions"
(snapshots of the set of open tabs) and a single auto-captured "previous"
session.  Sessions are persisted to a dedicated JSON file in the user's
configuration directory so the main ``config.json`` stays uncluttered.

Each tab may carry "pinned": true for its position in the tab bar. This
is independent of the session's top-level Start Page pin. Missing means false.

A session payload is a plain dict of the form::

    {
        "tabs": [
            {"type": "ssh", "nickname": "my-server", "custom_title": null},
            {"type": "local"},
            {
                "type": "split",
                "layout": "horizontal",
                "custom_title": null,
                "panes": [
                    [{"nickname": "server1"}, {"nickname": "server2"}],
                    [{"type": "local"}]
                ]
            },
            {"type": "files", "nickname": "server1"},
            {"type": "files"},
            {"type": "dashboard", "nickname": "server1"},
            {"type": "plugin-page", "page_id": "docker_manager:host-server1",
             "action": "docker_manager:open", "nickname": "server1"}
        ]
    }

"ssh" covers every connection tab, RDP and the other protocols included.
"files" without a connection is a file manager still choosing its host.
Web tabs are not saved: they show a container's web UI through a local
port forward that ends with the app.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from typing import Dict, List, Optional

from .platform.fs import makedirs_private
from .platform_utils import get_config_dir

logger = logging.getLogger(__name__)


def _same_tab_key(entry):
    """What makes two saved tabs the same one: not the pin or its title, and
    the connection by its id where there is one."""
    if isinstance(entry, list):
        return tuple(_same_tab_key(item) for item in entry)
    if not isinstance(entry, dict):
        return entry
    fields = {key: value for key, value in entry.items()
              if key not in ('pinned', 'custom_title', 'connection_id', 'nickname')}
    fields['connection'] = entry.get('connection_id') or entry.get('nickname')
    return tuple(sorted((key, repr(_same_tab_key(value))) for key, value in fields.items()))


def same_tab(entry: dict, other: dict) -> bool:
    return _same_tab_key(entry) == _same_tab_key(other)


def pinned_tabs(session: Optional[dict]) -> List[dict]:
    """The pinned tabs of a saved session, in order."""
    tabs = session.get('tabs') if isinstance(session, dict) else None
    if not isinstance(tabs, list):
        return []
    return [tab for tab in tabs if isinstance(tab, dict) and tab.get('pinned') is True]


def tabs_with_pins(tabs: List[dict], pins: List[dict], *,
                   only: bool = False) -> List[dict]:
    """``tabs`` plus the ``pins`` it lacks, which come first.

    A pin the session already has is not opened twice: that tab is pinned.
    Of several tabs for the same thing it is the one with the pin's title,
    then one that is already pinned. With ``only``, the other tabs lose
    their pins.
    """
    keys = [_same_tab_key(tab) for tab in tabs]
    pin_keys = [_same_tab_key(pin) for pin in pins]
    free = list(range(len(tabs)))
    missing = list(range(len(pins)))
    # Every pin gets its best match before any settles for a lesser one.
    for need_title, need_pinned in (
            (True, True), (True, False), (False, True), (False, False)):
        for number in list(missing):
            title = pins[number].get('custom_title') or None
            index = next((
                i for i in free if keys[i] == pin_keys[number]
                and (not need_title or (tabs[i].get('custom_title') or None) == title)
                and (not need_pinned or tabs[i].get('pinned') is True)), None)
            if index is not None:
                free.remove(index)
                missing.remove(number)
    result = []
    for index, tab in enumerate(tabs):
        if index not in free:
            tab = {**tab, 'pinned': True}
        elif only and isinstance(tab, dict):
            tab = {key: value for key, value in tab.items() if key != 'pinned'}
        result.append(tab)
    return [pins[number] for number in missing] + result


def connection_session_reference(connection) -> dict:
    """How a saved tab names its connection."""
    nickname = getattr(connection, 'nickname', '')
    return {'nickname': nickname, 'connection_id': nickname}

SESSIONS_FILENAME = "sessions.json"
ISOLATED_SESSIONS_FILENAME = "sessions-isolated.json"


def sessions_path_for(isolated: bool) -> str:
    """The saved-session store belonging to one operation mode.

    A session names its tabs by connection nickname, and the same nickname
    means a different server in the two SSH configuration roots -- so a
    session saved in one mode would reopen the wrong hosts in the other.
    The default store keeps its historical name.
    """
    name = ISOLATED_SESSIONS_FILENAME if isolated else SESSIONS_FILENAME
    return os.path.join(get_config_dir(), name)


class SessionManager:
    """Manages named tab sessions and the auto-captured previous session."""

    def __init__(self, config=None, connection_manager=None, isolated: bool = False):
        # ``config`` is accepted for symmetry with the other managers but the
        # session store uses its own JSON file rather than the shared config.
        self.config = config
        self.sessions: Dict[str, dict] = {}
        self.previous: Optional[dict] = None
        self._isolated = bool(isolated)
        self._connection_manager = connection_manager
        self._path = sessions_path_for(self._isolated)
        self._load()
        if connection_manager is not None:
            self.migrate_connection_references(connection_manager)

    @property
    def is_isolated(self) -> bool:
        return self._isolated

    def set_isolated(self, isolated: bool) -> None:
        """Point at the store belonging to the daemon-confirmed mode.

        The window builds this before the daemon has confirmed a mode, and a
        live switch changes which world the saved nicknames refer to, so the
        store is repointed and re-read rather than carried across.
        """
        isolated = bool(isolated)
        if isolated == self._isolated:
            return
        self._isolated = isolated
        self._path = sessions_path_for(isolated)
        self.sessions = {}
        self.previous = None
        self._load()
        if self._connection_manager is not None:
            self.migrate_connection_references(self._connection_manager)

    # ── persistence ──────────────────────────────────────────────────────────

    def _load(self) -> None:
        """Load sessions from disk, tolerating a missing or invalid file."""
        try:
            if not os.path.exists(self._path):
                return
            with open(self._path, encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                data = {}

            raw_sessions = data.get("sessions", {})
            if isinstance(raw_sessions, dict):
                self.sessions = {
                    str(name): payload
                    for name, payload in raw_sessions.items()
                    if isinstance(payload, dict)
                }

            raw_previous = data.get("previous")
            if isinstance(raw_previous, dict):
                self.previous = raw_previous
        except Exception as exc:
            logger.error(f"Failed to load sessions from {self._path}: {exc}")
            self.sessions = {}
            self.previous = None

    def _save(self) -> None:
        """Persist sessions atomically with restrictive permissions."""
        try:
            directory = os.path.dirname(self._path)
            makedirs_private(directory)
            payload = {
                "sessions": self.sessions,
                "previous": self.previous,
                "connection_identity_version": 1,
            }
            if os.path.lexists(self._path) and os.path.islink(self._path):
                raise OSError("refusing to replace a symlinked session file")
            backup = f"{self._path}.bak"
            if os.path.exists(self._path) and not os.path.exists(backup):
                shutil.copy2(self._path, backup)
                os.chmod(backup, 0o600)
            fd, temporary = tempfile.mkstemp(
                dir=directory,
                prefix=".sshpilot-sessions-",
                suffix=".tmp",
            )
            try:
                if hasattr(os, "fchmod"):  # absent on Windows before 3.13
                    os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, indent=2)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self._path)
                os.chmod(self._path, 0o600)
            except Exception:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
        except Exception as exc:
            logger.error(f"Failed to save sessions to {self._path}: {exc}")

    def migrate_connection_references(self, connection_manager) -> bool:
        """Add stable IDs to legacy nickname session references."""

        changed = False

        def migrate_payload(payload):
            nonlocal changed
            if not isinstance(payload, dict):
                return
            for tab in payload.get("tabs", []) or []:
                if not isinstance(tab, dict):
                    continue
                entries = []
                if tab.get("type") == "ssh":
                    entries.append(tab)
                elif tab.get("type") == "split":
                    for pane in tab.get("panes", []) or []:
                        entries.extend(
                            entry for entry in pane or ()
                            if isinstance(entry, dict)
                        )
                for entry in entries:
                    if entry.get("connection_id"):
                        continue
                    nickname = entry.get("nickname")
                    connection = (
                        connection_manager.find_connection_by_nickname(nickname)
                        if nickname
                        else None
                    )
                    if connection is None:
                        continue
                    entry["connection_id"] = connection.nickname
                    changed = True

        for payload in self.sessions.values():
            migrate_payload(payload)
        migrate_payload(self.previous)
        if changed:
            self._save()
        return changed

    # ── named sessions ─────────────────────────────────────────────────────────

    def list_session_names(self) -> List[str]:
        """Return saved session names sorted case-insensitively."""
        return sorted(self.sessions.keys(), key=str.lower)

    def has_session(self, name: str) -> bool:
        return name in self.sessions

    def get_session(self, name: str) -> Optional[dict]:
        return self.sessions.get(name)

    def save_session(self, name: str, data: dict) -> None:
        """Create or overwrite a named session.

        When overwriting an existing session, its pinned state is preserved
        unless the incoming payload explicitly carries a ``pinned`` flag.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("Session name must not be empty")
        if not isinstance(data, dict):
            raise TypeError("Session data must be a dict")
        payload = dict(data)
        if 'pinned' not in payload:
            existing = self.sessions.get(name)
            if isinstance(existing, dict) and existing.get('pinned'):
                payload['pinned'] = True
        self.sessions[name] = payload
        self._save()
        logger.info(f"Saved session '{name}' ({len(payload.get('tabs', []))} tabs)")

    def delete_session(self, name: str) -> bool:
        """Remove a named session. Returns True if it existed."""
        if name in self.sessions:
            del self.sessions[name]
            self._save()
            logger.info(f"Deleted session '{name}'")
            return True
        return False

    def rename_session(self, old_name: str, new_name: str) -> None:
        """Rename a session, preserving its payload and pinned state."""
        new_name = (new_name or "").strip()
        if not new_name:
            raise ValueError("Session name must not be empty")
        if old_name not in self.sessions:
            raise KeyError(f"Session '{old_name}' does not exist")
        if new_name == old_name:
            return
        if new_name in self.sessions:
            raise ValueError(f"A session named '{new_name}' already exists")
        # Preserve insertion order as closely as possible by rebuilding the dict
        self.sessions = {
            (new_name if key == old_name else key): value
            for key, value in self.sessions.items()
        }
        self._save()
        logger.info(f"Renamed session '{old_name}' to '{new_name}'")

    # ── pinning (quick launch from the start page) ─────────────────────────────

    def set_pinned(self, name: str, pinned: bool) -> None:
        """Pin or unpin a session for display on the start page."""
        payload = self.sessions.get(name)
        if not isinstance(payload, dict):
            return
        if pinned:
            payload['pinned'] = True
        else:
            payload.pop('pinned', None)
        self._save()

    def is_pinned(self, name: str) -> bool:
        payload = self.sessions.get(name)
        return bool(isinstance(payload, dict) and payload.get('pinned'))

    def get_pinned_session_names(self) -> List[str]:
        """Return pinned session names sorted case-insensitively."""
        return sorted(
            (name for name, payload in self.sessions.items()
             if isinstance(payload, dict) and payload.get('pinned')),
            key=str.lower,
        )

    # ── previous session (auto captured on quit) ──────────────────────────────

    def save_previous(self, data: dict) -> None:
        """Store the auto-captured previous session."""
        if not isinstance(data, dict):
            return
        self.previous = data
        self._save()

    def get_previous(self) -> Optional[dict]:
        return self.previous
