"""GTK-free login profile controller and presentation helpers.

Wraps the daemon-backed ``SshPilotClient`` ``login_profiles.*`` methods with
a cached :class:`LoginProfileSnapshot`, and holds the pure helpers the dialogs
use (picker choices, group-profile resolution, delete plans) so they are
testable without a display. Display text lives in ``login_profile_messages``.

Threading: client RPCs block; call them from a worker (the window's client
bridge or a thread) and deliver results on the GTK thread. The lock guards
only the cached snapshot.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.login_profiles import (
    AssignLoginProfileRequest,
    CreateLoginProfileRequest,
    DeleteLoginProfileRequest,
    DeleteLoginProfileResult,
    LoginProfileAssignmentPreview,
    LoginProfileLinkMode,
    LoginProfileReassignment,
    LoginProfileSecretKind,
    LoginProfileSettings,
    LoginProfileSnapshot,
    LoginProfileSummary,
    PreviewLoginProfileAssignmentRequest,
    SetGroupLoginProfileRequest,
    SetLoginProfileSecretRequest,
    UpdateLoginProfileRequest,
)

from sshpilot.core.login_profiles.resolver import follows_group

# Secret edits from the editor: ``None`` keeps the stored value, ``""`` clears
# it, anything else replaces it.
SecretEdit = Optional[str]

CHOICE_CUSTOM = "custom"
CHOICE_INHERIT = "inherit"
CHOICE_PROFILE = "profile"


@dataclass(frozen=True)
class ProfileChoice:
    """One entry of a login profile picker."""

    kind: str  # CHOICE_CUSTOM | CHOICE_INHERIT | CHOICE_PROFILE
    label: str
    profile_id: Optional[str] = None

    @property
    def mode(self) -> Optional[LoginProfileLinkMode]:
        if self.kind == CHOICE_PROFILE:
            return LoginProfileLinkMode.EXPLICIT
        if self.kind == CHOICE_INHERIT:
            return LoginProfileLinkMode.INHERIT
        return None


def resolve_group_profile(
    snapshot: LoginProfileSnapshot,
    group_id: Optional[str],
    parents: Mapping[str, Optional[str]],
) -> Optional[LoginProfileSummary]:
    """The profile a connection in *group_id* inherits (nearest ancestor)."""
    seen = set()
    current = group_id
    while current and current not in seen:
        seen.add(current)
        profile = snapshot.profile(snapshot.group_profile_id(current))
        if profile is not None:
            return profile
        current = parents.get(current)
    return None


def profile_choices(
    snapshot: LoginProfileSnapshot,
    *,
    inherited: Optional[LoginProfileSummary] = None,
    custom_label: str,
    inherit_label: str = "",
    include_inherit: bool = True,
) -> Tuple[ProfileChoice, ...]:
    """Picker entries: custom, inherit (when a group supplies a profile), profiles.

    The caller supplies the translated labels; ``inherit_label`` may use
    ``{name}`` for the inherited profile.
    """
    choices: List[ProfileChoice] = [ProfileChoice(CHOICE_CUSTOM, custom_label)]
    if include_inherit and inherited is not None:
        choices.append(
            ProfileChoice(CHOICE_INHERIT, inherit_label.format(name=inherited.name))
        )
    for profile in snapshot.profiles:
        choices.append(ProfileChoice(CHOICE_PROFILE, profile.name, profile.id))
    return tuple(choices)


def current_choice_index(
    choices: Sequence[ProfileChoice],
    snapshot: LoginProfileSnapshot,
    connection_id: Optional[str],
) -> int:
    """Index of the picker entry matching the connection's current link."""
    link = snapshot.link_for(connection_id) if connection_id else None
    if link is None:
        return 0
    for index, choice in enumerate(choices):
        if link.mode is LoginProfileLinkMode.EXPLICIT and (
            choice.kind == CHOICE_PROFILE and choice.profile_id == link.profile_id
        ):
            return index
        if link.mode is LoginProfileLinkMode.INHERIT and choice.kind == CHOICE_INHERIT:
            return index
    return 0


@dataclass(frozen=True)
class AffectedItem:
    """One connection or group that uses a profile being deleted."""

    key: str  # connection id or "group:<id>"
    label: str
    is_group: bool


def affected_items(
    snapshot: LoginProfileSnapshot,
    profile_id: str,
    group_names: Mapping[str, str],
) -> Tuple[AffectedItem, ...]:
    """Explicitly linked connections and assigned groups (inheriting
    connections follow their group's decision)."""
    items: List[AffectedItem] = []
    for link in snapshot.group_links:
        if link.profile_id == profile_id:
            items.append(
                AffectedItem(
                    f"group:{link.group_id}",
                    group_names.get(link.group_id, link.group_id),
                    True,
                )
            )
    for link in snapshot.connection_links:
        if link.mode is LoginProfileLinkMode.EXPLICIT and link.profile_id == profile_id:
            items.append(AffectedItem(link.connection_id, link.connection_id, False))
    return tuple(items)


