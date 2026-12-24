"""Tests for the headless connection repository (daemon-owned store)."""

from __future__ import annotations

import json
import logging
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import conftest  # noqa: F401  (installs the GI stub)

from sshpilot.core.connections.repository import (  # noqa: E402
    ConnectionRepository,
)
from sshpilot.core.connections.ssh_config_store import SshConfigStore  # noqa: E402
from sshpilot.core.connections.state_file import (  # noqa: E402
    read_identity_state_v2,
)
from sshpilot.core.connections.identity_state_v2 import ReferenceKind  # noqa: E402
from sshpilot.core.errors import CoreError  # noqa: E402


def _repo(tmp_path, ssh_text: str = "", *, isolated: bool = False):
    root = tmp_path / "ssh_config"
    if ssh_text:
        root.write_text(ssh_text)
    state = tmp_path / "connections.json"
    legacy = tmp_path / "config.json"
    return ConnectionRepository(
        ssh_store=SshConfigStore(root, isolated=isolated),
        state_path=state,
        legacy_config_path=legacy,
        isolated=isolated,
    ), root, state, legacy


def _isolated_workspace(tmp_path, ssh_text: str):
    """Build the isolated root plus the sidecar that belongs to it.

    The two SSH configuration roots are independent documents, so each owns
    its own identity sidecar. Every mode transition therefore carries the
    state path for the root it is switching to.
    """
    root = tmp_path / "isolated_ssh_config"
    root.write_text(ssh_text)
    return root, tmp_path / "connections-isolated.json"


def _write_state(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2))


def _v1_projection(path: Path) -> dict:
    """Project v2 placement into the legacy shape for compatibility assertions."""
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
# Initial load
# ---------------------------------------------------------------------------


def test_initial_default_load_is_empty(tmp_path):
    repo, root, state, _ = _repo(tmp_path)
    snap = repo.snapshot()
    assert snap.generation == 0
    assert snap.connections == ()
    assert snap.groups == ()
    assert snap.root_connection_ids == ()


def test_repository_rejects_new_option_like_ssh_alias(tmp_path):
    repo, _root, _state, _legacy = _repo(tmp_path)
    with pytest.raises(CoreError, match="begin with"):
        repo.create_connection(
            {
                "nickname": "-G",
                "hostname": "example.com",
                "username": "alice",
                "protocol": "ssh",
            }
        )


def test_legacy_migration_reconciles_deleted_connections_and_preserves_order(tmp_path):
    repo, root, state, legacy = _repo(
        tmp_path,
        "Host web\n    HostName web.example\n\n"
        "Host db\n    HostName db.example\n",
    )
    del repo
    state.unlink()
    legacy.write_text(
        json.dumps(
            {
                "connections": {"non_ssh": [{"nickname": "serial", "protocol": "serial"}]},
                "connection_groups": {
                    "groups": {
                        "prod": {
                            "id": "prod",
                            "name": "Production",
                            "order": 0,
                            "connections": ["deleted", "db", "db"],
                            "parent_id": "missing",
                        }
                    },
                    "connections": {"deleted": "prod", "web": "prod"},
                    "root_connections": ["deleted", "web", "web"],
                },
                "connections_meta": {
                    "deleted": {"pinned": True},
                    "db": {"tags": ["database"]},
                },
            }
        ),
        encoding="utf-8",
    )
    before = legacy.read_bytes()
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=state,
        legacy_config_path=legacy,
        isolated=False,
    )
    snapshot = repo.snapshot()
    assert [item.id for item in snapshot.connections] == ["web", "db", "serial"]
    assert snapshot.groups[0].parent_id is None
    assert snapshot.groups[0].connection_ids == ("db", "web")
    assert snapshot.root_connection_ids == ("serial",)
    assert [item.connection_id for item in snapshot.metadata] == ["db"]
    assert state.exists()
    assert legacy.read_bytes() == before
    assert repo._legacy_migration_result.dangling_memberships_removed == 1
    assert repo._legacy_migration_result.dangling_root_entries_removed == 1
    assert repo._legacy_migration_result.dangling_metadata_entries_removed == 1
    assert repo._legacy_migration_result.dangling_parent_links_removed == 1


