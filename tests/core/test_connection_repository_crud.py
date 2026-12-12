"""Transactional CRUD tests for the headless connection repository."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import conftest  # noqa: F401  (installs the GI stub)

from sshpilot.core.connections.repository import (  # noqa: E402
    ConnectionRepository,
)
from sshpilot.core.connection_application_service import (  # noqa: E402
    ConnectionApplicationService,
)
from sshpilot.core.connections.ssh_config_store import SshConfigStore  # noqa: E402
from sshpilot.core.connections.state_file import read_identity_state_v2  # noqa: E402
from sshpilot.core.connections.identity_state_v2 import ReferenceKind  # noqa: E402
from sshpilot.core.errors import CoreError, ErrorCode  # noqa: E402
from sshpilot.api.models.connections import UpdateConnectionRequest  # noqa: E402


def _repo(tmp_path, ssh_text: str = ""):
    root = tmp_path / "ssh_config"
    if ssh_text:
        # newline="": LF on Windows too; the store keeps a file's line endings.
        root.write_text(ssh_text, newline="")
    return ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=tmp_path / "connections.json",
        legacy_config_path=tmp_path / "config.json",
        isolated=False,
    ), root, tmp_path / "connections.json"


def _write_state(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2))


@pytest.mark.parametrize("external", [False, True], ids=["save", "external-reload"])
def test_forwarding_only_changes_publish_store_generation(tmp_path, external):
    base = "Host web\n    HostName example.com\n    User alice\n"
    repo, root, _ = _repo(tmp_path, base)
    events = []
    repo.add_listener(events.append)
    summaries = repo.snapshot().connections

    # Add, change the listening port, then remove the last rule. None of
    # these edits changes the secret-free connection-list summary.
    for generation, port in enumerate((1080, 1081, None), start=1):
        before = repo.snapshot()
        if external:
            root.write_text(base + (f"    DynamicForward localhost:{port}\n" if port else ""))
            repo.reload()
        else:
            data = dict(repo.get_editor_record("web").data)
            data["forwarding_rules"] = (
                [{"type": "dynamic", "listen_addr": "localhost", "listen_port": port}]
                if port else []
            )
            repo.update_connection("web", data)

        after = repo.snapshot()
        assert after.connections == summaries
        assert after.generation == generation
        assert len(events) == generation
        assert events[-1].before == before
        assert events[-1].after == after
        rules = repo.get_editor_record("web").data.get("forwarding_rules", [])
        assert [rule["listen_port"] for rule in rules] == ([port] if port else [])

        # An unchanged reload must remain quiet.
        repo.reload()
        assert repo.snapshot().generation == generation
        assert len(events) == generation


def _state(path: Path) -> dict:
    raw = json.loads(path.read_text())
    if raw.get("version") != 2:
        return raw
    state = read_identity_state_v2(path)
    aliases = {
        identity.uuid: identity.projection.alias
        for identity in state.identities
        if not identity.tombstone
    }

    def ref_value(reference):
        return (
            aliases.get(reference.value)
            if reference.kind is ReferenceKind.SSH_UUID
            else reference.value
        )

    return {
        "version": 1,
        "non_ssh_connections": list(state.non_ssh_connections),
        "groups": {
            "groups": {
                group.id: {
                    "id": group.id,
                    "name": group.name,
                    "parent_id": group.parent_id,
                    "order": group.order,
                    "color": group.color,
                    "connection_ids": [
                        value for member in group.members
                        if (value := ref_value(member)) is not None
                    ],
                }
                for group in state.groups
            },
            "root_connections": [
                value for reference in state.root_connections
                if (value := ref_value(reference)) is not None
            ],
        },
        "metadata": {
            aliases[uuid]: values
            for uuid, values in state.metadata.items()
            if uuid in aliases
        },
    }


# ---------------------------------------------------------------------------
# SSH CRUD
# ---------------------------------------------------------------------------


def test_ssh_create(tmp_path):
    repo, root, state = _repo(tmp_path, "")
    created = repo.create_connection(
        {"nickname": "new", "hostname": "example.net", "username": "u", "protocol": "ssh"}
    )
    assert created.id == "new"
    assert "Host new" in root.read_text()
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["new"]
    assert snap.generation == 1


def test_ssh_create_that_inherits_everything_is_saved(tmp_path):
    """Issue #1320: a host typed in the search box and saved with every option
    left to ``Host *`` writes a bare ``Host`` block. The save used to fail
    because that block was never read back as a connection."""
    repo, root, state = _repo(
        tmp_path,
        "Host *\n    HostName %h.example.net\n    Port 2022\n    User root\n",
    )
    created = repo.create_connection(
        {"nickname": "hi", "hostname": "hi", "port": 22, "protocol": "ssh"}
    )
    assert created.id == "hi"
    assert root.read_text().rstrip().endswith("Host hi")
    assert [c.id for c in repo.snapshot().connections] == ["hi"]


def test_ssh_create_rolls_back_when_state_write_fails(tmp_path, monkeypatch):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    before_root = root.read_bytes()
    before_state = state.read_bytes() if state.exists() else None
    before_snapshot = repo.snapshot()
    events = []
    repo.add_listener(events.append)

    def fail_write(*_args, **_kwargs):
        raise OSError("injected state write failure")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository.write_identity_state_v2",
        fail_write,
    )
    with pytest.raises(OSError):
        repo.create_connection(
            {"nickname": "new", "hostname": "example.net", "protocol": "ssh"}
        )
    assert root.read_bytes() == before_root
    assert (state.read_bytes() if state.exists() else None) == before_state
    assert repo.snapshot() == before_snapshot
    assert events == []


def test_ssh_create_duplicate_rejected(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    with pytest.raises(CoreError) as exc:
        repo.create_connection(
            {"nickname": "web", "hostname": "x", "protocol": "ssh"}
        )
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert repo.snapshot().generation == 0


def _items(*nicknames, **extra):
    return [
        {"nickname": name, "hostname": f"{name}.example", "protocol": "ssh", **extra}
        for name in nicknames
    ]


@pytest.mark.parametrize("ssh_text", [
    "", "Host web\n    HostName example.com\n", "Host web\r\n    HostName example.com\r\n",
])
def test_ssh_create_many_writes_what_single_creates_write(tmp_path, ssh_text):
    (tmp_path / "one").mkdir()
    (tmp_path / "many").mkdir()
    one, one_root, one_state = _repo(tmp_path / "one")
    many, many_root, many_state = _repo(tmp_path / "many")
    if ssh_text:
        for repo, root in ((one, one_root), (many, many_root)):
            root.write_bytes(ssh_text.encode())
            repo.reload()
    items = _items("a", "b", "c")
    items[1]["display_name"] = "Second"

    for item in items:
        one.create_connection(item)
    created = many.create_connections(items)

    assert [record.id for record in created] == ["a", "b", "c"]
    assert [record.generation for record in created] == [1, 1, 1]
    assert many_root.read_bytes() == one_root.read_bytes()
    assert _state(many_state) == _state(one_state)
    assert [
        (c.id, c.display_name) for c in many.snapshot().connections
    ] == [(c.id, c.display_name) for c in one.snapshot().connections]
    assert not (tmp_path / "many" / "connections.json.pending").exists()


def test_ssh_create_many_is_one_transaction(tmp_path, monkeypatch):
    """The cost of a batch must not grow with (entries x connections stored)."""
    from sshpilot.core.connections import ssh_config_store

    loads = []
    real_load = ssh_config_store.load_ssh_configuration

    def counting_load(*args, **kwargs):
        loads.append(1)
        return real_load(*args, **kwargs)

    monkeypatch.setattr(ssh_config_store, "load_ssh_configuration", counting_load)
    repo, root, state = _repo(tmp_path)
    events = []
    repo.add_listener(events.append)

    loads.clear()
    repo.create_connection(_items("first")[0])
    loads_for_one = len(loads)
    loads.clear()
    repo.create_connections(_items(*(f"h{n}" for n in range(30))))

    assert len(loads) == loads_for_one
    assert len(events) == 2
    assert len(events[1].after.connections) == 31


def test_ssh_create_many_leaves_out_only_the_items_it_cannot_add(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection({"nickname": "tty", "protocol": "serial", "hostname": ""})
    items = _items("a", "web", "a", "-oProxyCommand=id", "tty", "b")
    items.append({"nickname": "c", "hostname": "c.example\nProxyCommand id"})

    outcomes = repo.create_connections(items)

    assert [getattr(outcome, "id", None) for outcome in outcomes] == [
        "a", None, None, None, None, "b", None,
    ]
    assert [getattr(outcome, "code", None) for outcome in outcomes] == [
        None,
        ErrorCode.CONNECTION_ALREADY_EXISTS,
        ErrorCode.CONNECTION_ALREADY_EXISTS,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.CONNECTION_ALREADY_EXISTS,
        None,
        ErrorCode.VALIDATION_ERROR,
    ]
    assert root.read_text().count("Host ") == 3
    assert "ProxyCommand" not in root.read_text()
    assert {c.id for c in repo.snapshot().connections} == {"web", "tty", "a", "b"}


def test_ssh_create_many_with_nothing_to_add_writes_nothing(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    before_root = root.read_bytes()
    before_state = state.read_bytes()
    events = []
    repo.add_listener(events.append)

    assert repo.create_connections([]) == ()
    (outcome,) = repo.create_connections(_items("web"))

    assert outcome.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert root.read_bytes() == before_root
    assert state.read_bytes() == before_state
    assert events == []


def test_ssh_create_many_places_connections_in_their_groups(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    group = repo.create_group("Lab")
    repo.assign_connection_to_group("web", group.id)
    items = _items("a", "b", "c", "d")
    items[0]["group_id"] = group.id
    items[2]["group_id"] = group.id
    items[3]["group_id"] = "no-such-group"

    repo.create_connections(items)

    stored = _state(state)["groups"]
    assert stored["groups"][group.id]["connection_ids"] == ["web", "a", "c"]
    assert stored["root_connections"] == ["b", "d"]
    assert list(stored["groups"]) == [group.id]
    assert "group_id" not in root.read_text()
    repo.reload()
    snap = repo.snapshot()
    assert snap.groups[0].connection_ids == ("web", "a", "c")
    assert snap.root_connection_ids == ("b", "d")


def test_ssh_create_many_refuses_other_protocols(tmp_path):
    repo, root, state = _repo(tmp_path)
    with pytest.raises(CoreError) as exc:
        repo.create_connections(
            _items("a") + [{"nickname": "tty", "protocol": "serial"}]
        )
    assert exc.value.code is ErrorCode.VALIDATION_ERROR
    assert repo.snapshot().connections == ()


def test_ssh_create_many_rolls_back_when_state_write_fails(tmp_path, monkeypatch):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    before_root = root.read_bytes()
    before_state = state.read_bytes() if state.exists() else None
    before_snapshot = repo.snapshot()
    events = []
    repo.add_listener(events.append)

    def fail_write(*_args, **_kwargs):
        raise OSError("injected state write failure")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository.write_identity_state_v2",
        fail_write,
    )
    with pytest.raises(OSError):
        repo.create_connections(_items("a", "b"))
    assert root.read_bytes() == before_root
    assert (state.read_bytes() if state.exists() else None) == before_state
    assert repo.snapshot() == before_snapshot
    assert events == []


def test_ssh_update_rewrites_only_target_block(tmp_path):
    repo, root, state = _repo(
        tmp_path,
        "# header\nHost web\n    # pinned\n    HostName example.com\n    User alice\n\n"
        "Host other\n    HostName o.example.com\n",
    )
    repo.update_connection(
        "web",
        {
            "nickname": "web",
            "hostname": "example.org",
            "username": "bob",
            "protocol": "ssh",
        },
        expected_generation=0,
    )
    text = root.read_text()
    assert "# header" in text
    assert "# pinned" in text
    assert "HostName example.org" in text
    assert "Host other" in text


def test_ssh_rename_migrates_everything(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n    User alice\n")
    # Set up group membership and metadata through the internal store (the
    # public group/metadata ops land in the next repository task).
    gid = repo._service.create_group("Prod").id
    repo._service.copy_connection_to_group("web", gid)
    repo._metadata["web"] = {"pinned": True, "tags": ["a"]}
    repo.update_connection(
        "web",
        {"nickname": "web2", "hostname": "example.com", "username": "alice", "protocol": "ssh"},
        expected_generation=0,
    )
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["web2"]
    assert snap.connections[0].groups[0].id == gid
    assert snap.metadata[0].connection_id == "web2"
    assert "Host web2" in root.read_text()
    assert "Host web\n" not in root.read_text()


def test_ssh_rename_stale_editor_rejected(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.update_connection(
        "web",
        {"nickname": "web", "hostname": "a", "protocol": "ssh"},
        expected_generation=0,
    )
    with pytest.raises(CoreError) as exc:
        repo.update_connection(
            "web",
            {"nickname": "web2", "hostname": "b", "protocol": "ssh"},
            expected_generation=0,  # stale: current is 1
        )
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE
    # Nothing changed.
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["web"]


def test_repeated_host_update_is_rejected_without_repository_side_effects(tmp_path):
    repo, root, state = _repo(
        tmp_path,
        "Host foo\n    HostName first.example\n\n"
        "Host foo bar\n    User deploy\n",
    )
    before_root = root.read_bytes()
    before_state = state.read_bytes()
    events = []
    repo.add_listener(events.append)
    with pytest.raises(CoreError) as exc:
        repo.update_connection(
            "foo",
            {"nickname": "foo", "hostname": "changed.example", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    assert root.read_bytes() == before_root
    assert state.read_bytes() == before_state
    assert not state.with_name(state.name + ".pending").exists()
    assert events == []


def test_ssh_delete_removes_block_and_metadata(tmp_path):
    repo, root, state = _repo(
        tmp_path,
        "# header\nHost web\n    HostName example.com\n\nHost other\n    HostName o.example.com\n",
    )
    repo._metadata["web"] = {"pinned": True}
    repo.delete_connection("web")
    text = root.read_text()
    assert "Host web" not in text
    assert "Host other" in text
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["other"]
    assert snap.metadata == ()
    assert "web" not in _state(state)["metadata"]


def test_ssh_delete_one_alias_keeps_block(tmp_path):
    repo, root, state = _repo(tmp_path, "Host db jump\n    HostName=db.internal\n    User dbuser\n")
    repo.delete_connection("jump")
    assert "Host db" in root.read_text()
    assert repo.get_record("db") is not None
    assert repo.get_record("jump") is None


def test_ssh_duplicate_mirrors_group_placement(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n    User alice\n")
    gid = repo._service.create_group("Prod").id
    repo._service.copy_connection_to_group("web", gid)
    dup = repo.duplicate_connection("web")
    assert dup.id != "web"
    snap = repo.snapshot()
    dup_summary = next(c for c in snap.connections if c.id == dup.id)
    assert dup_summary.groups[0].id == gid


def test_ssh_split_one_alias(tmp_path):
    repo, root, state = _repo(tmp_path, "Host db jump\n    HostName=db.internal\n    User dbuser\n")
    result = repo.split_connection(
        "jump",
        "jump",
        {
            "nickname": "jump2",
            "hostname": "jump.example",
            "username": "j",
            "protocol": "ssh",
        },
        expected_generation=0,
    )
    assert result.id == "jump2"
    text = root.read_text()
    assert "Host db" in text
    assert "Host jump2" in text
    assert repo.get_record("jump") is None
    assert repo.get_record("jump2") is not None


# ---------------------------------------------------------------------------
# Non-SSH CRUD
# ---------------------------------------------------------------------------


def test_non_ssh_create_persists_to_state_file(tmp_path):
    repo, root, state = _repo(tmp_path)
    created = repo.create_connection(
        {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5", "port": 2323}
    )
    assert created.id == "tel"
    stored = _state(state)
    assert any(d.get("nickname") == "tel" for d in stored["non_ssh_connections"])
    assert "tel" not in root.read_text() if root.exists() else True
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["tel"]


def test_non_ssh_display_name_is_record_owned_and_survives_restart(tmp_path):
    repo, root, state = _repo(tmp_path)
    created = repo.create_connection(
        {
            "nickname": "router1",
            "protocol": "telnet",
            "hostname": "192.0.2.10",
            "display_name": "Office Router",
        }
    )
    assert created.id == "router1"
    assert repo.snapshot().connections[0].display_name == "Office Router"
    assert read_identity_state_v2(state).identities == ()
    assert not root.exists()

    restarted, _root, _state = _repo(tmp_path)
    summary = restarted.snapshot().connections[0]
    assert summary.id == "router1"
    assert summary.display_name == "Office Router"


def test_non_ssh_display_name_update_is_persisted_once_and_noop_is_quiet(tmp_path):
    repo, root, state = _repo(tmp_path)
    repo.create_connection(
        {"nickname": "router1", "protocol": "telnet", "hostname": "192.0.2.10"}
    )
    events = []
    repo.add_listener(events.append)
    before_bytes = state.read_bytes()
    before_generation = repo.snapshot().generation

    updated = repo.set_display_name("router1", "Office Router")
    assert updated.data["display_name"] == "Office Router"
    assert repo.snapshot().connections[0].display_name == "Office Router"
    assert repo.snapshot().generation == before_generation + 1
    assert len(events) == 1
    assert root.exists() is False

    after_bytes = state.read_bytes()
    event_count = len(events)
    generation = repo.snapshot().generation
    repo.set_display_name("router1", "Office Router")
    assert state.read_bytes() == after_bytes
    assert len(events) == event_count
    assert repo.snapshot().generation == generation
    assert after_bytes != before_bytes


def test_application_display_name_update_supports_non_ssh_connection(tmp_path):
    repo, _root, _state = _repo(tmp_path)
    repo.create_connection(
        {"nickname": "router1", "protocol": "telnet", "hostname": "192.0.2.10"}
    )
    application = ConnectionApplicationService(repo, client_name="test")
    result = application.update_connection(
        "router1", UpdateConnectionRequest(display_name="Office Router")
    )
    assert result.connection_id == "router1"
    assert result.display_name == "Office Router"
    assert repo.snapshot().connections[0].display_name == "Office Router"


def test_non_ssh_update_and_rename_preserve_display_name(tmp_path):
    repo, _root, state = _repo(tmp_path)
    repo.create_connection(
        {
            "nickname": "router1",
            "protocol": "telnet",
            "hostname": "192.0.2.10",
            "display_name": "Office Router",
        }
    )
    repo.update_connection(
        "router1",
        {"nickname": "router2", "protocol": "telnet", "hostname": "192.0.2.11"},
        expected_generation=1,
    )
    assert repo.snapshot().connections[0].display_name == "Office Router"
    assert _state(state)["non_ssh_connections"][0]["display_name"] == "Office Router"


def test_invalid_non_ssh_display_name_falls_back_to_nickname(tmp_path):
    _write_state(
        tmp_path / "connections.json",
        {
            "version": 1,
            "non_ssh_connections": [
                {
                    "nickname": "router1",
                    "protocol": "telnet",
                    "hostname": "192.0.2.10",
                    "display_name": ["not text"],
                }
            ],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    repo, _root, _state_path = _repo(tmp_path)
    assert repo.snapshot().connections[0].display_name == "router1"


def test_non_ssh_update_and_rename(tmp_path):
    _write_state(
        tmp_path / "connections.json",
        {
            "version": 1,
            "non_ssh_connections": [
                {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"}
            ],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    repo, root, state = _repo(tmp_path)
    repo.update_connection(
        "tel",
        {"nickname": "tel2", "protocol": "telnet", "hostname": "10.0.0.6"},
        expected_generation=0,
    )
    stored = _state(state)
    names = [d.get("nickname") for d in stored["non_ssh_connections"]]
    assert names == ["tel2"]
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["tel2"]
    assert snap.connections[0].hostname == "10.0.0.6"


def test_non_ssh_duplicate_resets_generation_coherently_and_survives_restart(tmp_path):
    repo, _root, state = _repo(tmp_path)
    source = repo.create_connection(
        {
            "nickname": "router1",
            "protocol": "telnet",
            "hostname": "192.0.2.10",
            "display_name": "Office Router",
            "plugin_value": "preserve-me",
        }
    )
    for expected in (1, 2, 3):
        source = repo.update_connection(
            "router1",
            {"hostname": f"192.0.2.{10 + expected}", "protocol": "telnet"},
            expected_generation=expected,
        )
    assert source.generation == 4
    group = repo.create_group("Routers")
    repo.assign_connection_to_group("router1", group.id)

    events = []
    repo.add_listener(events.append)
    duplicate = repo.duplicate_connection("router1")
    assert duplicate.generation == 1
    assert duplicate.data["generation"] == 1
    assert repo.get_record(duplicate.id).generation == 1
    assert repo.get_record(duplicate.id).data["generation"] == 1
    assert repo.get_editor_record(duplicate.id).generation == 1
    assert repo._non_ssh_generations[duplicate.id] == 1
    assert source.generation == 4
    assert duplicate.data["display_name"] == "Office Router"
    assert duplicate.data["plugin_value"] == "preserve-me"
    assert repo.snapshot().connections[-1].groups[0].id == group.id
    assert len(events) == 1
    assert read_identity_state_v2(state).identities == ()
    stored = _state(state)["non_ssh_connections"]
    assert next(item for item in stored if item["nickname"] == duplicate.id)["generation"] == 1
    assert next(item for item in stored if item["nickname"] == "router1")["generation"] == 4

    application = ConnectionApplicationService(repo, client_name="test")
    api_duplicate = application.duplicate_connection("router1")
    assert api_duplicate.generation == 1

    restarted, _root, _state_path = _repo(tmp_path)
    duplicate_record = restarted.get_record(duplicate.id)
    assert duplicate_record.generation == 1
    assert duplicate_record.data["generation"] == 1
    assert restarted.get_editor_record(duplicate.id).generation == 1
    assert restarted._non_ssh_generations[duplicate.id] == 1
    assert duplicate_record.data["display_name"] == "Office Router"
    assert restarted.get_record("router1").generation == 4

    before = state.read_bytes()
    no_events = []
    restarted.add_listener(no_events.append)
    with pytest.raises(CoreError) as exc:
        restarted.update_connection(
            duplicate.id,
            {"hostname": "192.0.2.99", "protocol": "telnet"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE
    assert state.read_bytes() == before
    assert no_events == []

    updated = restarted.update_connection(
        duplicate.id,
        {"hostname": "192.0.2.99", "protocol": "telnet"},
        expected_generation=1,
    )
    assert updated.generation == 2
    assert restarted.get_record(duplicate.id).data["generation"] == 2
    assert restarted._non_ssh_generations[duplicate.id] == 2
    assert next(
        item for item in _state(state)["non_ssh_connections"]
        if item["nickname"] == duplicate.id
    )["generation"] == 2


def test_non_ssh_duplicate_without_stored_generation_starts_at_one(tmp_path):
    _write_state(
        tmp_path / "connections.json",
        {
            "version": 1,
            "non_ssh_connections": [
                {"nickname": "router1", "protocol": "telnet", "hostname": "192.0.2.10"}
            ],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    repo, _root, _state_path = _repo(tmp_path)
    duplicate = repo.duplicate_connection("router1")
    assert duplicate.generation == 1
    assert duplicate.data["generation"] == 1
    assert repo.get_record(duplicate.id).generation == 1
    assert repo.get_editor_record(duplicate.id).generation == 1


def test_non_ssh_delete(tmp_path):
    _write_state(
        tmp_path / "connections.json",
        {
            "version": 1,
            "non_ssh_connections": [
                {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"}
            ],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    repo, root, state = _repo(tmp_path)
    repo.delete_connection("tel")
    assert _state(state)["non_ssh_connections"] == []
    assert repo.snapshot().connections == ()


def test_non_ssh_duplicate(tmp_path):
    _write_state(
        tmp_path / "connections.json",
        {
            "version": 1,
            "non_ssh_connections": [
                {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"}
            ],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    repo, root, state = _repo(tmp_path)
    dup = repo.duplicate_connection("tel")
    assert dup.id.startswith("tel-")
    assert len(_state(state)["non_ssh_connections"]) == 2


# ---------------------------------------------------------------------------
# Failure atomicity and events
# ---------------------------------------------------------------------------


def test_no_events_on_failure(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    events = []
    repo.add_listener(lambda change: events.append(change))
    with pytest.raises(CoreError):
        repo.create_connection(
            {"nickname": "web", "hostname": "x", "protocol": "ssh"}
        )
    assert events == []
    assert repo.snapshot().generation == 0


def test_exactly_one_change_per_mutation(tmp_path):
    repo, root, state = _repo(tmp_path)
    events = []
    repo.add_listener(lambda change: events.append(change))
    repo.create_connection(
        {"nickname": "a", "hostname": "a.example", "protocol": "ssh"}
    )
    assert len(events) == 1
    assert events[0].before.generation == 0
    assert events[0].after.generation == 1


def test_write_failure_rolls_back_memory(tmp_path, monkeypatch):
    repo, root, state = _repo(tmp_path)
    import sshpilot.core.connections.ssh_config_store as store_mod

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(store_mod.os, "replace", _boom)
    with pytest.raises(CoreError):
        repo.create_connection(
            {"nickname": "x", "hostname": "x.example", "protocol": "ssh"}
        )
    monkeypatch.undo()
    assert repo.get_record("x") is None
    assert repo.snapshot().generation == 0


def test_concurrent_writes_serialized(tmp_path):
    repo, root, state = _repo(tmp_path)
    errors = []
    barrier = threading.Barrier(3)

    def writer(i):
        barrier.wait()
        try:
            repo.create_connection(
                {"nickname": f"h{i}", "hostname": f"h{i}.example", "protocol": "ssh"}
            )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    barrier.wait()
    for t in threads:
        t.join()
    assert not errors
    snap = repo.snapshot()
    assert len(snap.connections) == 8


def test_rename_grouped_connection_without_metadata_survives_reload(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    gid = repo._service.create_group("Prod").id
    repo._service.copy_connection_to_group("web", gid)
    repo.update_connection(
        "web",
        {"nickname": "web2", "hostname": "example.com", "protocol": "ssh"},
        expected_generation=0,
    )
    # The state file must carry the renamed membership so a reload stays valid.
    snap = repo.reload()
    assert [c.id for c in snap.connections] == ["web2"]
    web2 = next(c for c in snap.connections if c.id == "web2")
    assert web2.groups[0].id == gid


def test_create_then_reload_preserves_root_order(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection(
        {"nickname": "new", "hostname": "new.example", "protocol": "ssh"}
    )
    snap = repo.reload()
    assert snap.root_connection_ids == ("web", "new")


def test_delete_grouped_connection_survives_reload(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    gid = repo._service.create_group("Prod").id
    repo._service.copy_connection_to_group("web", gid)
    repo.delete_connection("web")
    snap = repo.reload()  # stale group membership would fail here
    assert snap.connections == ()
    assert snap.groups[0].connection_ids == ()


def test_managed_delete_removes_persisted_root_reference(tmp_path):
    repo, root, state = _repo(
        tmp_path,
        "Host A\n    HostName a.example\n\n"
        "Host B\n    HostName b.example\n",
    )

    repo.delete_connection("A")

    assert _state(state)["groups"]["root_connections"] == ["B"]


def test_non_ssh_update_stale_generation_rejected(tmp_path):
    _write_state(
        tmp_path / "connections.json",
        {
            "version": 1,
            "non_ssh_connections": [
                {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"}
            ],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    repo, root, state = _repo(tmp_path)
    repo.update_connection(
        "tel",
        {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.6"},
        expected_generation=0,
    )
    with pytest.raises(CoreError) as exc:
        repo.update_connection(
            "tel",
            {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.7"},
            expected_generation=0,  # stale: current is 1
        )
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE
    assert repo.get_record("tel").hostname == "10.0.0.6"


def test_no_uuid_anywhere(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection(
        {"nickname": "a", "hostname": "a.example", "protocol": "ssh", "uuid": "deadbeef"}
    )
    assert "uuid" not in root.read_text()
    assert "deadbeef" not in root.read_text()
    for record in repo.list_records():
        assert "uuid" not in record.data


def test_rollback_after_state_persistence_failure_ssh_create(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    pre_bytes = root.read_bytes()
    state.unlink()
    state.mkdir()
    try:
        with pytest.raises(CoreError):
            repo.create_connection({"nickname": "new", "hostname": "new.example", "protocol": "ssh"})
    finally:
        state.rmdir()
        _write_state(state, {"version": 1, "non_ssh_connections": [], "groups": {"groups": {}, "root_connections": []}, "metadata": {}})
    assert root.read_bytes() == pre_bytes


def test_external_edit_during_rollback_raises_ambiguity(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    disk_before = repo._capture_transaction_files_locked(root)
    repo._record_post_write_locked(disk_before, root)
    root.write_bytes(b"# externally edited")
    with pytest.raises(CoreError) as exc:
        repo._restore_transaction_files_locked(disk_before)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    # After ambiguity + resync, the repo reflects disk (externally edited).
    repo._resync_from_files()
    snap = repo.snapshot()
    # The externally edited file has no valid hosts, so connections is empty.
    assert snap.connections == ()


def test_no_event_on_rollback(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    changes = []
    repo.add_listener(lambda change: changes.append(change))
    state.unlink()
    state.mkdir()
    try:
        with pytest.raises(CoreError):
            repo.create_connection({"nickname": "new", "hostname": "new.example", "protocol": "ssh"})
    finally:
        state.rmdir()
        _write_state(state, {"version": 1, "non_ssh_connections": [], "groups": {"groups": {}, "root_connections": []}, "metadata": {}})
    assert len(changes) == 0


def test_non_ssh_mutation_does_not_capture_ssh_root(tmp_path):
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    pre_ssh = root.read_bytes()
    repo.create_connection({"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"})
    assert root.read_bytes() == pre_ssh


# ---------------------------------------------------------------------------
# Complete rollback test matrix (Commit 2)
# ---------------------------------------------------------------------------


def test_rollback_after_state_failure_ssh_update(tmp_path, monkeypatch):
    """SSH update: if state file write fails, the SSH file must be rolled back."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    # Use 'new' as nickname to avoid collision with 'web' in SSH config.
    repo.create_connection({"nickname": "new", "hostname": "example.com", "protocol": "ssh"})
    pre_bytes = root.read_bytes()

    def fail_write(*_args, **_kwargs):
        raise OSError("injected state write failure")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository.write_identity_state_v2",
        fail_write,
    )
    with pytest.raises(OSError):
        repo.update_connection("new", {"hostname": "updated.example.com"})
    monkeypatch.undo()
    assert root.read_bytes() == pre_bytes


