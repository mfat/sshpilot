"""Daemon-owned secret transfer (export / import).

Runs entirely inside the daemon process so no decrypted credential value ever
travels to a frontend: the manifest is built, encrypted, decrypted and applied
here, and callers receive only paths, counts and warnings.

This module is deliberately a **thin execution adapter over the existing
``BackupManager``** — it does not maintain a parallel backup implementation.
Manifest construction (app settings, SSH config tree, known_hosts, credentials,
private keys), backup-option interpretation, credential/private-key restoration,
path rebasing, merge/non-destructive import and destination handling are all
``BackupManager`` (plus ``backup_archive`` / ``backup_backends``) behaviors:

* :mod:`sshpilot.backup_manager` — the authoritative backup/restore engine,
  driven here through a small GTK-free ``Config``-compatible shim;
* :mod:`sshpilot.backup_archive` — the ``.spbk`` container and its
  scrypt + AES-256-GCM encryption;
* :mod:`sshpilot.backup_backends` — the backup destinations themselves;
* :mod:`sshpilot.credential_manager` — the normalized, eager credential
  enumeration and the save path used by every normal credential write.

The SSH-server destination stores nothing itself: it asks
:mod:`sshpilot.daemon.backup_transport` for somewhere to put bytes, which
delegates to the SFTP and transfer runtimes the file manager uses and falls
back to the one-shot command service behind Host Info. No ssh command line or
credential lookup is composed here.

Restore is **non-destructive exactly like the GUI path** (``merge``): a secret
already present in the selected backend is left untouched, an existing
private-key file is never overwritten, SSH hosts are merged into an Include
fragment, and app settings keep this machine's local values.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sshpilot.api.models.secrets import (
    SecretOperationState,
    SecretTransferMessage,
    SecretTransferMessageCode,
    SecretTransferPreview,
    SecretTransferResult,
)
from sshpilot.core.settings import CONFIG_VERSION

logger = logging.getLogger(__name__)

BACKUP_OPTION_KEYS = ("app_settings", "ssh_config", "known_hosts", "private_keys", "secrets")
DEFAULT_BACKUP_OPTIONS = {
    "app_settings": True,
    "ssh_config": True,
    "known_hosts": True,
    "secrets": True,
    "private_keys": False,
}


def _message(
    code: SecretTransferMessageCode,
    *,
    parameters: Optional[Dict[str, object]] = None,
    diagnostic: str = "",
) -> SecretTransferMessage:
    return SecretTransferMessage(
        code=code,
        parameters=dict(parameters or {}),
        diagnostic=diagnostic,
    )


def normalize_backup_options(options: Optional[Dict[str, Any]] = None) -> Dict[str, bool]:
    """Complete boolean option map — same semantics as ``BackupManager``.

    ``encrypted`` is a transfer-only flag (not a stored category): the caller
    uses it to decide whether the daemon collects a passphrase.
    """
    merged = dict(DEFAULT_BACKUP_OPTIONS)
    if options:
        for key in BACKUP_OPTION_KEYS:
            if key in options:
                merged[key] = bool(options[key])
    return merged


class _HeadlessBackupConfig:
    """GTK-free ``Config``-compatible shim over the daemon's settings file.

    ``BackupManager`` reads app settings (``get_setting``), the raw
    ``config_data`` and a few path helpers through its ``config``; this shim
    satisfies that surface from the same ``config.json`` the daemon owns,
    without importing the GObject-facing ``Config`` adapter.
    """

    def __init__(self, settings_path: Path | str) -> None:
        self._path = Path(settings_path)
        self._data: Optional[Dict[str, Any]] = None

    def _load(self) -> Dict[str, Any]:
        if self._data is not None:
            return self._data
        try:
            with open(self._path, encoding="utf-8") as fh:
                data = json.load(fh)
            self._data = data if isinstance(data, dict) else {}
        except Exception:
            self._data = {}
        return self._data

    def _invalidate(self) -> None:
        """Drop the cached copy so the next read reflects on-disk changes.

        ``BackupManager`` mutates ``config_data`` in place after a restore
    (``self.config.reload_json_cache_strict()``); the
        shim mirrors that contract by re-reading the settings file.
        """
        self._data = None

    def _nested(self, dotted: str, default: Any) -> Any:
        cur: Any = self._load()
        for part in (dotted or "").split("."):
            if not part:
                return default
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def get_setting(self, key: str, default: Any = None) -> Any:
        try:
            return self._nested(key, default)
        except Exception:
            return default

    def load_json_config(self) -> Dict[str, Any]:
        return self._load()

    def get_default_config(self) -> Dict[str, Any]:
        return {"config_version": CONFIG_VERSION}

    @property
    def config_data(self) -> Dict[str, Any]:
        return self._load()

    @config_data.setter
    def config_data(self, value: Dict[str, Any]) -> None:
        self._data = dict(value) if isinstance(value, dict) else {}

    def get_ssh_config(self) -> Dict[str, Any]:
        """The effective app-level ``ssh.*`` preferences, same shape as ``Config``.

        Part of the ``Config`` surface this shim stands in for. Remote transports
        no longer read it -- they delegate to the launch provider, which has the
        daemon's own settings view -- but a ``Config`` stand-in that answered
        ``None`` here once broke every SSH-server backup, so it stays correct.
        """
        from sshpilot.core.settings import ssh_config_from_settings

        return ssh_config_from_settings(self.get_setting)


class _CallableConnectionStore:
    """Adapts two narrow callables to ``BackupManager``'s ``connection_store``
    surface (``snapshot_for_backup``/``restore_connection_store``).

    Keeps this module holding only bound methods off the real
    ``ConnectionRepository`` — never the repository object itself — mirroring
    the existing ``connections_source=repository.list_records`` convention.
    """

    def __init__(self, snapshot_fn: Optional[Any], restore_fn: Optional[Any]) -> None:
        self._snapshot_fn = snapshot_fn
        self._restore_fn = restore_fn

    def snapshot_for_backup(self) -> Dict[str, Any]:
        if self._snapshot_fn is None:
            # A merge leaves alone what this lists. Without it a restore
            # would treat every connection as the backup's own, so refuse.
            if self._restore_fn is not None:
                raise RuntimeError("the current connections cannot be read")
            return {}
        return self._snapshot_fn()

    def backup_credentials(self) -> List[Dict[str, Any]]:
        extra = getattr(self._snapshot_fn, "backup_credentials", None)
        return list(extra()) if callable(extra) else []

    def restore_connection_store(
        self,
        section: Dict[str, Any],
        *,
        mode: str = "merge",
        preexisting: Optional[Dict[str, Any]] = None,
    ):
        if self._restore_fn is None:
            from sshpilot.core.connections.repository import ConnectionStoreRestoreResult

            return ConnectionStoreRestoreResult()
        if preexisting is None:
            return self._restore_fn(section, mode=mode)
        return self._restore_fn(section, mode=mode, preexisting=preexisting)


def _backup_manager(
    settings_path: Path | str,
    *,
    connection_store_snapshot: Optional[Any] = None,
    connection_store_restore: Optional[Any] = None,
):
    """One ``BackupManager`` driven by a headless config shim."""
    from sshpilot.backup_manager import BackupManager

    connection_store = None
    if connection_store_snapshot is not None or connection_store_restore is not None:
        connection_store = _CallableConnectionStore(
            connection_store_snapshot, connection_store_restore
        )
    return BackupManager(
        _HeadlessBackupConfig(settings_path), connection_store=connection_store
    )


def _connection_key_paths(view: Any) -> List[str]:
    paths: List[str] = []
    kf = getattr(view, "keyfile", "") or ""
    if kf:
        paths.append(kf)
    for p in (getattr(view, "identity_files", None) or []):
        if p:
            paths.append(p)
    for p in (getattr(view, "resolved_identity_files", None) or []):
        if p and p not in paths:
            paths.append(p)
    return paths


def _selected_views(
    manager: Any,
    connections_source: Optional[Any],
    connection_ids: Optional[List[str]] = None,
    settings_path: Optional[Path | str] = None,
) -> List[Any]:
    """Resolve the connections to include in an export as headless views.

    Each view carries the composed Settings ▸ SSH Options, so the account and
    keys it resolves are the ones a launch would use.

    ``connections_source`` is either a callable returning records or an
    iterable of records (the production composition passes
    ``repository.list_records``). When ``connection_ids`` is non-empty, only
    those connections are included (matched by record id or nickname).
    """
    records: Iterable[Any] = ()
    if callable(connections_source):
        try:
            records = list(connections_source())
        except Exception:
            logger.debug("listing connections for backup failed", exc_info=True)
            records = []
    elif connections_source is not None:
        try:
            records = list(connections_source)
        except Exception:
            records = []
    records = list(records)

    from sshpilot.daemon.connection_launch_provider import HeadlessConnectionView

    views = [HeadlessConnectionView(r) for r in records]
    try:
        composed = _HeadlessBackupConfig(
            settings_path or _settings_path()
        ).get_ssh_config().get("ssh_overrides") or ()
        global_options = tuple(str(entry) for entry in composed if entry)
    except Exception:
        logger.debug("reading global SSH options for backup failed", exc_info=True)
        global_options = ()
    for view in views:
        view.global_ssh_options = global_options
    if not connection_ids:
        return views
    wanted = set(str(c) for c in connection_ids)
    return [v for v in views if str(v.id) in wanted or str(v.nickname) in wanted]


def _left_out_warnings(mgr: Any) -> List[SecretTransferMessage]:
    """What the export just made does not hold: the same for every destination."""
    warnings = []
    skipped = getattr(mgr, "last_export_skipped_config_files", None) or []
    if skipped:
        warnings.append(
            _message(
                SecretTransferMessageCode.SSH_CONFIG_FILES_SKIPPED,
                parameters={"count": len(skipped), "paths": ", ".join(skipped)},
            )
        )
    missing_keys = getattr(mgr, "last_export_missing_key_files", None) or []
    if missing_keys:
        warnings.append(
            _message(
                SecretTransferMessageCode.REFERENCED_KEY_FILES_MISSING,
                parameters={
                    "count": len(missing_keys),
                    "paths": ", ".join(missing_keys),
                },
            )
        )
    return warnings


def daemon_export_backup(
    manager: Any,
    *,
    destination: str,
    connection_ids: Optional[List[str]] = None,
    options: Optional[Dict[str, Any]] = None,
    mirror_logins: bool = False,
    connections_source: Optional[Any] = None,
    passphrase: Optional[str] = None,
    settings_path: Optional[Path | str] = None,
    transport: Any = None,
    client_id: Any = None,
    connection_store_snapshot: Optional[Any] = None,
    mirror_scope: Any = contextlib.nullcontext,
) -> SecretTransferResult:
    """Export the full backup (settings, SSH config, known_hosts, secrets,
    private keys) to a ``.spbk`` file or a Bitwarden backup note.

    Returns counts (``credentials`` / ``private_keys``) and warnings; no secret
    value is ever returned.
    """
    views = _selected_views(
        manager, connections_source, connection_ids, settings_path=settings_path
    )
    options = normalize_backup_options(options)
    if not any(options.values()):
        return SecretTransferResult(
            operation="export",
            path=destination,
            counts={"credentials": 0, "private_keys": 0},
            warnings=(_message(SecretTransferMessageCode.BACKUP_ITEMS_REQUIRED),),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.NOTHING_SELECTED_TO_EXPORT
            ),
        )

    mgr = _backup_manager(
        settings_path or _settings_path(),
        connection_store_snapshot=connection_store_snapshot,
    )
    warnings: List[SecretTransferMessage] = []

    ssh_dest = _ssh_server_destination(destination)
    if ssh_dest is not None:
        return _daemon_export_to_ssh(
            manager, ssh_dest, views, options, passphrase=passphrase,
            connections_source=connections_source, settings_path=settings_path,
            connection_store_snapshot=connection_store_snapshot,
            transport=transport, client_id=client_id,
        )

    if _is_bitwarden_destination(destination):
        backend = manager.get_backend("bitwarden")
        if backend is None or not _safe(lambda: backend.is_available()):
            return SecretTransferResult(
                operation="export",
                path=destination,
                counts={},
                warnings=warnings,
                status=SecretOperationState.FAILED,
                message=_message(
                    SecretTransferMessageCode.BITWARDEN_BACKUP_UNAVAILABLE
                ),
            )
        from sshpilot.backup_backends import (
            BackupError,
            BackupTooLargeForNote,
            BitwardenBackupBackend,
        )

        name = "sshPilot Backup {}".format(datetime.now().strftime("%Y-%m-%d %H:%M"))
        try:
            mgr.export_to_backend(
                BitwardenBackupBackend(backend, item_name=name),
                connections=views,
                options=options,
                mirror_to=(backend if mirror_logins else None),
                mirror_scope=mirror_scope,
            )
        except BackupTooLargeForNote as exc:
            counts = dict(getattr(mgr, "last_export_counts", {}) or {})
            # Every other failure here is logged; this one was returned to the
            # UI and logged nowhere, so a user who read "Export failed" and went
            # looking for the reason found no trace of the export at all.
            logger.warning(
                "Bitwarden backup export refused: %s "
                "(%d credential(s), %d private key(s))",
                exc,
                counts.get("credentials", 0),
                counts.get("private_keys", 0),
            )
            # The message names the part that dominates this particular backup
            # (see ``largest_note_section``), so the warning stays generic.
            too_large = [
                _message(SecretTransferMessageCode.BITWARDEN_ATTACHMENT_NEEDS_PREMIUM)
            ]
            section = getattr(exc, "largest_section", "")
            cost = getattr(exc, "largest_section_cost", 0)
            if section and cost:
                too_large.append(
                    _message(
                        SecretTransferMessageCode.BITWARDEN_NOTE_LARGEST_SECTION,
                        parameters={"section": section, "cost": cost},
                    )
                )
            too_large.extend(
                (
                    _message(SecretTransferMessageCode.EXPORT_SPBK_INSTEAD),
                    _message(
                        SecretTransferMessageCode.BITWARDEN_BACKUP_TOO_LARGE
                    ),
                    _message(SecretTransferMessageCode.BITWARDEN_NOTE_REDUCE),
                )
            )
            return SecretTransferResult(
                operation="export",
                path=destination,
                counts=counts,
                warnings=tuple(too_large),
                status=SecretOperationState.FAILED,
                message=exc.transfer_message,
            )
        except BackupError as exc:
            logger.error("Bitwarden backup export failed: %s", exc)
            return SecretTransferResult(
                operation="export",
                path=destination,
                counts={},
                warnings=warnings,
                status=SecretOperationState.FAILED,
                message=exc.transfer_message,
            )
        except Exception as exc:
            logger.error("Bitwarden backup export failed", exc_info=True)
            return SecretTransferResult(
                operation="export",
                path=destination,
                counts={},
                warnings=warnings,
                status=SecretOperationState.FAILED,
                message=_message(
                    SecretTransferMessageCode.BITWARDEN_EXPORT_FAILED,
                    diagnostic=str(exc),
                ),
            )
        counts = dict(getattr(mgr, "last_export_counts", {}) or {})
        warnings.extend(_left_out_warnings(mgr))
        mirror = getattr(mgr, "last_mirror_counts", None)
        if mirror:
            counts["mirrored"] = int(mirror.get("mirrored", 0))
            if mirror.get("failed"):
                logger.warning(
                    "%d credential(s) could not be saved as Bitwarden logins",
                    mirror["failed"],
                )
                warnings.append(
                    _message(
                        SecretTransferMessageCode.MIRRORED_LOGINS_FAILED,
                        parameters={"count": int(mirror["failed"])},
                    )
                )
        logger.info(
            "Backup exported to Bitwarden (%d credential(s), %d private key(s))",
            counts.get("credentials", 0),
            counts.get("private_keys", 0),
        )
        return SecretTransferResult(
            operation="export",
            path=destination,
            counts=counts,
            warnings=warnings,
            status=SecretOperationState.SUCCESS,
            message=None,
        )

    try:
        ok, error = mgr.export_backup(
            os.path.expanduser(destination),
            connections=views,
            passphrase=passphrase,
            options=options,
        )
    except Exception as exc:
        logger.error("Backup export failed: %s", exc)
        return SecretTransferResult(
            operation="export",
            path=destination,
            counts={},
            warnings=warnings,
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BACKUP_EXPORT_FAILED,
                diagnostic=str(exc),
            ),
        )
    counts = dict(getattr(mgr, "last_export_counts", {}) or {})
    warnings.extend(_left_out_warnings(mgr))
    logger.info(
        "Backup exported to %s (%d credential(s), %d private key(s), encrypted=%s)",
        destination,
        counts.get("credentials", 0),
        counts.get("private_keys", 0),
        bool(passphrase),
    )
    return SecretTransferResult(
        operation="export",
        path=destination,
        counts=counts,
        warnings=tuple(warnings),
        status=(
            SecretOperationState.SUCCESS if ok else SecretOperationState.FAILED
        ),
        message=(
            getattr(mgr, "last_transfer_message", None)
            if not ok
            else None
        ) or (
            _message(
                SecretTransferMessageCode.BACKUP_EXPORT_FAILED,
                diagnostic=error or "",
            )
            if not ok
            else None
        ),
    )


def _daemon_export_to_ssh(
    manager: Any,
    ssh_dest: Tuple[str, str],
    views: List[Any],
    options: Dict[str, bool],
    *,
    passphrase: Optional[str] = None,
    connections_source: Any = None,
    settings_path: Optional[Path | str] = None,
    connection_store_snapshot: Optional[Any] = None,
    transport: Any = None,
    client_id: Any = None,
) -> SecretTransferResult:
    """Export the backup to a ``.spbk`` file on one of the user's SSH servers.

    The manifest is built and encrypted inside the daemon; only the archive is
    uploaded over ssh. The frontend never receives the manifest.
    """
    connection_id, remote_dir = ssh_dest
    from sshpilot.backup_backends import BackupError, SSHServerBackupBackend

    if not passphrase:
        # A restore from a server refuses a plaintext archive (the server
        # could have written it), so never upload one.
        return SecretTransferResult(
            operation="export",
            path=f"ssh:{connection_id}:{remote_dir}",
            counts={},
            warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BACKUP_EXPORT_FAILED,
                diagnostic="A backup on an SSH server must be encrypted",
            ),
        )

    name = "sshpilot_backup_{}.spbk".format(
        datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    try:
        mgr = _backup_manager(
            settings_path or _settings_path(),
            connection_store_snapshot=connection_store_snapshot,
        )
        with _backup_store(transport, connection_id, client_id) as store:
            mgr.export_to_backend(
                SSHServerBackupBackend(store, remote_dir, item_name=name),
                connections=views,
                passphrase=passphrase,
                options=options,
            )
    except BackupError as exc:
        logger.error("SSH server backup export failed: %s", exc)
        return SecretTransferResult(
            operation="export", path="ssh", counts={}, warnings=(),
            status=SecretOperationState.FAILED, message=exc.transfer_message,
        )
    except Exception as exc:
        logger.error("SSH server backup export failed: %s", exc)
        return SecretTransferResult(
            operation="export", path="ssh", counts={}, warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.SSH_BACKUP_EXPORT_FAILED,
                diagnostic=str(exc),
            ),
        )
    counts = dict(getattr(mgr, "last_export_counts", {}) or {})
    logger.info(
        "Backup exported to SSH server %s (%d credential(s), %d private key(s))",
        connection_id, counts.get("credentials", 0), counts.get("private_keys", 0),
    )
    return SecretTransferResult(
        operation="export", path="ssh", counts=counts,
        warnings=tuple(_left_out_warnings(mgr)),
        status=SecretOperationState.SUCCESS, message=None,
    )


def daemon_import_backup(
    manager: Any,
    *,
    source: str,
    options: Optional[Dict[str, Any]] = None,
    passphrase: Optional[str] = None,
    settings_path: Optional[Path | str] = None,
    manifest: Optional[Dict[str, Any]] = None,
    connection_store_restore: Optional[Any] = None,
    connection_store_snapshot: Optional[Any] = None,
) -> SecretTransferResult:
    """Import a ``.spbk`` archive or a legacy JSON config, and restore it.

    The daemon owns the manifest: a ``.spbk`` is decrypted here (and the caller
    supplies the passphrase, which the service collects through a protected
    interaction), while a legacy JSON config is imported without secrets. The
    ``mode`` option (``"replace"`` / ``"merge"``) selects the config-apply
    behaviour; merge is the non-destructive default.

    Returns counts (``restored`` / ``skipped`` / ``keys_written`` /
    ``keys_skipped``) and warnings. No decrypted value is ever returned.
    """
    source = os.path.expanduser(source)
    if not os.path.isfile(source):
        return SecretTransferResult(
            operation="import",
            path=source,
            counts={},
            warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BACKUP_FILE_NOT_FOUND,
                parameters={"source": source},
            ),
        )
    mode = str((options or {}).get("mode") or "merge")
    if mode not in ("replace", "merge"):
        mode = "merge"

    from sshpilot.backup_archive import is_spbk

    if not is_spbk(source):
        # Legacy JSON config import — no secrets involved.
        mgr = _backup_manager(
            settings_path or _settings_path(),
            connection_store_snapshot=connection_store_snapshot,
            connection_store_restore=connection_store_restore,
        )
        try:
            success, error = mgr.import_configuration(
                source, mode=mode, create_backup=True
            )
        except Exception as exc:
            logger.error("Config import failed: %s", exc)
            return SecretTransferResult(
                operation="import", path=source, counts={}, warnings=(),
                status=SecretOperationState.FAILED,
                message=_message(
                    SecretTransferMessageCode.CONFIGURATION_IMPORT_FAILED,
                    diagnostic=str(exc),
                ),
            )
        if not success:
            return SecretTransferResult(
                operation="import", path=source, counts={}, warnings=(),
                status=SecretOperationState.FAILED,
                message=(
                    getattr(mgr, "last_transfer_message", None)
                    or _message(
                        SecretTransferMessageCode.CONFIGURATION_IMPORT_FAILED_GENERIC,
                        diagnostic=error or "",
                    )
                ),
            )
        ignored = int(getattr(mgr, "last_import_ignored_secrets", 0) or 0)
        counts = {"restored": 1, "ignored_secrets": ignored}
        cs_warnings = _restore_warnings(mgr)
        return SecretTransferResult(
            operation="import", path=source, counts=counts, warnings=cs_warnings,
            status=SecretOperationState.SUCCESS, message=None,
        )

    if manifest is None:
        manifest = _read_manifest(source, passphrase)
        if manifest is None:
            return SecretTransferResult(
                operation="import",
                path=source,
                counts={},
                warnings=(
                    _message(
                        SecretTransferMessageCode.ARCHIVE_DECRYPT_OR_READ_FAILED
                    ),
                ),
                status=SecretOperationState.FAILED,
                message=_message(
                    SecretTransferMessageCode.WRONG_PASSPHRASE_OR_CORRUPT_BACKUP
                ),
            )

    mgr = _backup_manager(
        settings_path or _settings_path(),
        connection_store_snapshot=connection_store_snapshot,
        connection_store_restore=connection_store_restore,
    )
    try:
        success, error, restored, keys_written = mgr.apply_imported_manifest(
            manifest,
            mode=mode,
            create_backup=True,
            restore_options=options,
        )
    except Exception as exc:
        logger.error("Backup import failed: %s", exc)
        return SecretTransferResult(
            operation="import",
            path=source,
            counts={},
            warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BACKUP_IMPORT_FAILED,
                diagnostic=str(exc),
            ),
        )
    counts = {
        "restored": restored,
        "skipped": int(getattr(mgr, "last_import_skipped_credentials", 0) or 0),
        "keys_written": keys_written,
        "keys_skipped": int(getattr(mgr, "last_import_skipped_keys", 0) or 0),
    }
    warnings = list(_restore_warnings(mgr))
    if not success:
        return SecretTransferResult(
            operation="import",
            path=source,
            counts=counts,
            warnings=(),
            status=SecretOperationState.FAILED,
            message=(
                getattr(mgr, "last_transfer_message", None)
                or _message(
                    SecretTransferMessageCode.BACKUP_IMPORT_FAILED_GENERIC,
                    diagnostic=error or "",
                )
            ),
        )
    if not _persists_secrets(manager):
        warnings.append(_message(SecretTransferMessageCode.SECRETS_NOT_PERSISTED))
    logger.info(
        "Backup imported from %s (restored=%d skipped=%d keys_written=%d keys_skipped=%d)",
        source,
        restored,
        counts["skipped"],
        keys_written,
        counts["keys_skipped"],
    )
    return SecretTransferResult(
        operation="import",
        path=source,
        counts=counts,
        warnings=tuple(warnings),
        status=SecretOperationState.SUCCESS,
        message=None,
    )


def _included_categories(
    settings_path: Path | str,
    manifest: Dict[str, Any],
) -> Dict[str, bool]:
    """Which backup categories a manifest actually contains (metadata only).

    Mirrors the GUI mode-dialog logic (``BackupManager._restore_options_for_manifest``
    with every category requested): absent categories read ``False`` and the mode
    dialog disables them. No credential value is ever returned.
    """
    from sshpilot.backup_manager import BACKUP_OPTION_KEYS

    mgr = _backup_manager(settings_path)
    all_requested = {key: True for key in BACKUP_OPTION_KEYS}
    try:
        return mgr._restore_options_for_manifest(manifest, restore_options=all_requested)
    except Exception:
        logger.debug("restore-option preview failed", exc_info=True)
        return {}


def _connection_store_warnings(manager: Any) -> Tuple[SecretTransferMessage, ...]:
    warnings = tuple(
        getattr(manager, "last_connection_store_warnings", ()) or ()
    )
    if not all(type(warning) is SecretTransferMessage for warning in warnings):
        raise TypeError("connection-store warnings must be structured messages")
    return warnings


def _read_manifest(
    source: str,
    passphrase: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Decrypt/read a ``.spbk`` manifest; ``None`` on wrong passphrase or corrupt data."""
    from sshpilot.backup_archive import read_spbk

    try:
        manifest = read_spbk(source, passphrase or None)
    except Exception as exc:
        logger.debug("backup manifest read failed: %s", exc)
        return None
    return manifest if isinstance(manifest, dict) else None