def test_invalid_legacy_metadata_is_skipped_and_migration_succeeds(
    tmp_path, caplog
):
    repo, root, state, legacy = _repo(
        tmp_path, "Host web\n    HostName web.example\n"
    )
    del repo
    state.unlink()
    legacy.write_text(
        json.dumps(
            {
                "connections": {
                    "non_ssh": [
                        {"nickname": "serial", "protocol": "serial", "hostname": "ttyS0"}
                    ]
                },
                "connection_groups": {
                    "groups": {
                        "ops": {
                            "id": "ops",
                            "name": "Operations",
                            "connections": ["web"],
                        }
                    },
                    "connections": {"web": "ops"},
                    "root_connections": ["serial"],
                },
                "connections_meta": {
                    "web": {"pinned": True},
                    "deleted": {"password": "secret"},
                },
            }
        ),
        encoding="utf-8",
    )
    before = legacy.read_bytes()
    with caplog.at_level(logging.WARNING):
        repo = ConnectionRepository(
            ssh_store=SshConfigStore(root),
            state_path=state,
            legacy_config_path=legacy,
            isolated=False,
        )
    snapshot = repo.snapshot()
    assert [record.id for record in snapshot.connections] == ["web", "serial"]
    assert snapshot.groups[0].connection_ids == ("web",)
    assert snapshot.root_connection_ids == ("serial",)
    assert snapshot.metadata[0].connection_id == "web"
    assert state.exists()
    assert legacy.read_bytes() == before
    assert repo._identity_state_unavailable is False
    assert "secret" not in caplog.text


def test_legacy_references_cannot_veto_completely_changed_ssh_config(tmp_path):
    repo, root, state, legacy = _repo(
        tmp_path,
        "Host X\n    HostName x.example\n\n"
        "Host Y\n    HostName y.example\n\n"
        "Host Z\n    HostName z.example\n",
    )
    del repo
    state.unlink()
    legacy.write_text(
        json.dumps(
            {
                "connection_groups": {
                    "groups": {
                        "prod": {
                            "id": "prod",
                            "name": "Production",
                            "connections": ["A", "B"],
                        }
                    },
                    "connections": {"A": "prod"},
                    "root_connections": ["C"],
                },
                "connections_meta": {"A": {"pinned": True}},
            }
        ),
        encoding="utf-8",
    )

    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=state,
        legacy_config_path=legacy,
        isolated=False,
    )

    assert [record.id for record in repo.snapshot().connections] == ["X", "Y", "Z"]


def test_malformed_legacy_state_is_nonfatal_and_does_not_create_canonical_state(
    tmp_path,
):
    repo, root, state, legacy = _repo(
        tmp_path, "Host web\n    HostName web.example\n"
    )
    del repo
    state.unlink()
    legacy.write_bytes(b"{not-json")
    before = legacy.read_bytes()

    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=state,
        legacy_config_path=legacy,
        isolated=False,
    )

    assert [record.id for record in repo.snapshot().connections] == ["web"]
    assert not state.exists()
    assert legacy.read_bytes() == before


def test_canonical_orphan_metadata_is_dormant_and_preserved(tmp_path):
    ssh_text = "Host web\n    HostName web.example\n"
    _, root, state, _ = _repo(tmp_path, ssh_text)
    state.unlink()
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [],
            "groups": {"groups": {}, "root_connections": ["web"]},
            "metadata": {"deleted": {"pinned": True}},
        },
    )
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=state,
        legacy_config_path=tmp_path / "config.json",
        isolated=False,
    )

    assert repo.snapshot().metadata == ()
    assert read_identity_state_v2(state).legacy_orphans


def test_canonical_orphan_group_and_root_ids_are_filtered_and_preserved(tmp_path):
    root = tmp_path / "ssh_config"
    root.write_text(
        "Host A\n    HostName a.example\n\n"
        "Host B\n    HostName b.example\n"
    )
    state = tmp_path / "connections.json"
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [],
            "groups": {
                "groups": {
                    "prod": {
                        "id": "prod",
                        "name": "Production",
                        "connection_ids": ["A", "OLD_HOST"],
                    }
                },
                "root_connections": ["B", "OLD_ROOT"],
            },
            "metadata": {
                "A": {"pinned": True},
                "OLD_HOST": {"tags": ["dormant"]},
            },
        },
    )
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=state,
        legacy_config_path=tmp_path / "config.json",
        isolated=False,
    )

    snapshot = repo.snapshot()
    assert snapshot.groups[0].connection_ids == ("A",)
    assert snapshot.root_connection_ids == ("B",)
    assert [item.connection_id for item in snapshot.metadata] == ["A"]
    assert read_identity_state_v2(state).version == 2

    root.write_text(
        "Host A\n    HostName a.example\n\n"
        "Host B\n    HostName b.example\n\n"
        "Host OLD_HOST\n    HostName old.example\n\n"
        "Host OLD_ROOT\n    HostName root.example\n"
    )
    snapshot = repo.reload()
    assert snapshot.groups[0].connection_ids == ("A", "OLD_HOST")
    assert snapshot.root_connection_ids == ("B", "OLD_ROOT")
    assert [item.connection_id for item in snapshot.metadata] == [
        "A",
        "OLD_HOST",
    ]
    assert read_identity_state_v2(state).version == 2