def test_rollback_after_state_failure_ssh_delete(tmp_path, monkeypatch):
    """SSH delete: if state file write fails, the SSH file must be rolled back."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection({"nickname": "new", "hostname": "example.com", "protocol": "ssh"})
    pre_bytes = root.read_bytes()

    def fail_write(*_args, **_kwargs):
        raise OSError("injected state write failure")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository.write_identity_state_v2",
        fail_write,
    )
    with pytest.raises(OSError):
        repo.delete_connection("new")
    monkeypatch.undo()
    assert root.read_bytes() == pre_bytes


def test_rollback_after_state_failure_non_ssh_create(tmp_path):
    """Non-SSH create: if state file write fails, the state must be rolled back."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    pre_ssh = root.read_bytes()
    state.unlink()
    state.mkdir()
    try:
        with pytest.raises(CoreError):
            repo.create_connection({"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"})
    finally:
        state.rmdir()
        _write_state(state, {"version": 1, "non_ssh_connections": [], "groups": {"groups": {}, "root_connections": []}, "metadata": {}})
    # SSH root must remain unchanged.
    assert root.read_bytes() == pre_ssh


def test_rollback_after_state_failure_non_ssh_update(tmp_path):
    """Non-SSH update: if state file write fails, the state must be rolled back."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection({"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"})
    state.unlink()
    state.mkdir()
    try:
        with pytest.raises(CoreError):
            repo.update_connection("tel", {"hostname": "10.0.0.6"})
    finally:
        state.rmdir()
        _write_state(state, {"version": 1, "non_ssh_connections": [], "groups": {"groups": {}, "root_connections": []}, "metadata": {}})
    # The connection should still have the old hostname.
    rec = repo.get_record("tel")
    assert rec.data.get("hostname") == "10.0.0.5"


def test_rollback_after_state_failure_non_ssh_delete(tmp_path):
    """Non-SSH delete: if state file write fails, the state must be rolled back."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection({"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"})
    state.unlink()
    state.mkdir()
    try:
        with pytest.raises(CoreError):
            repo.delete_connection("tel")
    finally:
        state.rmdir()
        _write_state(state, {"version": 1, "non_ssh_connections": [], "groups": {"groups": {}, "root_connections": []}, "metadata": {}})
    # The connection should still exist.
    assert repo.get_record("tel") is not None