def daemon_preview_backup(
    manager: Any,
    *,
    source: str,
    passphrase: Optional[str] = None,
    settings_path: Optional[Path | str] = None,
) -> Tuple[SecretTransferPreview, Optional[Dict[str, Any]]]:
    """Inspect a backup file without exposing its contents.

    Returns ``(public, manifest)``: ``public`` carries only ``kind``
    (``"spbk"`` / ``"json"`` / ``"unknown"``), ``encrypted``, and the
    ``included`` category map; ``manifest`` is the decrypted payload handed to
    the daemon's manifest cache so the subsequent import never re-prompts for
    the passphrase. The frontend only ever sees ``public``.
    """
    source = os.path.expanduser(source)
    if not os.path.isfile(source):
        return (
            SecretTransferPreview(
                kind="unknown",
                error=_message(
                    SecretTransferMessageCode.BACKUP_FILE_NOT_FOUND,
                    parameters={"source": source},
                ),
            ),
            None,
        )
    from sshpilot.backup_archive import is_spbk, spbk_is_encrypted

    if not is_spbk(source):
        # Legacy JSON config — no secret-bearing manifest to preview.
        return SecretTransferPreview(kind="json"), None
    try:
        encrypted = bool(spbk_is_encrypted(source))
    except Exception:
        encrypted = False
    if encrypted and not passphrase:
        return SecretTransferPreview(kind="spbk", encrypted=True), None
    manifest = _read_manifest(source, passphrase)
    if manifest is None:
        return (
            SecretTransferPreview(
                kind="spbk",
                encrypted=encrypted,
                error=_message(
                    SecretTransferMessageCode.WRONG_PASSPHRASE_OR_CORRUPT_BACKUP
                ),
            ),
            None,
        )
    settings_path = settings_path or _settings_path()
    return (
        SecretTransferPreview(
            kind="spbk",
            encrypted=encrypted,
            included=_included_categories(settings_path, manifest),
        ),
        manifest,
    )