def test_temporary_include_disappearance_preserves_dormant_decorations(tmp_path):
    root = tmp_path / "ssh_config"
    included = tmp_path / "fragment.conf"
    root.write_text(
        "Include fragment.conf\n\n"
        "Host Root\n    HostName root.example\n"
    )
    included.write_text("Host Included\n    HostName included.example\n")
    state = tmp_path / "connections.json"
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [],
            "groups": {
                "groups": {
                    "prod": {
                        "id": "prod",
                        "name": "Production",
                        "connection_ids": ["Included"],
                    }
                },
                "root_connections": ["Root"],
            },
            "metadata": {"Included": {"pinned": True}},
        },
    )
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=state,
        legacy_config_path=tmp_path / "config.json",
        isolated=False,
    )
    assert [record.id for record in repo.snapshot().connections] == [
        "Root",
        "Included",
    ]

    included.unlink()
    snapshot = repo.reload()
    assert [record.id for record in snapshot.connections] == ["Root"]
    assert snapshot.groups[0].connection_ids == ()
    assert snapshot.metadata == ()
    assert snapshot.root_connection_ids == ("Root",)
    assert read_identity_state_v2(state).version == 2

    included.write_text("Host Included\n    HostName included.example\n")
    snapshot = repo.reload()
    assert [record.id for record in snapshot.connections] == [
        "Root",
        "Included",
    ]
    # The disappeared identity was retired; a later alias reuse is a new
    # UUID and cannot resurrect the old group or metadata ownership.
    assert snapshot.groups[0].connection_ids == ()
    assert snapshot.metadata == ()
    assert read_identity_state_v2(state).version == 2