def build_delete_request(
    profile_id: str,
    targets: Mapping[str, Optional[str]],
) -> DeleteLoginProfileRequest:
    """``targets`` maps each affected key to a profile id or ``None`` (detach)."""
    return DeleteLoginProfileRequest(
        profile_id=profile_id,
        replacement_profile_id=None,
        overrides=tuple(
            LoginProfileReassignment(key=key, target_profile_id=target)
            for key, target in sorted(targets.items())
        ),
    )


def group_profile_members(
    snapshot: LoginProfileSnapshot,
    group_id: str,
    groups: Mapping[str, Mapping[str, object]],
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """``(direct, nested)`` connections that can inherit *group_id*'s profile.

    *groups* maps each group id, in store order, to its ``connections`` and
    ``parent_id``. A connection follows the first group listing it; one that
    follows another group, or a nested group with a profile of its own, is
    not concerned.
    """
    primary: Dict[str, str] = {}
    for gid, info in groups.items():
        for cid in info.get("connections") or ():
            if cid:
                primary.setdefault(str(cid), gid)
    parents = {gid: info.get("parent_id") for gid, info in groups.items()}
    with_profile = {
        link.group_id for link in snapshot.group_links
        if snapshot.profile(link.profile_id) is not None
    }
    following = [
        cid for cid, gid in primary.items()
        if follows_group(gid, group_id, parents, with_profile)
    ]
    return (
        tuple(cid for cid in following if primary[cid] == group_id),
        tuple(cid for cid in following if primary[cid] != group_id),
    )


def unapplied_connections(
    snapshot: Optional[LoginProfileSnapshot], profile_ids: Iterable[Optional[str]]
) -> Tuple[str, ...]:
    """Connections one of *profile_ids* is meant for but not written to."""
    wanted = set(profile_ids)
    if snapshot is None:
        return ()
    return tuple(
        link.connection_id for link in snapshot.connection_links
        if not link.applied and link.effective_profile_id in wanted
    )


def default_group_members_to_link(
    snapshot: LoginProfileSnapshot,
    member_ids: Iterable[str],
    group_id: Optional[str] = None,
    nested_ids: Iterable[str] = (),
) -> Tuple[str, ...]:
    """Members pre-checked to inherit a group's profile.

    Those that inherit and, while the group has no profile yet, those without
    one of their own. Once it has one, a member without a link was left out.
    *nested_ids*, members of groups below it, are checked when they inherit.
    """
    selected = []
    nested = set(nested_ids)
    has_profile = snapshot.group_profile_id(group_id) is not None if group_id else False
    for cid in member_ids:
        link = snapshot.link_for(cid)
        if (
            not has_profile and cid not in nested if link is None
            else link.mode is LoginProfileLinkMode.INHERIT
        ):
            selected.append(cid)
    return tuple(selected)


class LoginProfileSecretError(RuntimeError):
    """The profile was saved but a secret could not be stored or cleared.

    ``error`` is the underlying failure; ``login_profile_messages`` words it.
    """

    def __init__(self, summary: LoginProfileSummary, error: BaseException) -> None:
        super().__init__(str(error))
        self.summary = summary
        self.error = error


class KeyPassphraseStorageError(RuntimeError):
    """A key passphrase from the profile editor could not be stored or deleted."""


class LoginProfileController:
    """Blocking client wrapper with a cached snapshot."""

    def __init__(self, client_getter: Callable[[], object]) -> None:
        # A getter, not a client: the window replaces its client on daemon
        # reconnect, and a controller must follow it.
        self._client_getter = client_getter
        self._lock = threading.RLock()
        self._snapshot: Optional[LoginProfileSnapshot] = None

    def _client(self):
        client = self._client_getter()
        if client is None:
            raise SshPilotError(
                ErrorCode.DAEMON_UNAVAILABLE, "the SSH Pilot daemon is not connected"
            )
        return client

    @property
    def snapshot(self) -> Optional[LoginProfileSnapshot]:
        with self._lock:
            return self._snapshot

    def refresh(self) -> LoginProfileSnapshot:
        snapshot = self._client().get_login_profiles()
        with self._lock:
            self._snapshot = snapshot
        return snapshot

    # -- profile CRUD ------------------------------------------------------

    def _apply_secrets(self, profile_id: str, password: SecretEdit, sudo: SecretEdit) -> None:
        for kind, value in (
            (LoginProfileSecretKind.LOGIN, password),
            (LoginProfileSecretKind.SUDO, sudo),
        ):
            if value is None:
                continue
            client = self._client()
            if value == "":
                client.set_login_profile_secret(
                    SetLoginProfileSecretRequest(profile_id, kind, clear=True)
                )
            else:
                secret = bytearray(value.encode("utf-8"))
                try:
                    client.set_login_profile_secret(
                        SetLoginProfileSecretRequest(profile_id, kind), secret
                    )
                finally:
                    secret[:] = b"\0" * len(secret)

    def create(
        self,
        settings: LoginProfileSettings,
        *,
        password: SecretEdit = None,
        sudo_password: SecretEdit = None,
    ) -> LoginProfileSummary:
        summary = self._client().create_login_profile(CreateLoginProfileRequest(settings))
        self._apply_secrets_or_raise(summary, password, sudo_password)
        return summary

    def update(
        self,
        profile_id: str,
        settings: LoginProfileSettings,
        *,
        expected_revision: Optional[int] = None,
        password: SecretEdit = None,
        sudo_password: SecretEdit = None,
    ) -> LoginProfileSummary:
        summary = self._client().update_login_profile(
            UpdateLoginProfileRequest(profile_id, settings, expected_revision)
        )
        self._apply_secrets_or_raise(summary, password, sudo_password)
        return summary

    def preview_update(self, profile_id: str, settings: LoginProfileSettings):
        """Linked connections' own values saving *settings* would replace."""
        from ..api.models.login_profiles import PreviewLoginProfileUpdateRequest

        return self._client().preview_login_profile_update(
            PreviewLoginProfileUpdateRequest(profile_id, settings)
        )

    def _apply_secrets_or_raise(
        self, summary: LoginProfileSummary, password: SecretEdit, sudo: SecretEdit
    ) -> None:
        try:
            self._apply_secrets(summary.id, password, sudo)
        except Exception as error:
            self.refresh()
            raise LoginProfileSecretError(summary, error) from error
        self.refresh()

    def delete(
        self, profile_id: str, targets: Mapping[str, Optional[str]]
    ) -> DeleteLoginProfileResult:
        result = self._client().delete_login_profile(build_delete_request(profile_id, targets))
        self.refresh()
        return result

    # -- assignment --------------------------------------------------------

    def preview(
        self,
        connection_ids: Sequence[str],
        mode: Optional[LoginProfileLinkMode],
        profile_id: Optional[str] = None,
    ) -> Tuple[LoginProfileAssignmentPreview, ...]:
        return self._client().preview_login_profile_assignment(
            PreviewLoginProfileAssignmentRequest(tuple(connection_ids), mode, profile_id)
        )

    def assign(
        self,
        connection_ids: Sequence[str],
        mode: Optional[LoginProfileLinkMode],
        profile_id: Optional[str] = None,
    ) -> bool:
        result = self._client().assign_login_profile(
            AssignLoginProfileRequest(tuple(connection_ids), mode, profile_id)
        )
        self.refresh()
        return result

    def set_group_profile(
        self,
        group_id: str,
        profile_id: Optional[str],
        link_members: Sequence[str] = (),
        unlink_members: Sequence[str] = (),
    ) -> bool:
        result = self._client().set_group_login_profile(
            SetGroupLoginProfileRequest(
                group_id, profile_id, tuple(link_members), tuple(unlink_members)
            )
        )
        self.refresh()
        return result


#: Profile fields, as in the daemon's model: each is the profile's only when
#: set (non-empty text or list, or a choice other than "Not set").
PROFILE_FIELDS = (
    "username", "identities_only", "identity_files", "certificate_files",
    "identity_agent", "add_keys_to_agent", "pkcs11_provider",
    "security_key_provider", "forward_agent", "proxy_command",
)


def settings_owned_fields(settings) -> tuple:
    """The fields a profile's settings set; the rest stay each connection's."""
    owned = []
    for name in PROFILE_FIELDS:
        value = getattr(settings, name, None)
        if value is None or value == "" or value == ():
            continue
        owned.append(name)
    return tuple(owned)


def settings_from_values(values: Mapping[str, object]) -> LoginProfileSettings:
    """Build settings from an editor form mapping (strings/bools/ints/lists)."""

    def text(key: str) -> str:
        return str(values.get(key) or "").strip()

    def paths(key: str) -> Tuple[str, ...]:
        raw = values.get(key) or ()
        if isinstance(raw, str):
            raw = raw.splitlines()
        seen: Dict[str, None] = {}
        for item in raw:
            item = str(item).strip()
            if item:
                seen[item] = None
        return tuple(seen)

    return LoginProfileSettings(
        name=text("name"),
        username=text("username"),
        auth_method=int(values.get("auth_method") or 0),
        key_select_mode=(
            None if values.get("key_select_mode") is None
            else int(values["key_select_mode"])
        ),
        identity_files=paths("identity_files"),
        certificate_files=paths("certificate_files"),
        identity_agent=text("identity_agent"),
        add_keys_to_agent=text("add_keys_to_agent"),
        pkcs11_provider=text("pkcs11_provider"),
        security_key_provider=text("security_key_provider"),
        pubkey_auth_no=bool(values.get("pubkey_auth_no")),
        forward_agent=(
            None if values.get("forward_agent") is None
            else bool(values["forward_agent"])
        ),
        forward_agent_target=text("forward_agent_target"),
        proxy_command=text("proxy_command"),
        extra_ssh_config=str(values.get("extra_ssh_config") or "").strip(),
        identities_only=(
            None if values.get("identities_only") is None
            else bool(values["identities_only"])
        ),
    )