def daemon_preview_bitwarden_backup(
    manager: Any,
    *,
    entry_id: str,
    settings_path: Optional[Path | str] = None,
) -> Tuple[SecretTransferPreview, Optional[Dict[str, Any]]]:
    """Preview one Bitwarden backup note: included categories (metadata only)."""
    from sshpilot.backup_backends import BitwardenBackupBackend

    backend = manager.get_backend("bitwarden")
    if backend is None or not _safe(lambda: backend.is_available()):
        return (
            SecretTransferPreview(
                kind="bitwarden",
                error=_message(
                    SecretTransferMessageCode.BITWARDEN_BACKUP_UNAVAILABLE
                ),
            ),
            None,
        )
    bw_backend = BitwardenBackupBackend(backend)
    try:
        entries = bw_backend.list_exports()
    except Exception as exc:
        logger.error("Bitwarden backup listing failed: %s", exc)
        return (
            SecretTransferPreview(
                kind="bitwarden",
                error=_message(
                    SecretTransferMessageCode.BITWARDEN_BACKUP_LIST_FAILED
                ),
            ),
            None,
        )
    entry = next((e for e in entries if str(getattr(e, "id", "")) == entry_id), None)
    if entry is None:
        return (
            SecretTransferPreview(
                kind="bitwarden",
                error=_message(
                    SecretTransferMessageCode.BITWARDEN_BACKUP_NOT_FOUND
                ),
            ),
            None,
        )
    try:
        manifest = bw_backend.read(entry)
    except Exception as exc:
        logger.error("Bitwarden backup read failed: %s", exc)
        return (
            SecretTransferPreview(
                kind="bitwarden",
                error=getattr(exc, "transfer_message", None)
                or _message(SecretTransferMessageCode.BITWARDEN_BACKUP_READ_FAILED),
            ),
            None,
        )
    if not isinstance(manifest, dict):
        return (
            SecretTransferPreview(
                kind="bitwarden",
                error=_message(SecretTransferMessageCode.INVALID_SSHPILOT_BACKUP),
            ),
            None,
        )
    settings_path = settings_path or _settings_path()
    return (
        SecretTransferPreview(
            kind="bitwarden",
            included=_included_categories(settings_path, manifest),
        ),
        manifest,
    )