def test_legacy_parent_cycle_is_nonfatal_without_canonical_file(tmp_path):
    _, root, state, legacy = _repo(tmp_path, "Host web\n    HostName web.example\n")
    state.unlink()
    legacy.write_text(
        json.dumps(
            {
                "connection_groups": {
                    "groups": {
                        "a": {"name": "A", "parent_id": "b", "connections": []},
                        "b": {"name": "B", "parent_id": "a", "connections": []},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    before = legacy.read_bytes()
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=state,
        legacy_config_path=legacy,
        isolated=False,
    )
    assert [record.id for record in repo.snapshot().connections] == ["web"]
    assert not state.exists()
    assert legacy.read_bytes() == before


def test_loads_ssh_connections_in_order(tmp_path):
    repo, root, state, _ = _repo(
        tmp_path,
        "Host web\n    HostName example.com\n    User alice\n\n"
        "Host db\n    HostName db.internal\n",
    )
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["web", "db"]
    assert [c.nickname for c in snap.connections] == ["web", "db"]
    assert snap.connections[0].hostname == "example.com"
    assert snap.root_connection_ids == ("web", "db")
    assert repo.get_record("web") is not None
    assert repo.get_record("nope") is None


def test_isolated_load_marks_records(tmp_path):
    repo, root, state, _ = _repo(
        tmp_path, "Host web\n    HostName example.com\n", isolated=True
    )
    record = repo.get_record("web")
    assert record is not None
    assert record.data.get("isolated_mode") is True


def test_mode_round_trip_leaves_the_departed_workspace_byte_identical(tmp_path):
    """Leaving a root must not touch that root's sidecar at all.

    Preservation of the display name and UUID used to depend on tombstoning
    every identity on the way out and resurrecting it on the way back. With a
    sidecar per root there is nothing to preserve: the file the excursion did
    not load is the file that comes back, byte for byte. That is a strictly
    stronger statement than "the display name survived".
    """
    repo, default_root, state, legacy = _repo(
        tmp_path,
        "Host prod\n    HostName prod.example.com\n",
    )
    repo.set_display_name("prod", "Production Database")

    before_bytes = state.read_bytes()
    before_identity = next(
        identity
        for identity in read_identity_state_v2(state).identities
        if not identity.tombstone and identity.projection.alias == "prod"
    )

    isolated_root, isolated_state = _isolated_workspace(
        tmp_path, "Host isolated\n    HostName isolated.example.com\n"
    )

    repo.transition_ssh_config(
        SshConfigStore(isolated_root, isolated=True),
        True,
        state_path=isolated_state,
    )
    # The default workspace was not loaded, reconciled, or rewritten.
    assert state.read_bytes() == before_bytes

    snapshot = repo.transition_ssh_config(
        SshConfigStore(default_root, isolated=False),
        False,
        state_path=state,
        legacy_config_path=legacy,
    )

    assert [item.id for item in snapshot.connections] == ["prod"]
    assert snapshot.connections[0].display_name == "Production Database"

    after_state = read_identity_state_v2(state)
    after_identity = next(
        identity
        for identity in after_state.identities
        if not identity.tombstone and identity.projection.alias == "prod"
    )
    assert after_identity.uuid == before_identity.uuid
    assert after_identity.display_name == "Production Database"
    # No tombstone was ever minted: leaving a root is not a deletion.
    assert all(not identity.tombstone for identity in after_state.identities)


def test_repeated_mode_round_trips_cause_no_sidecar_churn(tmp_path):
    """Toggling modes repeatedly must not accumulate state in either file.

    The shared sidecar minted a fresh tombstone generation on every exit and
    resurrected it on every return, so a second round trip had to pick between
    two tombstones for the same alias -- an effectively arbitrary choice once
    the reload order is UUID-lexicographic. With a file per root, a round trip
    is a no-op on both files: nothing is retired, so nothing has to be chosen.
    """
    repo, default_root, state, legacy = _repo(
        tmp_path,
        "Host prod\n    HostName prod.example.com\n",
    )
    repo.set_display_name("prod", "Production Database")

    original_uuid = next(
        identity
        for identity in read_identity_state_v2(state).identities
        if not identity.tombstone and identity.projection.alias == "prod"
    ).uuid
    settled_bytes = state.read_bytes()

    isolated_root, isolated_state = _isolated_workspace(
        tmp_path, "Host isolated\n    HostName isolated.example.com\n"
    )

    for _ in range(2):
        repo.transition_ssh_config(
            SshConfigStore(isolated_root, isolated=True), True, state_path=isolated_state
        )
        snapshot = repo.transition_ssh_config(
            SshConfigStore(default_root, isolated=False),
            False,
            state_path=state,
            legacy_config_path=legacy,
        )

    assert [item.id for item in snapshot.connections] == ["prod"]
    assert snapshot.connections[0].display_name == "Production Database"

    after_state = read_identity_state_v2(state)
    after_identity = next(
        identity
        for identity in after_state.identities
        if not identity.tombstone and identity.projection.alias == "prod"
    )
    assert after_identity.uuid == original_uuid
    assert after_identity.display_name == "Production Database"
    # No churn at all: two full round trips left the file exactly as it was.
    assert state.read_bytes() == settled_bytes


def test_group_membership_survives_a_mode_round_trip(tmp_path):
    """A folder is workspace state, so it neither empties nor crosses over.

    With one shared sidecar the round trip pruned every membership (the
    identity was tombstoned, and placement drops references to anything not
    currently active) and needed ``retired_group_id`` to put it back. Per
    root, the membership is simply never touched -- and the group must not
    appear in the other root's workspace at all.
    """
    repo, default_root, state, legacy = _repo(
        tmp_path,
        "Host web\n    HostName web.example.com\n",
    )
    group = repo.create_group("Servers")
    repo.assign_connection_to_group("web", group.id)
    assert [
        tuple(ref.id for ref in item.groups) for item in repo.snapshot().connections
    ] == [(group.id,)]

    isolated_root, isolated_state = _isolated_workspace(
        tmp_path, "Host other\n    HostName other.example.com\n"
    )

    isolated_snapshot = repo.transition_ssh_config(
        SshConfigStore(isolated_root, isolated=True), True, state_path=isolated_state
    )
    # The isolated workspace is its own world: the default root's folder is
    # not part of it, and its connection is not filed anywhere.
    assert [item.id for item in isolated_snapshot.connections] == ["other"]
    assert [group.id for group in isolated_snapshot.groups] == []
    assert tuple(ref.id for ref in isolated_snapshot.connections[0].groups) == ()

    snapshot = repo.transition_ssh_config(
        SshConfigStore(default_root, isolated=False),
        False,
        state_path=state,
        legacy_config_path=legacy,
    )

    assert [item.id for item in snapshot.connections] == ["web"]
    assert tuple(ref.id for ref in snapshot.connections[0].groups) == (group.id,)


def test_mode_switch_does_not_hand_one_root_identity_to_the_other(tmp_path):
    """A root switch must not let destination evidence move an identity.

    Within one root, renaming the sole Host at a unique destination is a
    rename, and the identity is expected to follow it -- that is the
    DESTINATION_USER contract. Across an Isolated Mode switch the same
    evidence means something else entirely: the two roots are independent
    documents, and an entry in the other one that merely points at the same
    (hostname, port, user) is a different connection, not a renamed one.

    This used to be enforced by switching destination inference off for the
    duration of a mode change. It now holds structurally: the two roots never
    read each other's identities, because they do not share a file. The
    strongest form of that claim is that the two sidecars' UUID sets are
    disjoint.
    """
    repo, default_root, state, legacy = _repo(
        tmp_path,
        "Host web\n    HostName shared.example.com\n",
    )
    repo.set_display_name("web", "Default Web")
    default_uuid = next(
        identity
        for identity in read_identity_state_v2(state).identities
        if not identity.tombstone and identity.projection.alias == "web"
    ).uuid

    # Same destination, different alias, different root.
    isolated_root, isolated_state = _isolated_workspace(
        tmp_path, "Host prod\n    HostName shared.example.com\n"
    )

    snapshot = repo.transition_ssh_config(
        SshConfigStore(isolated_root, isolated=True), True, state_path=isolated_state
    )

    assert [item.id for item in snapshot.connections] == ["prod"]
    # The isolated root's own entry is its own connection: it must not
    # inherit the default root's identity just for sharing a destination.
    assert snapshot.connections[0].display_name != "Default Web"
    isolated_identity = next(
        identity
        for identity in read_identity_state_v2(isolated_state).identities
        if not identity.tombstone and identity.projection.alias == "prod"
    )
    assert isolated_identity.uuid != default_uuid

    # And the default root's identity is still intact on the way back.
    snapshot = repo.transition_ssh_config(
        SshConfigStore(default_root, isolated=False),
        False,
        state_path=state,
        legacy_config_path=legacy,
    )
    assert [item.id for item in snapshot.connections] == ["web"]
    assert snapshot.connections[0].display_name == "Default Web"
    restored = next(
        identity
        for identity in read_identity_state_v2(state).identities
        if not identity.tombstone and identity.projection.alias == "web"
    )
    assert restored.uuid == default_uuid

    # The two workspaces share no identity whatsoever.
    default_uuids = {
        identity.uuid for identity in read_identity_state_v2(state).identities
    }
    isolated_uuids = {
        identity.uuid for identity in read_identity_state_v2(isolated_state).identities
    }
    assert default_uuids.isdisjoint(isolated_uuids)


def test_same_alias_in_both_roots_is_two_different_connections(tmp_path):
    """The same Host name in both roots names two unrelated servers.

    This is the normal shape of an Isolated config seeded from ~/.ssh/config
    and then allowed to drift: both roots declare ``Host web``, pointing at
    different machines. EXACT_ALIAS is the strongest matching rule and was
    deliberately left untouched by the mode-switch heuristics, so with one
    shared sidecar the isolated ``web`` inherited the default ``web``'s UUID
    and display name outright -- the user's label for their production server
    silently reattached to a different host. Nothing guarded this; per-root
    sidecars make it impossible.
    """
    repo, default_root, state, legacy = _repo(
        tmp_path,
        "Host web\n    HostName default.example.com\n",
    )
    repo.set_display_name("web", "My Production Server")
    default_uuid = next(
        identity
        for identity in read_identity_state_v2(state).identities
        if not identity.tombstone and identity.projection.alias == "web"
    ).uuid

    isolated_root, isolated_state = _isolated_workspace(
        tmp_path, "Host web\n    HostName isolated.example.com\n"
    )
    snapshot = repo.transition_ssh_config(
        SshConfigStore(isolated_root, isolated=True), True, state_path=isolated_state
    )

    assert [item.id for item in snapshot.connections] == ["web"]
    assert snapshot.connections[0].display_name != "My Production Server"
    isolated_uuid = next(
        identity
        for identity in read_identity_state_v2(isolated_state).identities
        if not identity.tombstone and identity.projection.alias == "web"
    ).uuid
    assert isolated_uuid != default_uuid

    # Back in the default root, the label still belongs to the right server.
    snapshot = repo.transition_ssh_config(
        SshConfigStore(default_root, isolated=False),
        False,
        state_path=state,
        legacy_config_path=legacy,
    )
    assert snapshot.connections[0].display_name == "My Production Server"


def test_mode_switch_does_not_resurrect_the_other_workspaces_tombstones(tmp_path):
    """Entering a root is not an undelete.

    While one sidecar backed both roots, leaving a root tombstoned everything
    in it and returning had to resurrect it, so a switch was also a bulk
    undelete -- and with two tombstones for one alias the winner came down to
    a ``retired_generation`` tie-break (covered directly in
    ``tests/core/test_connection_identity_reconciliation.py``). Per root there
    is nothing to undo: a tombstone in a workspace means the user genuinely
    deleted that connection there, and re-adding the alias is a new
    connection, exactly as it is on an ordinary reload.
    """
    repo, default_root, state, legacy = _repo(
        tmp_path,
        "Host prod\n    HostName prod.example.com\n",
    )
    isolated_root, isolated_state = _isolated_workspace(
        tmp_path, "Host prod\n    HostName prod.example.com\n"
    )

    # Give the isolated workspace a genuine, previously deleted "prod".
    repo.transition_ssh_config(
        SshConfigStore(isolated_root, isolated=True), True, state_path=isolated_state
    )
    repo.set_display_name("prod", "Isolated Prod")
    deleted_uuid = next(
        identity
        for identity in read_identity_state_v2(isolated_state).identities
        if not identity.tombstone and identity.projection.alias == "prod"
    ).uuid
    isolated_root.write_text("")
    repo.reload()
    tombstoned = next(
        identity
        for identity in read_identity_state_v2(isolated_state).identities
        if identity.uuid == deleted_uuid
    )
    assert tombstoned.tombstone is True

    # Leave and come back with the alias restored in the file.
    repo.transition_ssh_config(
        SshConfigStore(default_root, isolated=False),
        False,
        state_path=state,
        legacy_config_path=legacy,
    )
    isolated_root.write_text("Host prod\n    HostName prod.example.com\n")
    snapshot = repo.transition_ssh_config(
        SshConfigStore(isolated_root, isolated=True), True, state_path=isolated_state
    )

    assert [item.id for item in snapshot.connections] == ["prod"]
    live = next(
        identity
        for identity in read_identity_state_v2(isolated_state).identities
        if not identity.tombstone and identity.projection.alias == "prod"
    )
    assert live.uuid != deleted_uuid
    assert live.display_name != "Isolated Prod"
    still_dead = next(
        identity
        for identity in read_identity_state_v2(isolated_state).identities
        if identity.uuid == deleted_uuid
    )
    assert still_dead.tombstone is True


def test_loads_non_ssh_records_from_state_file(tmp_path):
    state = tmp_path / "connections.json"
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [
                {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5", "port": 2323}
            ],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    repo, root, _, _ = _repo(tmp_path)
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["tel"]
    assert snap.connections[0].protocol == "telnet"


def test_loads_groups_and_metadata_from_state_file(tmp_path):
    state = tmp_path / "connections.json"
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [],
            "groups": {
                "groups": {
                    "prod": {
                        "id": "prod",
                        "name": "Production",
                        "order": 0,
                        "color": "#ff0000",
                        "connection_ids": ["web"],
                    }
                },
                "root_connections": [],
            },
            "metadata": {"web": {"pinned": True, "tags": ["prod"]}},
        },
    )
    repo, root, _, _ = _repo(
        tmp_path, "Host web\n    HostName example.com\n    User alice\n"
    )
    snap = repo.snapshot()
    assert [g.id for g in snap.groups] == ["prod"]
    group = snap.groups[0]
    assert group.name == "Production"
    assert group.color == "#ff0000"
    assert group.connection_ids == ("web",)
    assert snap.root_connection_ids == ()
    assert [m.connection_id for m in snap.metadata] == ["web"]
    assert snap.metadata[0].values["pinned"] is True
    assert snap.connections[0].groups[0].id == "prod"


def test_migrates_legacy_config_json(tmp_path):
    legacy = tmp_path / "config.json"
    legacy.write_text(
        json.dumps(
            {
                "connections": {
                    "non_ssh": [
                        {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"}
                    ]
                },
                "connection_groups": {
                    "groups": {
                        "prod": {"id": "prod", "name": "Production", "connections": ["web"]}
                    },
                    "connections": {"web": "prod"},
                    "root_connections": [],
                },
                "connections_meta": {"web": {"pinned": True}},
            }
        )
    )
    repo, root, state, _ = _repo(
        tmp_path, "Host web\n    HostName example.com\n    User alice\n"
    )
    snap = repo.snapshot()
    assert [c.id for c in snap.connections] == ["web", "tel"]
    assert [g.id for g in snap.groups] == ["prod"]
    assert snap.metadata[0].values["pinned"] is True
    # The dedicated file was written; legacy values were not deleted.
    assert state.exists()
    original = json.loads(legacy.read_text())
    assert "web" in original["connections_meta"]


def test_isolated_workspace_never_inherits_legacy_config_json(tmp_path):
    """A first switch to Isolated Mode must not import the default's folders.

    The legacy ``config.json`` connection state predates per-root sidecars and
    belongs to the default root alone. A brand-new isolated sidecar is absent
    on disk, and the absent-sidecar branch is exactly where that legacy
    migration runs -- so without an owner check, the very first switch would
    copy every default-mode group, tag and pin into the isolated workspace and
    re-create the leak this split exists to close.
    """
    legacy = tmp_path / "config.json"
    legacy.write_text(
        json.dumps(
            {
                "connection_groups": {
                    "groups": {
                        "prod": {"id": "prod", "name": "Production", "connections": ["web"]}
                    },
                    "connections": {"web": "prod"},
                    "root_connections": [],
                },
                "connections_meta": {"web": {"pinned": True}},
            }
        )
    )
    repo, default_root, state, legacy_path = _repo(
        tmp_path, "Host web\n    HostName example.com\n"
    )
    # The default root does own that legacy state.
    assert [group.id for group in repo.snapshot().groups] == ["prod"]

    isolated_root, isolated_state = _isolated_workspace(
        tmp_path, "Host web\n    HostName isolated.example.com\n"
    )
    snapshot = repo.transition_ssh_config(
        SshConfigStore(isolated_root, isolated=True),
        True,
        state_path=isolated_state,
        legacy_config_path=None,
    )

    assert [item.id for item in snapshot.connections] == ["web"]
    assert [group.id for group in snapshot.groups] == []
    assert snapshot.metadata == ()


def test_no_partial_state_when_ssh_config_unreadable(tmp_path):
    root = tmp_path / "ssh_config"
    root.write_text("Host web\n    HostName example.com\n")
    repo, root, state, legacy = _repo(tmp_path, "Host web\n    HostName example.com\n")
    before = repo.snapshot()
    # A subsequent reload with an unreadable tree must leave state untouched:
    # replace the config with a directory so reading it fails.
    root.unlink()
    root.mkdir()
    with pytest.raises(CoreError):
        repo.reload()
    assert repo.snapshot().connections == before.connections
    assert repo.snapshot().generation == before.generation


def _quarantine_copies(tmp_path):
    return sorted(
        item for item in tmp_path.iterdir() if ".corrupt-" in item.name
    )


def test_malformed_canonical_state_is_salvaged_and_stays_writable(
    tmp_path, caplog
):
    """Bytes that are not JSON support no salvage, but must not block saving.

    The damaged file is copied aside first, so starting a new sidecar never
    destroys the only copy of whatever it held.
    """
    root = tmp_path / "ssh_config"
    root.write_text("Host web\n    HostName web.example\n")
    state = tmp_path / "connections.json"
    state.write_bytes(b"{not-json")
    before = state.read_bytes()
    with caplog.at_level(logging.WARNING):
        repo, _root, _state, _legacy = _repo(tmp_path)
    assert [record.id for record in repo.snapshot().connections] == ["web"]
    assert repo._identity_state_unavailable is False
    quarantined = _quarantine_copies(tmp_path)
    assert [item.read_bytes() for item in quarantined] == [before]
    assert "unreadable" in caplog.text
    assert repo.create_connection(
        {"nickname": "fresh", "hostname": "fresh.example", "protocol": "ssh"}
    ).id == "fresh"


def test_unsupported_canonical_state_is_kept_verbatim_before_salvage(tmp_path):
    """A future version is a downgrade, not corruption.

    The newer document is copied aside byte-for-byte before this build writes
    its own, so running an older SSH Pilot never silently destroys state the
    newer one can still read.
    """
    state = tmp_path / "connections.json"
    _write_state(
        state,
        {
            "version": 99,
            "non_ssh_connections": [],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    before = state.read_bytes()
    repo, _root, _state, _legacy = _repo(
        tmp_path, "Host web\n    HostName web.example\n"
    )
    assert [record.id for record in repo.snapshot().connections] == ["web"]
    assert repo._identity_state_unavailable is False
    quarantined = _quarantine_copies(tmp_path)
    assert [item.read_bytes() for item in quarantined] == [before]


@pytest.mark.parametrize(
    "groups",
    [
        {
            "g1": {
                "id": "g1",
                "name": "G1",
                "parent_id": "missing",
            }
        },
        {
            "g1": {
                "id": "g1",
                "name": "G1",
                "parent_id": "g2",
            },
            "g2": {
                "id": "g2",
                "name": "G2",
                "parent_id": "g1",
            },
        },
    ],
    ids=["unknown-parent", "parent-cycle"],
)
def test_inconsistent_canonical_groups_do_not_block_ssh_startup(
    tmp_path, groups
):
    state = tmp_path / "connections.json"
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [],
            "groups": {"groups": groups, "root_connections": []},
            "metadata": {},
        },
    )
    before = state.read_bytes()
    repo, _root, _state, _legacy = _repo(
        tmp_path, "Host web\n    HostName web.example\n"
    )
    assert [record.id for record in repo.snapshot().connections] == ["web"]
    assert repo.snapshot().groups == ()
    assert state.read_bytes() == before


def test_dormant_root_order_survives_unrelated_sidecar_writes(tmp_path):
    state = tmp_path / "connections.json"
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [],
            "groups": {
                "groups": {},
                "root_connections": ["A", "MISSING", "B"],
            },
            "metadata": {},
        },
    )
    repo, root, _state, _legacy = _repo(
        tmp_path,
        "Host A\n    HostName a.example\n\n"
        "Host B\n    HostName b.example\n",
    )
    assert repo.snapshot().root_connection_ids == ("A", "B")

    repo.update_connection_metadata("A", {"pinned": True})
    assert _v1_projection(state)["groups"]["root_connections"] == ["A", "B"]

    group = repo.create_group("Production")
    repo.rename_group(group.id, "Production Servers")
    repo.set_group_color(group.id, "#ff0000")
    assert _v1_projection(state)["groups"]["root_connections"] == ["A", "B"]

    root.write_text(
        "Host A\n    HostName a.example\n\n"
        "Host MISSING\n    HostName missing.example\n\n"
        "Host B\n    HostName b.example\n"
    )
    assert repo.reload().root_connection_ids == ("A", "MISSING", "B")


def test_external_root_removal_stays_dormant_but_managed_delete_removes_it(
    tmp_path,
):
    repo, root, state, _legacy = _repo(
        tmp_path,
        "Host A\n    HostName a.example\n\n"
        "Host B\n    HostName b.example\n",
    )

    root.write_text("Host B\n    HostName b.example\n")
    assert repo.reload().root_connection_ids == ("B",)
    assert _v1_projection(state)["groups"]["root_connections"] == ["B"]

    root.write_text(
        "Host A\n    HostName a.example\n\n"
        "Host B\n    HostName b.example\n",
    )
    repo.reload()
    repo.delete_connection("A")
    assert _v1_projection(state)["groups"]["root_connections"] == ["B"]


# ---------------------------------------------------------------------------
# Snapshot validation
# ---------------------------------------------------------------------------


def test_snapshot_filters_unknown_group_membership(tmp_path):
    state = tmp_path / "connections.json"
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [],
            "groups": {
                "groups": {
                    "g1": {"id": "g1", "name": "G1", "connection_ids": ["ghost"]}
                },
                "root_connections": [],
            },
            "metadata": {},
        },
    )
    repo, _root, state, _ = _repo(tmp_path)
    assert repo.snapshot().groups[0].connection_ids == ()
    assert _v1_projection(state)["groups"]["groups"]["g1"][
        "connection_ids"
    ] == []


