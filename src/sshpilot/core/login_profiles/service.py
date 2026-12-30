"""Daemon-owned login profile service (GTK-free).

Owns ``login_profiles.json`` (profiles and group links) and keeps every linked
SSH connection's ``Host`` block resolved to its effective profile:

* profile edits, assignments, and group-profile changes re-render the affected
  Host blocks through ``ConnectionRepository.update_connection``;
* the connection's link (``login_profile`` connection metadata) records a
  fingerprint of the block as written, and the profile revision it came from;
* :meth:`reconcile` — also run on every repository change not caused by this
  service — detaches links whose block was edited outside the profile (drift),
  detaches explicit links to missing profiles, and re-applies links whose
  effective profile or revision changed (e.g. after a group move).

Profile secrets go through an injected :class:`ProfileSecretStore` (the daemon
backs it with the active secret backend, keyed under
:func:`~.models.profile_secret_host`); only ``has_*`` flags are persisted here.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Tuple

from ..errors import CoreError, ErrorCode
from .models import (
    LINK_EXPLICIT,
    LINK_INHERIT,
    LINK_METADATA_KEY,
    REASON_BACKUP_INVALID,
    REASON_GROUP_NOT_FOUND,
    REASON_INVALID_VALUE,
    REASON_NAME_EXISTS,
    REASON_NOT_SSH_CONNECTION,
    REASON_OPTION_REJECTED,
    REASON_PROFILE_NOT_FOUND,
    REASON_PROFILES_UNAVAILABLE,
    REASON_REPLACEMENT_INVALID,
    REASON_SECRET_STORAGE_UNAVAILABLE,
    REASON_SHARED_HOST,
    PROFILE_PASSWORD_ACCOUNT,
    PROFILE_SUDO_ACCOUNT,
    EDITABLE_FIELDS,
    FieldChange,
    LoginProfile,
    LoginProfileState,
    ProfileLink,
    apply_profile_to_data,
    auth_fingerprint,
    has_legacy_link_fields,
    is_legacy_auth_link,
    link_fingerprint,
    matches_legacy_auth_fingerprint,
    profile_owned_fields,
    auth_projection,
    diff_projections,
    profile_owned_keywords,
    new_profile_id,
    parse_link,
    revision_token,
    sorted_profiles,
)
from .resolver import (
    EffectiveProfile,
    effective_profile,
    follows_group,
    group_profile,
    primary_group_id,
)
from .store import read_login_profiles, write_login_profiles

logger = logging.getLogger(__name__)

SCOPE_DEFAULT = "default"
SCOPE_ISOLATED = "isolated"

DETACH_DRIFT = "drift"
DETACH_MISSING = "profile_missing"
DETACH_DELETED = "profile_deleted"

EVENT_DETACHED = "detached"
EVENT_CHANGED = "changed"


def _not_found() -> CoreError:
    return _validation("The login profile does not exist", REASON_PROFILE_NOT_FOUND)


def _validation(message: str, reason: str = REASON_INVALID_VALUE, **details: str) -> CoreError:
    """A rejection whose ``details["reason"]`` frontends translate."""
    return CoreError(ErrorCode.VALIDATION_ERROR, message, {"reason": reason, **details})


def _invalid_value(exc: Exception) -> CoreError:
    """A rejection for a profile value the model refused."""
    return _validation(
        str(exc),
        getattr(exc, "reason", REASON_INVALID_VALUE),
        **getattr(exc, "details", {}),
    )


def rejected_profile_option(profile: LoginProfile, root_config: Any = None) -> str:
    """The option of *profile* OpenSSH refuses in a Host block, or ``""``."""
    from ...ssh_config_formatter import format_ssh_config_entry
    from ..ssh_config_effective import rejected_host_option

    try:
        entry = format_ssh_config_entry(
            apply_profile_to_data({"nickname": "sshpilot-profile-check"}, profile)
        )
    except ValueError as exc:
        raise _invalid_value(exc) from exc
    return rejected_host_option(entry, str(root_config) if root_config else None)


# How long a starting daemon leaves the store alone before it finishes writing
# profiles: the write holds the store's lock, which startup and the app's
# first requests need too.
STARTUP_APPLY_DELAY_SECONDS = 10.0


class ProfileSecretStore(Protocol):
    """Secret persistence for one profile secret (``account`` = login/sudo)."""

    def store(self, profile_id: str, account: str, value: str) -> bool: ...

    def lookup(self, profile_id: str, account: str) -> Optional[str]: ...

    def delete(self, profile_id: str, account: str) -> bool: ...


@dataclass(frozen=True)
class ProfileUsage:
    profile_id: str
    connections: Tuple[str, ...]  # explicitly linked
    inherited_connections: Tuple[str, ...]  # linked through a group
    groups: Tuple[str, ...]  # groups (in the active scope) assigned this profile


@dataclass(frozen=True)
class AssignmentPreview:
    connection_id: str
    profile_name: str  # "" when the target resolves to no profile
    changes: Tuple[FieldChange, ...]


def _user_set(field: str, value: Any) -> bool:
    """A value the connection holds itself (not empty, not the default)."""
    if field == "key_select_mode":
        return value not in (None, 0)
    if field == "identities_only":
        return value not in (None, "")
    if field == "forward_agent":
        return bool(value)
    return value not in (None, "", [], ())


@dataclass(frozen=True)
class DetachedConnection:
    connection_id: str
    profile_name: str
    reason: str


class LoginProfileService:
    """Authoritative login profile state and its resolution into Host blocks."""

    def __init__(
        self,
        repository: Any,
        path: Path,
        *,
        secret_store: Optional[ProfileSecretStore] = None,
        on_event: Optional[Callable[[str, Mapping[str, Any]], None]] = None,
        listen: bool = True,
        check_options: Optional[Callable[[LoginProfile], Optional[str]]] = None,
        check_config: Optional[Callable[[str, str, str], Mapping[int, str]]] = None,
        effective_username: Optional[Callable[[str], str]] = None,
    ) -> None:
        # One line OpenSSH refuses keeps every host of the configuration from
        # connecting. ``check_options`` returns the keyword it refuses in a
        # profile by itself, or ``None``: an early answer, before any host
        # uses it. ``check_config`` judges the file about to be written.
        self._check_options = check_options
        self._check_config = check_config
        # The account a launch of a connection logs in to, as OpenSSH says.
        self._effective_username = effective_username
        # Held while a secret and its ``has_*`` flag change together.
        self._secret_lock = threading.Lock()
        self._repository = repository
        self._path = Path(path)
        self._lock = threading.RLock()
        self._busy = 0
        self._secret_store = secret_store
        self._on_event = on_event
        self._load_error: Optional[CoreError] = None
        # Why the last reconciliation could not write a connection's profile.
        self._apply_errors: Dict[str, CoreError] = {}
        try:
            self._state = read_login_profiles(self._path)
        except CoreError as exc:
            # Never replace an unreadable file with defaults, and never
            # reconcile against an empty state (that would detach every link).
            logger.error(
                "Login profiles are unavailable: %s could not be read (%s)",
                self._path,
                exc.diagnostic_reason or exc,
            )
            self._state = LoginProfileState()
            self._load_error = exc
        if listen and hasattr(repository, "add_listener"):
            repository.add_listener(self._on_repository_change)

    # ------------------------------------------------------------------
    # infrastructure
    # ------------------------------------------------------------------

    @contextmanager
    def _operation(self):
        with self._lock:
            self._busy += 1
            try:
                yield
            finally:
                self._busy -= 1

    def _scope(self) -> str:
        isolated = bool(getattr(self._repository, "ssh_config_isolated", False))
        return SCOPE_ISOLATED if isolated else SCOPE_DEFAULT

    @property
    def available(self) -> bool:
        return self._load_error is None

    def _require_available(self) -> None:
        if self._load_error is not None:
            raise CoreError(
                ErrorCode.CONNECTION_STATE_IO_ERROR,
                "Login profiles are unavailable because their file could not be read",
                {"reason": REASON_PROFILES_UNAVAILABLE},
            )

    def _save(self, state: LoginProfileState) -> None:
        self._require_available()
        write_login_profiles(self._path, state)
        self._state = state

    def _emit(self, kind: str, payload: Mapping[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(kind, payload)
        except Exception:  # an observer must never break a mutation
            logger.exception("Login profile event observer failed")

    def _secrets(self) -> ProfileSecretStore:
        if self._secret_store is None:
            raise CoreError(
                ErrorCode.CONNECTION_STATE_IO_ERROR,
                "No secret storage is configured for login profiles",
                {"reason": REASON_SECRET_STORAGE_UNAVAILABLE},
            )
        return self._secret_store

    def _require_accepted(self, profile: Optional[LoginProfile]) -> None:
        """Refuse a profile with a line OpenSSH does not accept."""
        if profile is None or self._check_options is None:
            return
        keyword = self._check_options(profile)
        if keyword:
            raise _validation(
                f"OpenSSH does not accept {keyword} as set in the login profile",
                REASON_OPTION_REJECTED,
                keyword=keyword,
            )

    def _require_writable(
        self,
        state: LoginProfileState,
        new_links: Optional[Mapping[str, Optional[ProfileLink]]] = None,
    ) -> None:
        """Refuse a change whose outcome OpenSSH would not read.

        *state* and *new_links* are the profiles, group links and changed
        connection links the change is about to save. Whatever way a profile
        reaches a host (its own link, its group, a replacement), the Host
        blocks it would write are tried first; nothing is written here.
        """
        if self._check_config is None:
            return
        new_links = new_links or {}
        snapshot = self._snapshot()
        metadata = self._metadata_map(snapshot)
        links = state.links_for(self._scope())
        updates = {}
        for cid in self._ssh_ids(snapshot):
            link = previous = parse_link(metadata.get(cid))
            if cid in new_links:
                link = new_links[cid]
            record = self._repository.get_record(cid)
            eff = effective_profile(cid, link, snapshot.groups, links, state)
            if eff is None or record is None:
                continue
            if cid not in new_links and link.rev == revision_token(eff.profile):
                continue
            updates[cid] = apply_profile_to_data(
                record.data, eff.profile, *self._still_applied(record.data, previous)
            )
        refused = self._repository.update_ssh_connections(
            updates, lambda _record: {}, check=self._check_config, dry_run=True
        )
        for error in refused.values():
            if (error.details or {}).get("refusal") == "option_rejected":
                keyword = str(error.details.get("keyword") or "")
                raise _validation(
                    f"OpenSSH does not accept {keyword} as set in the login profile",
                    REASON_OPTION_REJECTED,
                    keyword=keyword,
                )

    def _require_editable(self, connection_ids: Iterable[str]) -> None:
        """Refuse hosts whose ``Host`` block is not theirs alone to write."""
        refused = self._repository.uneditable_ssh_connections(tuple(connection_ids))
        if refused:
            raise _validation(
                "The Host block is shared or declared more than once",
                REASON_SHARED_HOST,
                connections=", ".join(sorted(refused)),
            )

    def _snapshot(self):
        return self._repository.snapshot()

    def _metadata_map(self, snapshot) -> Dict[str, Mapping[str, Any]]:
        return {m.connection_id: m.values for m in snapshot.metadata}

    def _ssh_ids(self, snapshot) -> List[str]:
        return [c.id for c in snapshot.connections if (c.protocol or "ssh") == "ssh"]

    def _group_links(self) -> Dict[str, str]:
        return self._state.links_for(self._scope())

    def _link_for(self, connection_id: str, snapshot=None) -> Optional[ProfileLink]:
        snapshot = snapshot or self._snapshot()
        return parse_link(self._metadata_map(snapshot).get(connection_id))

    def _record_or_not_found(self, connection_id: str):
        record = self._repository.get_record(connection_id)
        if record is None:
            raise CoreError(ErrorCode.CONNECTION_NOT_FOUND, "The connection does not exist")
        return record

    def _require_ssh(self, connection_id: str):
        record = self._record_or_not_found(connection_id)
        if (record.protocol or "ssh") != "ssh":
            raise _validation(
                "Login profiles apply to SSH connections only", REASON_NOT_SSH_CONNECTION
            )
        return record

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------

    def list_profiles(self) -> Tuple[LoginProfile, ...]:
        with self._lock:
            return self._state.profiles

    def get_profile(self, profile_id: str) -> Optional[LoginProfile]:
        with self._lock:
            return self._state.get(profile_id)

    def set_event_observer(
        self, callback: Optional[Callable[[str, Mapping[str, Any]], None]]
    ) -> None:
        self._on_event = callback

    def group_links(self) -> Dict[str, str]:
        """Group id -> profile id for the active SSH configuration."""
        with self._lock:
            return self._group_links()

    def link_states(
        self,
    ) -> Tuple[Tuple[str, ProfileLink, Optional[EffectiveProfile]], ...]:
        """Every linked SSH connection with its link and effective profile."""
        with self._lock:
            snapshot = self._snapshot()
            metadata = self._metadata_map(snapshot)
            links = self._group_links()
            states = []
            for cid in self._ssh_ids(snapshot):
                link = parse_link(metadata.get(cid))
                if link is None:
                    continue
                states.append(
                    (cid, link, effective_profile(cid, link, snapshot.groups, links, self._state))
                )
            return tuple(states)

    def group_profile_id(self, group_id: str) -> Optional[str]:
        with self._lock:
            return self._group_links().get(group_id)

    def effective_for(self, connection_id: str) -> Optional[EffectiveProfile]:
        with self._lock:
            snapshot = self._snapshot()
            return effective_profile(
                connection_id,
                self._link_for(connection_id, snapshot),
                snapshot.groups,
                self._group_links(),
                self._state,
            )

    def link_for(self, connection_id: str) -> Optional[ProfileLink]:
        with self._lock:
            return self._link_for(connection_id)

    def inherited_profile_for_group(self, group_id: Optional[str]) -> Optional[EffectiveProfile]:
        """Profile a connection in *group_id* would inherit (for editors)."""
        with self._lock:
            snapshot = self._snapshot()
            return group_profile(group_id, snapshot.groups, self._group_links(), self._state)

    def usage(self, profile_id: str) -> ProfileUsage:
        with self._lock:
            if self._state.get(profile_id) is None:
                raise _not_found()
            snapshot = self._snapshot()
            metadata = self._metadata_map(snapshot)
            links = self._group_links()
            explicit: List[str] = []
            inherited: List[str] = []
            for cid in self._ssh_ids(snapshot):
                link = parse_link(metadata.get(cid))
                if link is None:
                    continue
                if link.mode == LINK_EXPLICIT and link.profile_id == profile_id:
                    explicit.append(cid)
                elif link.mode == LINK_INHERIT:
                    eff = effective_profile(cid, link, snapshot.groups, links, self._state)
                    if eff is not None and eff.profile.id == profile_id:
                        inherited.append(cid)
            groups = tuple(
                g.id for g in snapshot.groups if links.get(g.id) == profile_id
            )
            return ProfileUsage(profile_id, tuple(explicit), tuple(inherited), groups)

    # ------------------------------------------------------------------
    # profile CRUD
    # ------------------------------------------------------------------

    def _check_name(self, name: str, *, exclude: Optional[str] = None) -> None:
        folded = str(name or "").strip().casefold()
        for profile in self._state.profiles:
            if profile.id != exclude and profile.name.casefold() == folded:
                raise _validation(
                    "A login profile with this name already exists", REASON_NAME_EXISTS
                )

    @staticmethod
    def _settings(values: Mapping[str, Any]) -> Dict[str, Any]:
        unknown = set(values) - EDITABLE_FIELDS
        if unknown:
            raise _validation(f"Unknown login profile fields: {sorted(unknown)}")
        return dict(values)

    def create_profile(self, values: Mapping[str, Any]) -> LoginProfile:
        with self._operation():
            settings = self._settings(values)
            self._check_name(settings.get("name", ""))
            try:
                profile = LoginProfile(id=new_profile_id(), **settings)
            except (TypeError, ValueError) as exc:
                raise _invalid_value(exc) from exc
            self._require_accepted(profile)
            state = LoginProfileState(
                profiles=sorted_profiles(self._state.profiles + (profile,)),
                group_links=self._state.group_links,
            )
            self._save(state)
            self._emit(EVENT_CHANGED, {"profile_id": profile.id})
            return profile

    def update_profile(
        self,
        profile_id: str,
        changes: Mapping[str, Any],
        *,
        expected_revision: Optional[int] = None,
    ) -> LoginProfile:
        """Update a profile and re-render every connection that uses it."""
        with self._operation():
            current = self._state.get(profile_id)
            if current is None:
                raise _not_found()
            if expected_revision is not None and expected_revision != current.revision:
                raise CoreError(
                    ErrorCode.STALE_CONNECTION_STATE,
                    "The login profile has been modified since it was last read",
                )
            settings = self._settings(changes)
            if "name" in settings:
                self._check_name(settings["name"], exclude=profile_id)
            try:
                updated = current.with_changes(revision=current.revision + 1, **settings)
            except (TypeError, ValueError) as exc:
                raise _invalid_value(exc) from exc
            self._require_accepted(updated)
            self._require_writable(self._state.with_profile(updated))
            self._replace_profile(updated)
            self._reconcile_locked()
            self._emit(EVENT_CHANGED, {"profile_id": profile_id})
            return updated

    def _replace_profile(self, profile: LoginProfile) -> None:
        self._save(self._state.with_profile(profile))

    def delete_profile(
        self,
        profile_id: str,
        *,
        replacement_id: Optional[str] = None,
        overrides: Optional[Mapping[str, Optional[str]]] = None,
    ) -> Tuple[DetachedConnection, ...]:
        """Delete a profile, reassigning or detaching everything that used it.

        Every affected connection id and ``group:<id>`` key resolves to
        ``overrides.get(key, replacement_id)``: a profile id reassigns it, and
        ``None`` detaches it. A detached connection keeps its current Host
        block values; connections inheriting through a detached group become
        custom (unlinked) with their current values.
        """
        with self._operation():
            self._require_available()
            profile = self._state.get(profile_id)
            if profile is None:
                raise _not_found()
            overrides = dict(overrides or {})
            targets = [replacement_id, *overrides.values()]
            for target in targets:
                if target is not None and (
                    target == profile_id or self._state.get(target) is None
                ):
                    raise _validation(
                        "Replacement login profile is invalid", REASON_REPLACEMENT_INVALID
                    )
            for target in dict.fromkeys(targets):
                self._require_accepted(self._state.get(target))

            usage = self.usage(profile_id)
            detached: List[DetachedConnection] = []

            # Group links (in every scope) first, so inheriting connections
            # resolve against the post-delete assignment.
            scope = self._scope()
            group_links: Dict[str, Dict[str, str]] = {}
            for link_scope, links in self._state.group_links.items():
                updated_links: Dict[str, str] = {}
                for gid, pid in links.items():
                    if pid != profile_id:
                        updated_links[gid] = pid
                        continue
                    key = f"group:{gid}"
                    target = overrides.get(key, replacement_id) if link_scope == scope else replacement_id
                    if target is not None:
                        updated_links[gid] = target
                group_links[link_scope] = updated_links

            # Connections inheriting the deleted profile whose group is being
            # detached become custom *before* the profile disappears.
            snapshot = self._snapshot()
            new_links = group_links.get(scope, {})
            link_changes: Dict[str, Optional[ProfileLink]] = {}
            for cid in usage.inherited_connections:
                gid = primary_group_id(cid, snapshot.groups)
                eff_after = group_profile(
                    gid,
                    snapshot.groups,
                    new_links,
                    LoginProfileState(
                        profiles=tuple(p for p in self._state.profiles if p.id != profile_id),
                    ),
                )
                if eff_after is None:
                    link_changes[cid] = None
                    detached.append(DetachedConnection(cid, profile.name, DETACH_DELETED))

            for cid in usage.connections:
                target = overrides.get(cid, replacement_id)
                if target is None:
                    link_changes[cid] = None
                    detached.append(DetachedConnection(cid, profile.name, DETACH_DELETED))
                else:
                    link_changes[cid] = ProfileLink(LINK_EXPLICIT, target)
            remaining = LoginProfileState(
                profiles=tuple(p for p in self._state.profiles if p.id != profile_id),
                group_links=group_links,
            )
            # A host the replacement cannot be written to would lose its link
            # without a word; the user decides what it gets instead.
            self._require_editable(
                [cid for cid, link in link_changes.items() if link is not None]
            )
            self._require_writable(remaining, link_changes)
            self._set_links_locked(link_changes)
            self._save(remaining)
            self._delete_secrets(profile_id)
            self._reconcile_locked()
            self._emit(EVENT_CHANGED, {"profile_id": profile_id, "deleted": True})
            return tuple(detached)

    # ------------------------------------------------------------------
    # secrets
    # ------------------------------------------------------------------

    def _set_secret(self, profile_id: str, account: str, flag: str, value: Optional[str]) -> bool:
        with self._lock:
            self._require_available()
            if self._state.get(profile_id) is None:
                raise _not_found()
        if value and "\x00" in value:
            raise _validation("Secrets must not contain NUL")
        # The backend call may wait on an unlock prompt: never hold the
        # service lock across it.
        store = self._secrets()
        with self._secret_lock:
            if value:
                ok = bool(store.store(profile_id, account, value))
            else:
                # Deleting an absent secret already satisfies the request.
                store.delete(profile_id, account)
                ok = True
            if ok:
                with self._operation():
                    profile = self._state.get(profile_id)
                    if profile is None:  # deleted meanwhile
                        store.delete(profile_id, account)
                        raise _not_found()
                    self._replace_profile(profile.with_changes(**{flag: bool(value)}))
        return ok

    def set_password(self, profile_id: str, password: Optional[str]) -> bool:
        return self._set_secret(profile_id, PROFILE_PASSWORD_ACCOUNT, "has_password", password)

    def set_sudo_password(self, profile_id: str, password: Optional[str]) -> bool:
        return self._set_secret(profile_id, PROFILE_SUDO_ACCOUNT, "has_sudo_password", password)

    def lookup_password(self, profile_id: str) -> Optional[str]:
        return self._lookup_secret(profile_id, PROFILE_PASSWORD_ACCOUNT, "has_password")

    def lookup_sudo_password(self, profile_id: str) -> Optional[str]:
        return self._lookup_secret(profile_id, PROFILE_SUDO_ACCOUNT, "has_sudo_password")

    def _lookup_secret(self, profile_id: str, account: str, flag: str) -> Optional[str]:
        """The stored secret, if the profile still says it has one.

        Removing a secret while a vault is locked cannot delete it; the flag
        is cleared at once, so a "removed" password is never sent after the
        next unlock, and is deleted when it is found again. A restored
        backup brings its profiles' flags with them.
        """
        value = self._secrets().lookup(profile_id, account) or None
        if not value or not self._secret_removed(profile_id, flag):
            return value
        # A secret being saved right now is stored before its flag is set:
        # only one no one is saving is a leftover to delete.
        if self._secret_lock.acquire(blocking=False):
            try:
                if self._secret_removed(profile_id, flag):
                    self._secrets().delete(profile_id, account)
            except Exception:
                logger.debug("Could not delete a removed profile secret", exc_info=True)
            finally:
                self._secret_lock.release()
        return None

    def _secret_removed(self, profile_id: str, flag: str) -> bool:
        profile = self._state.get(profile_id)
        return profile is not None and not getattr(profile, flag, False)

    def _applied_profile_id(self, connection_id: str) -> Optional[str]:
        """The effective profile, once it is written into the Host block as
        it is now.

        Until then the block has another username (an older revision's, or
        another profile's), and the profile's passwords are not for that
        account.
        """
        with self._lock:
            link = self._link_for(connection_id)
            eff = self.effective_for(connection_id)
            if eff is None or link is None or not self.is_applied(link, eff):
                return None
            return eff.profile.id

    @staticmethod
    def is_applied(link: ProfileLink, effective: Optional[EffectiveProfile]) -> bool:
        """Whether the Host block has what *link* resolves to (nothing, when
        no group supplies a profile)."""
        return effective is None or (
            bool(link.applied) and link.rev == revision_token(effective.profile)
        )

    def password_for_connection(self, connection_id: str) -> Optional[str]:
        # A test of an editor's form follows the profile chosen there.
        form = self._repository.draft_test_settings(connection_id)
        profile_id = (
            self._applied_profile_id(connection_id) if form is None
            else self._draft_test_profile_id(connection_id, form.login_profile_id)
        )
        if profile_id is None or self._secret_store is None:
            return None
        return self.lookup_password(profile_id)

    def _draft_test_profile_id(self, connection_id: str, profile_id: str) -> Optional[str]:
        """*profile_id*, unless the test logs in to another account than the
        profile's: an earlier block of the configuration can set the user."""
        profile = self._state.get(profile_id) if profile_id else None
        if profile is None:
            return None
        if profile.username:
            if self._effective_username is not None:
                account = self._effective_username(connection_id)
            else:
                account = getattr(self._repository.get_record(connection_id), "username", "")
            if account != profile.username:
                return None
        return profile_id

    def sudo_password_for_connection(self, connection_id: str) -> Optional[str]:
        profile_id = self._applied_profile_id(connection_id)
        if profile_id is None or self._secret_store is None:
            return None
        return self.lookup_sudo_password(profile_id)

    def backup_secrets(self) -> Tuple[Tuple[str, str, str], ...]:
        """``(profile_id, account, value)`` for every stored profile secret."""
        if self._secret_store is None:
            return ()
        out = []
        for profile in self.list_profiles():
            for account in (PROFILE_PASSWORD_ACCOUNT, PROFILE_SUDO_ACCOUNT):
                try:
                    value = self._secret_store.lookup(profile.id, account)
                except Exception:
                    logger.warning("Could not read a login profile secret for backup")
                    continue
                if value:
                    out.append((profile.id, account, value))
        return tuple(out)

    def _delete_secrets(self, profile_id: str) -> None:
        try:
            store = self._secrets()
            for account in (PROFILE_PASSWORD_ACCOUNT, PROFILE_SUDO_ACCOUNT):
                store.delete(profile_id, account)
        except Exception:
            logger.warning("Could not delete secrets of login profile %s", profile_id)

    # ------------------------------------------------------------------
    # assignment
    # ------------------------------------------------------------------

    def _target_link(self, mode: Optional[str], profile_id: Optional[str]) -> Optional[ProfileLink]:
        if mode is None:
            return None
        if mode == LINK_EXPLICIT:
            if self._state.get(profile_id) is None:
                raise _not_found()
            return ProfileLink(LINK_EXPLICIT, profile_id)
        if mode == LINK_INHERIT:
            return ProfileLink(LINK_INHERIT)
        raise _validation("Unknown login profile link mode")

    def preview_assignment(
        self,
        connection_ids: Iterable[str],
        mode: Optional[str],
        profile_id: Optional[str] = None,
    ) -> Tuple[AssignmentPreview, ...]:
        """What linking each connection would change in its Host block."""
        with self._lock:
            link = self._target_link(mode, profile_id)
            snapshot = self._snapshot()
            previews: List[AssignmentPreview] = []
            for cid in connection_ids:
                record = self._require_ssh(cid)
                eff = effective_profile(
                    cid, link, snapshot.groups, self._group_links(), self._state
                )
                if eff is None:
                    previews.append(AssignmentPreview(cid, "", ()))
                    continue
                current = self._link_for(cid, snapshot)
                previous_keys, previous_fields = self._still_applied(
                    record.data, current
                )
                keys = tuple(dict.fromkeys(
                    profile_owned_keywords(eff.profile) + tuple(previous_keys)
                ))
                fields = profile_owned_fields(eff.profile) + previous_fields
                before = auth_projection(
                    record.data, keys, expand_paths=True, owned_fields=fields
                )
                after = auth_projection(
                    apply_profile_to_data(
                        record.data, eff.profile, previous_keys, previous_fields
                    ),
                    keys, expand_paths=True, owned_fields=fields,
                )
                previews.append(
                    AssignmentPreview(cid, eff.profile.name, diff_projections(before, after))
                )
            return tuple(previews)

    def preview_update(
        self, profile_id: str, changes: Mapping[str, Any]
    ) -> Tuple[int, Tuple[AssignmentPreview, ...]]:
        """Which linked connections' own values an edit would replace.

        Returns ``(linked_count, previews)``. A preview lists, for one linked
        connection, the fields the edited profile starts to set (it did not
        before) where the connection holds a value of its own that differs.
        Values the profile already set are its own and are not reported, nor
        are fields the connection leaves empty. No side effects.
        """
        with self._lock:
            current = self._state.get(profile_id)
            if current is None:
                raise _not_found()
            settings = self._settings(changes)
            try:
                updated = current.with_changes(**settings)
            except (TypeError, ValueError) as exc:
                raise _invalid_value(exc) from exc
            newly = tuple(
                f for f in profile_owned_fields(updated)
                if f not in profile_owned_fields(current)
            )
            new_keys = tuple(
                k for k in profile_owned_keywords(updated)
                if k not in profile_owned_keywords(current)
            )
            snapshot = self._snapshot()
            metadata = self._metadata_map(snapshot)
            group_links = self._group_links()
            linked = 0
            previews: List[AssignmentPreview] = []
            for cid in self._ssh_ids(snapshot):
                eff = effective_profile(
                    cid, parse_link(metadata.get(cid)), snapshot.groups,
                    group_links, self._state,
                )
                if eff is None or eff.profile.id != profile_id:
                    continue
                linked += 1
                if not newly and not new_keys:
                    continue
                record = self._repository.get_record(cid)
                if record is None:
                    continue
                before = auth_projection(
                    record.data, new_keys, expand_paths=True, owned_fields=newly
                )
                after = auth_projection(
                    apply_profile_to_data(record.data, updated), new_keys,
                    expand_paths=True, owned_fields=newly,
                )
                replaced = tuple(
                    change for change in diff_projections(before, after)
                    if _user_set(change.field, change.before)
                )
                if replaced:
                    previews.append(AssignmentPreview(cid, updated.name, replaced))
            return linked, tuple(previews)

    def assign_connections(
        self,
        connection_ids: Iterable[str],
        mode: Optional[str],
        profile_id: Optional[str] = None,
    ) -> None:
        """Link connections explicitly, to their group (inherit), or unlink (``None``).

        Unlinking keeps the connection's current Host block values.
        """
        with self._operation():
            self._require_available()
            link = self._target_link(mode, profile_id)
            ids = list(connection_ids)
            for cid in ids:
                self._require_ssh(cid)
            if link is not None:
                self._require_accepted(self._state.get(link.profile_id))
                self._require_editable(ids)
                self._require_writable(self._state, dict.fromkeys(ids, link))
            metadata = self._metadata_map(self._snapshot())
            previous = {cid: parse_link(metadata.get(cid)) for cid in ids}
            self._set_links_locked(dict.fromkeys(ids, link))
            self._reconcile_locked()
            failed = [cid for cid in ids if cid in self._apply_errors]
            if failed:
                # Written to none of these: they keep the link they had.
                self._repository.update_connections_metadata({
                    cid: {
                        LINK_METADATA_KEY: old.to_metadata()
                        if (old := previous[cid]) is not None else None
                    }
                    for cid in failed
                })
                raise self._apply_errors[failed[0]]

    def set_group_profile(
        self,
        group_id: str,
        profile_id: Optional[str],
        *,
        link_members: Iterable[str] = (),
        unlink_members: Iterable[str] = (),
    ) -> None:
        """Assign (or clear) a group's profile.

        ``link_members`` are connections switched to ``inherit`` as part of
        the change (the UI preselects members with no explicit profile).
        Connections already inheriting follow the new assignment, except
        ``unlink_members``: those stop inheriting and keep their values. A
        member with a profile of its own keeps it. Members of nested groups
        count when no nearer group has a profile; any other connection is
        refused, as this group's profile does not concern it.
        """
        with self._operation():
            snapshot = self._snapshot()
            if group_id not in {g.id for g in snapshot.groups}:
                raise _validation("The group does not exist", REASON_GROUP_NOT_FOUND)
            if profile_id is not None and self._state.get(profile_id) is None:
                raise _not_found()
            # Profiles only render SSH Host blocks, so a non-SSH member of a
            # mixed group is skipped rather than failing the whole change.
            # Resolved before the save so a bad member cannot half-apply it.
            members = [
                cid for cid in link_members
                if (self._record_or_not_found(cid).protocol or "ssh") == "ssh"
            ]
            unlink_members = tuple(unlink_members)
            parents = {g.id: g.parent_id for g in snapshot.groups}
            for cid in (*members, *unlink_members):
                self._record_or_not_found(cid)
                if not follows_group(
                    primary_group_id(cid, snapshot.groups), group_id,
                    parents, self._group_links(),
                ):
                    raise _validation("A connection does not follow the group's profile")
            self._require_accepted(self._state.get(profile_id))
            self._require_editable(members)
            unlinked = []
            for cid in unlink_members:
                current = self._link_for(cid, snapshot)
                if current is not None and current.mode == LINK_INHERIT:
                    unlinked.append(cid)
            scope = self._scope()
            group_links = {s: dict(l) for s, l in self._state.group_links.items()}
            links = group_links.setdefault(scope, {})
            if profile_id is None:
                links.pop(group_id, None)
            else:
                links[group_id] = profile_id
            state = LoginProfileState(
                profiles=self._state.profiles, group_links=group_links
            )
            link_changes = {
                **dict.fromkeys(unlinked),
                **dict.fromkeys(members, ProfileLink(LINK_INHERIT)),
            }
            self._require_writable(state, link_changes)
            self._save(state)
            self._set_links_locked(link_changes)
            self._reconcile_locked()
            self._emit(EVENT_CHANGED, {"group_id": group_id})

    @staticmethod
    def _still_applied(
        data: Mapping[str, Any], link: Optional[ProfileLink]
    ) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
        """The keywords and fields *link* wrote into the block and that are
        unchanged there. A block edited since then is the user's."""
        if link is None:
            return (), ()
        if (
            link.applied
            and link_fingerprint(data, link) != link.applied
            and not matches_legacy_auth_fingerprint(data, link.extra_keys, link.applied)
        ):
            return (), ()
        return link.extra_keys, link.fields

    def _set_links_locked(self, links: Mapping[str, Optional[ProfileLink]]) -> None:
        """Record each connection's link, ``None`` unlinking it, in one write."""
        metadata = self._metadata_map(self._snapshot())
        changes: Dict[str, Mapping[str, Any]] = {}
        for connection_id, link in links.items():
            # A fresh link carries no fingerprint/revision, so reconcile
            # applies it. It keeps the keywords and fields the replaced link
            # wrote, so switching profiles removes the first profile's values
            # instead of leaving them behind.
            previous = parse_link(metadata.get(connection_id))
            record = self._repository.get_record(connection_id)
            if link is not None and previous is not None and record is not None:
                keys, fields = self._still_applied(record.data, previous)
                link = ProfileLink(
                    link.mode, link.profile_id, link.applied, link.rev, keys, fields
                )
            changes[connection_id] = {
                LINK_METADATA_KEY: link.to_metadata() if link is not None else None
            }
        self._repository.update_connections_metadata(changes)

    def _apply_links_locked(
        self, links: Mapping[str, Tuple[ProfileLink, LoginProfile]]
    ) -> None:
        """Write each profile into its connection's Host block, all together.

        One store transaction per connection took the square of their
        number: a backup of a few hundred linked hosts held the daemon for
        minutes, again at every start until all were written.
        """

        def applied(record: Any) -> Mapping[str, Any]:
            link, profile = links[record.id]
            keys = profile_owned_keywords(profile)
            fields = profile_owned_fields(profile)
            return {
                LINK_METADATA_KEY: ProfileLink(
                    link.mode,
                    link.profile_id,
                    auth_fingerprint(record.data, keys, owned_fields=fields),
                    revision_token(profile),
                    keys,
                    fields,
                ).to_metadata()
            }

        refused = self._repository.update_ssh_connections(
            {
                # What the profile wrote last time and no longer has goes too.
                cid: apply_profile_to_data(
                    self._require_ssh(cid).data, profile, link.extra_keys, link.fields
                )
                for cid, (link, profile) in links.items()
            },
            applied,
            check=self._check_config,
        )
        self._apply_errors.update(refused)
        for cid, error in refused.items():
            logger.warning(
                "Could not apply login profile %s to %s (%s)",
                links[cid][1].id, cid, error.code.value,
            )
        # A link that was never written and cannot be (an older version, or a
        # backup, linked a host sharing its Host line) is no link at all.
        self._repository.update_connections_metadata({
            cid: {LINK_METADATA_KEY: None}
            for cid, error in refused.items()
            if error.code is ErrorCode.MUTATION_AMBIGUOUS and not links[cid][0].applied
        })

    # ------------------------------------------------------------------
    # reconciliation
    # ------------------------------------------------------------------

    def reconcile(self) -> Tuple[DetachedConnection, ...]:
        with self._operation():
            return self._reconcile_locked()

    def reconcile_at_startup(self) -> None:
        """:meth:`reconcile` for a daemon no client can reach yet.

        Profiles still to be written into Host blocks (an import or a
        profile edit the last daemon did not finish) are written a little
        later, from a thread: on a large configuration that outlasts the
        time the app waits for a starting daemon, which it then stops, at
        every start. Once started, a daemon is not stopped for being busy.
        """
        with self._operation():
            pending: List[str] = []
            self._reconcile_locked(deferred=pending)
        if pending:
            logger.info(
                "Applying login profiles to %d connections in the background",
                len(pending),
            )
            timer = threading.Timer(
                STARTUP_APPLY_DELAY_SECONDS, self._reconcile_in_background
            )
            timer.name = "sshpilot-login-profiles"
            timer.daemon = True
            timer.start()

    def _reconcile_in_background(self) -> None:
        try:
            self.reconcile()
        except Exception:
            logger.exception("Login profile reconciliation failed")

    def _reconcile_locked(
        self, *, deferred: Optional[List[str]] = None
    ) -> Tuple[DetachedConnection, ...]:
        """Settle every link. With *deferred*, the connections whose Host
        block needs writing are added to it and left for a later call."""
        self._apply_errors = {}
        if self._load_error is not None:
            return ()
        snapshot = self._snapshot()
        metadata = self._metadata_map(snapshot)
        links = self._group_links()
        detached: List[DetachedConnection] = []
        link_changes: Dict[str, Mapping[str, Any]] = {}
        pending: Dict[str, Tuple[ProfileLink, LoginProfile]] = {}
        for cid in self._ssh_ids(snapshot):
            link = parse_link(metadata.get(cid))
            if link is None:
                continue
            record = self._repository.get_record(cid)
            if record is None:
                continue
            previous = self._state.get((link.rev or "").split(":", 1)[0])
            previous_name = previous.name if previous else ""
            fingerprint = link_fingerprint(record.data, link)
            eff = effective_profile(cid, link, snapshot.groups, links, self._state)
            if link.applied and fingerprint != link.applied:
                if matches_legacy_auth_fingerprint(record.data, link.extra_keys, link.applied):
                    # Upgrade only the metadata after validating the old hash;
                    # never rewrite the Host block or accept real drift.
                    migrated = link.to_metadata()
                    migrated["applied"] = fingerprint
                    link_changes[cid] = {LINK_METADATA_KEY: migrated}
                elif eff is None and link.mode == LINK_INHERIT:
                    # No group profile applies, so nothing was drifted from:
                    # the values are the connection's own from here on, and
                    # it follows the next profile its group gets.
                    link_changes[cid] = {
                        LINK_METADATA_KEY: ProfileLink(LINK_INHERIT).to_metadata()
                    }
                    continue
                else:
                    link_changes[cid] = {LINK_METADATA_KEY: None}
                    detached.append(DetachedConnection(cid, previous_name, DETACH_DRIFT))
                    continue
            if eff is None:
                if link.mode == LINK_EXPLICIT:
                    link_changes[cid] = {LINK_METADATA_KEY: None}
                    detached.append(DetachedConnection(cid, previous_name, DETACH_MISSING))
                continue
            if (
                link.applied
                and (is_legacy_auth_link(link.applied) or has_legacy_link_fields(link))
                and link.rev == revision_token(eff.profile)
            ):
                # Recorded by a version where a profile owned every field.
                # It matched above, so the block is as that version wrote it:
                # record what the profile owns now, without rewriting the
                # block. Otherwise a field the dialog now leaves editable
                # (one the profile does not set) would read as drift. Links
                # that list a retired field (key_select_mode) move to the
                # profile's current fields the same way.
                keys = profile_owned_keywords(eff.profile)
                fields = profile_owned_fields(eff.profile)
                upgraded = ProfileLink(
                    link.mode, link.profile_id,
                    auth_fingerprint(record.data, keys, owned_fields=fields),
                    link.rev, keys, fields,
                )
                link_changes[cid] = {LINK_METADATA_KEY: upgraded.to_metadata()}
                continue
            if link.rev != revision_token(eff.profile) or not link.applied:
                pending[cid] = (link, eff.profile)
        self._repository.update_connections_metadata(link_changes)
        if deferred is not None:
            deferred.extend(pending)
            pending = {}
        try:
            self._apply_links_locked(pending)
        except CoreError as error:
            self._apply_errors.update(dict.fromkeys(pending, error))
            logger.warning(
                "Could not apply login profiles to %d connections",
                len(pending), exc_info=True,
            )
        for item in detached:
            logger.info(
                "Connection %s detached from login profile %r (%s)",
                item.connection_id,
                item.profile_name,
                item.reason,
            )
            self._emit(
                EVENT_DETACHED,
                {
                    "connection_id": item.connection_id,
                    "profile_name": item.profile_name,
                    "reason": item.reason,
                },
            )
        return tuple(detached)

    def _on_repository_change(self, _change: Any) -> None:
        with self._lock:
            if self._busy:
                return
            try:
                with self._operation():
                    self._reconcile_locked()
            except Exception:
                logger.exception("Login profile reconciliation failed")

    # ------------------------------------------------------------------
    # backup
    # ------------------------------------------------------------------

    def snapshot_for_backup(self) -> Dict[str, Any]:
        """Profiles and group links. Secrets travel separately (backup credentials)."""
        with self._lock:
            return self._state.to_dict()

    def restore_from_backup(self, section: Mapping[str, Any], *, mode: str = "merge") -> int:
        """Restore profiles; ``merge`` keeps existing ones and suffixes clashing names.

        A merge adds profiles only. Its group links depend on which groups the
        same restore creates, so :meth:`merge_backup` settles them after the
        connection store is restored.
        """
        with self._operation():
            incoming = self._parse_backup(section)
            if mode == "replace":
                self._save(incoming)
                self._reconcile_locked()
                return len(incoming.profiles)
            return len(self._merge_profiles_locked(incoming))

    def merge_backup(
        self,
        section: Optional[Mapping[str, Any]],
        restore_store: Callable[[], Any],
        *,
        existing_connection_ids: Iterable[str],
        existing_group_ids: Iterable[str],
        backup_groups: Iterable[Mapping[str, Any]],
    ) -> Tuple[Any, Optional[CoreError]]:
        """Merge a backup's profiles around the restore of its connection store.

        A merge brings new things and changes nothing the user already has.
        So a backup's group link is kept only for a group this restore
        created, pointing at a profile this backup brought, and a host the
        restore created keeps its link only when it resolves to such a
        profile: never to one of the user's own (which would hand that
        profile's username and saved password to the backup's host).
        Reconciliation is held until that is settled, so no profile is
        written into a Host block on the way.

        Returns ``restore_store()``'s result and the error that kept the
        profiles section from being restored, if any; the connection store is
        restored either way.
        """
        with self._operation():
            incoming: Optional[LoginProfileState] = None
            added: Tuple[str, ...] = ()
            error: Optional[CoreError] = None
            if section is not None:
                try:
                    incoming = self._parse_backup(section)
                    added = self._merge_profiles_locked(incoming)
                except CoreError as exc:
                    incoming, error = None, exc
            result = restore_store()
            self._settle_merged_links_locked(
                incoming.links_for(self._scope()) if incoming is not None else {},
                set(added),
                set(existing_connection_ids),
                set(existing_group_ids),
                [g for g in backup_groups if isinstance(g, Mapping)],
            )
            self._reconcile_locked()
            return result, error

    def _parse_backup(self, section: Mapping[str, Any]) -> LoginProfileState:
        try:
            return LoginProfileState.from_dict(section)
        except (TypeError, ValueError) as exc:
            raise _validation(
                "The login profile backup is invalid", REASON_BACKUP_INVALID
            ) from exc

    def _merge_profiles_locked(self, incoming: LoginProfileState) -> Tuple[str, ...]:
        profiles = list(self._state.profiles)
        names = {p.name.casefold() for p in profiles}
        ids = {p.id for p in profiles}
        added: List[str] = []
        for profile in incoming.profiles:
            if profile.id in ids:
                continue
            name = profile.name
            n = 2
            while name.casefold() in names:
                name = f"{profile.name} ({n})"
                n += 1
            profiles.append(profile.with_changes(name=name))
            names.add(name.casefold())
            ids.add(profile.id)
            added.append(profile.id)
        if added:
            self._save(
                LoginProfileState(
                    profiles=sorted_profiles(profiles), group_links=self._state.group_links
                )
            )
        return tuple(added)

    def _settle_merged_links_locked(
        self,
        backup_links: Mapping[str, str],
        added: set,
        existing_connections: set,
        existing_groups: set,
        backup_groups: List[Mapping[str, Any]],
    ) -> None:
        snapshot = self._snapshot()
        by_key = {(g.parent_id, g.name): g.id for g in snapshot.groups}
        created = {g.id for g in snapshot.groups} - existing_groups
        by_id = {str(g.get("id")): g for g in backup_groups}
        local_ids: Dict[str, Optional[str]] = {}

        # Where the repository put each backup group: it matches groups by
        # (local parent, name), so follow the same key here.
        def local_id(backup_id: str, seen: frozenset = frozenset()) -> Optional[str]:
            if backup_id in local_ids:
                return local_ids[backup_id]
            entry = by_id.get(backup_id)
            if entry is None or backup_id in seen:
                return None
            parent = entry.get("parent_id")
            local_parent = local_id(str(parent), seen | {backup_id}) if parent else None
            name = str(entry.get("name") or backup_id).strip() or backup_id
            found = None if parent and local_parent is None else by_key.get((local_parent, name))
            local_ids[backup_id] = found
            return found

        if self._load_error is None:
            accepted = {}
            for backup_id, profile_id in backup_links.items():
                target = local_id(str(backup_id))
                if profile_id in added and target in created:
                    accepted[target] = profile_id
            if accepted:
                group_links = {s: dict(l) for s, l in self._state.group_links.items()}
                links = group_links.setdefault(self._scope(), {})
                for group_id, profile_id in accepted.items():
                    links.setdefault(group_id, profile_id)
                self._save(
                    LoginProfileState(profiles=self._state.profiles, group_links=group_links)
                )

        links = self._group_links()
        metadata = self._metadata_map(snapshot)
        dropped: List[str] = []
        for cid in self._ssh_ids(snapshot):
            if cid in existing_connections:
                continue
            link = parse_link(metadata.get(cid))
            if link is None:
                continue
            eff = effective_profile(cid, link, snapshot.groups, links, self._state)
            if eff is None and link.mode == LINK_INHERIT:
                continue
            if eff is not None and eff.profile.id in added:
                continue
            dropped.append(cid)
        self._set_links_locked(dict.fromkeys(dropped))
