"""Daemon connection-secret provider.

The core ``ConnectionApplicationService`` delegates password/passphrase/plugin
secret operations to an injected secret provider; this module is the daemon's
implementation. It resolves connections through a headless
``ConnectionRecord`` resolver and persists secrets through the legacy secret
subsystem (``secret_storage`` / ``credential_model`` / ``askpass_utils``).

This is M5 compatibility debt: the provider may use the existing secret
subsystem until the M5 migration owns secret storage. No secret value is ever
logged, serialized to the API, or included in ``repr``.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from ..api.models.connections import ConnectionId
from ..core.connections.models import ConnectionRecord

logger = logging.getLogger(__name__)


def _string(value: Any) -> str:
    return str(value or "").strip()


#: Connection metadata key. ``False`` means the user cleared this connection's
#: saved password: the per-host keyring entry is not used for it. The entry is
#: keyed only on ``username@host`` and so may be shared with other connections
#: (an SSH and an RDP connection to one Windows host, two ports on one
#: machine), which is why clearing cannot always delete it.
USE_SAVED_LOGIN_KEY = "use_saved_login"


class DaemonConnectionSecretProvider:
    """Secret contract implementation backed by the legacy secret subsystem."""

    def __init__(
        self,
        resolver: Callable[[ConnectionId], Optional[ConnectionRecord]],
        *,
        secret_manager_factory: Optional[Callable[[], Any]] = None,
        profile_password_lookup: Optional[Callable[[ConnectionId], Optional[str]]] = None,
        records: Optional[Callable[[], Iterable[ConnectionRecord]]] = None,
        metadata_lookup: Optional[Callable[[ConnectionId], Mapping[str, Any]]] = None,
        metadata_update: Optional[Callable[[ConnectionId, Mapping[str, Any]], Any]] = None,
        inherited_username: Optional[Callable[[ConnectionRecord], Optional[str]]] = None,
    ) -> None:
        if resolver is None:
            raise ValueError("a connection resolver is required")
        self._resolver = resolver
        if secret_manager_factory is None:
            from ..secret_storage import get_secret_manager

            secret_manager_factory = get_secret_manager
        self._secret_manager_factory = secret_manager_factory
        # A linked login profile's password is shared by all its connections
        # and takes precedence over a per-host entry.
        self._profile_password_lookup = profile_password_lookup
        # Without these the provider cannot see other connections or record
        # an opt-out, and keeps the old behaviour: delete, and always autofill.
        self._records = records
        self._metadata_lookup = metadata_lookup
        self._metadata_update = metadata_update
        # The account OpenSSH uses for a host that names none of its own.
        # ``None``: it has none to inherit (not an SSH host); ``""``: unknown.
        self._inherited_username = inherited_username
        self._session_passwords: Dict[ConnectionId, tuple[float, str]] = {}
        self._session_password_lock = threading.RLock()
        self._session_password_ttl = 3600.0

    # -- connection passwords ------------------------------------------------

    def _record(self, connection_id: ConnectionId) -> Optional[ConnectionRecord]:
        return self._resolver(connection_id)

    def _inherited(self, record: ConnectionRecord) -> Optional[str]:
        if self._inherited_username is None:
            return None
        try:
            name = self._inherited_username(record)
        except Exception:
            logger.debug("Inherited username unavailable", exc_info=True)
            return ""
        return None if name is None else _string(name)

    def _username(self, record: ConnectionRecord) -> str:
        """The account *record* signs in as: its own ``User``, or the one it
        inherits (a ``Host *`` block, OpenSSH's local-user default). A password
        is filed under it, so saving and connecting have to agree on it."""
        return _string(getattr(record, "username", "")) or self._inherited(record) or ""

    def _may_sign_in_as(self, record: ConnectionRecord, user: str) -> bool:
        """Whether another connection, *record*, may use the account *user*.

        An account that cannot be worked out counts: keeping a secret is
        recoverable. Asking OpenSSH takes a process, so callers compare the
        host first.
        """
        own = _string(getattr(record, "username", ""))
        if own:
            return own == user
        inherited = self._inherited(record)
        return inherited is not None and inherited in ("", user)

    def _saved_login_off(self, connection_id: ConnectionId) -> bool:
        if self._metadata_lookup is None:
            return False
        try:
            metadata = self._metadata_lookup(connection_id) or {}
        except Exception:
            logger.debug("Connection metadata unavailable", exc_info=True)
            return False
        return metadata.get(USE_SAVED_LOGIN_KEY) is False

    def _set_saved_login_off(self, connection_id: ConnectionId, off: bool) -> None:
        if self._metadata_update is None or self._saved_login_off(connection_id) is off:
            return
        try:
            self._metadata_update(
                connection_id, {USE_SAVED_LOGIN_KEY: False if off else None}
            )
        except Exception:
            logger.warning(
                "Could not record the saved-password choice connection=%s",
                connection_id,
            )

    def _entry_used_elsewhere(self, host: str, user: str, record: ConnectionRecord) -> bool:
        """Whether a connection other than *record* reads ``user@host``.

        A connection reads every entry among its host candidates, so any of
        them matching counts -- unless that connection opted out.
        """
        if self._records is None:
            return False
        from ..credential_model import (
            legacy_password_host_candidates,
            password_host_candidates,
        )

        try:
            others = tuple(self._records())
        except Exception:
            # Unknown is treated as shared: keeping a secret is recoverable,
            # deleting one another connection needs is not.
            logger.debug("Connection records unavailable", exc_info=True)
            return True
        for other in others:
            if other.id == record.id:
                continue
            other_conn = self._record_dict(other)
            reads = host in password_host_candidates(other_conn) or (
                # An entry under the old, port-less key is read by a
                # connection on another port only as its one clear owner.
                host in legacy_password_host_candidates(other_conn)
                and not self._legacy_entry_owner_unclear(host, user, other)
            )
            if not reads or not self._may_sign_in_as(other, user):
                continue
            if not self._saved_login_off(ConnectionId(other.id)):
                return True
        return False

    def _legacy_entry_owner_unclear(
        self, host: str, user: str, record: ConnectionRecord
    ) -> bool:
        """Whether an entry under the old key ``user@host`` may not be *record*'s.

        Before the port was part of the key, every connection to one user and
        host shared one entry. When another connection to that user and host
        uses a different port, nothing tells whose password it is -- the last
        to save won -- so it is sent to neither, on port 22 as on any other.
        Unknown counts as unclear.
        """
        if self._records is None:
            return True
        from ..credential_model import legacy_password_host_candidates

        try:
            others = tuple(self._records())
        except Exception:
            logger.debug("Connection records unavailable", exc_info=True)
            return True
        port = getattr(record, "port", None)
        for other in others:
            if other.id == record.id or getattr(other, "port", None) == port:
                continue
            if host not in legacy_password_host_candidates(self._record_dict(other)):
                continue
            if self._may_sign_in_as(other, user) and not self._saved_login_off(
                ConnectionId(other.id)
            ):
                return True
        return False

    def _delete_unless_shared(
        self, manager: Any, host: str, user: str, record: Optional[ConnectionRecord]
    ) -> None:
        from ..secret_storage import password_spec

        if record is not None and self._entry_used_elsewhere(host, user, record):
            logger.info(
                "Connection password kept connection=%s: another connection "
                "uses the same saved login",
                record.id,
            )
            return
        manager.delete(password_spec(host, user))

    def _forget_previous(
        self,
        manager: Any,
        host: str,
        user: str,
        port: int,
        record: Optional[ConnectionRecord],
        *,
        keep: Optional[tuple] = None,
    ) -> None:
        """Delete what was saved for the address a connection moved away from.

        Both the key with its port and the old one without, unless another
        connection to that very server still uses it. A connection to another
        port does not save the old key: it would then be its only possible
        owner, and be sent a password that may have been this one's.
        """
        from ..core.secrets.keys import password_key_host
        from ..credential_model import legacy_password_host_candidates
        from ..secret_storage import password_spec

        port = port or 22
        try:
            others = tuple(self._records()) if self._records is not None else ()
        except Exception:
            logger.debug("Connection records unavailable", exc_info=True)
            return
        shared = any(
            (record is None or other.id != record.id)
            and (getattr(other, "port", None) or 22) == port
            and host in legacy_password_host_candidates(self._record_dict(other))
            and self._may_sign_in_as(other, user)
            and not self._saved_login_off(ConnectionId(other.id))
            for other in others
        )
        if shared:
            return
        for key_host in (password_key_host(host, port), host):
            if (key_host, user) == keep:
                continue
            try:
                manager.delete(password_spec(key_host, user))
            except Exception:
                logger.debug("Could not delete a previous password", exc_info=True)

    def legacy_password_host(self, connection_id: ConnectionId) -> str:
        """The old, port-less key host of *connection_id*'s secrets, or ``""``
        when another connection to that host could own what is saved there."""
        record = self._record(connection_id)
        user = self._username(record) if record is not None else ""
        if not user:
            return ""
        from ..credential_model import legacy_password_host_candidates

        host = next(iter(legacy_password_host_candidates(self._record_dict(record))), "")
        if not host or self._legacy_entry_owner_unclear(host, user, record):
            return ""
        return host

    def _identity(self, record: ConnectionRecord) -> tuple:
        return (
            _string(getattr(record, "hostname", "")) or _string(record.nickname),
            self._username(record),
            getattr(record, "port", None),
        )

    def _record_dict(self, record: ConnectionRecord) -> Dict[str, Any]:
        """Compatibility mapping for ``credential_model`` host helpers."""
        return {
            "hostname": _string(getattr(record, "hostname", "")),
            "host": _string(getattr(record, "host", "")) or _string(record.nickname),
            "nickname": _string(record.nickname),
            "username": _string(getattr(record, "username", "")),
            "port": getattr(record, "port", None),
        }

    def lookup_connection_password(
        self, connection_id: ConnectionId
    ) -> Optional[str]:
        record = self._record(connection_id)
        if record is None:
            return None
        now = time.monotonic()
        with self._session_password_lock:
            session_value = self._session_passwords.get(connection_id)
            if session_value is not None:
                expires, value, identity = session_value
                # Only for the account it was typed for: re-pointing the
                # alias within the hour sent it to the new host.
                if expires > now and identity == self._identity(record):
                    return value
                self._session_passwords.pop(connection_id, None)
        if self._profile_password_lookup is not None:
            try:
                profile_value = self._profile_password_lookup(connection_id)
            except Exception:
                logger.warning(
                    "Login profile password lookup failed connection=%s", connection_id
                )
                profile_value = None
            if profile_value:
                return profile_value
        if self._saved_login_off(connection_id):
            return None
        user = self._username(record)
        if not user:
            return None
        from ..credential_model import (
            canonical_password_host,
            legacy_password_host_candidates,
            password_host_candidates,
        )
        from ..secret_storage import password_spec

        manager = self._secret_manager_factory()
        conn = self._record_dict(record)
        canonical = canonical_password_host(conn)
        candidates = list(password_host_candidates(conn) or ([canonical] if canonical else []))
        qualified = set(candidates)
        # Entries saved before the port was part of the key, only for a
        # connection that is their one possible owner.
        candidates += [
            host
            for host in legacy_password_host_candidates(conn)
            if host not in qualified
            and not self._legacy_entry_owner_unclear(host, user, record)
        ]
        for host in candidates:
            if not host:
                continue
            value = manager.lookup(password_spec(host, user))
            if value:
                if canonical and host != canonical:
                    try:
                        if manager.store(password_spec(canonical, user), value):
                            self._delete_unless_shared(manager, host, user, record)
                    except Exception:
                        pass
                return value
        return None

    def set_session_connection_password(
        self, connection_id: ConnectionId, password: bytearray
    ) -> bool:
        """Keep a credential in daemon memory only until expiry/restart."""
        try:
            record = self._record(connection_id)
            if record is None or type(password) is not bytearray:
                return False
            value = password.decode("utf-8")
            if not value or "\x00" in value:
                return False
            with self._session_password_lock:
                self._session_passwords[connection_id] = (
                    time.monotonic() + self._session_password_ttl,
                    value,
                    self._identity(record),
                )
            return True
        except UnicodeDecodeError:
            return False
        finally:
            if isinstance(password, bytearray):
                password[:] = b"\0" * len(password)
                password.clear()

    def clear_session_connection_password(self, connection_id: ConnectionId) -> bool:
        """Forget a daemon-memory-only credential without touching persistence."""
        with self._session_password_lock:
            self._session_passwords.pop(connection_id, None)
        return True

    def has_connection_password(self, connection_id: ConnectionId) -> bool:
        return self.lookup_connection_password(connection_id) is not None

    def store_connection_password(
        self,
        connection_id: ConnectionId,
        password: str,
        *,
        previous_hostname: str = "",
        previous_host: str = "",
        previous_username: str = "",
        previous_port: int = 0,
    ) -> bool:
        # Every refusal below is logged: a password the user asked to save must
        # never fail silently, and the caller only sees a bare False.
        record = self._record(connection_id)
        if record is None:
            logger.warning(
                "Connection password not stored connection=%s: no such connection",
                connection_id,
            )
            return False
        from ..credential_model import (
            canonical_password_host,
            legacy_password_host_candidates,
            password_host_candidates,
        )
        from ..secret_storage import password_spec

        # The primary key uses the record's *current* identity. The previous_*
        # fields describe the old identity and only feed the cleanup set.
        user = self._username(record)
        if not user:
            logger.warning(
                "Connection password not stored connection=%s: no username is "
                "known to key the secret on",
                connection_id,
            )
            return False
        if not password:
            logger.warning(
                "Connection password not stored connection=%s: the password is empty",
                connection_id,
            )
            return False
        conn = self._record_dict(record)
        canonical = canonical_password_host(conn)
        if not canonical:
            logger.warning(
                "Connection password not stored connection=%s user=%s: the "
                "connection has no resolvable host to key the secret on",
                connection_id,
                user,
            )
            return False
        manager = self._secret_manager_factory()
        stored = manager.store(password_spec(canonical, user), password)
        if not stored:
            # The manager names the backends it tried; name the connection.
            logger.warning(
                "Connection password not stored connection=%s target=%s@%s: "
                "secure storage rejected the write",
                connection_id,
                user,
                canonical,
            )
        else:
            cleanup = {
                (host, user)
                for host in (
                    password_host_candidates(conn) + legacy_password_host_candidates(conn)
                )
                if host and host != canonical
            }
            if previous_hostname or previous_host:
                prev_user = _string(previous_username) or user
                prev_host = _string(previous_hostname) or _string(previous_host)
                self._forget_previous(
                    manager, prev_host, prev_user, previous_port, record,
                    keep=(canonical, user),
                )
            for host, cleanup_user in cleanup:
                try:
                    self._delete_unless_shared(manager, host, cleanup_user, record)
                except Exception:
                    pass
        if stored:
            self.clear_session_connection_password(connection_id)
            self._set_saved_login_off(connection_id, False)
        return bool(stored)

    def delete_connection_password(
        self,
        connection_id: ConnectionId,
        *,
        previous_hostname: str = "",
        previous_host: str = "",
        previous_username: str = "",
        previous_port: int = 0,
    ) -> bool:
        """Stop *connection_id* using a saved login password.

        The keyring entry is deleted only when no other connection reads it;
        either way the connection is marked so it stops reading it, which
        also keeps it from picking up an entry another connection saves later.
        """
        record = self._record(connection_id)
        from ..credential_model import (
            legacy_password_host_candidates,
            password_host_candidates,
        )

        manager = self._secret_manager_factory()
        if record is not None:
            # Delete under the record's current username (the primary identity).
            user = self._username(record)
            conn = self._record_dict(record)
            if user:
                hosts = dict.fromkeys(
                    password_host_candidates(conn) + legacy_password_host_candidates(conn)
                )
                for host in hosts:
                    if host:
                        self._delete_unless_shared(manager, host, user, record)
        if previous_hostname or previous_host:
            prev_host = _string(previous_hostname) or _string(previous_host)
            prev_user = _string(previous_username) or (
                self._username(record) if record is not None else ""
            )
            if prev_host and prev_user:
                self._forget_previous(
                    manager, prev_host, prev_user, previous_port, record
                )
        if record is not None:
            self._set_saved_login_off(connection_id, True)
        # Idempotent by contract: an absent credential satisfies the request.
        self.clear_session_connection_password(connection_id)
        return True

    # -- key passphrases ------------------------------------------------------

    def lookup_may_prompt(self) -> bool:
        """Whether reading a saved secret could itself ask the user something."""

        return bool(self._secret_manager_factory().lookup_may_prompt())

    def lookup_key_passphrase(self, key_path: str) -> Optional[str]:
        from ..askpass_utils import lookup_passphrase

        if not key_path:
            return None
        passphrase = lookup_passphrase(key_path)
        return passphrase if passphrase else None

    def has_key_passphrase(self, key_path: str) -> bool:
        return self.lookup_key_passphrase(key_path) is not None

    def store_key_passphrase(self, key_path: str, passphrase: str) -> bool:
        from ..askpass_utils import store_passphrase

        if not key_path or not isinstance(passphrase, str):
            return False
        return bool(store_passphrase(key_path, passphrase))

    def delete_key_passphrase(self, key_path: str) -> bool:
        from ..askpass_utils import clear_passphrase

        if not key_path:
            return True
        # Idempotent without masking a failed backend deletion: a missing value
        # is already in the requested state; False for a known value is a real
        # persistence failure.
        existing = self.lookup_key_passphrase(key_path)
        if existing is None:
            return True
        return bool(clear_passphrase(key_path))

    # -- plugin secrets --------------------------------------------------------

    @staticmethod
    def _plugin_secret_host(plugin_id: str) -> str:
        return f"sshpilot-plugin/{_string(plugin_id)}"

    def store_plugin_secret(self, plugin_id: str, key: str, value: str) -> bool:
        from ..secret_storage import password_spec

        if not plugin_id or not key or not isinstance(value, str):
            return False
        manager = self._secret_manager_factory()
        return bool(manager.store(password_spec(self._plugin_secret_host(plugin_id), key), value))

    def get_plugin_secret(self, plugin_id: str, key: str) -> Optional[str]:
        from ..secret_storage import password_spec

        if not plugin_id or not key:
            return None
        manager = self._secret_manager_factory()
        return manager.lookup(password_spec(self._plugin_secret_host(plugin_id), key))

    def delete_plugin_secret(self, plugin_id: str, key: str) -> bool:
        from ..secret_storage import password_spec

        if not plugin_id or not key:
            return True
        manager = self._secret_manager_factory()
        return bool(manager.delete(password_spec(self._plugin_secret_host(plugin_id), key)))


class DaemonLoginProfileSecretStore:
    """Login profile secrets in the active secret backend.

    Profile secrets use the plugin-secret convention: a login password spec
    keyed on the pseudo host ``profile_secret_host(profile_id)``, so every
    secret backend, backup, and the Credential Manager handle them unchanged.
    """

    def __init__(self, secret_manager_factory: Optional[Callable[[], Any]] = None) -> None:
        if secret_manager_factory is None:
            from ..secret_storage import get_secret_manager

            secret_manager_factory = get_secret_manager
        self._secret_manager_factory = secret_manager_factory

    @staticmethod
    def _spec(profile_id: str, account: str):
        from ..core.login_profiles.models import profile_secret_host
        from ..secret_storage import password_spec

        return password_spec(profile_secret_host(profile_id), account)

    def store(self, profile_id: str, account: str, value: str) -> bool:
        return bool(self._secret_manager_factory().store(self._spec(profile_id, account), value))

    def lookup(self, profile_id: str, account: str) -> Optional[str]:
        return self._secret_manager_factory().lookup(self._spec(profile_id, account)) or None

    def delete(self, profile_id: str, account: str) -> bool:
        return bool(self._secret_manager_factory().delete(self._spec(profile_id, account)))