# ---------------------------------------------------------------------------
# Reload and generation
# ---------------------------------------------------------------------------


def test_stable_noop_reload_does_not_increment_generation(tmp_path):
    repo, root, state, _ = _repo(
        tmp_path, "Host web\n    HostName example.com\n"
    )
    assert repo.snapshot().generation == 0
    after = repo.reload()
    assert after.generation == 0


def test_reload_after_external_change_increments_generation(tmp_path):
    repo, root, state, _ = _repo(
        tmp_path, "Host web\n    HostName example.com\n"
    )
    root.write_text(
        "Host web\n    HostName example.com\n\n"
        "Host other\n    HostName o.example.com\n"
    )
    events = []
    repo.add_listener(lambda change: events.append(change))
    after = repo.reload()
    assert after.generation == 1
    assert [c.id for c in after.connections] == ["web", "other"]
    assert len(events) == 1
    assert events[0].before.generation == 0
    assert events[0].after.generation == 1


def test_reload_after_state_file_change(tmp_path):
    repo, root, state, _ = _repo(tmp_path)
    _write_state(
        state,
        {
            "version": 1,
            "non_ssh_connections": [
                {"nickname": "tel", "protocol": "telnet", "hostname": "10.0.0.5"}
            ],
            "groups": {"groups": {}, "root_connections": []},
            "metadata": {},
        },
    )
    after = repo.reload()
    assert after.generation == 1
    assert [c.id for c in after.connections] == ["tel"]