def test_rollback_after_state_failure_ssh_rename(tmp_path, monkeypatch):
    """SSH rename (update with new nickname): state failure must roll back SSH."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection({"nickname": "new", "hostname": "example.com", "protocol": "ssh"})
    pre_bytes = root.read_bytes()

    def fail_write(*_args, **_kwargs):
        raise OSError("injected state write failure")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository.write_identity_state_v2",
        fail_write,
    )
    with pytest.raises(OSError):
        repo.update_connection("new", {"nickname": "renamed", "hostname": "example.com"})
    monkeypatch.undo()
    assert root.read_bytes() == pre_bytes


def test_rollback_after_state_failure_ssh_duplicate(tmp_path, monkeypatch):
    """SSH duplicate: state failure must roll back the SSH file."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection({"nickname": "new", "hostname": "example.com", "protocol": "ssh"})
    pre_bytes = root.read_bytes()

    def fail_write(*_args, **_kwargs):
        raise OSError("injected state write failure")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository.write_identity_state_v2",
        fail_write,
    )
    with pytest.raises(OSError):
        repo.duplicate_connection("new")
    monkeypatch.undo()
    assert root.read_bytes() == pre_bytes


def test_rollback_after_state_failure_ssh_split(tmp_path, monkeypatch):
    """SSH split: state failure must roll back the SSH file."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    repo.create_connection({"nickname": "new", "hostname": "example.com", "protocol": "ssh"})
    pre_bytes = root.read_bytes()

    def fail_write(*_args, **_kwargs):
        raise OSError("injected state write failure")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository.write_identity_state_v2",
        fail_write,
    )
    with pytest.raises((CoreError, OSError)):
        repo.split_connection("new", "new", {"hostname": "split.example.com", "username": "u", "protocol": "ssh"})
    monkeypatch.undo()
    assert root.read_bytes() == pre_bytes


def test_external_edit_after_daemon_state_write_raises_ambiguity(tmp_path, monkeypatch):
    """After daemon writes the state file, an external edit must cause MUTATION_AMBIGUOUS."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    # Capture pre-write state and manually record post-write state,
    # then simulate an external edit before rollback.
    disk_before = repo._capture_transaction_files_locked()
    repo._record_post_write_locked(disk_before, state)
    # Now simulate an external edit.
    state.write_text("{\"externally\": \"edited\"}")
    # Restore should detect the external edit.
    with pytest.raises(CoreError) as exc:
        repo._restore_transaction_files_locked(disk_before)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS


def test_symlink_swap_during_post_write_raises_ambiguity(tmp_path):
    """Symlink swap during post-write capture must raise MUTATION_AMBIGUOUS."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    disk_before = repo._capture_transaction_files_locked(root)
    # Replace the file with a symlink before recording post-write.
    root.unlink()
    root.symlink_to("/etc/hostname")
    with pytest.raises(CoreError) as exc:
        repo._record_post_write_locked(disk_before, root)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS


def test_rollback_write_failure_raises_ambiguity(tmp_path, monkeypatch):
    """If rollback write itself fails, the repository reports ambiguity."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    disk_before = repo._capture_transaction_files_locked(root)
    repo._record_post_write_locked(disk_before, root)
    # Patch _atomic_write_text to simulate a write failure.
    def fail_atomic(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository._atomic_write_text",
        fail_atomic,
    )
    with pytest.raises(CoreError) as exc:
        repo._restore_transaction_files_locked(disk_before)
    assert exc.value.code in (ErrorCode.MUTATION_AMBIGUOUS, ErrorCode.CONNECTION_STATE_IO_ERROR)


def test_exact_mode_and_existence_restoration(tmp_path):
    """Rollback restores exact file mode and existence state."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    import os
    os.chmod(str(root), 0o600)
    disk_before = repo._capture_transaction_files_locked(root)
    # Verify mode was captured.
    assert disk_before[root][2] == 0o600
    # Simulate a daemon write that changes the mode.
    root.write_text("Host new\n    HostName new.example\n")
    os.chmod(str(root), 0o644)
    repo._record_post_write_locked(disk_before, root)
    # Rollback should restore the original mode.
    repo._restore_transaction_files_locked(disk_before)
    st = os.stat(str(root))
    assert (st.st_mode & 0o777) == 0o600


def test_unchanged_generation_and_memory(tmp_path):
    """Rollback does not change the generation counter."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    gen_before = repo._generation
    # Simulate a failed mutation that rolls back.
    state.unlink()
    state.mkdir()
    try:
        with pytest.raises(CoreError):
            repo.create_connection({"nickname": "new", "hostname": "new.example", "protocol": "ssh"})
    finally:
        state.rmdir()
        _write_state(state, {"version": 1, "non_ssh_connections": [], "groups": {"groups": {}, "root_connections": []}, "metadata": {}})
    assert repo._generation == gen_before


