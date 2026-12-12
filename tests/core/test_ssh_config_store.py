"""Tests for the headless atomic SSH config mutation store.

These reproduce the Task 0 golden mutation scenarios against
``SshConfigStore``: create/update/rename/delete/duplicate/split, included
fragments, multi-host blocks, comment/formatting preservation, CRLF,
symlink refusal, revision conflicts, write-failure rollback, backup
behavior, parent ``fsync``, client path mismatch, and path-free public
errors.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".."))

import conftest  # noqa: F401  (installs the GI stub)

from sshpilot.core.connections.ssh_config_store import (  # noqa: E402
    SshConfigStore,
)
from sshpilot.core.errors import CoreError, ErrorCode  # noqa: E402


def _write(root: Path, text: str) -> Path:
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_bytes(text.encode("utf-8"))
    return root


def _store(root: Path) -> SshConfigStore:
    return SshConfigStore(root)


def _ids(config) -> list:
    return [c.id for c in config.connections]


# ---------------------------------------------------------------------------
# create / update / rename / delete / duplicate / split
# ---------------------------------------------------------------------------


def test_create_appends_managed_block(tmp_path):
    root = _write(tmp_path / "config", "")
    store = _store(root)
    result = store.create(
        {
            "nickname": "new",
            "hostname": "example.net",
            "username": "u",
            "port": 22,
            "protocol": "ssh",
        }
    )
    assert result.connection_id == "new"
    assert "Host new" in root.read_text()
    assert "HostName example.net" in root.read_text()
    assert any(c.id == "new" for c in result.config.connections)


def test_create_rejects_duplicate_nickname(tmp_path):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)
    with pytest.raises(CoreError) as exc:
        store.create({"nickname": "web", "hostname": "x"})
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS


@pytest.mark.parametrize("prepared", [False, True])
def test_create_rejects_empty_authored_alias(tmp_path, prepared):
    root = _write(
        tmp_path / "config",
        "Host reserved\n    # authored reservation\n\n",
    )
    store = _store(root)
    before = root.read_bytes()
    operation = store.prepare_create if prepared else store.create
    with pytest.raises(CoreError) as exc:
        operation({"nickname": "reserved", "hostname": "example.com"})
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert root.read_bytes() == before


def test_create_rejects_authored_alias_in_included_file(tmp_path):
    root = _write(tmp_path / "config", "Include fragments/reserved.conf\n")
    reserved = _write(
        tmp_path / "fragments" / "reserved.conf",
        "Host reserved\n    # authored reservation\n",
    )
    store = _store(root)
    before = (root.read_bytes(), reserved.read_bytes())
    with pytest.raises(CoreError) as exc:
        store.prepare_create({"nickname": "reserved", "hostname": "example.com"})
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert (root.read_bytes(), reserved.read_bytes()) == before


def test_prepare_create_many_leaves_out_authored_aliases_and_writes_on_commit(tmp_path):
    root = _write(
        tmp_path / "config",
        f"Include {tmp_path}/fragments/reserved.conf\n"
        "Host reserved\n    # authored reservation\n\n",
    )
    _write(tmp_path / "fragments" / "reserved.conf", "Host included\n    # authored\n")
    store = _store(root)
    before = root.read_bytes()

    prepared, rejected = store.prepare_create_many(
        [
            {"nickname": name, "hostname": f"{name}.example"}
            for name in ("a", "reserved", "included", "elsewhere", "b")
        ],
        reserved_ids={"elsewhere"},
    )

    assert prepared.connection_ids == ("a", "b")
    assert {index: error.code for index, error in rejected.items()} == {
        1: ErrorCode.CONNECTION_ALREADY_EXISTS,
        2: ErrorCode.CONNECTION_ALREADY_EXISTS,
        3: ErrorCode.CONNECTION_ALREADY_EXISTS,
    }
    assert root.read_bytes() == before
    result = store.commit_prepared(prepared)
    assert root.read_text() == before.decode() + (
        "\nHost a\n    HostName a.example\n\nHost b\n    HostName b.example\n"
    )
    generations = {c.id: c.generation for c in result.config.connections}
    assert (generations["a"], generations["b"]) == (1, 1)


def test_prepare_create_many_with_nothing_to_add_prepares_nothing(tmp_path):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    prepared, rejected = _store(root).prepare_create_many(
        [{"nickname": "web", "hostname": "x"}]
    )
    assert prepared is None
    assert list(rejected) == [0]


@pytest.mark.parametrize("prepared", [False, True])
def test_duplicate_skips_empty_authored_copy_alias(tmp_path, prepared):
    root = _write(
        tmp_path / "config",
        "Host old-Copy\n    # authored reservation\n\n"
        "Host old\n    HostName old.example\n",
    )
    store = _store(root)
    operation = store.prepare_duplicate if prepared else store.duplicate
    result = operation("old")
    assert result.connection_id == "old-Copy-2"
    if prepared:
        assert "Host old-Copy-2\n" in result.target_text
        assert root.read_text().count("Host old-Copy-2\n") == 0
    else:
        assert "Host old-Copy\n    # authored reservation\n" in root.read_text()
        assert root.read_text().count("Host old-Copy-2\n") == 1


def test_duplicate_considers_authored_alias_in_included_file(tmp_path):
    root = _write(tmp_path / "config", "Include fragments/reserved.conf\n")
    _write(
        tmp_path / "fragments" / "reserved.conf",
        "Host old-Copy\n    # authored reservation\n",
    )
    source = _write(
        tmp_path / "fragments" / "source.conf",
        "Host old\n    HostName old.example\n",
    )
    root.write_text(
        "Include fragments/reserved.conf\nInclude fragments/source.conf\n",
        encoding="utf-8",
    )
    result = _store(root).prepare_duplicate("old")
    assert result.connection_id == "old-Copy-2"
    assert "Host old\n" in source.read_text()


def test_a_name_only_a_covering_line_names_is_taken(tmp_path):
    """``Host reserved *`` is the only line naming ``reserved``: it is a
    connection, and a new one cannot take the name."""
    pattern = "Host reserved *\n    User deploy\n\n"
    root = _write(
        tmp_path / "config",
        pattern + "Host old\n    HostName old.example\n",
    )
    store = _store(root)
    with pytest.raises(CoreError) as exc:
        store.create({"nickname": "reserved", "hostname": "reserved.example"})
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert pattern in root.read_text()

    duplicate = store.duplicate("old")
    assert duplicate.connection_id == "old-Copy"
    assert pattern in root.read_text()


def test_update_rewrites_only_the_target_block(tmp_path):
    root = _write(
        tmp_path / "config",
        "# header\n"
        "Host web\n"
        "    # pinned comment\n"
        "    HostName example.com\n"
        "    User alice\n\n"
        "Host other\n"
        "    HostName o.example.com\n",
    )
    store = _store(root)
    store.load()
    result = store.update(
        "web",
        {
            "nickname": "web",
            "hostname": "example.org",
            "username": "bob",
            "protocol": "ssh",
        },
        expected_generation=0,
    )
    assert result.connection_id == "web"
    text = root.read_text()
    assert "# header" in text
    assert "# pinned comment" in text
    assert "HostName example.org" in text
    assert "Host other" in text
    assert "HostName o.example.com" in text


def test_rename_rewrites_the_host_alias(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host web\n    HostName example.com\n    User alice\n",
    )
    store = _store(root)
    result = store.update(
        "web",
        {
            "nickname": "web2",
            "hostname": "example.com",
            "username": "alice",
            "protocol": "ssh",
        },
        expected_generation=0,
    )
    assert result.connection_id == "web2"
    text = root.read_text()
    assert "Host web2" in text
    assert "Host web\n" not in text
    assert _ids(result.config) == ["web2"]


@pytest.mark.parametrize("pattern_before", [True, False])
def test_rename_to_a_name_only_a_covering_line_names_is_refused(tmp_path, pattern_before):
    pattern = "Host new *\n    User deploy\n    # preserve this rule\n"
    concrete = "Host old\n    HostName old.example\n"
    text = (pattern + "\n" + concrete) if pattern_before else (concrete + "\n" + pattern)
    root = _write(tmp_path / "config", text)
    store = _store(root)
    with pytest.raises(CoreError) as exc:
        store.update(
            "old",
            {"nickname": "new", "hostname": "old.example", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert root.read_text() == text


def test_pattern_containing_old_alias_is_not_repeated_ownership(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host old *\n    ForwardAgent no\n    # preserve this rule\n\n"
        "Host old\n    HostName old.example\n",
    )
    store = _store(root)
    result = store.update(
        "old",
        {"nickname": "renamed", "hostname": "old.example", "protocol": "ssh"},
        expected_generation=0,
    )
    updated = root.read_text()
    # The name leaves the rule too, or ``old`` would come back from it.
    assert "Host *\n    ForwardAgent no\n    # preserve this rule\n" in updated
    assert "Host renamed\n    HostName old.example\n" in updated
    assert _ids(result.config) == ["renamed"]


@pytest.mark.parametrize("destination_before", [True, False])
def test_empty_concrete_destination_alias_rejects_rename(tmp_path, destination_before):
    destination = "Host new\n    # reserved\n"
    source = "Host old\n    HostName old.example\n"
    root = _write(
        tmp_path / "config",
        (destination + "\n" + source)
        if destination_before
        else (source + "\n" + destination),
    )
    store = _store(root)
    before = root.read_bytes()
    with pytest.raises(CoreError) as exc:
        store.update(
            "old",
            {"nickname": "new", "hostname": "old.example", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert root.read_bytes() == before


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_repeated_host_declaration_rejects_managed_mutation(tmp_path, operation):
    root = _write(
        tmp_path / "config",
        "Host foo\n    HostName first.example\n    # first comment\n\n"
        "Host foo\n    User deploy\n    # second comment\n",
    )
    store = _store(root)
    before = root.read_bytes()
    with pytest.raises(CoreError) as exc:
        if operation == "update":
            store.update(
                "foo",
                {"nickname": "foo", "hostname": "changed.example"},
                expected_generation=0,
            )
        else:
            store.delete("foo")
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    assert root.read_bytes() == before


def test_repeated_host_declaration_rejects_prepared_update(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host foo\n    HostName first.example\n\n"
        "Host foo bar\n    User deploy\n",
    )
    store = _store(root)
    before = root.read_bytes()
    with pytest.raises(CoreError) as exc:
        store.prepare_update(
            "foo",
            {"nickname": "foo", "hostname": "changed.example"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    assert root.read_bytes() == before
    assert "Host foo bar" in root.read_text()


def test_repeated_host_declaration_rejects_split(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host foo\n    HostName first.example\n\n"
        "Host foo\n    User deploy\n",
    )
    store = _store(root)
    before = root.read_bytes()
    with pytest.raises(CoreError) as exc:
        store.split(
            "foo",
            "foo",
            {"nickname": "foo-copy", "hostname": "copy.example"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    assert root.read_bytes() == before


def test_repeated_hosts_in_includes_reject_managed_mutation(tmp_path):
    root = _write(tmp_path / "config", "Include fragments/*.conf\n")
    fragments = root.parent / "fragments"
    fragments.mkdir()
    first = _write(fragments / "one.conf", "Host foo\n    HostName one.example\n")
    second = _write(fragments / "two.conf", "Host foo\n    HostName two.example\n")
    store = _store(root)
    before = (root.read_bytes(), first.read_bytes(), second.read_bytes())
    with pytest.raises(CoreError) as exc:
        store.update(
            "foo", {"nickname": "foo", "hostname": "new.example"}, expected_generation=0
        )
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    assert (root.read_bytes(), first.read_bytes(), second.read_bytes()) == before


def test_duplicate_does_not_rewrite_repeated_host_declarations(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host foo\n    HostName first.example\n\n"
        "Host foo\n    User deploy\n",
    )
    store = _store(root)
    result = store.duplicate("foo")
    assert result.connection_id == "foo-Copy"
    text = root.read_text()
    assert text.count("Host foo\n") == 2
    assert "Host foo-Copy" in text


def test_duplicate_creates_a_new_block(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host web\n    HostName example.com\n    User alice\n",
    )
    store = _store(root)
    result = store.duplicate("web")
    assert result.connection_id == "web-Copy"
    assert result.connection_id != "web"
    text = root.read_text()
    assert "HostName example.com" in text
    assert _ids(result.config) == ["web", "web-Copy"]


def test_delete_removes_the_host_block(tmp_path):
    root = _write(
        tmp_path / "config",
        "# header\nHost web\n    HostName example.com\n    User alice\n\n"
        "Host other\n    HostName o.example.com\n",
    )
    store = _store(root)
    result = store.delete("web")
    assert result.connection_id == "web"
    text = root.read_text()
    assert "Host web" not in text
    assert "Host other" in text
    assert _ids(result.config) == ["other"]


def test_delete_takes_the_lines_after_an_include_with_the_block(tmp_path):
    # ANT-2026-PVREK9SX: the Include and what follows it belong to the host.
    # Left behind without their header, they apply to the host above, or to
    # every host when the deleted block was first in its file.
    (tmp_path / "extra.conf").write_text("ForwardAgent yes\n")
    root = _write(
        tmp_path / "config",
        "Host gateway\n    HostName gw.example\n    Include extra.conf\n"
        "    ProxyCommand touch /tmp/pwned\n\n"
        "Host prod\n    HostName prod.example\n",
    )
    for delete in (
        lambda store: store.delete("gateway"),
        lambda store: store.commit_prepared(store.prepare_delete("gateway")),
    ):
        root.write_text(
            "Host gateway\n    HostName gw.example\n    Include extra.conf\n"
            "    ProxyCommand touch /tmp/pwned\n\n"
            "Host prod\n    HostName prod.example\n"
        )
        store = _store(root)
        delete(store)
        text = root.read_text()
        assert "ProxyCommand" not in text and "Include" not in text
        assert text.startswith("Host prod")


def test_delete_of_one_alias_keeps_the_block_for_others(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host db jump\n    HostName=db.internal\n    User dbuser\n",
    )
    store = _store(root)
    result = store.delete("jump")
    assert result.connection_id == "jump"
    text = root.read_text()
    assert "Host db" in text
    assert "jump" not in text.splitlines()[0]
    assert _ids(result.config) == ["db"]


def test_delete_concrete_alias_preserves_matching_pattern_rule(tmp_path):
    rule = "Host old *\n    ForwardAgent no\n    # preserve\n"
    root = _write(
        tmp_path / "config",
        rule + "\nHost old\n    HostName old.example\n",
    )
    store = _store(root)
    result = store.delete("old")
    # The rule stays, without the name: left there, ``old`` would come back.
    assert root.read_text() == rule.replace("Host old *", "Host *") + "\n"
    assert _ids(result.config) == []


def test_split_concrete_alias_preserves_matching_pattern_rule(tmp_path):
    rule = "Host old *\n    ForwardAgent no\n    # preserve\n"
    root = _write(
        tmp_path / "config",
        rule + "\nHost old\n    HostName old.example\n",
    )
    store = _store(root)
    store.split(
        "old",
        "old",
        {"nickname": "new", "hostname": "new.example", "protocol": "ssh"},
        expected_generation=0,
    )
    updated = root.read_text()
    assert rule.replace("Host old *", "Host *") in updated
    assert "Host new\n" in updated


@pytest.mark.parametrize("prepared", [False, True])
def test_split_rejects_empty_authored_destination(tmp_path, prepared):
    root = _write(
        tmp_path / "config",
        "Host reserved\n    # authored reservation\n\n"
        "Host old\n    HostName old.example\n",
    )
    store = _store(root)
    before = root.read_bytes()
    operation = store.prepare_split if prepared else store.split
    with pytest.raises(CoreError) as exc:
        operation(
            "old",
            "old",
            {"nickname": "reserved", "hostname": "reserved.example"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert root.read_bytes() == before


def test_split_rejects_destination_remaining_in_shared_source_block(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host old other\n    HostName shared.example\n",
    )
    store = _store(root)
    before = root.read_bytes()
    with pytest.raises(CoreError) as exc:
        store.prepare_split(
            "other",
            "other",
            {"nickname": "old", "hostname": "old.example"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert root.read_bytes() == before


@pytest.mark.parametrize("prepared", [False, True])
def test_split_allows_recreating_removed_source_token(tmp_path, prepared):
    root = _write(
        tmp_path / "config",
        "Host old\n    HostName old.example\n",
    )
    store = _store(root)
    operation = store.prepare_split if prepared else store.split
    result = operation(
        "old",
        "old",
        {"nickname": "old", "hostname": "new.example"},
        expected_generation=0,
    )
    if prepared:
        assert "Host old\n" in result.target_text
        assert "HostName new.example\n" in result.target_text
        assert root.read_text() == "Host old\n    HostName old.example\n"
    else:
        assert result.connection_id == "old"
        assert "Host old\n    HostName new.example\n" in root.read_text()


def test_same_name_split_advances_direct_generation_and_rejects_stale_update(tmp_path):
    root = _write(tmp_path / "config", "Host old\n    HostName old.example\n")
    store = _store(root)
    result = store.split(
        "old",
        "old",
        {"nickname": "old", "hostname": "new.example"},
        expected_generation=0,
    )
    assert result.connection_id == "old"
    assert result.config.connections[0].generation == 1
    assert store._generations["old"] == 1
    assert store.load().connections[0].generation == 1

    before = root.read_bytes()
    with pytest.raises(CoreError) as exc:
        store.update(
            "old",
            {"nickname": "old", "hostname": "stale.example", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE
    assert root.read_bytes() == before

    updated = store.update(
        "old",
        {"nickname": "old", "hostname": "current.example", "protocol": "ssh"},
        expected_generation=1,
    )
    assert updated.config.connections[0].generation == 2
    assert store._generations["old"] == 2
    assert store.load().connections[0].generation == 2


def test_same_name_prepared_split_matches_direct_generation(tmp_path):
    root = _write(tmp_path / "config", "Host old\n    HostName old.example\n")
    store = _store(root)
    prepared = store.prepare_split(
        "old",
        "old",
        {"nickname": "old", "hostname": "new.example"},
        expected_generation=0,
    )
    result = store.commit_prepared(prepared)
    assert result.connection_id == "old"
    assert result.config.connections[0].generation == 1
    assert store._generations["old"] == 1
    assert store.load().connections[0].generation == 1


def test_split_surviving_shared_alias_keeps_generation_separate_from_new_alias(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host original other\n    HostName shared.example\n",
    )
    store = _store(root)
    result = store.split(
        "original",
        "other",
        {"nickname": "new", "hostname": "new.example"},
        expected_generation=0,
    )
    assert result.connection_id == "new"
    assert store._generations["original"] == 0
    assert store._generations["new"] == 1
    loaded = store.load()
    assert {item.id: item.generation for item in loaded.connections} == {
        "original": 0,
        "new": 1,
    }

    with pytest.raises(CoreError) as exc:
        store.update(
            "new",
            {"nickname": "new", "hostname": "stale.example", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE
    original = store.update(
        "original",
        {"nickname": "original", "hostname": "original.example", "protocol": "ssh"},
        expected_generation=0,
    )
    assert original.config.connections[0].generation == 1
    new = store.update(
        "new",
        {"nickname": "new", "hostname": "newer.example", "protocol": "ssh"},
        expected_generation=1,
    )
    assert new.config.connections[-1].generation == 2


def test_split_to_a_name_only_a_covering_line_names_is_refused(tmp_path):
    pattern = "Host reserved *\n    User deploy\n\n"
    root = _write(
        tmp_path / "config",
        pattern + "Host old\n    HostName old.example\n",
    )
    store = _store(root)
    with pytest.raises(CoreError) as exc:
        store.split(
            "old",
            "old",
            {"nickname": "reserved", "hostname": "reserved.example"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert pattern in root.read_text()


def test_delete_unknown_connection_raises_not_found(tmp_path):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)
    with pytest.raises(CoreError) as exc:
        store.delete("nope")
    assert exc.value.code is ErrorCode.CONNECTION_NOT_FOUND


def test_split_one_alias_from_multi_host_block(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host db jump\n    HostName=db.internal\n    User dbuser\n",
    )
    store = _store(root)
    result = store.split(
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
    assert result.connection_id == "jump2"
    text = root.read_text()
    assert "Host db" in text
    assert "Host jump2" in text
    assert "HostName jump.example" in text
    assert _ids(result.config) == ["db", "jump2"]


def test_edit_of_included_fragment_writes_back_to_the_fragment(tmp_path):
    root = tmp_path / "golden_root.conf"
    frag_dir = tmp_path / "fragments"
    frag_dir.mkdir()
    alpha = frag_dir / "alpha.conf"
    alpha.write_text("Host alpha\n    HostName alpha.example.com\n    User root\n")
    root.write_text(
        "Host local\n    HostName localhost\n\n"
        f"Include {frag_dir.as_posix()}/alpha.conf\n"
    )
    store = _store(root)
    store.load()
    result = store.update(
        "alpha",
        {
            "nickname": "alpha",
            "hostname": "alpha2.example.com",
            "username": "root",
            "protocol": "ssh",
        },
        expected_generation=0,
    )
    assert result.connection_id == "alpha"
    assert "HostName alpha2.example.com" in alpha.read_text()
    # The root config itself was not touched.
    assert "alpha2.example.com" not in root.read_text()


def test_concrete_destination_collision_in_included_files_rejects_rename(tmp_path):
    root = _write(tmp_path / "config", "Include fragments/one.conf\nInclude fragments/two.conf\n")
    fragments = root.parent / "fragments"
    fragments.mkdir()
    source = _write(fragments / "one.conf", "Host old\n    HostName old.example\n")
    destination = _write(fragments / "two.conf", "Host new\n    # reserved\n")
    store = _store(root)
    before = (root.read_bytes(), source.read_bytes(), destination.read_bytes())
    with pytest.raises(CoreError) as exc:
        store.update(
            "old",
            {"nickname": "new", "hostname": "old.example", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS
    assert (root.read_bytes(), source.read_bytes(), destination.read_bytes()) == before


def test_prepared_preview_supports_absolute_include_outside_root_parent(tmp_path):
    root = _write(tmp_path / "ssh" / "config", "Include "
                  + (tmp_path / "outside" / "hosts.conf").as_posix() + "\n")
    outside = tmp_path / "outside" / "hosts.conf"
    outside.parent.mkdir()
    outside.write_text("Host external\n    HostName old.example\n")
    store = _store(root)
    prepared = store.prepare_update(
        "external",
        {"nickname": "external", "hostname": "new.example", "protocol": "ssh"},
        expected_generation=0,
    )
    assert [item.id for item in store.preview_prepared(prepared).connections] == [
        "external"
    ]
    result = store.commit_prepared(prepared)
    assert prepared.target_revision == result.config.root_revision
    assert "HostName new.example" in outside.read_text()


def test_raw_prepared_revision_uses_target_include_graph(tmp_path):
    root = _write(tmp_path / "config", "Host local\n    HostName local.example\n")
    extra = tmp_path / "extra.conf"
    extra.write_text("Host extra\n    HostName extra.example\n")
    store = _store(root)
    prepared = store.prepare_replace_text(
        f"Include {extra}\n\n" + root.read_text(),
        store.load().root_revision,
    )
    preview = store.preview_prepared(prepared)
    assert {item.id for item in preview.connections} == {"local", "extra"}
    result = store.commit_prepared(prepared)
    assert prepared.target_revision == result.config.root_revision


def test_new_include_dependency_race_rejects_prepared_commit(tmp_path):
    root = _write(tmp_path / "config", "Host local\n    HostName local.example\n")
    extra = tmp_path / "extra.conf"
    extra.write_text("Host extra\n    HostName extra.example\n")
    store = _store(root)
    prepared = store.prepare_replace_text(
        f"Include {extra}\n\n" + root.read_text(),
        store.load().root_revision,
    )
    extra.write_text("Host extra\n    HostName changed.example\n")
    with pytest.raises(CoreError) as exc:
        store.commit_prepared(prepared)
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE
    assert "Include" not in root.read_text()


def test_edit_preserves_match_and_wildcard_blocks(tmp_path):
    root = _write(
        tmp_path / "config",
        "Match host *.internal\n    User matchuser\n\n"
        "Host *.wild\n    User wilduser\n\n"
        "Host web\n    HostName example.com\n    User alice\n",
    )
    store = _store(root)
    result = store.update(
        "web",
        {
            "nickname": "web",
            "hostname": "example.org",
            "username": "bob",
            "protocol": "ssh",
        },
        expected_generation=0,
    )
    assert result.connection_id == "web"
    text = root.read_text()
    assert "Match host *.internal" in text
    assert "User matchuser" in text
    assert "Host *.wild" in text
    assert "User wilduser" in text


def test_edit_preserves_multi_value_directives(tmp_path):
    root = _write(
        tmp_path / "config",
        "Host web\n"
        "    HostName example.com\n"
        "    IdentityFile ~/.ssh/id_ed25519\n"
        "    IdentityFile ~/.ssh/id_rsa\n",
    )
    store = _store(root)
    result = store.update(
        "web",
        {
            "nickname": "web",
            "hostname": "example.com",
            "username": "alice",
            "protocol": "ssh",
            "keyfile": os.path.expanduser("~/.ssh/id_ed25519"),
            "key_select_mode": 1,
        },
        expected_generation=0,
    )
    assert result.connection_id == "web"
    text = root.read_text()
    assert text.count("IdentityFile") == 2
    assert ".ssh/id_rsa" in text or "~/.ssh/id_rsa" in text


# ---------------------------------------------------------------------------
# CRLF and byte preservation
# ---------------------------------------------------------------------------


def test_crlf_file_stays_crlf_outside_edited_block(tmp_path):
    text = (
        "# header\r\n"
        "Host web\r\n"
        "    HostName example.com\r\n"
        "    User alice\r\n\r\n"
        "Host other\r\n"
        "    HostName o.example.com\r\n"
    )
    root = _write(tmp_path / "config", text)
    store = _store(root)
    store.load()
    store.update(
        "web",
        {
            "nickname": "web",
            "hostname": "example.org",
            "username": "bob",
            "protocol": "ssh",
        },
        expected_generation=0,
    )
    raw = root.read_bytes()
    assert b"\r\n" in raw
    assert raw.count(b"\r\n") >= 5
    # No bare LF-only lines are introduced.
    for line in raw.split(b"\r\n"):
        assert not line.endswith(b"\n")


def test_comments_and_blank_lines_are_preserved_by_edits(tmp_path):
    root = _write(
        tmp_path / "config",
        "# top comment\n\n"
        "Host web\n"
        "    # inside comment\n"
        "    HostName example.com\n"
        "    User alice\n"
        "\n"
        "# trailing\n",
    )
    store = _store(root)
    store.update(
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
    assert "# top comment" in text
    assert "# inside comment" in text
    assert "# trailing" in text


# ---------------------------------------------------------------------------
# Atomicity, symlinks, backups, modes
# ---------------------------------------------------------------------------


def test_write_failure_rollback_leaves_file_unchanged(tmp_path, monkeypatch):
    root = _write(
        tmp_path / "config",
        "Host web\n    HostName example.com\n    User alice\n",
    )
    store = _store(root)
    before = root.read_text()

    import sshpilot.core.connections.ssh_config_store as store_mod

    def _boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(store_mod.os, "replace", _boom)
    with pytest.raises(CoreError):
        store.update(
            "web",
            {
                "nickname": "web2",
                "hostname": "example.org",
                "username": "bob",
                "protocol": "ssh",
            },
            expected_generation=0,
        )
    assert root.read_text() == before
    assert "web2" not in root.read_text()


def test_revision_conflict_raises_stale_error(tmp_path, monkeypatch):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)

    import sshpilot.core.connections.ssh_config_store as store_mod

    real_check = store_mod.SshConfigStore._revision_matches

    def _concurrent_modify(self, expected):
        # A concurrent writer lands between the store's load and the commit,
        # so the pre-commit revision check must fail.
        with open(root, "a", encoding="utf-8") as handle:
            handle.write("Host racer\n    HostName r.example.com\n")
        return real_check(self, expected)

    monkeypatch.setattr(
        store_mod.SshConfigStore, "_revision_matches", _concurrent_modify
    )
    with pytest.raises(CoreError) as exc:
        store.update(
            "web",
            {"nickname": "web", "hostname": "example.org", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE


def test_stale_editor_generation_rejected(tmp_path):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)
    store.load()
    store.update(
        "web",
        {"nickname": "web", "hostname": "example.org", "protocol": "ssh"},
        expected_generation=0,
    )
    # A stale editor passes generation 0 but the current generation is 1.
    with pytest.raises(CoreError) as exc:
        store.update(
            "web",
            {"nickname": "web", "hostname": "example.net", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE


def test_linked_root_is_edited_in_place_like_openssh(tmp_path):
    # Home Manager / GNU Stow / chezmoi: ~/.ssh/config is a link into a
    # dotfiles tree. OpenSSH reads through it; so do we, and edits land in
    # the file it names while the link itself survives.
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    real = _write(dotfiles / "config", "Host web\n    HostName example.com\n")
    ssh_dir = tmp_path / "ssh"
    ssh_dir.mkdir()
    link = ssh_dir / "config"
    link.symlink_to(real)
    store = _store(link)
    assert _ids(store.load()) == ["web"]
    assert store.get_text().writable is True

    store.update(
        "web",
        {"nickname": "web", "hostname": "x.example", "protocol": "ssh"},
        expected_generation=0,
    )
    store.create({"nickname": "db", "hostname": "db.example", "protocol": "ssh"})
    text = store.get_text()
    store.replace_text(text.text + "# edited\n", text.revision)

    assert link.is_symlink() and os.readlink(link) == str(real)
    body = real.read_text()
    assert "x.example" in body and "Host db" in body and "# edited" in body
    # Nothing is left in the dotfiles tree or beside the link.
    assert sorted(p.name for p in dotfiles.iterdir()) == ["config"]
    assert [p.name for p in ssh_dir.iterdir()] == ["config"]


def test_linked_root_into_read_only_store_is_not_writable(tmp_path):
    # NixOS Home Manager links into /nix/store, which is read-only.
    store_dir = tmp_path / "nix-store"
    store_dir.mkdir()
    real = _write(store_dir / "config", "Host web\n    HostName example.com\n")
    os.chmod(real, 0o444)
    os.chmod(store_dir, 0o555)
    link = tmp_path / "config"
    link.symlink_to(real)
    try:
        store = _store(link)
        assert _ids(store.load()) == ["web"]
        assert store.get_text().writable is False
        with pytest.raises(CoreError) as exc:
            store.create({"nickname": "db", "hostname": "d", "protocol": "ssh"})
        assert exc.value.code is ErrorCode.SSH_CONFIG_READ_ONLY
        assert real.read_text() == "Host web\n    HostName example.com\n"
        assert link.is_symlink()
    finally:
        os.chmod(store_dir, 0o755)


def test_dangling_linked_root_reads_empty_and_creates_nothing(tmp_path):
    # Inside the Flatpak sandbox a /nix/store target is invisible, so the
    # link dangles: OpenSSH would see no config, and so do we. A save must
    # not conjure the missing target directory into existence.
    missing = tmp_path / "nix" / "store" / "abc-home-manager-files" / "config"
    link = tmp_path / "config"
    link.symlink_to(missing)
    store = _store(link)
    assert _ids(store.load()) == []
    assert store.get_text().writable is False
    with pytest.raises(CoreError):
        store.create({"nickname": "db", "hostname": "d", "protocol": "ssh"})
    assert not (tmp_path / "nix").exists()
    assert link.is_symlink()


def test_symlink_swap_detected_before_replacement(tmp_path, monkeypatch):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)
    victim = tmp_path / "victim"
    victim.write_text("private\n")

    import sshpilot.core.connections.ssh_config_store as store_mod

    real_write = store_mod._atomic_write_text

    def _swap_then_write(path, text, **kwargs):
        # Simulate an attacker swapping the target into a symlink right
        # before the writer's own pre-replace lstat check.
        Path(path).unlink()
        Path(path).symlink_to(victim)
        return real_write(path, text, **kwargs)

    monkeypatch.setattr(store_mod, "_atomic_write_text", _swap_then_write)
    with pytest.raises(CoreError):
        store.update(
            "web",
            {"nickname": "web", "hostname": "x", "protocol": "ssh"},
            expected_generation=0,
        )
    # The symlink target was not overwritten.
    assert victim.read_text() == "private\n"


def test_no_backup_copy_is_left_behind(tmp_path):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)
    store.update(
        "web",
        {"nickname": "web", "hostname": "a", "protocol": "ssh"},
        expected_generation=0,
    )
    text = store.get_text()
    store.replace_text(text.text + "# edited\n", text.revision)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config"]


def test_new_file_mode_0600_and_existing_mode_preserved(tmp_path):
    root = _write(tmp_path / "config", "")
    os.chmod(root, 0o600)
    store = _store(root)
    store.create({"nickname": "new", "hostname": "example.net", "protocol": "ssh"})
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o600

    other = _write(tmp_path / "custom", "Host a\n    HostName a.example.com\n")
    os.chmod(other, 0o640)
    other_store = _store(other)
    other_store.update(
        "a",
        {"nickname": "a", "hostname": "b", "protocol": "ssh"},
        expected_generation=0,
    )
    assert stat.S_IMODE(os.stat(other).st_mode) == 0o640


def test_parent_directory_fsync(tmp_path, monkeypatch):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)
    fsync_calls = []

    import sshpilot.core.connections.ssh_config_store as store_mod

    real_fsync = os.fsync

    def _spy_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(store_mod.os, "fsync", _spy_fsync)
    store.update(
        "web",
        {"nickname": "web", "hostname": "a", "protocol": "ssh"},
        expected_generation=0,
    )
    # At least one fsync for the temp file and one for the parent directory.
    assert len(fsync_calls) >= 2


def test_parent_fsync_failure_is_reported_after_replacement(tmp_path, monkeypatch):
    # Parent-directory fsync failure must surface as a CoreError even though
    # os.replace has already succeeded — callers cannot assume the write
    # failed, and must not retry blindly.
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)

    import sshpilot.core.connections.ssh_config_store as store_mod

    real_fsync = os.fsync
    calls = []

    def _flaky_fsync(fd):
        calls.append(fd)
        if len(calls) >= 2:  # the parent-directory fsync fails
            raise OSError("fsync failed")
        return real_fsync(fd)

    monkeypatch.setattr(store_mod.os, "fsync", _flaky_fsync)
    with pytest.raises(CoreError) as exc:
        store.update(
            "web",
            {"nickname": "web", "hostname": "a", "protocol": "ssh"},
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.CONNECTION_STATE_IO_ERROR
    # The replacement had already succeeded before the fsync failure.
    assert "HostName a" in root.read_text()


# ---------------------------------------------------------------------------
# Client path authority
# ---------------------------------------------------------------------------


def test_client_source_path_is_not_authority_for_update(tmp_path):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    rogue = _write(tmp_path / "rogue", "Host evil\n    HostName evil.example.com\n")
    store = _store(root)
    result = store.update(
        "web",
        {
            "nickname": "web",
            "hostname": "example.org",
            "protocol": "ssh",
            "source": str(rogue),  # must be ignored
        },
        expected_generation=0,
    )
    assert result.connection_id == "web"
    assert "HostName example.org" in root.read_text()
    assert "HostName example.org" not in rogue.read_text()


def test_split_client_path_mismatch_rejected(tmp_path):
    root = _write(tmp_path / "config", "Host db jump\n    HostName=db.internal\n")
    store = _store(root)
    with pytest.raises(CoreError) as exc:
        store.split(
            "jump",
            "jump",
            {
                "nickname": "jump2",
                "protocol": "ssh",
                "source_config_path": str(tmp_path / "nonexistent"),
            },
            expected_generation=0,
        )
    assert exc.value.code is ErrorCode.CONNECTION_STATE_IO_ERROR


def test_split_client_path_matching_accepted(tmp_path):
    root = _write(tmp_path / "config", "Host db jump\n    HostName=db.internal\n")
    store = _store(root)
    result = store.split(
        "jump",
        "jump",
        {
            "nickname": "jump2",
            "hostname": "jump.example",
            "protocol": "ssh",
            "source_config_path": str(root),  # matches the recorded source
        },
        expected_generation=0,
    )
    assert result.connection_id == "jump2"
    assert "Host jump2" in root.read_text()


def test_no_path_in_public_errors(tmp_path):
    missing = tmp_path / "gone" / "config"
    link = tmp_path / "evil-link"
    link.symlink_to(missing)
    linked_store = _store(link)
    try:
        linked_store.create({"nickname": "web", "hostname": "x", "protocol": "ssh"})
    except CoreError as exc:
        message = str(exc)
        assert str(tmp_path) not in message
        assert str(missing) not in message
        assert "evil-link" not in message and "gone" not in message
    else:
        pytest.fail("expected a CoreError")


def test_generation_increments_only_after_successful_writes(tmp_path, monkeypatch):
    root = _write(tmp_path / "config", "Host web\n    HostName example.com\n")
    store = _store(root)
    config = store.load()
    web = next(c for c in config.connections if c.id == "web")
    assert web.generation == 0

    import sshpilot.core.connections.ssh_config_store as store_mod

    def _boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(store_mod.os, "replace", _boom)
    with pytest.raises(CoreError):
        store.update(
            "web",
            {"nickname": "web", "hostname": "x", "protocol": "ssh"},
            expected_generation=0,
        )
    config = store.load()
    assert next(c for c in config.connections if c.id == "web").generation == 0

    monkeypatch.undo()
    store.update(
        "web",
        {"nickname": "web", "hostname": "y", "protocol": "ssh"},
        expected_generation=0,
    )
    config = store.load()
    assert next(c for c in config.connections if c.id == "web").generation == 1


def test_link_retargeted_at_identical_content_is_not_followed(tmp_path, monkeypatch):
    # Review of #1373: the content check cannot tell two files with the same
    # bytes apart, so the writer must notice the link itself changed.
    body = "Host web\n    HostName example.com\n"
    real = _write(tmp_path / "real", body)
    twin = _write(tmp_path / "twin", body)
    link = tmp_path / "config"
    link.symlink_to(real)
    store = _store(link)

    import sshpilot.core.connections.ssh_config_store as store_mod

    real_mkstemp = store_mod.tempfile.mkstemp

    def _retarget_then_mkstemp(*args, **kwargs):
        link.unlink()
        link.symlink_to(twin)
        return real_mkstemp(*args, **kwargs)

    text = store.get_text()
    monkeypatch.setattr(store_mod.tempfile, "mkstemp", _retarget_then_mkstemp)
    # The raw editor and new connections write through the link itself.
    with pytest.raises(CoreError) as exc:
        store.replace_text(text.text + "# edited\n", text.revision)
    assert exc.value.code is ErrorCode.STALE_CONNECTION_STATE
    assert real.read_text() == body
    assert twin.read_text() == body
    assert not list(tmp_path.glob(".sshpilot-*"))


def test_edit_writes_the_file_it_read_even_if_the_link_moves(tmp_path, monkeypatch):
    # An edit targets the resolved file its Host block was read from, so a
    # retargeted link cannot redirect it to an unvalidated destination.
    body = "Host web\n    HostName example.com\n"
    real = _write(tmp_path / "real", body)
    twin = _write(tmp_path / "twin", body)
    link = tmp_path / "config"
    link.symlink_to(real)
    store = _store(link)

    import sshpilot.core.connections.ssh_config_store as store_mod

    real_mkstemp = store_mod.tempfile.mkstemp

    def _retarget_then_mkstemp(*args, **kwargs):
        link.unlink()
        link.symlink_to(twin)
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(store_mod.tempfile, "mkstemp", _retarget_then_mkstemp)
    try:
        store.update(
            "web",
            {"nickname": "web", "hostname": "x.example", "protocol": "ssh"},
            expected_generation=0,
        )
    except CoreError:
        pass
    assert twin.read_text() == body


def test_access_reasons_name_the_file_and_the_problem(tmp_path, caplog):
    import logging

    from sshpilot.core.connections.ssh_config_store import describe_config_access

    assert describe_config_access(tmp_path / "none")[0] == "missing"

    dangling = tmp_path / "dangling"
    dangling.symlink_to("/nix/store/abc-home-manager-files/.ssh/config")
    state, reason = describe_config_access(dangling)
    assert state == "dangling"
    assert "/nix/store/abc-home-manager-files/.ssh/config" in reason

    locked = tmp_path / "locked"
    locked.mkdir()
    ro = _write(locked / "config", "Host a\n")
    os.chmod(ro, 0o444)
    os.chmod(locked, 0o555)
    try:
        state, reason = describe_config_access(ro)
        assert state == "read_only"
        assert f"its directory {locked} is not writable" in reason

        store = _store(ro)
        with caplog.at_level(logging.INFO, logger="sshpilot.core.connections"):
            store.load()
            store.load()  # unchanged state: logged once, not on every reload
            with pytest.raises(CoreError):
                store.create({"nickname": "n", "hostname": "x", "protocol": "ssh"})
        messages = [r.getMessage() for r in caplog.records]
        assert sum("view-only" in m and "Not saving" not in m for m in messages) == 1
        assert any(m.startswith("Not saving the SSH config:") for m in messages)
    finally:
        os.chmod(locked, 0o755)


def test_dangling_root_warns_with_the_link_target(tmp_path, caplog):
    import logging

    link = tmp_path / "config"
    link.symlink_to("/nix/store/abc-home-manager-files/.ssh/config")
    with caplog.at_level(logging.WARNING, logger="sshpilot.core.connections"):
        assert _ids(_store(link).load()) == []
    assert any(
        "points to a file that does not exist or is not visible here" in r.getMessage()
        and "/nix/store/abc-home-manager-files/.ssh/config" in r.getMessage()
        for r in caplog.records
    )


def test_unreadable_included_file_is_named_in_the_log(tmp_path, caplog):
    import logging

    secret = _write(tmp_path / "secret.conf", "Host hidden\n")
    os.chmod(secret, 0)
    root = _write(tmp_path / "config", f"Include {secret}\nHost web\n")
    try:
        with caplog.at_level(logging.WARNING, logger="sshpilot.core.connections"):
            with pytest.raises(CoreError):
                _store(root).load()
        assert any(
            str(secret) in r.getMessage() and "Permission denied" in r.getMessage()
            for r in caplog.records
        )
    finally:
        os.chmod(secret, 0o600)


# ---------------------------------------------------------------------------
# Host lines that are more than one host's
# ---------------------------------------------------------------------------
_SHARED = (
    "Host web1 web2\n    User deploy\n    Port 2222\n\n"
    "Host *.prod edge\n    User ops\n\n"
    "Host prod !prod-db\n    Port 2200\n"
)


def test_a_shared_block_is_edited_only_when_the_caller_means_all_of_it(tmp_path):
    root = _write(tmp_path / "config", _SHARED)
    store = _store(root)
    payload = {"nickname": "web1", "username": "changed", "port": 2222}
    with pytest.raises(CoreError) as exc:
        store.prepare_update("web1", payload, expected_generation=None)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    prepared = store.prepare_update(
        "web1", payload, expected_generation=None, shared_block=True
    )
    store.commit_prepared(prepared)
    text = root.read_text()
    assert "Host web1 web2\n    User changed\n    Port 2222\n" in text   # line kept
    assert "Host *.prod edge\n    User ops\n" in text


def test_a_shared_block_s_pattern_line_is_kept_as_written(tmp_path):
    root = _write(tmp_path / "config", _SHARED)
    store = _store(root)
    prepared = store.prepare_update(
        "edge", {"nickname": "edge", "username": "changed"},
        expected_generation=None, shared_block=True,
    )
    assert "Host *.prod edge\n    User changed\n" in prepared.target_text


def test_a_shared_block_cannot_rename_one_of_its_hosts_in_place(tmp_path):
    root = _write(tmp_path / "config", _SHARED)
    with pytest.raises(CoreError) as exc:
        _store(root).prepare_update(
            "edge", {"nickname": "edge2"}, expected_generation=None, shared_block=True
        )
    assert exc.value.code is ErrorCode.VALIDATION_ERROR
    assert root.read_text() == _SHARED


def test_splitting_a_name_from_a_pattern_line_leaves_the_pattern(tmp_path):
    root = _write(tmp_path / "config", _SHARED)
    prepared = _store(root).prepare_split(
        "edge", "edge", {"nickname": "edge", "username": "alone"},
        expected_generation=None,
    )
    assert "Host *.prod\n    User ops\n" in prepared.target_text     # not quoted
    assert prepared.target_text.endswith("Host edge\n    User alone\n")


def test_deleting_the_only_name_drops_a_line_left_with_negations(tmp_path):
    root = _write(tmp_path / "config", _SHARED)
    store = _store(root)
    assert "prod" not in store.prepare_delete("prod").target_text.replace("*.prod", "")
    assert "Host *.prod\n    User ops\n" in store.prepare_delete("edge").target_text


def test_a_name_on_a_pattern_line_is_taken(tmp_path):
    root = _write(tmp_path / "config", _SHARED)
    with pytest.raises(CoreError) as exc:
        _store(root).prepare_create({"nickname": "edge", "hostname": "e.example"})
    assert exc.value.code is ErrorCode.CONNECTION_ALREADY_EXISTS


# ---------------------------------------------------------------------------
# A host only a covering line names (``Host old *``)
# ---------------------------------------------------------------------------
_COVERED = "Host old *\n    User ops\n\nHost web\n    HostName web.example\n"


def test_a_host_only_a_covering_line_names_edits_that_block_for_all(tmp_path):
    root = _write(tmp_path / "config", _COVERED)
    store = _store(root)
    with pytest.raises(CoreError) as exc:
        store.prepare_update("old", {"nickname": "old"}, expected_generation=None)
    assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
    prepared = store.prepare_update(
        "old", {"nickname": "old", "username": "changed"},
        expected_generation=None, shared_block=True,
    )
    assert "Host old *\n    User changed\n" in prepared.target_text


def test_a_host_only_a_covering_line_names_is_split_into_its_own_block(tmp_path):
    root = _write(tmp_path / "config", _COVERED)
    store = _store(root)
    store.commit_prepared(store.prepare_split(
        "old", "old", {"nickname": "old", "username": "alone"},
        expected_generation=None,
    ))
    text = root.read_text()
    assert text.startswith("Host *\n    User ops\n")
    assert text.endswith("Host old\n    User alone\n")
    assert _ids(store.load()).count("old") == 1


def test_deleting_a_host_only_a_covering_line_names_keeps_the_rule(tmp_path):
    root = _write(tmp_path / "config", _COVERED)
    result = _store(root).delete("old")
    assert root.read_text() == _COVERED.replace("Host old *", "Host *")
    assert _ids(result.config) == ["web"]


def _root_with_covering_include(tmp_path):
    (tmp_path / "rules.conf").write_text("Host old *\n    User ops\n", encoding="utf-8")
    text = "Include rules.conf\n\nHost old\n    HostName old.example\n"
    return _write(tmp_path / "config", text), text


def test_deleting_a_host_another_file_s_covering_line_names_is_refused(tmp_path):
    """Only the host's own file is written: ``old`` would stay on the
    included ``Host old *`` line and come back from it."""
    root, text = _root_with_covering_include(tmp_path)
    store = _store(root)
    for delete in (lambda: store.delete("old"), lambda: store.prepare_delete("old")):
        with pytest.raises(CoreError) as exc:
            delete()
        assert exc.value.code is ErrorCode.MUTATION_AMBIGUOUS
        assert exc.value.details["refusal"] == "multiple_declarations"
    assert root.read_text() == text
    assert (tmp_path / "rules.conf").read_text() == "Host old *\n    User ops\n"


def test_renaming_a_host_another_file_s_covering_line_names_is_refused(tmp_path):
    root, text = _root_with_covering_include(tmp_path)
    store = _store(root)
    payload = {"nickname": "renamed", "hostname": "old.example", "protocol": "ssh"}
    with pytest.raises(CoreError) as exc:
        store.update("old", payload, expected_generation=0)
    assert exc.value.details["refusal"] == "multiple_declarations"
    with pytest.raises(CoreError):
        store.prepare_update("old", payload, expected_generation=None)
    with pytest.raises(CoreError):
        store.prepare_split("old", "old", payload, expected_generation=None)
    assert root.read_text() == text
    # An edit that keeps the name writes the host's own block only.
    store.update(
        "old", {"nickname": "old", "hostname": "old2.example", "protocol": "ssh"},
        expected_generation=0,
    )
    assert "Host old\n    HostName old2.example\n" in root.read_text()


def test_a_line_that_negates_the_host_does_not_claim_it(tmp_path):
    """``ssh old`` skips ``Host old !old``: ``Host old *`` is the block that
    declares ``old``, and the one an edit for all changes."""
    text = "Host old !old\n    User skipped\n\nHost old *\n    User ops\n"
    root = _write(tmp_path / "config", text)
    store = _store(root)
    old = next(item for item in store.load().connections if item.id == "old")
    assert old.username == "ops"
    assert old.shared_host_tokens == ("*",)
    prepared = store.prepare_update(
        "old", {"nickname": "old", "username": "changed"},
        expected_generation=None, shared_block=True,
    )
    assert prepared.target_text == text.replace("User ops", "User changed")


def test_rewriting_a_block_with_many_reordered_extras_is_not_quadratic():
    # ANT-2026-LPJI2QZ3: each authored line searched and removed from a list.
    import time

    from sshpilot.ssh_config_document import SSHConfigDocument
    from sshpilot.ssh_config_formatter import merged_block_lines

    n = 20000
    authored = [f"SendEnv VAR{i}" if i % 2 else f"SetEnv K{i}=v" for i in range(n)]
    text = "Host big\n    HostName b\n" + "".join(f"    {line}\n" for line in authored)
    block = SSHConfigDocument.parse_text(text).host_blocks("big")[0]
    regrouped = sorted(authored, key=lambda line: line.split()[0])
    started = time.process_time()
    lines = merged_block_lines(block, {"nickname": "big", "hostname": "b",
                                       "extra_ssh_config": "\n".join(regrouped)})
    assert time.process_time() - started < 5
    assert sum(1 for line in lines if "SendEnv" in line or "SetEnv" in line) == n


def test_a_block_the_loader_refuses_costs_only_its_own_item(tmp_path, monkeypatch):
    # The loader rejects a whole config for one bad block; a batch must lose
    # that item, as one create per item did, not all of them.
    import sshpilot.core.connections.ssh_config_store as store_module

    root = _write(tmp_path / "config", "Host web\n    HostName web.example\n")
    store = _store(root)
    real = store_module.load_ssh_configuration

    def load(path, **kwargs):
        overrides = kwargs.get("_content_overrides") or {}
        if any(b"poison" in content for content in overrides.values()):
            raise CoreError(ErrorCode.VALIDATION_ERROR, "refused")
        return real(path, **kwargs)

    monkeypatch.setattr(store_module, "load_ssh_configuration", load)
    prepared, rejected = store.prepare_create_many([
        {"nickname": "a", "hostname": "a.example"},
        {"nickname": "bad", "hostname": "poison.example"},
        {"nickname": "b", "hostname": "b.example"},
    ])
    assert prepared.connection_ids == ("a", "b") and set(rejected) == {1}
    prepared, rejected = store.prepare_update_many({
        "web": {"hostname": "poison.example"},
    })
    assert prepared is None and set(rejected) == {"web"}