# ---------------------------------------------------------------------------
# Listeners and threads
# ---------------------------------------------------------------------------


def test_listener_reentrancy(tmp_path):
    repo, root, state, _ = _repo(tmp_path)
    seen = []

    def callback(change):
        seen.append(change.after.generation)
        # Re-entrant snapshot from inside the callback must not deadlock.
        assert repo.snapshot().generation == change.after.generation

    repo.add_listener(callback)
    root.write_text("Host a\n    HostName a.example.com\n")
    repo.reload()
    assert seen == [1]


def test_listener_runs_after_repository_lock_release(tmp_path):
    repo, root, _state, _ = _repo(tmp_path)
    completed = threading.Event()

    def callback(change):
        assert repo.snapshot().generation == change.after.generation
        reader = threading.Thread(target=lambda: (repo.snapshot(), completed.set()))
        reader.start()
        reader.join(60)
        assert completed.is_set()

    repo.add_listener(callback)
    root.write_text("Host a\n    HostName a.example.com\n")
    repo.reload()


def test_thread_serialization(tmp_path):
    repo, root, state, _ = _repo(tmp_path)
    errors = []
    barrier = threading.Barrier(3)

    def reader():
        barrier.wait()
        try:
            for _ in range(20):
                repo.snapshot()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def writer():
        barrier.wait()
        try:
            for i in range(20):
                root.write_text(f"Host h{i}\n    HostName h{i}.example.com\n")
                repo.reload()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=reader), threading.Thread(target=writer)]
    for t in threads:
        t.start()
    barrier.wait()
    for t in threads:
        t.join()
    assert not errors


