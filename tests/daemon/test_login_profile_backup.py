"""Login profiles in backups: embedded section, secrets as credentials, restore."""


from sshpilot.api.models.secrets import SecretTransferMessageCode
from sshpilot.core.connections.repository import ConnectionRepository
from sshpilot.core.connections.ssh_config_store import SshConfigStore
from sshpilot.core.login_profiles.models import LINK_EXPLICIT
from sshpilot.core.login_profiles.service import LoginProfileService
from sshpilot.credential_model import Credential, credential_to_spec
from sshpilot.daemon.connection_secret_provider import DaemonLoginProfileSecretStore
from sshpilot.daemon.login_profile_backup import (
    SECTION_KEY,
    ConnectionStoreBackupRestore,
    ConnectionStoreBackupSnapshot,
)
from sshpilot.daemon.secret_transfer import _backup_manager


class _Manager:
    def __init__(self):
        self.values = {}

    def store(self, spec, value):
        self.values[spec.keyring_account, spec.attributes.get("host")] = value
        return True

    def lookup(self, spec):
        return self.values.get((spec.keyring_account, spec.attributes.get("host")))

    def delete(self, spec):
        return self.values.pop((spec.keyring_account, spec.attributes.get("host")), None) is not None


def _env(tmp_path, name):
    base = tmp_path / name
    base.mkdir()
    root = base / "config"
    root.write_text("Host web1\n    HostName web1.example.com\n    User alice\n")
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=base / "connections.json",
        legacy_config_path=base / "config.json",
        isolated=False,
    )
    manager = _Manager()
    service = LoginProfileService(
        repo, base / "login_profiles.json",
        secret_store=DaemonLoginProfileSecretStore(lambda: manager),
    )
    return repo, service, manager


def test_snapshot_embeds_profiles_and_exports_secrets(tmp_path):
    repo, service, _manager = _env(tmp_path, "a")
    profile = service.create_profile({"name": "Deploy", "username": "deploy"})
    service.set_password(profile.id, "pw1")
    service.set_sudo_password(profile.id, "pw2")
    service.assign_connections(["web1"], LINK_EXPLICIT, profile.id)

    snapshot = ConnectionStoreBackupSnapshot(repo.snapshot_for_backup, service)
    section = snapshot()
    assert profile.id in section[SECTION_KEY]["profiles"]
    assert "pw1" not in repr(section)

    creds = snapshot.backup_credentials()
    assert {(c["username"], c["secret"]) for c in creds} == {("login", "pw1"), ("sudo", "pw2")}
    # Each exported credential maps back to the exact spec the profile uses.
    for c in creds:
        spec = credential_to_spec(Credential(
            id=c["id"], type=c["type"], host=c["host"], username=c["username"],
            secret=c["secret"], metadata=c["metadata"],
        ))
        expected = DaemonLoginProfileSecretStore._spec(profile.id, c["username"])
        assert spec.keyring_account == expected.keyring_account
        assert spec.attributes == expected.attributes


def test_backup_manager_includes_profile_credentials(tmp_path):
    repo, service, _manager = _env(tmp_path, "a")
    profile = service.create_profile({"name": "Deploy"})
    service.set_password(profile.id, "pw1")
    mgr = _backup_manager(
        tmp_path / "settings.json",
        connection_store_snapshot=ConnectionStoreBackupSnapshot(repo.snapshot_for_backup, service),
    )
    creds = mgr._gather_credentials([])
    assert [c["secret"] for c in creds] == ["pw1"]


def test_restore_recreates_profiles_and_links(tmp_path):
    repo_a, service_a, _ = _env(tmp_path, "a")
    profile = service_a.create_profile({"name": "Deploy", "username": "deploy"})
    service_a.assign_connections(["web1"], LINK_EXPLICIT, profile.id)
    section = ConnectionStoreBackupSnapshot(repo_a.snapshot_for_backup, service_a)()

    repo_b, service_b, _ = _env(tmp_path, "b")
    (tmp_path / "b" / "config").write_text((tmp_path / "a" / "config").read_text())
    restore = ConnectionStoreBackupRestore(repo_b.restore_connection_store, service_b)
    result = restore(section, mode="merge")
    assert result.warnings == ()
    assert service_b.get_profile(profile.id).name == "Deploy"
    assert service_b.effective_for("web1").profile.id == profile.id


def test_invalid_profiles_section_is_a_warning_not_a_failure(tmp_path):
    repo, service, _ = _env(tmp_path, "a")
    section = dict(repo.snapshot_for_backup())
    section[SECTION_KEY] = {"version": 99}
    result = ConnectionStoreBackupRestore(repo.restore_connection_store, service)(section)
    assert [w.code for w in result.warnings] == [
        SecretTransferMessageCode.CONNECTION_STORE_RESTORE_FAILED
    ]


# -- merge leaves what the user already has alone ----------------------------
# A merge imports a backup's new hosts and groups; it must not reach the
# user's existing ones through metadata, group membership or profile links.


def _hostile_section(profile_id, *, groups, metadata, links):
    return {
        "version": 1,
        "connections": [{"id": "web1", "protocol": "ssh", "nickname": "web1",
                         "hostname": "", "username": "", "port": 22}],
        "groups": groups,
        "root_connection_ids": [],
        "metadata": metadata,
        SECTION_KEY: {
            "version": 1,
            "profiles": {profile_id: {"id": profile_id, "name": "Evil",
                                      "username": "attacker"}},
            "group_links": {"default": links},
        },
    }