# ---------------------------------------------------------------------------
# Commit 2: Writer-authenticated rollback token tests
# ---------------------------------------------------------------------------


def test_non_ssh_create_captures_no_ssh_path(tmp_path):
    """Failed non-SSH mutation must not capture or restore the SSH root."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    pre_ssh = root.read_bytes()
    # Capture what a non-SSH mutation would capture.
    disk_before = repo._capture_transaction_files_locked()  # no ssh_target
    # The SSH root must not be in the captured set.
    assert root not in disk_before
    assert state in disk_before
    # The SSH bytes must remain unchanged after any operation.
    repo.create_connection({"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"})
    assert root.read_bytes() == pre_ssh


def test_regular_file_replaced_with_identical_bytes_different_inode(tmp_path):
    """Replacement with identical bytes but a different inode must cause MUTATION_AMBIGUOUS."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    disk_before = repo._capture_transaction_files_locked(root)
    repo._record_post_write_locked(disk_before, root)
    # Replace with a new file that has identical bytes but a different inode.
    original_bytes = root.read_bytes()
    root.unlink()
    root.write_bytes(original_bytes)  # new file, new inode
    # The post-write identity won't match the new inode.
    with pytest.raises(CoreError) as exc:
        repo._restore_transaction_files_locked(disk_before)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS


def test_regular_file_replaced_with_different_bytes(tmp_path):
    """Replacement with different bytes must cause MUTATION_AMBIGUOUS."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    disk_before = repo._capture_transaction_files_locked(root)
    repo._record_post_write_locked(disk_before, root)
    # Replace with different bytes.
    root.write_bytes(b"Host different\n    HostName other.com\n")
    with pytest.raises(CoreError) as exc:
        repo._restore_transaction_files_locked(disk_before)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS


def test_newly_created_file_replaced_before_token_capture(tmp_path):
    """A newly created file replaced before token capture must cause MUTATION_AMBIGUOUS."""
    repo, root, state = _repo(tmp_path, "")
    disk_before = repo._capture_transaction_files_locked(root)
    # Simulate: daemon created the file, then it was replaced before token capture.
    root.write_bytes(b"Host web\n    HostName example.com\n")
    # Record post-write token.
    repo._record_post_write_locked(disk_before, root)
    # Now replace the file.
    root.write_bytes(b"Host replaced\n    HostName replaced.com\n")
    # Rollback should detect the replacement.
    with pytest.raises(CoreError) as exc:
        repo._restore_transaction_files_locked(disk_before)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS


def test_state_file_replaced_before_token_capture(tmp_path):
    """State file replaced before token capture must cause MUTATION_AMBIGUOUS."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    disk_before = repo._capture_transaction_files_locked()
    repo._record_post_write_locked(disk_before, state)
    # Replace the state file.
    state.write_text("{\"externally\": \"replaced\"}")
    with pytest.raises(CoreError) as exc:
        repo._restore_transaction_files_locked(disk_before)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS


