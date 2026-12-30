"""Login profiles: model, resolution into Host blocks, inheritance, drift, delete."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sshpilot.core.connections.repository import ConnectionRepository
from sshpilot.core.connections.ssh_config_store import SshConfigStore
from sshpilot.core.errors import CoreError, ErrorCode
from sshpilot.core.ssh_config_effective import newly_rejected_lines
from sshpilot.core.login_profiles.models import (
    LINK_EXPLICIT,
    LINK_INHERIT,
    REASON_EXTRA_MANAGED_OPTION,
    LoginProfile,
    LoginProfileState,
    LoginProfileValueError,
    ProfileLink,
    apply_profile_to_data,
    auth_projection,
    diff_projections,
    parse_link,
    profile_owned_keywords,
)
from sshpilot.core.login_profiles.service import (
    DETACH_DELETED,
    DETACH_DRIFT,
    LoginProfileService,
    rejected_profile_option,
)
from sshpilot.core.login_profiles.store import read_login_profiles
from sshpilot.daemon.connection_secret_provider import DaemonLoginProfileSecretStore


SSH_CONFIG = (
    "Host web1\n"
    "    HostName web1.example.com\n"
    "    User alice\n"
    "\n"
    "Host web2\n"
    "    HostName web2.example.com\n"
    "    User bob\n"
    "\n"
    "Host db1\n"
    "    HostName db1.example.com\n"
    "    User carol\n"
)


class FakeManager:
    """Stands in for the secret-storage manager (keyed like a real backend)."""

    def __init__(self):
        self.values = {}

    def store(self, spec, value):
        self.values[spec.keyring_account, spec.attributes.get("host")] = value
        return True

    def lookup(self, spec):
        return self.values.get((spec.keyring_account, spec.attributes.get("host")))

    def delete(self, spec):
        return self.values.pop((spec.keyring_account, spec.attributes.get("host")), None) is not None


@pytest.fixture
def env(tmp_path):
    if sys.platform == "win32":
        # pytest's folder gives its files an ACL OpenSSH refuses to include.
        from sshpilot.platform.windows.acl import drop_owner_rights

        drop_owner_rights(tmp_path)
    root = tmp_path / "config"
    root.write_text(SSH_CONFIG)
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=tmp_path / "connections.json",
        legacy_config_path=tmp_path / "config.json",
        isolated=False,
    )
    secrets = FakeManager()
    events = []
    service = LoginProfileService(
        repo,
        tmp_path / "login_profiles.json",
        secret_store=DaemonLoginProfileSecretStore(lambda: secrets),
        on_event=lambda kind, payload: events.append((kind, dict(payload))),
    )
    return repo, service, root, secrets, events


def _block(root, alias):
    text = root.read_text()
    start = text.index(f"Host {alias}\n")
    end = text.find("\nHost ", start + 1)
    return text[start:] if end == -1 else text[start:end]


def _link(repo, cid):
    metadata = {m.connection_id: m.values for m in repo.snapshot().metadata}
    return parse_link(metadata.get(cid))


def _deploy(service, **extra):
    values = {
        "name": "Deploy",
        "username": "deploy",
        "key_select_mode": 1,
        "identity_files": ["/keys/deploy_ed25519"],
    }
    values.update(extra)
    return service.create_profile(values)


# -- model -------------------------------------------------------------------

def test_profile_validation_and_roundtrip():
    profile = LoginProfile(
        id="lp-0123456789abcdef",
        name=" Ops ",
        username="ops",
        identity_files=("/k/a", "/k/a", "/k/b"),
        extra_ssh_config="ServerAliveInterval 30\n# comment\n",
    )
    assert profile.name == "Ops"
    assert profile.identity_files == ("/k/a", "/k/b")
    assert profile.extra_ssh_config == "ServerAliveInterval 30"
    assert LoginProfile.from_dict(profile.to_dict()) == profile
    with pytest.raises(ValueError):
        LoginProfile(id="lp-0123456789abcdef", name="x", extra_ssh_config="User root")
    with pytest.raises(ValueError):
        LoginProfile(id="lp-0123456789abcdef", name="x", username="a b")
    with pytest.raises(ValueError):
        LoginProfile(id="bad", name="x")


def test_apply_profile_merges_extra_and_marks_user_authored():
    profile = LoginProfile(
        id="lp-0123456789abcdef",
        name="Ops",
        username="ops",
        extra_ssh_config="ServerAliveInterval 30",
    )
    out = apply_profile_to_data(
        {
            "username": "alice",
            "extra_ssh_config": "ServerAliveInterval 5\nCompression yes",
            "preferred_authentications": ["password"],
        },
        profile,
    )
    assert out["username"] == "ops"
    assert "user" in out["__authored_directives"]
    assert out["extra_ssh_config"] == "Compression yes\nServerAliveInterval 30"
    assert out["preferred_authentications"] == []


# -- CRUD & persistence ------------------------------------------------------

def test_create_persists_without_secrets(env, tmp_path):
    _repo, service, _root, secrets, _events = env
    profile = _deploy(service)
    assert service.set_password(profile.id, "hunter2")
    raw = (tmp_path / "login_profiles.json").read_text()
    assert "hunter2" not in raw
    state = read_login_profiles(tmp_path / "login_profiles.json")
    assert state.get(profile.id).has_password is True
    assert service.lookup_password(profile.id) == "hunter2"
    with pytest.raises(CoreError) as info:
        service.create_profile({"name": "deploy"})  # case-insensitive clash
    assert info.value.details == {"reason": "name_exists"}


def test_unknown_fields_rejected(env):
    _repo, service, *_ = env
    with pytest.raises(CoreError):
        service.create_profile({"name": "x", "password": "nope"})


@pytest.mark.parametrize("values, reason", [
    ({"name": "  "}, "name_empty"),
    ({"name": "x" * 200}, "name_too_long"),
    ({"name": "x", "username": "a b"}, "username_whitespace"),
    ({"name": "x", "extra_ssh_config": "Match all"}, "extra_forbidden_block"),
    ({"name": "x", "extra_ssh_config": "User root"}, "extra_managed_option"),
    ({"name": "x", "auth_method": 9}, "invalid_value"),
])
def test_rejections_name_a_stable_reason(env, values, reason):
    _repo, service, *_ = env
    with pytest.raises(CoreError) as info:
        service.create_profile(values)
    assert info.value.details["reason"] == reason


# -- explicit assignment -----------------------------------------------------

def test_assign_renders_host_blocks(env):
    repo, service, root, *_ = env
    profile = _deploy(service)
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, profile.id)
    for alias in ("web1", "web2"):
        block = _block(root, alias)
        assert "User deploy" in block
        assert "IdentityFile /keys/deploy_ed25519" in block
        assert "IdentitiesOnly yes" in block
        link = _link(repo, alias)
        assert link.mode == LINK_EXPLICIT and link.profile_id == profile.id
        assert link.applied and link.rev == f"{profile.id}:1"
    assert "User carol" in _block(root, "db1")


def test_preview_lists_changes(env):
    _repo, service, *_ = env
    profile = _deploy(service)
    (preview,) = service.preview_assignment(["web1"], LINK_EXPLICIT, profile.id)
    fields = {c.field: (c.before, c.after) for c in preview.changes}
    assert fields["username"] == ("alice", "deploy")
    assert fields["identity_files"] == ([], ["/keys/deploy_ed25519"])
    assert preview.profile_name == "Deploy"


def test_profile_edit_updates_every_linked_block(env):
    repo, service, root, *_ = env
    profile = _deploy(service)
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, profile.id)
    service.update_profile(profile.id, {"username": "release"}, expected_revision=1)
    assert "User release" in _block(root, "web1")
    assert "User release" in _block(root, "web2")
    assert _link(repo, "web1").rev == f"{profile.id}:2"
    with pytest.raises(CoreError):
        service.update_profile(profile.id, {"username": "x"}, expected_revision=1)


def test_unassign_keeps_values(env):
    repo, service, root, *_ = env
    profile = _deploy(service)
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    service.assign_connections(["web1"], None)
    assert _link(repo, "web1") is None
    assert "User deploy" in _block(root, "web1")


# -- groups ------------------------------------------------------------------

def test_group_inheritance_nested_and_explicit_wins(env):
    repo, service, root, *_ = env
    deploy = _deploy(service)
    admin = service.create_profile({"name": "Admin", "username": "admin"})
    parent = repo.create_group("Prod").id
    child = repo.create_group("Web", parent_id=parent).id
    repo.assign_connection_to_group("web1", child)
    repo.assign_connection_to_group("web2", child)

    service.set_group_profile(parent, deploy.id, link_members=["web1", "web2"])
    assert "User deploy" in _block(root, "web1")
    assert service.effective_for("web1").group_id == parent

    service.assign_connections(["web2"], LINK_EXPLICIT, admin.id)
    assert "User admin" in _block(root, "web2")

    # Nearest ancestor wins.
    service.set_group_profile(child, admin.id)
    assert "User admin" in _block(root, "web1")
    assert service.usage(admin.id).inherited_connections == ("web1",)
    assert service.usage(admin.id).connections == ("web2",)


def test_group_move_reapplies_inherited_profile(env):
    repo, service, root, *_ = env
    deploy = _deploy(service)
    admin = service.create_profile({"name": "Admin", "username": "admin"})
    a = repo.create_group("A").id
    b = repo.create_group("B").id
    repo.assign_connection_to_group("web1", a)
    service.set_group_profile(a, deploy.id, link_members=["web1"])
    service.set_group_profile(b, admin.id)
    assert "User deploy" in _block(root, "web1")

    repo.assign_connection_to_group("web1", b)  # listener reconciles
    assert "User admin" in _block(root, "web1")
    assert _link(repo, "web1").mode == LINK_INHERIT


# -- drift -------------------------------------------------------------------

def test_external_edit_auto_detaches(env):
    repo, service, root, _secrets, events = env
    profile = _deploy(service)
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, profile.id)
    root.write_text(root.read_text().replace(
        "Host web1\n    HostName web1.example.com\n    User deploy",
        "Host web1\n    HostName web1.example.com\n    User root",
    ))
    repo.reload()
    assert _link(repo, "web1") is None
    assert "User root" in _block(root, "web1")
    assert _link(repo, "web2") is not None
    assert ("detached", {
        "connection_id": "web1", "profile_name": "Deploy", "reason": DETACH_DRIFT,
    }) in events


def test_unrelated_edit_does_not_detach(env):
    repo, service, root, *_ = env
    profile = _deploy(service)
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    root.write_text(root.read_text().replace("web1.example.com", "web1.example.org"))
    repo.reload()
    assert _link(repo, "web1") is not None


# -- delete ------------------------------------------------------------------

def test_delete_with_reassign_and_detach(env):
    repo, service, root, secrets, _events = env
    deploy = _deploy(service)
    admin = service.create_profile({"name": "Admin", "username": "admin"})
    service.set_password(deploy.id, "pw")
    group = repo.create_group("G").id
    repo.assign_connection_to_group("db1", group)
    service.set_group_profile(group, deploy.id, link_members=["db1"])
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, deploy.id)

    detached = service.delete_profile(
        deploy.id,
        replacement_id=admin.id,
        overrides={"web2": None, f"group:{group}": None},
    )
    assert service.get_profile(deploy.id) is None
    assert "User admin" in _block(root, "web1")
    assert _link(repo, "web2") is None and "User deploy" in _block(root, "web2")
    assert _link(repo, "db1") is None and "User deploy" in _block(root, "db1")
    assert service.group_profile_id(group) is None
    assert {(d.connection_id, d.reason) for d in detached} == {
        ("web2", DETACH_DELETED), ("db1", DETACH_DELETED),
    }
    assert secrets.values == {}


# -- secrets -----------------------------------------------------------------

def test_password_resolves_through_group(env):
    repo, service, *_ = env
    deploy = _deploy(service)
    service.set_password(deploy.id, "s3cret")
    service.set_sudo_password(deploy.id, "sud0")
    group = repo.create_group("G").id
    repo.assign_connection_to_group("web1", group)
    service.set_group_profile(group, deploy.id, link_members=["web1"])
    assert service.password_for_connection("web1") == "s3cret"
    assert service.sudo_password_for_connection("web1") == "sud0"
    assert service.password_for_connection("web2") is None
    service.set_password(deploy.id, None)
    assert service.password_for_connection("web1") is None


# -- backup ------------------------------------------------------------------

def test_backup_roundtrip_merges_with_suffix(env):
    _repo, service, *_ = env
    profile = _deploy(service)
    service.set_password(profile.id, "pw")
    section = service.snapshot_for_backup()
    assert "pw" not in json.dumps(section)
    assert section["profiles"][profile.id]["has_password"] is True
    assert service.backup_secrets() == ((profile.id, "login", "pw"),)

    other = LoginProfileState.from_dict(section)
    renamed = other.profiles[0].with_changes(id="lp-aaaaaaaaaaaaaaaa")
    added = service.restore_from_backup(
        LoginProfileState(profiles=(renamed,)).to_dict()
    )
    assert added == 1
    assert sorted(p.name for p in service.list_profiles()) == ["Deploy", "Deploy (2)"]


def test_unreadable_file_disables_mutations_and_keeps_links(env, tmp_path):
    repo, service, root, *_ = env
    profile = _deploy(service)
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    path = tmp_path / "login_profiles.json"
    path.write_text("{not json")
    broken = LoginProfileService(repo, path, listen=False)
    assert broken.available is False
    assert broken.reconcile() == ()
    assert _link(repo, "web1") is not None
    with pytest.raises(CoreError):
        broken.create_profile({"name": "x"})
    assert path.read_text() == "{not json"


def test_daemon_secret_provider_prefers_profile_password(env):
    from sshpilot.daemon.connection_secret_provider import DaemonConnectionSecretProvider

    repo, service, _root, secrets, _events = env
    profile = _deploy(service)
    service.set_password(profile.id, "from-profile")
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    provider = DaemonConnectionSecretProvider(
        repo.get_record,
        secret_manager_factory=lambda: secrets,
        profile_password_lookup=service.password_for_connection,
    )
    assert provider.lookup_connection_password("web1") == "from-profile"
    assert provider.lookup_connection_password("web2") is None


def test_a_draft_test_uses_the_password_of_the_profile_in_the_form(env):
    from sshpilot.api.models.connections import DraftTestSettings

    repo, service, _root, _secrets, _events = env
    profile = _deploy(service)
    service.set_password(profile.id, "from-profile")
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)

    def password(settings):
        def write(folder):
            path = Path(folder) / "config"
            path.write_text("Host web1\n    User deploy\n")
            return str(path)

        record = repo.open_draft_test_connection(write, "web1", settings=settings)
        return service.password_for_connection(record.id)

    assert password(DraftTestSettings("web1", login_profile_id=profile.id)) == "from-profile"
    assert password(DraftTestSettings("web1")) is None, "unlinked in the form"


@pytest.mark.parametrize("username, first, expected", [
    ("deploy", "", "PW"), ("deploy", "Host *\n    User different\n", None),
    # A profile without a username is for whatever account the host has.
    ("", "Host *\n    User different\n", "PW"),
])
def test_a_draft_test_keeps_a_profile_password_from_another_account(
        env, username, first, expected):
    from sshpilot.api.models.connections import DraftTestSettings
    from sshpilot.daemon.connection_launch_provider import DaemonConnectionLaunchProvider

    repo, service, _root, _secrets, _events = env
    provider = DaemonConnectionLaunchProvider(repo.get_record)
    service._effective_username = lambda cid: provider.remote_identity(cid)[1]
    profile = _deploy(service, username=username)
    service.set_password(profile.id, "PW")

    def write(folder):
        path = Path(folder) / "config"
        path.write_text(first + "Host web1\n    User deploy\n")
        return str(path)

    record = repo.open_draft_test_connection(
        write, "web1", settings=DraftTestSettings("web1", login_profile_id=profile.id))
    assert service.password_for_connection(record.id) == expected


def test_credential_model_tags_profile_secrets():
    from sshpilot.credential_model import credential_from_attributes

    cred = credential_from_attributes(
        {"type": "ssh_password", "host": "sshpilot-login-profile/lp-0123456789abcdef",
         "username": "login"},
        "pw",
        "libsecret",
    )
    assert cred.metadata["login_profile"] == "lp-0123456789abcdef"
    plain = credential_from_attributes(
        {"type": "ssh_password", "host": "example.com", "username": "alice"}, "pw", "libsecret"
    )
    assert "login_profile" not in plain.metadata


def test_credential_prefix_matches_core_constant():
    from sshpilot import credential_model
    from sshpilot.core.login_profiles.models import PROFILE_SECRET_HOST_PREFIX

    assert credential_model._LOGIN_PROFILE_SECRET_PREFIX == PROFILE_SECRET_HOST_PREFIX


def test_added_directives_stay_above_the_block_separator(env):
    """Appended extra directives must not land after the blank line that
    separates the block from the next Host (pre-existing formatter bug that
    every profile with extra directives would otherwise hit)."""
    _repo, service, root, *_ = env
    profile = _deploy(service, extra_ssh_config="ServerAliveInterval 30")
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    text = root.read_text()
    assert "    ServerAliveInterval 30\n\nHost web2\n" in text
    assert "IdentitiesOnly yes\n    ServerAliveInterval 30\n" in text


def test_group_profile_skips_non_ssh_members(env):
    repo, service, root, *_ = env
    repo.create_connection({"nickname": "tel1", "protocol": "telnet", "host": "h"})
    group = repo.create_group("Mixed").id
    repo.assign_connection_to_group("web1", group)
    repo.assign_connection_to_group("tel1", group)
    deploy = _deploy(service)

    service.set_group_profile(group, deploy.id, link_members=["tel1", "web1"])

    assert service.group_profile_id(group) == deploy.id
    assert _link(repo, "web1").mode == LINK_INHERIT
    assert "User deploy" in _block(root, "web1")
    assert _link(repo, "tel1") is None


def test_group_profile_unknown_member_changes_nothing(env):
    repo, service, *_ = env
    group = repo.create_group("Prod").id
    deploy = _deploy(service)

    with pytest.raises(CoreError):
        service.set_group_profile(group, deploy.id, link_members=["missing"])
    assert service.group_profile_id(group) is None


def test_profile_proxy_command_replaces_connection_field_and_preserves_when_empty():
    data = {
        "proxy_command": "ssh old",
        "extra_ssh_config": "Compression yes\nProxyCommand ssh extra",
    }
    profile = LoginProfile(
        id="lp-0123456789abcdef",
        name="Proxy",
        proxy_command="  ssh -W %h:%p bastion  ",
    )
    assert profile.proxy_command == "ssh -W %h:%p bastion"
    applied = apply_profile_to_data(data, profile)
    assert applied["proxy_command"] == "ssh -W %h:%p bastion"
    assert applied["extra_ssh_config"] == "Compression yes"
    assert data["proxy_command"] == "ssh old"

    plain = LoginProfile(id="lp-0123456789abcdef", name="Plain")
    kept = apply_profile_to_data(data, plain)
    assert kept["proxy_command"] == "ssh old"
    assert "ProxyCommand ssh extra" in kept["extra_ssh_config"]

    keys = profile_owned_keywords(profile)
    assert "proxycommand" in keys
    changes = {
        change.field: (change.before, change.after)
        for change in diff_projections(
            auth_projection(data, keys, expand_paths=True),
            auth_projection(applied, keys, expand_paths=True),
        )
    }
    assert changes["proxy_command"] == ("ssh old", "ssh -W %h:%p bastion")
    assert "proxycommand" not in profile_owned_keywords(plain)

    with pytest.raises(LoginProfileValueError) as info:
        LoginProfile(
            id="lp-0123456789abcdef",
            name="Invalid",
            extra_ssh_config="ProxyCommand ssh -W %h:%p bastion",
        )
    assert info.value.reason == REASON_EXTRA_MANAGED_OPTION

    loaded = LoginProfile.from_dict({
        "id": "lp-0123456789abcdef",
        "name": "Legacy",
        "extra_ssh_config": (
            "Compression yes\nproxycommand=ssh -W %h:%p bastion\nProxyCommand ssh second"
        ),
    })
    assert loaded.proxy_command == "ssh -W %h:%p bastion"
    assert loaded.extra_ssh_config == "Compression yes"
    with pytest.raises(ValueError, match="ProxyCommand requires a value"):
        LoginProfile.from_dict({
            "id": "lp-0123456789abcdef",
            "name": "Broken",
            "extra_ssh_config": "ProxyCommand",
        })


@pytest.mark.parametrize('legacy', [False, True])
def test_proxy_command_preserves_quoted_whitespace(env, legacy):
    repo, service, root, _secrets, _events = env
    command = '"/tmp/proxy  helper" --label "two\t words" %h %p'
    values = {'id': 'lp-0123456789abcdef', 'name': 'Proxy'}
    values['extra_ssh_config' if legacy else 'proxy_command'] = (
        'ProxyCommand ' + command if legacy else command
    )
    profile = LoginProfile.from_dict(values)
    assert profile.proxy_command == command
    created = service.create_profile(profile.settings())
    service.assign_connections(('web1',), LINK_EXPLICIT, created.id)
    assert 'ProxyCommand ' + command in root.read_text()
    assert service.reconcile() == ()
    assert read_login_profiles(service._path).get(created.id).proxy_command == command
    repo.update_connection('web1', {'proxy_command': command.replace('proxy  helper', 'proxy helper')})
    service.reconcile()
    assert _link(repo, 'web1') is None


@pytest.mark.parametrize('representation', ['extra', 'field'])
@pytest.mark.parametrize('drift', [False, True])
def test_legacy_proxy_fingerprint_upgrade(env, representation, drift):
    import hashlib

    repo, service, root, _secrets, _events = env
    profile = service.create_profile({'name': 'Proxy', 'proxy_command': 'ssh -W %h:%p bastion'})
    service.assign_connections(('web1',), LINK_EXPLICIT, profile.id)
    # The exact projection formats persisted by the two previous releases.
    historical = {
        'username': '', 'auth_method': 0, 'key_select_mode': 0,
        'identity_files': [], 'certificate_files': [], 'identity_agent': '',
        'add_keys_to_agent': '', 'pkcs11_provider': '', 'security_key_provider': '',
        'pubkey_auth_no': False, 'forward_agent': False, 'forward_agent_target': '',
        'extra': [],
    }
    if representation == 'extra':
        historical['extra'] = ['ProxyCommand ssh -W %h:%p bastion']
    else:
        historical['proxy_command'] = 'ssh -W %h:%p bastion'
    old_hash = hashlib.sha256(json.dumps(
        historical, sort_keys=True, separators=(',', ':')
    ).encode()).hexdigest()[:32]
    link = _link(repo, 'web1').to_metadata()
    link['applied'] = old_hash
    with service._operation():  # simulate persisted metadata before reconciliation
        # Older releases applied every field, blanking the username too.
        repo.update_connection('web1', {'username': ''})
        repo.update_connection_metadata('web1', {'login_profile': link})
        if drift:
            repo.update_connection('web1', {'proxy_command': 'ssh changed'})
    before = root.read_text()
    detached = service.reconcile()
    assert root.read_text() == before
    if drift:
        assert len(detached) == 1 and detached[0].reason == DETACH_DRIFT
        assert _link(repo, 'web1') is None
    else:
        assert detached == ()
        # Matched as recorded, then re-recorded for what the profile owns
        # now; the block is untouched.
        assert _link(repo, 'web1').applied.startswith('v4:')
        assert root.read_text() == before
        assert service.reconcile() == ()
        service.update_profile(profile.id, {'proxy_command': 'ssh updated'})
        assert 'ProxyCommand ssh updated' in root.read_text()


@pytest.mark.parametrize('drift', [False, True])
def test_a_password_profile_link_recorded_before_auth_lines_keeps_matching(env, drift):
    """Links recorded when profiles had a Key/Password choice do not detach.

    Their fingerprint hashed the Key/Password view of the block; it is still
    computed that way for them, until the profile is next applied.
    """
    import hashlib

    from sshpilot.core.connections.auth_preferences import PASSWORD_MODE_PREFERRED_AUTH

    repo, service, root, _secrets, _events = env
    profile = service.create_profile({
        'name': 'Ops',
        'extra_ssh_config': f'PreferredAuthentications {PASSWORD_MODE_PREFERRED_AUTH}',
    })
    service.assign_connections(('web1',), LINK_EXPLICIT, profile.id)
    # The projection format persisted before the change: no owned extra keys,
    # the Key/Password view hashed.
    historical = {
        'username': '', 'auth_method': 1, 'key_select_mode': 0,
        'identity_files': [], 'certificate_files': [], 'identity_agent': '',
        'add_keys_to_agent': '', 'pkcs11_provider': '', 'security_key_provider': '',
        'pubkey_auth_no': False, 'forward_agent': False, 'forward_agent_target': '',
        'extra': [],
    }
    old_hash = hashlib.sha256(json.dumps(
        historical, sort_keys=True, separators=(',', ':')
    ).encode()).hexdigest()[:32]
    link = _link(repo, 'web1').to_metadata()
    link['applied'] = old_hash
    link['extra_keys'] = []
    link.pop('fields', None)
    with service._operation():
        # Older releases applied every field, blanking the username too.
        repo.update_connection('web1', {'username': ''})
        repo.update_connection_metadata('web1', {'login_profile': link})
        if drift:
            # Someone removes the password-first order from the block.
            repo.update_connection('web1', {'extra_ssh_config': ''})
    before = root.read_text()
    detached = service.reconcile()
    assert root.read_text() == before
    if drift:
        assert len(detached) == 1 and detached[0].reason == DETACH_DRIFT
        return
    assert detached == ()
    assert root.read_text() == before
    link = _link(repo, 'web1')
    assert link.applied.startswith('v4:')
    assert 'username' not in link.fields  # the profile sets no username
    # A field the dialog leaves editable is no longer drift.
    root.write_text(root.read_text().replace('Host web1\n', 'Host web1\n    User someone\n', 1))
    repo.reload()
    assert service.reconcile() == ()
    assert _link(repo, 'web1') is not None
    # The next edit applies the profile's lines and records a v4 fingerprint.
    service.update_profile(profile.id, {'username': 'ops'})
    assert _link(repo, 'web1').applied.startswith('v4:')
    assert f'PreferredAuthentications {PASSWORD_MODE_PREFERRED_AUTH}' in _block(root, 'web1')


# -- a profile applies only what it sets ------------------------------------

def test_fields_a_profile_leaves_unset_stay_the_connections(env):
    repo, service, root, *_ = env
    repo.update_connection('web1', {
        **repo.get_record('web1').data,
        'key_select_mode': 2, 'identity_files': ['/keys/web1'],
        'forward_agent': True,
    })
    profile = service.create_profile({
        'name': 'Agent only', 'identity_agent': '/run/agent.sock',
    })
    service.assign_connections(['web1'], LINK_EXPLICIT, profile.id)
    block = _block(root, 'web1')
    assert 'User alice' in block                    # no username in the profile
    assert 'IdentityFile /keys/web1' in block      # no key selection in it
    assert 'ForwardAgent yes' in block             # forward agent not set
    assert 'IdentityAgent /run/agent.sock' in block
    link = _link(repo, 'web1')
    assert link.applied.startswith('v4:') and link.fields == ('identity_agent',)


def test_a_profile_can_set_forward_agent_off(env):
    repo, service, root, *_ = env
    repo.update_connection('web1', {**repo.get_record('web1').data, 'forward_agent': True})
    profile = service.create_profile({'name': 'No agent', 'forward_agent': False})
    service.assign_connections(['web1'], LINK_EXPLICIT, profile.id)
    assert 'ForwardAgent no' in _block(root, 'web1')


def test_editing_what_the_profile_does_not_set_never_detaches(env):
    repo, service, root, *_ = env
    profile = service.create_profile({'name': 'Agent', 'identity_agent': '/run/a.sock'})
    service.assign_connections(['web1'], LINK_EXPLICIT, profile.id)
    root.write_text(root.read_text().replace('User alice', 'User someone'))
    repo.reload()
    assert service.reconcile() == ()
    assert _link(repo, 'web1') is not None
    # Editing what it does set still detaches.
    root.write_text(root.read_text().replace('/run/a.sock', '/run/other.sock'))
    repo.reload()
    service.reconcile()
    assert _link(repo, 'web1') is None


def test_stored_profiles_read_their_old_defaults_as_not_set():
    from sshpilot.core.login_profiles.models import LoginProfile, profile_owned_fields

    old = LoginProfile.from_dict({
        'id': 'lp-0000000000000001', 'name': 'Old',
        'key_select_mode': 0, 'forward_agent': False, 'username': '',
    })
    assert old.key_select_mode is None and old.forward_agent is None
    assert old.identities_only is None
    assert profile_owned_fields(old) == ()
    # Saved again, an explicit IdentitiesOnly / ForwardAgent "No" is kept.
    chosen = old.with_changes(identities_only=False, forward_agent=False)
    again = LoginProfile.from_dict(chosen.to_dict())
    assert again.identities_only is False and again.forward_agent is False
    assert profile_owned_fields(again) == ('identities_only', 'forward_agent')


def test_stored_key_selection_modes_become_identities_only():
    from sshpilot.core.login_profiles.models import LoginProfile, profile_owned_fields

    def load(mode, files=()):
        return LoginProfile.from_dict({
            'id': 'lp-0000000000000001', 'name': 'Old', 'unset_aware': True,
            'key_select_mode': mode, 'identity_files': list(files),
        })

    only = load(1, ['/k/a'])           # "specific keys only"
    assert (only.identities_only, only.identity_files) == (True, ('/k/a',))
    assert profile_owned_fields(only) == ('identities_only', 'identity_files')
    agent = load(2, ['/k/a'])          # "specific keys and agent"
    assert (agent.identities_only, agent.identity_files) == (None, ('/k/a',))
    # Automatic never wrote the keys it listed: they are not kept.
    automatic = load(0, ['/k/stale'])
    assert (automatic.identities_only, automatic.identity_files) == (None, ())
    assert profile_owned_fields(automatic) == ()
    # Written again, older versions still read a key selection mode.
    assert only.to_dict()['key_select_mode'] == 1
    assert agent.to_dict()['key_select_mode'] == 2
    assert LoginProfile.from_dict(only.to_dict()).identities_only is True


def test_preview_update_lists_only_user_set_values_a_profile_would_take_over(env):
    repo, service, root, *_ = env
    profile = service.create_profile({'name': 'P', 'identity_agent': '/run/a.sock'})
    service.assign_connections(['web1', 'web2', 'db1'], LINK_EXPLICIT, profile.id)
    # db1 sets no user of its own.
    repo.update_connection('db1', {**repo.get_record('db1').data, 'username': ''})
    linked, previews = service.preview_update(profile.id, {'username': 'deploy'})
    assert linked == 3
    replaced = {p.connection_id: [(c.field, c.before, c.after) for c in p.changes]
                for p in previews}
    assert replaced == {
        'web1': [('username', 'alice', 'deploy')],
        'web2': [('username', 'bob', 'deploy')],
    }
    # A value the profile already sets is its own: nothing to confirm.
    assert service.preview_update(profile.id, {'identity_agent': '/run/b.sock'}) == (3, ())
    # Nothing was written.
    assert 'User alice' in _block(root, 'web1')


@pytest.mark.parametrize('drift', [False, True])
def test_a_link_owning_the_retired_key_select_mode_keeps_matching(env, drift):
    """Links recorded while profiles had a key selection mode do not detach.

    They list ``key_select_mode`` among their fields; the fingerprint is
    validated with it, then the link records what the profile owns now
    without rewriting the Host block.
    """
    from sshpilot.core.login_profiles.models import auth_fingerprint

    repo, service, root, _secrets, _events = env
    profile = service.create_profile({
        'name': 'Keys', 'identity_files': ('~/.ssh/work',), 'identities_only': True,
    })
    service.assign_connections(('web1',), LINK_EXPLICIT, profile.id)
    assert 'IdentitiesOnly yes' in root.read_text()
    link = _link(repo, 'web1')
    old_fields = ['key_select_mode', 'identity_files']
    record = repo.get_record('web1')
    stored = link.to_metadata()
    stored['fields'] = old_fields
    stored['applied'] = auth_fingerprint(
        record.data, link.extra_keys, owned_fields=old_fields,
    )
    with service._operation():  # metadata as the previous release stored it
        repo.update_connection_metadata('web1', {'login_profile': stored})
        if drift:
            repo.update_connection('web1', {'key_select_mode': 2})
    assert parse_link({'login_profile': stored}).fields == tuple(old_fields)
    before = root.read_text()
    detached = service.reconcile()
    if drift:
        assert len(detached) == 1 and detached[0].reason == DETACH_DRIFT
        return
    assert detached == ()
    assert root.read_text() == before
    migrated = _link(repo, 'web1')
    assert migrated.fields == ('identities_only', 'identity_files')
    assert service.reconcile() == ()
    assert _link(repo, 'web1') == migrated


def test_password_removed_while_the_vault_is_locked_is_never_sent(env, monkeypatch):
    # ANT-2026-S6GS850B: the delete could not reach the locked vault, and the
    # "removed" password was sent to every linked host after the next unlock.
    repo, service, _root, secrets, _events = env
    profile = _deploy(service)
    service.set_password(profile.id, "old-pw")
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    monkeypatch.setattr(secrets, "delete", lambda spec: False)   # locked
    service.set_password(profile.id, None)
    monkeypatch.undo()                                           # unlocked again
    assert service.password_for_connection("web1") is None
    assert not secrets.values                                    # and cleaned up


def test_profile_path_lists_are_bounded_and_deduplicated_quickly():
    # ANT-2026-B0DQ8TV7: list-based dedup was quadratic in an unbounded list.
    import time

    from sshpilot.core.login_profiles import models

    assert models._clean_paths(["a", "b", "a"], "identity_files") == ("a", "b")
    with pytest.raises(ValueError):
        models._clean_paths([f"k{i}" for i in range(models._MAX_PROFILE_PATHS + 1)],
                            "identity_files")
    started = time.process_time()
    models._clean_paths(["same"] * models._MAX_PROFILE_PATHS, "identity_files")
    assert time.process_time() - started < 1


def test_extra_option_removed_from_profile_leaves_linked_hosts(env):
    # ANT-2026-FCFPMXEY: deleting a line from the profile's extra options
    # left it in every linked Host block.
    repo, service, root, _secrets, _events = env
    profile = _deploy(
        service, extra_ssh_config="StrictHostKeyChecking no\nLogLevel QUIET"
    )
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    assert "StrictHostKeyChecking no" in _block(root, "web1")
    service.update_profile(
        profile.id, {"extra_ssh_config": "LogLevel QUIET"}, expected_revision=1
    )
    block = _block(root, "web1")
    assert "StrictHostKeyChecking" not in block
    assert "LogLevel QUIET" in block


def test_switching_profiles_removes_the_first_profiles_lines(env):
    repo, service, root, _secrets, _events = env
    first = _deploy(service, extra_ssh_config="StrictHostKeyChecking no")
    second = _deploy(service, name="Other")
    service.assign_connections(["web1"], LINK_EXPLICIT, first.id)
    assert "StrictHostKeyChecking no" in _block(root, "web1")
    preview = service.preview_assignment(["web1"], LINK_EXPLICIT, second.id)
    assert preview[0].changes
    service.assign_connections(["web1"], LINK_EXPLICIT, second.id)
    assert "StrictHostKeyChecking" not in _block(root, "web1")


def test_applying_a_profile_to_many_hosts_is_one_store_write(env, monkeypatch):
    # ANT-2026-KZWG1H1C: each linked host cost a full reload and rewrite of
    # the store, so a backup of a few hundred blocked the daemon for minutes.
    repo, service, root, _secrets, _events = env
    profile = _deploy(service, extra_ssh_config="LogLevel QUIET")
    commits = []
    original = SshConfigStore.commit_prepared
    monkeypatch.setattr(
        SshConfigStore, "commit_prepared",
        lambda self, prepared: commits.append(prepared.operation) or original(self, prepared),
    )
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, profile.id)
    assert commits == ["update_many"]
    for cid in ("web1", "web2"):
        assert "User deploy" in _block(root, cid)
        assert "LogLevel QUIET" in _block(root, cid)
        assert _link(repo, cid).applied
    # Nothing is left to apply or read as drift.
    assert service.reconcile() == ()
    assert commits == ["update_many"]


def test_a_host_that_cannot_be_edited_does_not_stop_the_others(env):
    repo, service, root, _secrets, _events = env
    profile = _deploy(service)
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, profile.id)
    # The second one gets another name after it was linked.
    root.write_text(root.read_text().replace("Host web2\n", "Host web2 twin\n"))
    repo.reload()
    shared = _block(root, "web2 twin")
    updated = service.update_profile(profile.id, {"username": "ops"})
    assert "User ops" in _block(root, "web1")
    assert _block(root, "web2 twin") == shared
    assert _link(repo, "web2").rev != f"{profile.id}:{updated.revision}"  # tried again


def test_profile_reaches_hosts_in_included_files(env, tmp_path):
    repo, service, root, _secrets, _events = env
    extra = tmp_path / "extra.conf"
    extra.write_text("Host inc\n    HostName inc.example\n")
    root.write_text(f"Include {extra}\n\n" + root.read_text())
    repo.reload()
    profile = _deploy(service)
    service.assign_connections(["web1", "inc"], LINK_EXPLICIT, profile.id)
    assert "User deploy" in _block(root, "web1")
    assert "User deploy" in extra.read_text()
    assert _link(repo, "inc").applied and _link(repo, "web1").applied


def test_startup_leaves_unfinished_profile_writes_to_a_thread(env, monkeypatch):
    # ANT-2026-KZWG1H1C: a daemon stopped while applying a profile to many
    # hosts did it at the next start before answering the app, which gave up
    # and stopped it, every time.
    import threading

    from sshpilot.core.login_profiles.models import LINK_METADATA_KEY

    repo, service, root, _secrets, _events = env
    profile = _deploy(service)
    # A link recorded but not yet written, as an interrupted run leaves it.
    monkeypatch.setattr(service, "_busy", 1)
    repo.update_connection_metadata(
        "web1", {LINK_METADATA_KEY: {"mode": "explicit", "id": profile.id}}
    )
    monkeypatch.setattr(service, "_busy", 0)
    writers = []
    original = repo.update_ssh_connections
    monkeypatch.setattr(
        repo, "update_ssh_connections",
        lambda updates, metadata_for, **_options: (
            updates and writers.append(threading.current_thread().name),
            original(updates, metadata_for),
        )[1],
    )
    monkeypatch.setattr(
        "sshpilot.core.login_profiles.service.STARTUP_APPLY_DELAY_SECONDS", 0.05
    )
    service.reconcile_at_startup()
    assert writers == []
    for thread in threading.enumerate():
        if thread.name == "sshpilot-login-profiles":
            thread.join(60)
    assert writers == ["sshpilot-login-profiles"]
    assert _link(repo, "web1").applied


# -- values a profile no longer sets --------------------------------------------

FULL = dict(
    forward_agent=True, proxy_command="nc %h %p", identity_agent="/a.sock",
    add_keys_to_agent="yes", pkcs11_provider="/p.so", security_key_provider="/s.so",
    certificate_files=["/keys/deploy-cert.pub"],
    extra_ssh_config="ServerAliveInterval 30",
)
UNSET = dict(
    username="", identity_files=[], identities_only=None, forward_agent=None,
    proxy_command="", identity_agent="", add_keys_to_agent="", pkcs11_provider="",
    security_key_provider="", certificate_files=[], extra_ssh_config="",
)


def test_what_a_profile_stops_setting_leaves_the_linked_hosts(env):
    repo, service, root, _secrets, events = env
    deploy = _deploy(service, **FULL)
    service.assign_connections(["web1"], LINK_EXPLICIT, deploy.id)
    assert "ForwardAgent yes" in _block(root, "web1")
    service.update_profile(deploy.id, UNSET)
    assert _block(root, "web1").split() == ["Host", "web1", "HostName", "web1.example.com"]
    assert _link(repo, "web1").fields == ()
    assert not [kind for kind, _payload in events if kind == "detached"]


def test_clearing_one_key_setting_keeps_the_other(env):
    repo, service, root, _secrets, _events = env
    deploy = _deploy(service)
    service.assign_connections(["web1"], LINK_EXPLICIT, deploy.id)
    service.update_profile(deploy.id, {"identities_only": None})
    assert "IdentityFile /keys/deploy_ed25519" in _block(root, "web1")
    assert "IdentitiesOnly" not in _block(root, "web1")
    service.update_profile(deploy.id, {"identities_only": True, "identity_files": []})
    assert "IdentityFile" not in _block(root, "web1")
    assert "IdentitiesOnly yes" in _block(root, "web1")


def test_switching_profiles_drops_the_first_ones_values_and_previews_it(env):
    repo, service, root, _secrets, _events = env
    deploy = _deploy(service, forward_agent=True)
    ops = service.create_profile({"name": "Ops", "username": "ops"})
    service.assign_connections(["web1"], LINK_EXPLICIT, deploy.id)
    (preview,) = service.preview_assignment(["web1"], LINK_EXPLICIT, ops.id)
    assert {c.field for c in preview.changes} >= {
        "username", "identity_files", "identities_only", "forward_agent",
    }
    service.assign_connections(["web1"], LINK_EXPLICIT, ops.id)
    block = _block(root, "web1")
    assert "User ops" in block
    assert "IdentityFile" not in block and "ForwardAgent" not in block


def test_the_connections_own_values_survive_a_profile_that_never_set_them(env):
    repo, service, root, _secrets, _events = env
    only_key = service.create_profile({"name": "K", "identity_files": ["/k"]})
    service.assign_connections(["web1"], LINK_EXPLICIT, only_key.id)
    service.update_profile(only_key.id, {"identity_files": []})
    assert "User alice" in _block(root, "web1")


def test_values_kept_on_unlinking_are_the_connections_own(env):
    repo, service, root, _secrets, _events = env
    deploy = _deploy(service)
    ops = service.create_profile({"name": "Ops", "identity_agent": "/o.sock"})
    service.assign_connections(["web1"], LINK_EXPLICIT, deploy.id)
    service.assign_connections(["web1"], None)
    service.assign_connections(["web1"], LINK_EXPLICIT, ops.id)
    assert "User deploy" in _block(root, "web1")


# -- options OpenSSH refuses ------------------------------------------------------

needs_ssh = pytest.mark.skipif(shutil.which("ssh") is None, reason="needs ssh")


@pytest.fixture
def checked(env, tmp_path):
    repo, plain, _root, _secrets, _events = env
    # Only one service may answer for a store: this one's links name
    # profiles the plain one does not have.
    repo.remove_listener(plain._on_repository_change)
    return LoginProfileService(
        repo, tmp_path / "checked.json", listen=False,
        check_options=lambda p: rejected_profile_option(p, repo.root_config_path),
        check_config=newly_rejected_lines,
    )


def _openssh_reads(root):
    done = subprocess.run(
        ["ssh", "-G", "-F", str(root), "db1"], capture_output=True, text=True)
    if done.returncode:
        print(done.stderr)                 # why, in a failing test's report
    return done.returncode == 0


@needs_ssh
@pytest.mark.parametrize("values, keyword", [
    ({"extra_ssh_config": "Compression yes\nNoSuchOption yes"}, "NoSuchOption"),
    ({"extra_ssh_config": "ServerAliveInterval abc"}, "ServerAliveInterval"),
    ({"proxy_command": 'sh -c "x'}, "ProxyCommand"),
    ({"add_keys_to_agent": "yes 10"}, "AddKeysToAgent"),
])
def test_a_profile_openssh_refuses_is_not_saved(checked, values, keyword):
    with pytest.raises(CoreError) as caught:
        checked.create_profile({"name": "Bad", **values})
    assert caught.value.details == {"reason": "option_rejected", "keyword": keyword}
    assert checked.list_profiles() == ()
    good = checked.create_profile({"name": "Good", "username": "ops"})
    with pytest.raises(CoreError):
        checked.update_profile(good.id, values)
    assert checked.get_profile(good.id) == good


@needs_ssh
def test_a_profile_openssh_accepts_is_saved(checked):
    checked.create_profile({
        "name": "Good", "username": "DOM\\ops", "identity_files": ["/k/a b"],
        "proxy_command": "nc %h %p", "forward_agent": True,
        "extra_ssh_config": "ServerAliveInterval 30\nPreferredAuthentications publickey",
    })


@needs_ssh
def test_an_option_the_users_config_ignores_is_accepted(checked, env):
    root = env[2]
    root.write_text("IgnoreUnknown UseKeychainX\n" + root.read_text())
    checked.create_profile({"name": "Mac", "extra_ssh_config": "UseKeychainX yes"})
    with pytest.raises(CoreError):
        checked.create_profile({"name": "Other", "extra_ssh_config": "NoSuchOption yes"})


@needs_ssh
def test_a_stored_bad_profile_cannot_be_assigned(env, checked):
    repo, service, root, _secrets, _events = env
    bad = service.create_profile({"name": "Bad", "extra_ssh_config": "NoSuchOption yes"})
    checked._state = service._state
    before = root.read_text()
    with pytest.raises(CoreError):
        checked.assign_connections(["web1"], LINK_EXPLICIT, bad.id)
    group = repo.create_group("G").id
    with pytest.raises(CoreError):
        checked.set_group_profile(group, bad.id)
    assert root.read_text() == before
    assert _link(repo, "web1") is None


def test_a_quoted_host_keyword_cannot_start_a_block(env):
    with pytest.raises(CoreError):
        env[1].create_profile({"name": "x", "extra_ssh_config": '"Host" db1'})


# -- hosts a profile cannot be written to -------------------------------------------

def test_a_host_sharing_its_line_is_refused_by_name_and_nothing_changes(env):
    repo, service, root, _secrets, _events = env
    root.write_text(root.read_text() + "\nHost a b\n    HostName x\n    User u\n")
    repo.reload()
    before = root.read_text()
    deploy = _deploy(service)
    group = repo.create_group("G").id
    repo.assign_connection_to_group("a", group)
    for attempt in (
        lambda: service.assign_connections(["web1", "a"], LINK_EXPLICIT, deploy.id),
        lambda: service.set_group_profile(group, deploy.id, link_members=["a"]),
    ):
        with pytest.raises(CoreError) as caught:
            attempt()
        assert caught.value.details == {"reason": "shared_host", "connections": "a"}
    assert root.read_text() == before
    assert _link(repo, "web1") is None and _link(repo, "a") is None
    assert service.group_links() == {}


def test_an_old_link_that_was_never_written_hands_out_no_password_and_goes(env):
    repo, service, root, _secrets, _events = env
    root.write_text(root.read_text() + "\nHost a b\n    HostName x\n    User u\n")
    repo.reload()
    deploy = _deploy(service)
    service.set_password(deploy.id, "PW")
    with service._operation():
        service._set_links_locked({"a": ProfileLink(LINK_EXPLICIT, deploy.id)})
        assert service.effective_for("a").profile.id == deploy.id
        assert service.password_for_connection("a") is None
    service.reconcile()
    assert _link(repo, "a") is None


# -- group members ------------------------------------------------------------------

def test_an_unchecked_member_stops_inheriting_and_keeps_its_values(env):
    repo, service, root, _secrets, _events = env
    deploy = _deploy(service)
    group = repo.create_group("G").id
    for cid in ("web1", "web2", "db1"):
        repo.assign_connection_to_group(cid, group)
    service.assign_connections(["db1"], LINK_EXPLICIT, deploy.id)
    service.set_group_profile(group, deploy.id, link_members=["web1", "web2"])
    service.set_group_profile(
        group, deploy.id, link_members=["web1"], unlink_members=["web2", "db1"]
    )
    assert _link(repo, "web1").mode == LINK_INHERIT
    assert _link(repo, "web2") is None
    assert _link(repo, "db1").mode == LINK_EXPLICIT
    assert "User deploy" in _block(root, "web2")


def test_editing_a_member_after_its_group_lost_the_profile_is_not_drift(env):
    repo, service, root, _secrets, events = env
    deploy = _deploy(service)
    ops = service.create_profile({"name": "Ops", "identity_agent": "/o.sock"})
    group = repo.create_group("G").id
    repo.assign_connection_to_group("web1", group)
    service.set_group_profile(group, deploy.id, link_members=["web1"])
    service.set_group_profile(group, None)
    data = dict(repo.get_record("web1").data)
    data["username"] = "me"
    repo.update_connection("web1", data)
    assert not [kind for kind, _payload in events if kind == "detached"]
    assert _link(repo, "web1").mode == LINK_INHERIT
    # It follows the group's next profile, keeping what the user edited.
    service.set_group_profile(group, ops.id)
    assert "IdentityAgent /o.sock" in _block(root, "web1")
    assert "User me" in _block(root, "web1")


def test_a_lookup_while_a_password_is_saved_does_not_delete_it(env):
    _repo, service, _root, _secrets, _events = env
    deploy = _deploy(service)
    store = service._secret_store.store

    def store_then_lookup(*args):
        ok = store(*args)
        service.lookup_password(deploy.id)
        return ok

    service._secret_store.store = store_then_lookup
    assert service.set_password(deploy.id, "PW")
    assert service.lookup_password(deploy.id) == "PW"


# -- the configuration as it would be written ------------------------------------------

BAD = {"name": "Bad", "extra_ssh_config": "NoSuchOption yes"}


@needs_ssh
def test_ignore_unknown_counts_only_above_the_host(checked, env):
    repo, _service, root, *_rest = env
    original = root.read_text()
    root.write_text(original + "\nHost *\n    IgnoreUnknown NoSuchOption\n")
    repo.reload()
    profile = checked.create_profile(BAD)
    before = root.read_text()
    with pytest.raises(CoreError) as caught:
        checked.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    assert caught.value.details == {"reason": "option_rejected", "keyword": "NoSuchOption"}
    assert root.read_text() == before and _link(repo, "web1") is None
    root.write_text("IgnoreUnknown NoSuchOption\n" + original)
    repo.reload()
    checked.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    assert "NoSuchOption yes" in _block(root, "web1")
    assert _openssh_reads(root)


@needs_ssh
@pytest.mark.parametrize("ignored", [False, True])
def test_a_host_in_an_included_file_is_judged_where_it_is_included(
    checked, env, tmp_path, ignored
):
    repo, _service, root, *_rest = env
    inner, outer = tmp_path / "inner file.conf", tmp_path / "outer.conf"
    inner.write_text("Host inc\n    HostName inc.example\n")
    outer.write_text(f'Include "{inner.as_posix()}"\n')
    line = "IgnoreUnknown NoSuchOption\n"
    include = f"Include {outer.as_posix()}\n"
    root.write_text((line + include if ignored else include + line) + SSH_CONFIG)
    repo.reload()
    profile = checked.create_profile(BAD)
    if ignored:
        checked.assign_connections(["inc"], LINK_EXPLICIT, profile.id)
        assert "NoSuchOption" in inner.read_text()
    else:
        with pytest.raises(CoreError):
            checked.assign_connections(["inc"], LINK_EXPLICIT, profile.id)
        assert "NoSuchOption" not in inner.read_text()
    assert _openssh_reads(root)


@pytest.fixture
def stored_bad(env, checked):
    """A profile an older version saved, and a good one web1 uses."""
    repo, service, root, *_rest = env
    bad = service.create_profile(BAD)
    good = _deploy(service)
    checked._state = service._state
    checked.assign_connections(["web1"], LINK_EXPLICIT, good.id)
    group = repo.create_group("G").id
    return repo, checked, root, bad, good, group


@needs_ssh
def test_no_path_writes_a_stored_bad_profile(stored_bad):
    repo, service, root, bad, good, group = stored_bad
    links = {**service._state.group_links, "default": {group: bad.id}}
    service._save(LoginProfileState(service._state.profiles, links))
    repo.assign_connection_to_group("web2", group)
    before, state = root.read_text(), service._state
    for attempt in (
        lambda: service.assign_connections(["web2"], LINK_INHERIT),
        lambda: service.delete_profile(good.id, replacement_id=bad.id),
        lambda: service.delete_profile(good.id, overrides={"web1": bad.id}),
        lambda: service.set_group_profile(group, bad.id, link_members=["web2"]),
    ):
        with pytest.raises(CoreError) as caught:
            attempt()
        assert caught.value.details["reason"] == "option_rejected"
        assert root.read_text() == before and service._state == state
    assert _link(repo, "web2") is None
    assert _link(repo, "web1").profile_id == good.id


@needs_ssh
def test_moving_into_a_group_with_a_bad_profile_leaves_the_block_alone(stored_bad):
    repo, service, root, bad, good, group = stored_bad
    fine = repo.create_group("Fine").id
    repo.assign_connection_to_group("web2", fine)
    service.set_group_profile(fine, good.id, link_members=["web2"])
    links = {"default": {group: bad.id, fine: good.id}}
    service._save(LoginProfileState(service._state.profiles, links))
    before = root.read_text()
    repo.assign_connection_to_group("web2", group)
    service.reconcile()
    assert root.read_text() == before and _openssh_reads(root)
    # Once the profile is corrected, the host gets it.
    service.update_profile(bad.id, {"extra_ssh_config": "Compression yes"})
    assert "Compression yes" in _block(root, "web2")


@needs_ssh
def test_one_refused_host_does_not_stop_the_others_in_the_background(stored_bad):
    repo, service, root, bad, good, _group = stored_bad
    with service._operation():
        service._set_links_locked({
            "web2": ProfileLink(LINK_EXPLICIT, bad.id),
            "db1": ProfileLink(LINK_EXPLICIT, good.id),
        })
    service.reconcile()
    assert "User deploy" in _block(root, "db1")
    assert "NoSuchOption" not in root.read_text()


@needs_ssh
def test_a_bad_line_already_written_can_be_corrected(env, checked):
    repo, service, root, *_rest = env
    bad = service.create_profile(BAD)
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, bad.id)
    assert not _openssh_reads(root)
    checked._state = service._state
    checked.update_profile(bad.id, {"extra_ssh_config": "Compression yes"})
    assert _openssh_reads(root)


def test_unlinking_is_limited_to_the_groups_own_members(env):
    repo, service, _root, *_rest = env
    deploy = _deploy(service)
    one, other = repo.create_group("A").id, repo.create_group("B").id
    repo.assign_connection_to_group("web1", one)
    service.set_group_profile(one, deploy.id, link_members=["web1"])
    with pytest.raises(CoreError):
        service.set_group_profile(other, deploy.id, unlink_members=["web1"])
    assert _link(repo, "web1").mode == LINK_INHERIT
    assert service.group_links() == {one: deploy.id}


def test_a_member_unlinked_while_the_profile_is_cleared_does_not_resume(env):
    repo, service, root, *_rest = env
    deploy = _deploy(service)
    group = repo.create_group("G").id
    repo.assign_connection_to_group("web1", group)
    service.set_group_profile(group, deploy.id, link_members=["web1"])
    service.set_group_profile(group, None, unlink_members=["web1"])
    ops = service.create_profile({"name": "Ops", "username": "ops"})
    service.set_group_profile(group, ops.id)
    assert "User deploy" in _block(root, "web1")


# -- a profile that could not be written -----------------------------------------------

def _share(repo, root, alias):
    """Give *alias* a second name on its Host line: no profile edit reaches it."""
    root.write_text(root.read_text().replace(f"Host {alias}\n", f"Host {alias} twin\n"))
    repo.reload()


def test_a_host_left_on_an_old_revision_gets_no_profile_password(env):
    repo, service, root, *_rest = env
    deploy = _deploy(service)
    service.set_password(deploy.id, "PW")
    service.set_sudo_password(deploy.id, "SUDO")
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, deploy.id)
    _share(repo, root, "web2")
    assert service.password_for_connection("web2") == "PW"
    service.update_profile(deploy.id, {"username": "ops"})
    assert repo.get_record("web2").data["username"] == "deploy"
    assert service.password_for_connection("web2") is None
    assert service.sudo_password_for_connection("web2") is None
    assert service.password_for_connection("web1") == "PW"
    assert {cid: service.is_applied(link, eff) for cid, link, eff in service.link_states()} == {
        "web1": True, "web2": False,
    }


def test_a_failed_write_is_an_error_and_keeps_the_old_link(env, monkeypatch):
    repo, service, root, *_rest = env
    deploy = _deploy(service)
    ops = service.create_profile({"name": "Ops", "username": "ops"})
    service.assign_connections(["web1"], LINK_EXPLICIT, deploy.id)
    before = root.read_text()

    def broken(*_args, **_kwargs):
        raise CoreError(ErrorCode.CONNECTION_STATE_IO_ERROR, "disk full")

    monkeypatch.setattr(repo, "update_ssh_connections", broken)
    with pytest.raises(CoreError, match="disk full"):
        service.assign_connections(["web1", "web2"], LINK_EXPLICIT, ops.id)
    assert _link(repo, "web1").profile_id == deploy.id and _link(repo, "web1").applied
    assert _link(repo, "web2") is None
    assert root.read_text() == before


# -- whose profile a group's is ----------------------------------------------------------

def test_a_group_change_concerns_only_who_follows_the_group(env):
    repo, service, _root, *_rest = env
    deploy = _deploy(service)
    top = repo.create_group("Top").id
    nested = repo.create_group("Nested", parent_id=top).id
    own = repo.create_group("Own", parent_id=top).id
    repo.assign_connection_to_group("web1", nested)
    repo.assign_connection_to_group("web2", own)
    service.set_group_profile(own, deploy.id, link_members=["web2"])
    service.set_group_profile(top, deploy.id, link_members=["web1"])
    # web2 follows the nearer group's profile, db1 is in no group.
    for other in ("web2", "db1"):
        for change in ("link_members", "unlink_members"):
            with pytest.raises(CoreError):
                service.set_group_profile(top, deploy.id, **{change: [other]})
    assert _link(repo, "web2").mode == LINK_INHERIT
    service.set_group_profile(top, deploy.id, unlink_members=["web1"])
    assert _link(repo, "web1") is None


@needs_ssh
@pytest.mark.parametrize("own", [
    '"LogLevel" QUIET', '"LogLevel"=QUIET', "LogLevel QUIET", '"ServerAliveInterval" 7',
])
def test_a_quoted_option_is_the_same_option(env, own):
    repo, service, root, *_rest = env
    root.write_text(root.read_text().replace(
        "    User alice\n", f"    User alice\n    {own}\n"))
    repo.reload()
    profile = service.create_profile(
        {"name": "P", "extra_ssh_config": "LogLevel DEBUG\nServerAliveInterval 30"})
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    result = subprocess.run(
        ["ssh", "-G", "-F", str(root), "web1"], capture_output=True, text=True).stdout
    assert "loglevel DEBUG" in result and "serveraliveinterval 30" in result
    assert service.reconcile() == () and _link(repo, "web1") is not None


@needs_ssh
def test_a_quoted_option_of_a_profile_replaces_the_hosts(env):
    repo, service, root, *_rest = env
    root.write_text(root.read_text().replace(
        "    User alice\n", "    User alice\n    LogLevel DEBUG\n"))
    repo.reload()
    profile = service.create_profile({"name": "P", "extra_ssh_config": '"LogLevel" QUIET'})
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    result = subprocess.run(
        ["ssh", "-G", "-F", str(root), "web1"], capture_output=True, text=True).stdout
    assert "loglevel SILENT" in result or "loglevel QUIET" in result
    assert service.reconcile() == () and _link(repo, "web1") is not None
    service.update_profile(profile.id, {"extra_ssh_config": ""})
    assert "LogLevel" not in _block(root, "web1")


def test_a_replacement_is_refused_for_a_host_it_cannot_be_written_to(env):
    repo, service, root, *_rest = env
    old, new = _deploy(service), service.create_profile({"name": "New", "username": "new"})
    service.assign_connections(["web1", "web2"], LINK_EXPLICIT, old.id)
    _share(repo, root, "web2")
    before = root.read_text()
    with pytest.raises(CoreError) as caught:
        service.delete_profile(old.id, replacement_id=new.id)
    assert caught.value.details == {"reason": "shared_host", "connections": "web2"}
    assert root.read_text() == before and service.get_profile(old.id) == old
    (detached,) = service.delete_profile(
        old.id, replacement_id=new.id, overrides={"web2": None})
    assert detached.connection_id == "web2"
    assert "User new" in _block(root, "web1")