def _looks_like_passphrase_failure(exc: BaseException) -> bool:
    """Whether *exc* from ``read_spbk`` means "needs (a different) passphrase".

    ``backup_archive`` signals both a missing and a wrong passphrase with a
    plain error; the caller uses this to re-prompt instead of reporting an
    unreadable backup.
    """
    text = str(exc).lower()
    return "passphrase" in text or "encrypted" in text or "decrypt" in text


def daemon_preview_ssh_backup(
    manager: Any,
    *,
    connection_id: str,
    remote_dir: str,
    entry_id: str,
    connections_source: Any = None,
    settings_path: Optional[Path | str] = None,
    transport: Any = None,
    client_id: Any = None,
    passphrase: Optional[str] = None,
    archive_path: Optional[str] = None,
) -> Tuple[SecretTransferPreview, Optional[Dict[str, Any]], Optional[str]]:
    """Preview one SSH-stored backup: included categories (metadata only).

    Mirrors :func:`daemon_preview_backup` for a remote archive. An encrypted one
    reports ``encrypted=True`` without an error so the service can collect a
    passphrase and ask again. The decrypted manifest is cached by the caller, so
    the import that follows never re-prompts and never downloads the archive a
    second time.

    Returns ``(preview, manifest, staged_path)``. ``staged_path`` is the archive
    this call downloaded and deliberately kept, and it is non-``None`` in exactly
    one case: an encrypted archive reached without a passphrase. Pass it back as
    ``archive_path`` on the retry so the passphrase round trip costs no second
    connect and no second download -- an archive that only just fitted under the
    exec transport's capture cap would otherwise be pulled across twice. The
    caller owns that file and must delete it; a path it supplies is never
    deleted here.
    """
    import tempfile

    from sshpilot.backup_archive import spbk_is_encrypted
    from sshpilot.backup_backends import SSHServerBackupBackend

    def _failed(code: SecretTransferMessageCode, *, encrypted: bool = False):
        return (
            SecretTransferPreview(kind="ssh", encrypted=encrypted, error=_message(code)),
            None,
            None,
        )

    staged = archive_path if archive_path and os.path.exists(archive_path) else None
    tmp_path = staged
    if tmp_path is None:
        with tempfile.NamedTemporaryFile(suffix=".spbk", delete=False) as tmp:
            tmp_path = tmp.name
    # Only a file this call created is ours to remove.
    owned = staged is None
    keep = False
    try:
        if owned:
            try:
                with _backup_store(transport, connection_id, client_id) as store:
                    backend = SSHServerBackupBackend(store, remote_dir)
                    entries = backend.list_exports()
                    entry = next(
                        (e for e in entries if str(getattr(e, "id", "")) == entry_id),
                        None,
                    )
                    if entry is None:
                        return _failed(SecretTransferMessageCode.SSH_BACKUP_NOT_FOUND)
                    try:
                        backend.download(entry, tmp_path)
                    except Exception as exc:
                        logger.error("SSH backup read failed: %s", exc)
                        return _failed(
                            SecretTransferMessageCode.SSH_BACKUP_READ_FAILED
                        )
            except Exception as exc:
                logger.error("SSH backup listing failed: %s", exc)
                return _failed(SecretTransferMessageCode.SSH_BACKUP_LIST_FAILED)

        try:
            encrypted = bool(spbk_is_encrypted(tmp_path))
        except Exception:
            encrypted = False
        if not encrypted:
            # The app encrypts every upload; see require_encrypted_server_backup.
            return _failed(SecretTransferMessageCode.INVALID_SSHPILOT_BACKUP)
        if encrypted and not passphrase:
            # No error: the frontend reads this as "ask for the passphrase".
            # Hand the downloaded archive back so the retry can skip the fetch.
            keep = owned
            return (
                SecretTransferPreview(kind="ssh", encrypted=True),
                None,
                tmp_path if owned else archive_path,
            )

        manifest = _read_manifest(tmp_path, passphrase)
    finally:
        if owned and not keep:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    if manifest is None:
        return _failed(
            SecretTransferMessageCode.WRONG_PASSPHRASE_OR_CORRUPT_BACKUP
            if encrypted
            else SecretTransferMessageCode.INVALID_SSHPILOT_BACKUP,
            encrypted=encrypted,
        )
    settings_path = settings_path or _settings_path()
    return (
        SecretTransferPreview(
            kind="ssh",
            encrypted=encrypted,
            included=_included_categories(settings_path, manifest),
        ),
        manifest,
        None,
    )