def test_discover_paths(tmp_path):
    root = tmp_path / "ssh_config"
    root.write_text("Host web\n    HostName example.com\n")
    state = tmp_path / "connections.json"
    repo, root, state, _ = _repo(
        tmp_path, "Host web\n    HostName example.com\n"
    )
    paths = repo.discover_paths()
    assert state in paths
    assert any(str(p) == str(root) for p in paths)


# ---------------------------------------------------------------------------
# Editor records
# ---------------------------------------------------------------------------


def test_editor_record_carries_generation(tmp_path):
    repo, root, state, _ = _repo(
        tmp_path, "Host web\n    HostName example.com\n"
    )
    editor = repo.get_editor_record("web")
    assert editor is not None
    assert editor.generation == 0
    assert editor.source  # daemon-recorded source metadata


def test_a_host_alias_longer_than_a_label_does_not_stop_the_store(tmp_path):
    # ANT-2026-FAG959QJ: the label falls back to the alias, which failed the
    # summary's length check and kept the daemon from starting.
    from pathlib import Path

    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    config = tmp_path / "config"
    config.write_text("Host " + "a" * 600 + "\n  HostName x\nHost ok\n  HostName y\n")
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(Path(config)), state_path=tmp_path / "c.json",
        legacy_config_path=None, isolated=False,
    )
    ids = sorted(len(c.id) for c in repo.snapshot().connections)
    assert ids == [2, 600]