def test_post_write_identity_mismatch(tmp_path):
    """Post-write identity mismatch must cause MUTATION_AMBIGUOUS."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    disk_before = repo._capture_transaction_files_locked(root)
    # Simulate daemon write by recording post-write state.
    repo._record_post_write_locked(disk_before, root)
    # Replace the file (new inode).
    root.unlink()
    root.write_bytes(b"Host new\n    HostName new.example\n")
    # Identity mismatch should be detected.
    with pytest.raises(CoreError) as exc:
        repo._restore_transaction_files_locked(disk_before)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS


def test_chmod_failure_during_rollback_raises_ambiguity(tmp_path):
    """chmod() failure during rollback must raise MUTATION_AMBIGUOUS.

    We simulate this by making the target file immutable (``chattr +i`` on
    Linux).  If the OS doesn't support immutable flags, the test is skipped.
    """
    import subprocess
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    disk_before = repo._capture_transaction_files_locked(root)
    repo._record_post_write_locked(disk_before, root)
    # Make the file immutable so chmod fails.
    try:
        subprocess.run(
            ["chattr", "+i", str(root)],
            check=True, capture_output=True, timeout=5,
        )
    except (FileNotFoundError, subprocess.CalledProcessError, OSError):
        pytest.skip("chattr not available or not supported")
    try:
        with pytest.raises(CoreError) as exc:
            repo._restore_transaction_files_locked(disk_before)
        assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    finally:
        subprocess.run(
            ["chattr", "-i", str(root)],
            check=False, capture_output=True, timeout=5,
        )


def test_no_event_and_unchanged_generation_after_successful_rollback(tmp_path):
    """After a successful rollback, no event is published and generation is unchanged."""
    repo, root, state = _repo(tmp_path, "Host web\n    HostName example.com\n")
    gen_before = repo._generation
    changes = []
    repo.add_listener(lambda change: changes.append(change))
    # Force a rollback scenario.
    state.unlink()
    state.mkdir()
    try:
        with pytest.raises(CoreError):
            repo.create_connection({"nickname": "new", "hostname": "new.example", "protocol": "ssh"})
    finally:
        state.rmdir()
        _write_state(state, {"version": 1, "non_ssh_connections": [], "groups": {"groups": {}, "root_connections": []}, "metadata": {}})
    assert len(changes) == 0
    assert repo._generation == gen_before


def test_cascade_group_delete_removes_the_ssh_blocks_too(tmp_path):
    """"Delete group and contents" must reach the ssh config, not just the store.

    This is why the UI deletes connections through the connection API before
    it removes the emptied groups: a group delete only detaches membership,
    so a cascade that skipped that step would leave every Host block behind.
    """
    from sshpilot.actions import plan_group_delete

    repo, root, state = _repo(
        tmp_path,
        "Host web\n    HostName web.example\n\n"
        "Host db\n    HostName db.example\n\n"
        "Host keep\n    HostName keep.example\n",
    )
    parent = repo.create_group("Parent")
    child = repo.create_group("Child", parent_id=parent.id)
    other = repo.create_group("Other")
    repo.copy_connection_to_group("web", parent.id)
    repo.copy_connection_to_group("db", child.id)
    repo.copy_connection_to_group("keep", other.id)

    projection = {
        group.id: {
            "id": group.id,
            "name": group.name,
            "parent_id": group.parent_id,
            "connections": list(group.connection_ids),
        }
        for group in repo.reload().groups
    }
    plan = plan_group_delete(projection, [parent.id])

    for connection_id in plan.connections:
        repo.delete_connection(connection_id)
    for group_id in plan.subtree:
        repo.delete_group(group_id)

    remaining = root.read_text()
    assert "Host web" not in remaining
    assert "Host db" not in remaining
    assert "Host keep" in remaining

    snap = repo.reload()
    assert [c.nickname for c in snap.connections] == ["keep"]
    assert [g.name for g in snap.groups] == ["Other"]


def test_group_only_delete_keeps_the_ssh_blocks(tmp_path):
    """"Delete group only" is a grouping change; no host may disappear."""
    from sshpilot.actions import plan_group_delete

    repo, root, state = _repo(
        tmp_path,
        "Host web\n    HostName web.example\n\n"
        "Host db\n    HostName db.example\n",
    )
    parent = repo.create_group("Parent")
    child = repo.create_group("Child", parent_id=parent.id)
    repo.copy_connection_to_group("web", parent.id)
    repo.copy_connection_to_group("db", child.id)

    projection = {
        group.id: {
            "id": group.id,
            "name": group.name,
            "parent_id": group.parent_id,
            "connections": list(group.connection_ids),
        }
        for group in repo.reload().groups
    }
    plan = plan_group_delete(projection, [parent.id])

    for group_id in plan.selected:
        repo.delete_group(group_id)

    snap = repo.reload()
    assert sorted(c.nickname for c in snap.connections) == ["db", "web"]
    assert [g.name for g in snap.groups] == ["Child"]
    assert snap.groups[0].parent_id is None
    assert "Host web" in root.read_text()


def test_a_shared_host_block_is_edited_through_the_api_only_when_asked(tmp_path):
    """End to end below the wire: the editor is told the block is shared,
    a plain update is refused, and one that says so edits it for all."""
    from sshpilot.api.errors import SshPilotError

    text = "Host web1 web2\n    User deploy\n\nHost *.prod edge\n    User ops\n"
    repo, root, _ = _repo(tmp_path, text)
    application = ConnectionApplicationService(repo, client_name="test")

    assert application.get_connection_editor("web1").shared_host_tokens == ("web2",)
    assert application.get_connection_editor("edge").shared_host_tokens == ("*.prod",)

    with pytest.raises(SshPilotError):
        application.update_connection("web1", UpdateConnectionRequest(username="all"))
    assert root.read_text() == text

    application.update_connection(
        "web1", UpdateConnectionRequest(username="all", shared_block=True)
    )
    application.update_connection(
        "edge", UpdateConnectionRequest(username="prod-ops", shared_block=True)
    )
    assert root.read_text() == (
        "Host web1 web2\n    User all\n\nHost *.prod edge\n    User prod-ops\n"
    )
    records = {record.id: record for record in repo.snapshot().connections}
    assert records["web2"].username == "all"            # the same block


def test_an_included_config_file_is_read_and_saved_by_the_name_the_daemon_gave(tmp_path):
    from sshpilot.api.errors import SshPilotError
    from sshpilot.api.models.connections import SaveSshConfigTextRequest

    included = tmp_path / "hosts.conf"
    included.write_text("Host inc\n    User old\n", newline="")
    repo, root, _ = _repo(tmp_path, f"Include {included}\n\nHost top\n    User me\n")
    application = ConnectionApplicationService(repo, client_name="test")

    whole = application.get_ssh_config_text()
    assert whole.file == "" and whole.text.startswith("Include ")
    assert [item.file for item in whole.files] == ["", str(included)]
    assert all(item.writable for item in whole.files)

    part = application.get_ssh_config_text(str(included))
    assert part.file == str(included) and part.text == "Host inc\n    User old\n"
    assert part.revision == whole.revision          # one revision for the tree

    # A path the daemon did not list is not a file it answers for.
    outside = tmp_path / "outside.conf"
    outside.write_text("Host x\n")
    with pytest.raises(SshPilotError):
        application.get_ssh_config_text(str(outside))
    with pytest.raises(SshPilotError):
        application.save_ssh_config_text(
            SaveSshConfigTextRequest("Host y\n", whole.revision, file=str(outside))
        )
    assert outside.read_text() == "Host x\n"

    saved = application.save_ssh_config_text(
        SaveSshConfigTextRequest("Host inc\n    User new\n", part.revision, file=str(included))
    )
    assert saved.file == str(included) and saved.revision != part.revision
    assert included.read_text() == "Host inc\n    User new\n"
    assert root.read_text().startswith("Include ")  # the root is untouched
    records = {record.id: record for record in repo.snapshot().connections}
    assert records["inc"].username == "new"         # reloaded at once

    with pytest.raises(SshPilotError):              # the old revision is stale now
        application.save_ssh_config_text(
            SaveSshConfigTextRequest("Host inc\n", part.revision, file=str(included))
        )


def test_a_refused_change_says_which_refusal_it_is(tmp_path):
    """The API carries a code for a change refused before any write; one
    whose outcome is unknown carries none."""
    from sshpilot.api.errors import ErrorCode as ApiCode, MutationRefusal, SshPilotError
    from sshpilot.core.connection_application_service import _map_core_error

    text = "Host web1 web2\n    User deploy\n\nHost twice\n    User a\n\nHost twice\n    Port 2\n"
    repo, root, _ = _repo(tmp_path, text)
    application = ConnectionApplicationService(repo, client_name="test")

    def refusal(connection_id):
        with pytest.raises(SshPilotError) as caught:
            application.update_connection(connection_id, UpdateConnectionRequest(username="x"))
        assert caught.value.code is ApiCode.MUTATION_AMBIGUOUS
        return caught.value.details.get("refusal")

    assert refusal("web1") == MutationRefusal.SHARED_DECLARATION.value
    assert refusal("twice") == MutationRefusal.MULTIPLE_DECLARATIONS.value
    assert root.read_text() == text

    for message, expected in (
        ("Connection identity is unresolved", MutationRefusal.IDENTITY_UNRESOLVED.value),
    ):
        mapped = _map_core_error(CoreError(
            ErrorCode.MUTATION_AMBIGUOUS, message, details={"refusal": expected}
        ))
        assert mapped.details == {"refusal": expected}
    unknown = _map_core_error(CoreError(ErrorCode.MUTATION_AMBIGUOUS, "outcome unknown"))
    assert unknown.details == {} and "may have completed" in unknown.message
    made_up = _map_core_error(CoreError(
        ErrorCode.MUTATION_AMBIGUOUS, "x", details={"refusal": "not a code"}
    ))
    assert made_up.details == {}


def test_update_ssh_connections_matches_single_updates(tmp_path):
    text = "".join(
        f"# about {n}\nHost {n}\n    HostName {n}.example\n    LogLevel INFO\n\n"
        for n in ("a", "b", "c")
    )
    results = []
    for name in ("single", "many"):
        (tmp_path / name).mkdir()
        repo, root, _ = _repo(tmp_path / name, text)
        updates = {
            cid: {**repo.get_record(cid).data, "username": f"user-{cid}"}
            for cid in ("a", "c")
        }
        if name == "single":
            for cid, data in updates.items():
                repo.update_connection(cid, data)
                repo.update_connection_metadata(cid, {"pinned": True})
        else:
            events = []
            repo.add_listener(events.append)
            assert repo.update_ssh_connections(updates, lambda r: {"pinned": True}) == {}
            assert len(events) == 1
        snapshot = repo.snapshot()
        results.append((
            root.read_text(),
            {m.connection_id: dict(m.values) for m in snapshot.metadata},
            {cid: repo.get_record(cid).generation for cid in ("a", "b", "c")},
        ))
    assert results[0] == results[1]


def test_update_ssh_connections_rolls_back_when_state_write_fails(tmp_path, monkeypatch):
    repo, root, state = _repo(tmp_path, "Host a\n    HostName a.example\n")
    before = (root.read_bytes(), state.read_bytes())

    def broken(_record):
        raise ValueError("no metadata")

    with pytest.raises(ValueError):
        repo.update_ssh_connections({"a": {**repo.get_record("a").data, "username": "x"}}, broken)
    assert root.read_bytes() == before[0]
    assert json.loads(state.read_bytes()) == json.loads(before[1])
    assert repo.get_record("a").username != "x"
    assert not list(tmp_path.glob("*.pending"))
    # And the store still works.
    repo.update_connection("a", {**repo.get_record("a").data, "username": "y"})
    assert "User y" in root.read_text()