def daemon_list_bitwarden_backups(manager: Any) -> List[Dict[str, str]]:
    """List the Bitwarden backup-note entries (metadata only: id/name/date).

    Runs inside the daemon so the frontend never touches the Bitwarden backend:
    callers receive only identifiers and display names, never note contents.
    """
    backend = manager.get_backend("bitwarden")
    if backend is None or not _safe(lambda: backend.is_available()):
        return []
    from sshpilot.backup_backends import BitwardenBackupBackend

    try:
        entries = BitwardenBackupBackend(backend).list_exports()
    except Exception:
        logger.debug("Bitwarden backup listing failed", exc_info=True)
        return []
    return [{"id": e.id, "name": e.name, "date": e.date or ""} for e in entries]


def daemon_import_bitwarden_backup(
    manager: Any,
    *,
    entry_id: str,
    options: Optional[Dict[str, Any]] = None,
    settings_path: Optional[Path | str] = None,
    manifest: Optional[Dict[str, Any]] = None,
    connection_store_restore: Optional[Any] = None,
    connection_store_snapshot: Optional[Any] = None,
) -> SecretTransferResult:
    """Restore one Bitwarden backup note (merge by default, non-destructive).

    Reads the note inside the daemon and applies it through the same
    ``BackupManager.apply_imported_manifest`` path as every other restore — the
    frontend never receives the decrypted manifest. When ``manifest`` is given
    (from the daemon's preview cache) it is applied directly.
    """
    mode = str((options or {}).get("mode") or "merge")
    if mode not in ("replace", "merge"):
        mode = "merge"
    backend = manager.get_backend("bitwarden")
    if backend is None or not _safe(lambda: backend.is_available()):
        return SecretTransferResult(
            operation="import",
            path="bitwarden",
            counts={},
            warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BITWARDEN_BACKUP_UNAVAILABLE
            ),
        )
    from sshpilot.backup_backends import BitwardenBackupBackend

    bw_backend = BitwardenBackupBackend(backend)
    try:
        entries = bw_backend.list_exports()
    except Exception as exc:
        logger.error("Bitwarden backup listing failed: %s", exc)
        return SecretTransferResult(
            operation="import",
            path="bitwarden",
            counts={},
            warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BITWARDEN_BACKUP_LIST_FAILED
            ),
        )
    entry = next((e for e in entries if str(getattr(e, "id", "")) == entry_id), None)
    if entry is None:
        return SecretTransferResult(
            operation="import",
            path="bitwarden",
            counts={},
            warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BITWARDEN_BACKUP_NOT_FOUND
            ),
        )
    if manifest is None:
        try:
            manifest = bw_backend.read(entry)
        except Exception as exc:
            logger.error("Bitwarden backup read failed: %s", exc)
            return SecretTransferResult(
                operation="import",
                path="bitwarden",
                counts={},
                warnings=(),
                status=SecretOperationState.FAILED,
                message=getattr(exc, "transfer_message", None)
                or _message(SecretTransferMessageCode.BITWARDEN_BACKUP_READ_FAILED),
            )
    if not isinstance(manifest, dict):
        return SecretTransferResult(
            operation="import",
            path="bitwarden",
            counts={},
            warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(SecretTransferMessageCode.INVALID_SSHPILOT_BACKUP),
        )

    mgr = _backup_manager(
        settings_path or _settings_path(),
        connection_store_snapshot=connection_store_snapshot,
        connection_store_restore=connection_store_restore,
    )
    try:
        success, error, restored, keys_written = mgr.apply_imported_manifest(
            manifest,
            mode=mode,
            create_backup=True,
            restore_options=options,
        )
    except Exception as exc:
        logger.error("Bitwarden backup import failed: %s", exc)
        return SecretTransferResult(
            operation="import",
            path="bitwarden",
            counts={},
            warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BACKUP_IMPORT_FAILED,
                diagnostic=str(exc),
            ),
        )
    counts = {
        "restored": restored,
        "skipped": int(getattr(mgr, "last_import_skipped_credentials", 0) or 0),
        "keys_written": keys_written,
        "keys_skipped": int(getattr(mgr, "last_import_skipped_keys", 0) or 0),
    }
    warnings = list(_restore_warnings(mgr))
    if not success:
        return SecretTransferResult(
            operation="import",
            path="bitwarden",
            counts=counts,
            warnings=(),
            status=SecretOperationState.FAILED,
            message=(
                getattr(mgr, "last_transfer_message", None)
                or _message(
                    SecretTransferMessageCode.BACKUP_IMPORT_FAILED_GENERIC,
                    diagnostic=error or "",
                )
            ),
        )
    if not _persists_secrets(manager):
        warnings.append(_message(SecretTransferMessageCode.SECRETS_NOT_PERSISTED))
    logger.info(
        "Backup imported from Bitwarden (restored=%d skipped=%d keys_written=%d keys_skipped=%d)",
        restored, counts["skipped"], keys_written, counts["keys_skipped"],
    )
    return SecretTransferResult(
        operation="import",
        path="bitwarden",
        counts=counts,
        warnings=tuple(warnings),
        status=SecretOperationState.SUCCESS,
        message=None,
    )