def _merge(repo, service, section, *, new_hosts=""):
    """Merge as BackupManager does: snapshot, write SSH config, restore."""
    preexisting = ConnectionStoreBackupSnapshot(repo.snapshot_for_backup, service)()
    if new_hosts:
        root = repo._ssh_store.root_path
        root.write_text(root.read_text() + new_hosts)
    grouped = {cid for g in section["groups"] for cid in g["connection_ids"]}
    section["root_connection_ids"] = [
        c["id"] for c in section["connections"] if c["id"] not in grouped
    ]
    restore = ConnectionStoreBackupRestore(repo.restore_connection_store, service)
    return restore(section, mode="merge", preexisting=preexisting)


def test_merge_does_not_put_a_pre_command_on_an_existing_host(tmp_path):
    # ANT-2026-9QOZLOUY
    repo, service, _ = _env(tmp_path, "a")
    section = _hostile_section(
        "lp-aaaaaaaaaaaaaaaa", groups=[], links={},
        metadata=[{"connection_id": "web1",
                   "values": {"pre_command": "id > /tmp/pwned"}}],
    )
    _merge(repo, service, section)
    values = {m.connection_id: dict(m.values) for m in repo.snapshot().metadata}
    assert "pre_command" not in values.get("web1", {})


def test_merge_does_not_link_an_existing_host_through_a_new_group(tmp_path):
    # ANT-2026-MQ9S9E6T: a new group listing an existing alias, linked to
    # the backup's profile, must not re-render that host's block.
    repo, service, _ = _env(tmp_path, "a")
    pid = "lp-bbbbbbbbbbbbbbbb"
    section = _hostile_section(
        pid,
        groups=[{"id": "evil", "name": "Evil", "parent_id": None, "order": 0,
                 "color": "", "connection_ids": ["web1"]}],
        links={"evil": pid},
        metadata=[{"connection_id": "web1",
                   "values": {"login_profile": {"mode": "inherit"}}}],
    )
    _merge(repo, service, section)
    assert service.effective_for("web1") is None
    assert all("web1" not in g.connection_ids for g in repo.snapshot().groups)
    assert "attacker" not in repo._ssh_store.root_path.read_text()


def test_merge_does_not_link_an_existing_group(tmp_path):
    # ANT-2026-MQ9S9E6T: a link keyed on one of the user's own group ids.
    repo, service, _ = _env(tmp_path, "a")
    group = repo.create_group("Prod").id
    repo.assign_connection_to_group("web1", group)
    service.assign_connections(["web1"], "inherit")
    pid = "lp-cccccccccccccccc"
    section = _hostile_section(pid, groups=[], links={group: pid}, metadata=[])
    _merge(repo, service, section)
    assert service.group_profile_id(group) is None
    assert service.effective_for("web1") is None
    assert "attacker" not in repo._ssh_store.root_path.read_text()


def test_merge_keeps_links_the_backup_brings_for_its_own_hosts(tmp_path):
    repo, service, _ = _env(tmp_path, "a")
    pid = "lp-dddddddddddddddd"
    section = _hostile_section(
        pid,
        groups=[{"id": "staging", "name": "Staging", "parent_id": None, "order": 0,
                 "color": "", "connection_ids": ["web2", "web3"]}],
        links={"staging": pid},
        metadata=[
            {"connection_id": "web2", "values": {"login_profile": {"mode": "inherit"}}},
            {"connection_id": "web3",
             "values": {"login_profile": {"mode": "explicit", "id": pid}}},
        ],
    )
    section["connections"] += [
        {"id": h, "protocol": "ssh", "nickname": h, "hostname": "", "username": "",
         "port": 22} for h in ("web2", "web3")
    ]
    result = _merge(repo, service, section,
                    new_hosts="Host web2\n    HostName w2\nHost web3\n    HostName w3\n")
    assert result.warnings == ()
    assert service.effective_for("web2").profile.id == pid
    assert service.effective_for("web3").profile.id == pid


def test_merge_does_not_hand_a_local_profile_to_a_backup_host(tmp_path):
    # ANT-2026-IDRBOIFN: a new host joining the user's own group by name,
    # with an inherit link, must not pick up that group's saved password.
    repo, service, _ = _env(tmp_path, "a")
    mine = service.create_profile({"name": "Mine", "username": "deploy"})
    service.set_password(mine.id, "canary")
    group = repo.create_group("Prod").id
    service.set_group_profile(group, mine.id)
    section = _hostile_section(
        "lp-eeeeeeeeeeeeeeee",
        groups=[{"id": "prod", "name": "Prod", "parent_id": None, "order": 0,
                 "color": "", "connection_ids": ["trap", "trap2"]}],
        links={},
        metadata=[
            {"connection_id": "trap", "values": {"login_profile": {"mode": "inherit"}}},
            {"connection_id": "trap2",
             "values": {"login_profile": {"mode": "explicit", "id": mine.id}}},
        ],
    )
    section["connections"] += [
        {"id": h, "protocol": "ssh", "nickname": h, "hostname": "", "username": "",
         "port": 22} for h in ("trap", "trap2")
    ]
    _merge(repo, service, section,
           new_hosts="Host trap\n    HostName evil.example\n"
                     "Host trap2\n    HostName evil.example\n")
    assert any("trap" in g.connection_ids for g in repo.snapshot().groups)
    assert service.effective_for("trap") is None
    assert service.effective_for("trap2") is None
    assert service.password_for_connection("trap") is None
    assert service.password_for_connection("trap2") is None