def _backup_store(transport: Any, connection_id: str, client_id: Any):
    """Open the best remote store for *connection_id* as a context manager.

    ``transport`` is the daemon's :class:`~sshpilot.daemon.backup_transport.BackupTransportProvider`
    -- SFTP first, one-shot commands second. Backup code never constructs an ssh
    command; it asks the provider for somewhere to put bytes.

    ``client_id`` is the frontend that asked for the backup. It owns whatever
    the provider opens, which is what lets the connect's password, passphrase
    and host-key prompts reach that frontend; without it the daemon would
    authenticate on behalf of nobody and simply wait out the prompt.
    """
    from contextlib import contextmanager

    from sshpilot.backup_backends import BackupError

    @contextmanager
    def _opened():
        if transport is None:
            raise BackupError(
                SecretTransferMessageCode.SSH_SERVER_CONNECTION_FAILED,
                diagnostic="no remote backup transport is configured",
            )
        if client_id is None:
            raise BackupError(
                SecretTransferMessageCode.SSH_SERVER_CONNECTION_FAILED,
                diagnostic="no client owns this backup",
            )
        store = transport.open(connection_id, client_id=client_id)
        try:
            yield store
        finally:
            try:
                store.close()
            except Exception:  # pragma: no cover - best effort teardown
                logger.debug("Closing the backup store failed", exc_info=True)

    return _opened()


def _ssh_server_destination(destination: str) -> Optional[Tuple[str, str]]:
    """Parse an ``ssh:<connection-id>`` destination into ``(connection_id, remote_dir)``."""
    text = (destination or "").strip()
    if not text.lower().startswith("ssh:"):
        return None
    parts = text[4:].split(":", 1)
    connection_id = (parts[0] or "").strip()
    remote_dir = (parts[1] if len(parts) > 1 else "").strip() or "~/sshpilot-backups"
    if not connection_id:
        return None
    return connection_id, remote_dir


def daemon_list_ssh_backups(
    manager: Any,
    *,
    connection_id: str,
    remote_dir: str,
    connections_source: Any = None,
    settings_path: Optional[Path | str] = None,
    transport: Any = None,
    client_id: Any = None,
) -> List[Dict[str, str]]:
    """List the sshPilot backups stored in ``remote_dir`` on the given server.

    Metadata only (id/name/date) — the archive bytes never leave the daemon.

    Raises :class:`BackupError` when the server could not be reached or the
    listing was refused. An *empty* directory is not a failure and comes back as
    ``[]`` — the stores already draw that line. Swallowing everything into ``[]``
    told a user who had just cancelled the login prompt (or whose host key was
    rejected) that the server holds no backups.
    """
    from sshpilot.backup_backends import BackupError, SSHServerBackupBackend

    try:
        with _backup_store(transport, connection_id, client_id) as store:
            entries = SSHServerBackupBackend(store, remote_dir).list_exports()
    except BackupError:
        raise
    except Exception as exc:
        logger.error("SSH backup listing failed: %s", exc)
        raise BackupError(
            SecretTransferMessageCode.SSH_BACKUP_LIST_FAILED,
            diagnostic=str(exc),
        ) from exc
    return [
        {"id": getattr(e, "id", ""), "name": getattr(e, "name", ""),
         "date": getattr(e, "date", "") or ""}
        for e in entries
    ]


def daemon_import_ssh_backup(
    manager: Any,
    *,
    connection_id: str,
    remote_dir: str,
    entry_id: str,
    options: Optional[Dict[str, Any]] = None,
    connections_source: Any = None,
    settings_path: Optional[Path | str] = None,
    transport: Any = None,
    client_id: Any = None,
    manifest: Optional[Dict[str, Any]] = None,
    connection_store_restore: Optional[Any] = None,
    connection_store_snapshot: Optional[Any] = None,
    passphrase: Optional[str] = None,
) -> SecretTransferResult:
    """Download one SSH-stored backup and restore it (merge by default, non-destructive).

    The archive is read inside the daemon and applied through the same
    ``BackupManager.apply_imported_manifest`` path as every other restore. When
    ``manifest`` is given (from the daemon's preview cache) it is applied directly.
    """
    mode = str((options or {}).get("mode") or "merge")
    if mode not in ("replace", "merge"):
        mode = "merge"
    from sshpilot.backup_backends import SSHServerBackupBackend

    # A cached manifest (from the preview the user just confirmed) means the
    # archive is already in hand, so no remote transport is opened at all.
    if manifest is None:
        try:
            with _backup_store(transport, connection_id, client_id) as store:
                backend = SSHServerBackupBackend(store, remote_dir)
                entries = backend.list_exports()
                entry = next(
                    (e for e in entries if str(getattr(e, "id", "")) == entry_id), None
                )
                if entry is None:
                    return SecretTransferResult(
                        operation="import", path="ssh", counts={}, warnings=(),
                        status=SecretOperationState.FAILED,
                        message=_message(SecretTransferMessageCode.SSH_BACKUP_NOT_FOUND),
                    )
                try:
                    manifest = backend.read(entry, passphrase=passphrase)
                except Exception as exc:
                    logger.error("SSH backup read failed: %s", exc)
                    # An encrypted archive reached without a passphrase (the
                    # preview's cached manifest expired) must ask for one rather
                    # than read as an unreadable backup.
                    code = (
                        SecretTransferMessageCode.WRONG_PASSPHRASE_OR_CORRUPT_BACKUP
                        if _looks_like_passphrase_failure(exc)
                        else SecretTransferMessageCode.SSH_BACKUP_READ_FAILED
                    )
                    return SecretTransferResult(
                        operation="import", path="ssh", counts={}, warnings=(),
                        status=SecretOperationState.FAILED,
                        message=_message(code),
                    )
        except Exception as exc:
            logger.error("SSH backup listing failed: %s", exc)
            return SecretTransferResult(
                operation="import", path="ssh", counts={}, warnings=(),
                status=SecretOperationState.FAILED,
                message=_message(SecretTransferMessageCode.SSH_BACKUP_LIST_FAILED),
            )
    if not isinstance(manifest, dict):
        return SecretTransferResult(
            operation="import", path="ssh", counts={}, warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(SecretTransferMessageCode.INVALID_SSHPILOT_BACKUP),
        )

    mgr = _backup_manager(
        settings_path or _settings_path(),
        connection_store_snapshot=connection_store_snapshot,
        connection_store_restore=connection_store_restore,
    )
    try:
        success, error, restored, keys_written = mgr.apply_imported_manifest(
            manifest,
            mode=mode,
            create_backup=True,
            restore_options=options,
        )
    except Exception as exc:
        logger.error("SSH backup import failed: %s", exc)
        return SecretTransferResult(
            operation="import", path="ssh", counts={}, warnings=(),
            status=SecretOperationState.FAILED,
            message=_message(
                SecretTransferMessageCode.BACKUP_IMPORT_FAILED,
                diagnostic=str(exc),
            ),
        )
    counts = {
        "restored": restored,
        "skipped": int(getattr(mgr, "last_import_skipped_credentials", 0) or 0),
        "keys_written": keys_written,
        "keys_skipped": int(getattr(mgr, "last_import_skipped_keys", 0) or 0),
    }
    warnings = list(_restore_warnings(mgr))
    if not success:
        return SecretTransferResult(
            operation="import", path="ssh", counts=counts, warnings=(),
            status=SecretOperationState.FAILED,
            message=(
                getattr(mgr, "last_transfer_message", None)
                or _message(
                    SecretTransferMessageCode.BACKUP_IMPORT_FAILED_GENERIC,
                    diagnostic=error or "",
                )
            ),
        )
    if not _persists_secrets(manager):
        warnings.append(_message(SecretTransferMessageCode.SECRETS_NOT_PERSISTED))
    logger.info(
        "Backup imported from SSH server (restored=%d skipped=%d)",
        restored, counts["skipped"],
    )
    return SecretTransferResult(
        operation="import", path="ssh", counts=counts, warnings=tuple(warnings),
        status=SecretOperationState.SUCCESS, message=None,
    )


def _merge_warnings(manager: Any) -> List[SecretTransferMessage]:
    """What a merge restore left to this machine's own config, for the result screen: global
    stanzas it never writes, multi-name hosts imported only in part, backup hosts kept in this
    machine's version, and imported hosts that now jump through such a host."""
    warnings: List[SecretTransferMessage] = []
    dropped = int(getattr(manager, "last_merge_dropped_globals", 0) or 0)
    if dropped:
        warnings.append(_message(
            SecretTransferMessageCode.MERGE_GLOBAL_RULES_SKIPPED,
            parameters={"count": dropped},
        ))
    collisions = list(getattr(manager, "last_merge_collisions", None) or [])
    if collisions:
        warnings.append(_message(
            SecretTransferMessageCode.MERGE_PARTIAL_NAME_COLLISION,
            parameters={
                "count": len(collisions),
                "hosts": ", ".join(" ".join(patterns) for patterns in collisions),
            },
        ))
    kept = list(getattr(manager, "last_merge_kept_hosts", None) or [])
    if kept:
        warnings.append(_message(
            SecretTransferMessageCode.MERGE_EXISTING_HOSTS_KEPT,
            parameters={"count": len(kept), "hosts": ", ".join(kept)},
        ))
    for host, via in getattr(manager, "last_merge_routed_hosts", None) or []:
        warnings.append(_message(
            SecretTransferMessageCode.MERGE_HOST_ROUTED_THROUGH_EXISTING,
            parameters={"host": host, "via": via},
        ))
    return warnings


def _restore_warnings(manager: Any) -> Tuple[SecretTransferMessage, ...]:
    """Every non-fatal outcome of a restore that the result screen reports."""
    return _connection_store_warnings(manager) + tuple(_merge_warnings(manager))


def _settings_path() -> Path:
    from sshpilot.platform.paths import get_config_dir

    return get_config_dir() / "config.json"


def _persists_secrets(manager: Any) -> bool:
    try:
        return bool(manager.persists_secrets())
    except Exception:
        return True


def _is_bitwarden_destination(destination: str) -> bool:
    return (destination or "").strip().lower() in {"bitwarden", "bw"}


def _safe(fn, default: Any = False):
    try:
        return fn()
    except Exception:
        return default
