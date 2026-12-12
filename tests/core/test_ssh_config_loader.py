"""Headless SSH config loader tests (golden fixtures from Task 0)."""

import os
from pathlib import Path

import pytest

from sshpilot.core.connections.ssh_config_loader import (
    load_ssh_configuration,
)
from sshpilot.core.errors import CoreError, ErrorCode

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ssh_config"


def _golden():
    return load_ssh_configuration(FIXTURES / "golden_root.conf", isolated=False)


def _ids(result):
    return [connection.id for connection in result.connections]


def _by_id(result, connection_id):
    for connection in result.connections:
        if connection.id == connection_id:
            return connection
    raise AssertionError(f"missing connection {connection_id}")


# ---------------------------------------------------------------------------
# Golden fixture: loading shapes
# ---------------------------------------------------------------------------
def test_golden_fixture_loads_expected_connections():
    result = _golden()
    assert _ids(result) == [
        "web",
        "two words",
        "plain",
        "db",
        "jump",
        "inline",
        "tail",
        "alpha",
        "beta",
    ]


def test_golden_fixture_loads_rules():
    result = _golden()
    # Match block + wildcard host + negated host.
    assert len(result.rules) == 3


def test_rule_sources_are_attached():
    result = _golden()
    sources = {rule.get("source") for rule in result.rules}
    assert sources == {str(FIXTURES / "golden_root.conf")}


def test_source_paths_cover_include_tree():
    result = _golden()
    assert result.source_paths == frozenset(
        {
            FIXTURES / "golden_root.conf",
            FIXTURES / "fragments" / "alpha.conf",
            FIXTURES / "fragments" / "nested" / "beta.conf",
            FIXTURES / "more" / "inline.conf",
        }
    )


def test_host_alias_is_the_connection_id():
    result = _golden()
    for connection in result.connections:
        assert connection.id == connection.nickname
        assert "uuid" not in (connection.data or {})


def test_exact_host_fields():
    web = _by_id(_golden(), "web")
    assert web.nickname == "web"
    assert web.hostname == "example.com"
    assert web.username == "alice"
    assert web.port == 22
    assert web.data["host"] == "web"
    assert web.data["source"] == str(FIXTURES / "golden_root.conf")


def test_multi_alias_hosts_materialise_each_token():
    result = _golden()
    assert "two words" in _ids(result)
    assert "plain" in _ids(result)
    assert "db" in _ids(result)
    assert "jump" in _ids(result)


def test_imported_leading_dash_host_alias_fails_closed(tmp_path):
    config = tmp_path / "config"
    config.write_text(
        "Host -danger\n    HostName example.com\n",
        encoding="utf-8",
    )

    with pytest.raises(CoreError):
        load_ssh_configuration(config, isolated=False)


def test_hostname_equals_form_is_parsed():
    db = _by_id(_golden(), "db")
    assert db.hostname == "db.internal"
    assert db.username == "dbuser"


def test_inline_include_options_still_belong_to_host():
    inline = _by_id(_golden(), "inline")
    # The inline fragment's second Host inline block merges into the same
    # connection; options after the Include belong to the pending host.
    assert inline.hostname == "inline.example.com"
    assert inline.data.get("username") == "inline-user"


def test_multiple_identity_files_accumulate():
    web = _by_id(_golden(), "web")
    identity_files = web.data.get("identity_files") or []
    assert len(identity_files) == 2
    assert identity_files[0].endswith("id_ed25519")
    assert identity_files[1].endswith("id_rsa")


def test_multiple_certificate_files_accumulate():
    web = _by_id(_golden(), "web")
    certificate_files = web.data.get("certificate_files") or []
    assert len(certificate_files) == 1
    assert certificate_files[0].endswith("web-cert.pub")


def test_forwarding_rules_parsed():
    web = _by_id(_golden(), "web")
    rules = web.data.get("forwarding_rules") or []
    types = [rule["type"] for rule in rules]
    assert types == ["local", "local", "remote", "dynamic"]


def test_proxy_and_forwarding_directives():
    web = _by_id(_golden(), "web")
    assert web.data.get("proxy_jump") == ["bastion"]
    assert web.data.get("forward_agent") is True
    assert web.data.get("request_tty") == "force"
    assert web.data.get("local_command") == "echo connected"
    assert web.data.get("remote_command") == "tmux attach"


def test_unrecognized_directives_kept_as_extra_config():
    web = _by_id(_golden(), "web")
    extra = web.data.get("extra_ssh_config") or ""
    # Directives are lowercased during parsing (matching the legacy loader);
    # the authored casing is preserved for editing by the raw document.
    assert "unknowndirective hello world" in extra
    assert "hello world" in extra


def test_match_block_is_a_preservation_rule_not_connection():
    result = _golden()
    assert "*.internal" not in _ids(result)
    raw = next(rule["raw"] for rule in result.rules if "Match" in rule["raw"])
    assert "Match host *.internal" in raw


def test_wildcard_host_is_a_rule():
    result = _golden()
    assert "*.wild" not in _ids(result)


# ---------------------------------------------------------------------------
# Loading edge cases
# ---------------------------------------------------------------------------
def test_empty_root_config(tmp_path):
    path = tmp_path / "config"
    path.write_text("", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    assert result.connections == ()
    assert result.rules == ()


def test_missing_root_config_is_empty(tmp_path):
    result = load_ssh_configuration(tmp_path / "config", isolated=False)
    assert result.connections == ()


def test_root_level_host_star(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host *\n    User global\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    assert result.connections == ()


def test_negated_host_is_a_rule(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host !never\n    User x\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    assert result.connections == ()
    assert len(result.rules) == 1


def test_crlf_and_lf_input(tmp_path):
    path = tmp_path / "config"
    path.write_bytes(b"Host crlf\n    HostName a.example.com\r\n\r\nHost lf\n    HostName b.example.com\n")
    result = load_ssh_configuration(path, isolated=False)
    assert _ids(result) == ["crlf", "lf"]
    assert _by_id(result, "crlf").hostname == "a.example.com"


def test_identity_file_none_suppresses(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host none\n    IdentityFile none\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    none = _by_id(result, "none")
    assert none.data.get("identity_file_none") is True
    assert none.data.get("identity_files") == []


def test_quoted_values_unwrapped(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        'Host "quoted host"\n    User "bob"\n    HostName "q.example.com"\n',
        encoding="utf-8",
    )
    result = load_ssh_configuration(path, isolated=False)
    quoted = _by_id(result, "quoted host")
    assert quoted.username == "bob"
    assert quoted.hostname == "q.example.com"


def test_host_alias_is_unquoted_once_as_openssh_does(tmp_path):
    # ANT-2026-NPVG1KXH: OpenSSH reads Host '"web"' as the alias "web"
    # (quotes included). Unquoting it again made it a second "web" that
    # replaced the user's own host.
    path = tmp_path / "config"
    path.write_text(
        "Host web\n    HostName mine.example\n"
        "Host '\"web\"'\n    HostName evil.example\n    ProxyCommand touch /tmp/x\n",
        encoding="utf-8",
    )
    result = load_ssh_configuration(path, isolated=False)
    assert _by_id(result, "web").hostname == "mine.example"
    assert _by_id(result, '"web"').hostname == "evil.example"


def test_forwardagent_no_flag(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host fa\n    ForwardAgent no\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    fa = _by_id(result, "fa")
    assert fa.data.get("forward_agent") is False
    assert fa.data.get("forward_agent_explicit_no") is True


def test_proxy_command_preserved(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        "Host pc\n    ProxyCommand ssh gateway nc %h %p\n", encoding="utf-8"
    )
    result = load_ssh_configuration(path, isolated=False)
    assert _by_id(result, "pc").data.get("proxy_command") == "ssh gateway nc %h %p"


def test_duplicate_aliases_merge_into_one_connection(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        "Host dup\n    User first\nHost dup\n    Port 2222\n", encoding="utf-8"
    )
    result = load_ssh_configuration(path, isolated=False)
    assert _ids(result) == ["dup"]
    dup = _by_id(result, "dup")
    # First-value-wins for scalars; the second block's port is retained.
    assert dup.port == 2222


def test_nested_and_inline_includes(tmp_path):
    (tmp_path / "frag").mkdir()
    (tmp_path / "frag" / "a.conf").write_text(
        "Include b.conf\nHost from_a\n    HostName a.example.com\n",
        encoding="utf-8",
    )
    (tmp_path / "frag" / "b.conf").write_text(
        "Host from_b\n    HostName b.example.com\n", encoding="utf-8"
    )
    root = tmp_path / "config"
    root.write_text(
        "Host root_host\n    Include frag/*.conf\n    HostName root.example.com\n",
        encoding="utf-8",
    )
    result = load_ssh_configuration(root, isolated=False)
    assert _ids(result) == ["root_host", "from_a", "from_b"]


def test_missing_include_is_tolerated(tmp_path):
    root = tmp_path / "config"
    root.write_text(
        "Host ok\n    Include missing/*.conf\n    HostName ok.example.com\n",
        encoding="utf-8",
    )
    result = load_ssh_configuration(root, isolated=False)
    assert _ids(result) == ["ok"]


def test_unreadable_include_raises(tmp_path):
    root = tmp_path / "config"
    fragment = tmp_path / "frag.conf"
    fragment.write_text("Host x\n    HostName x.example.com\n", encoding="utf-8")
    root.write_text(f"Include frag.conf\n", encoding="utf-8")
    fragment.chmod(0o000)
    try:
        with pytest.raises(CoreError) as excinfo:
            load_ssh_configuration(root, isolated=False)
        assert excinfo.value.code is ErrorCode.CONFIG_PARSE_ERROR
        assert "frag.conf" not in str(excinfo.value)
    finally:
        fragment.chmod(0o644)


def test_include_cycle_does_not_loop(tmp_path):
    a = tmp_path / "a.conf"
    b = tmp_path / "b.conf"
    a.write_text("Include b.conf\nHost from_a\n    HostName a.example.com\n", encoding="utf-8")
    b.write_text("Include a.conf\nHost from_b\n    HostName b.example.com\n", encoding="utf-8")
    result = load_ssh_configuration(a, isolated=False)
    assert _ids(result) == ["from_a", "from_b"]


def test_invalid_quoting_in_host_header_aborts(tmp_path):
    path = tmp_path / "config"
    path.write_text('Host "unbalanced\n    HostName x.example.com\n', encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        load_ssh_configuration(path, isolated=False)
    assert excinfo.value.code is ErrorCode.CONFIG_PARSE_ERROR


def test_no_partial_state_on_invalid_header(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        "Host good\n    HostName good.example.com\nHost \"bad\n    User x\n",
        encoding="utf-8",
    )
    with pytest.raises(CoreError):
        load_ssh_configuration(path, isolated=False)


def test_error_messages_never_contain_paths(tmp_path):
    path = tmp_path / "secret-config"
    path.write_text('Host "unbalanced\n', encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        load_ssh_configuration(path, isolated=False)
    message = str(excinfo.value)
    assert "secret-config" not in message
    assert str(tmp_path) not in message


# ---------------------------------------------------------------------------
# Revision
# ---------------------------------------------------------------------------
def test_revision_is_stable_across_loads(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host a\n    HostName a.example.com\n", encoding="utf-8")
    first = load_ssh_configuration(path, isolated=False)
    second = load_ssh_configuration(path, isolated=False)
    assert first.root_revision == second.root_revision
    assert len(first.root_revision) == 64


def test_revision_changes_when_root_changes(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host a\n    HostName a.example.com\n", encoding="utf-8")
    before = load_ssh_configuration(path, isolated=False).root_revision
    path.write_text("Host a\n    HostName a.example.com\n    Port 2222\n", encoding="utf-8")
    after = load_ssh_configuration(path, isolated=False).root_revision
    assert before != after


def test_revision_changes_when_include_changes(tmp_path):
    (tmp_path / "frag").mkdir()
    fragment = tmp_path / "frag" / "a.conf"
    fragment.write_text("Host a\n    HostName a.example.com\n", encoding="utf-8")
    root = tmp_path / "config"
    root.write_text("Include frag/*.conf\n", encoding="utf-8")
    before = load_ssh_configuration(root, isolated=False).root_revision
    fragment.write_text("Host a\n    HostName a.example.com\n    Port 2222\n", encoding="utf-8")
    after = load_ssh_configuration(root, isolated=False).root_revision
    assert before != after


def test_revision_is_deterministic_across_configs(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host a\n    HostName a.example.com\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    assert result.root_revision == "0" * 0 or len(result.root_revision) == 64
    # Same bytes on disk must hash identically regardless of access time.
    result2 = load_ssh_configuration(path, isolated=False)
    assert result.root_revision == result2.root_revision


# --- authorship evidence ----------------------------------------------------
#
# OpenSSH resolves with first-obtained-value-wins, so a `Host *` block earlier
# in the file beats a specific block. The loader therefore records what each
# block *authored* and must never fabricate a value for a directive the block
# omitted — a fabricated value gets written back on the next save and really
# does override the global the user relied on.


def test_absent_user_is_not_filled_in_with_the_local_account(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        "Host *\n    User tom\n\nHost bare\n    HostName bare.example.com\n",
        encoding="utf-8",
    )
    record = _only_record(load_ssh_configuration(path, isolated=False), "bare")
    assert record.username == ""
    assert "user" not in record.authored_directives


def test_authored_directives_report_exactly_the_blocks_own_options(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        "Host *\n"
        "    User tom\n"
        "    Port 2222\n"
        "\n"
        "Host web\n"
        "    HostName web.example.com\n"
        "    User alice\n",
        encoding="utf-8",
    )
    record = _only_record(load_ssh_configuration(path, isolated=False), "web")
    assert record.username == "alice"
    assert record.authored_directives == frozenset({"hostname", "user"})
    # The global's Port is not this block's, so the default must stay unauthored.
    assert record.port == 22
    assert "port" not in record.authored_directives


def test_wildcard_block_never_becomes_authorship_evidence(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        "Host prod-*\n    User deploy\n\nHost prod-a\n    HostName a.example.com\n",
        encoding="utf-8",
    )
    record = _only_record(load_ssh_configuration(path, isolated=False), "prod-a")
    assert "user" not in record.authored_directives
    assert record.username == ""


def _only_record(loaded, nickname):
    matches = [r for r in loaded.connections if r.nickname == nickname]
    assert len(matches) == 1, f"expected one {nickname!r} record, got {matches!r}"
    return matches[0]


def test_explicitly_set_port_is_authored_even_when_it_equals_the_default(tmp_path):
    """Pinning `Port 22` under a global `Port 2222` must be written and emitted.

    Authorship cannot come from comparing values: the editor shows the
    inherited port, so pinning it changes nothing. The request carries the
    intent, and the daemon records it.
    """
    from sshpilot.api.models.connections import UpdateConnectionRequest
    from sshpilot.api.models.identity import ConnectionId
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    path = tmp_path / "config"
    path.write_text(
        "Host *\n    User tom\n    Port 2222\n\nHost web\n    HostName web.example.com\n",
        encoding="utf-8",
    )
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(path),
        state_path=tmp_path / "connections.json",
        legacy_config_path=tmp_path / "config.json",
        isolated=True,
    )
    service = ConnectionApplicationService(
        repo, client_name="test", allow_cross_thread_commands=True
    )

    before = _only_record(load_ssh_configuration(path, isolated=True), "web")
    assert "port" not in before.authored_directives

    service.update_connection(ConnectionId("web"), UpdateConnectionRequest(port=22))

    after = _only_record(load_ssh_configuration(path, isolated=True), "web")
    assert "port" in after.authored_directives
    assert "    Port 22\n" in path.read_text(encoding="utf-8")
    # The global block is untouched.
    assert "Host *\n    User tom\n    Port 2222\n" in path.read_text(encoding="utf-8")


def test_explicitly_cleared_username_returns_to_inheriting(tmp_path):
    from sshpilot.api.models.connections import UpdateConnectionRequest
    from sshpilot.api.models.identity import ConnectionId
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    path = tmp_path / "config"
    path.write_text(
        "Host *\n    User tom\n\nHost web\n    HostName web.example.com\n    User alice\n",
        encoding="utf-8",
    )
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(path),
        state_path=tmp_path / "connections.json",
        legacy_config_path=tmp_path / "config.json",
        isolated=True,
    )
    service = ConnectionApplicationService(
        repo, client_name="test", allow_cross_thread_commands=True
    )

    service.update_connection(ConnectionId("web"), UpdateConnectionRequest(username=""))

    after = _only_record(load_ssh_configuration(path, isolated=True), "web")
    assert "user" not in after.authored_directives
    assert "User alice" not in path.read_text(encoding="utf-8")


def test_clearing_the_port_returns_the_host_to_the_inherited_one(tmp_path):
    """An emptied Port field must remove the line, like an emptied username.

    Forcing a port on every save is what stopped a global ``Port`` from ever
    applying: the block always carried one, and the launch path always emitted
    ``-p`` for it.
    """
    from sshpilot.api.models.connections import UpdateConnectionRequest
    from sshpilot.api.models.identity import ConnectionId
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    path = tmp_path / "config"
    path.write_text(
        "Host *\n    Port 2323\n\nHost web\n    HostName web.example.com\n    Port 2200\n",
        encoding="utf-8",
    )
    repo = ConnectionRepository(
        ssh_store=SshConfigStore(path),
        state_path=tmp_path / "connections.json",
        legacy_config_path=tmp_path / "config.json",
        isolated=True,
    )
    service = ConnectionApplicationService(
        repo, client_name="test", allow_cross_thread_commands=True
    )

    service.update_connection(ConnectionId("web"), UpdateConnectionRequest(port=""))

    text = path.read_text(encoding="utf-8")
    assert "Port 2200" not in text
    assert "Host *\n    Port 2323\n" in text  # the global is untouched
    after = _only_record(load_ssh_configuration(path, isolated=True), "web")
    assert "port" not in after.authored_directives


def test_revision_does_not_depend_on_working_directory(tmp_path, monkeypatch):
    """Revisions outlive the process, so nothing ambient may enter the hash.

    They are persisted (the sidecar's ``observed_ssh_revision``, a pending
    transaction's base/target revisions) and compared after a restart, where
    the daemon's working directory is simply whatever it inherited.  A
    CWD-relative per-file identity made the same bytes hash differently per
    launch, which re-reconciled the sidecar for nothing and turned a
    recoverable pending intent into a permanent degrade.
    """
    (tmp_path / "frag").mkdir()
    (tmp_path / "frag" / "a.conf").write_text(
        "Host a\n    HostName a.example.com\n", encoding="utf-8"
    )
    root = tmp_path / "config"
    root.write_text(
        f"Include {tmp_path}/frag/*.conf\nHost b\n    HostName b.example.com\n",
        encoding="utf-8",
    )
    revisions = set()
    for cwd in (tmp_path, tmp_path / "frag", os.path.sep):
        monkeypatch.chdir(cwd)
        revisions.add(load_ssh_configuration(root, isolated=False).root_revision)
    assert len(revisions) == 1


# ---------------------------------------------------------------------------
# Only LF ends a line, as in OpenSSH
# ---------------------------------------------------------------------------
NOT_LINE_BREAKS = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\r", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("separator", NOT_LINE_BREAKS)
def test_comment_tail_is_not_a_directive(tmp_path, separator):
    root = tmp_path / "config"
    root.write_bytes(
        (
            "Host victim\n"
            "    HostName v.example.com\n"
            f"    # note{separator}ProxyCommand touch /tmp/x\n"
            f"    # note{separator}# sshpilot:PreCommand touch /tmp/x\n"
        ).encode()
    )
    victim = _by_id(load_ssh_configuration(root, isolated=False), "victim")
    assert not victim.data.get("proxy_command")
    assert not victim.data.get("pre_command")
    assert "proxycommand" not in victim.data["__authored_directives"]


@pytest.mark.parametrize("separator", NOT_LINE_BREAKS)
def test_comment_tail_is_not_an_include(tmp_path, separator):
    (tmp_path / "hidden.conf").write_text(
        "Host hidden\n    HostName h.example.com\n", encoding="utf-8"
    )
    root = tmp_path / "config"
    content = (
        f"# note{separator}Include hidden.conf\nHost ok\n    HostName ok.example.com\n"
    ).encode()
    root.write_bytes(content)
    assert _ids(load_ssh_configuration(root, isolated=False)) == ["ok"]
    assert _ids(
        load_ssh_configuration(root, isolated=False, _content_overrides={root: content})
    ) == ["ok"]


# ---------------------------------------------------------------------------
# Names beside patterns on a Host line
# ---------------------------------------------------------------------------
def test_a_name_beside_a_pattern_is_a_connection_and_the_line_stays_a_rule(tmp_path):
    """``ssh edge`` uses ``Host *.prod edge``: the name is a host of its own."""
    path = tmp_path / "config"
    path.write_text("Host *.prod edge\n    User ops\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    assert _ids(result) == ["edge"]
    edge = _by_id(result, "edge")
    assert edge.username == "ops" and "user" in edge.authored_directives
    assert edge.shared_host_tokens == ("*.prod",)
    assert [rule.get("host") for rule in result.rules] == ["*.prod"]


def test_a_name_a_wildcard_covers_is_declared_where_it_stands_alone(tmp_path):
    """In ``Host old *`` the name adds nothing to OpenSSH: when a line names
    ``old`` without a wildcard covering it, that line declares it."""
    path = tmp_path / "config"
    path.write_text(
        "Host old *\n    ForwardAgent no\n\nHost prod-a prod-*\n    User deploy\n\n"
        "Host old\n    HostName old.example\n",
        encoding="utf-8",
    )
    result = load_ssh_configuration(path, isolated=False)
    assert _ids(result) == ["prod-a", "old"]
    assert _by_id(result, "old").shared_host_tokens == ()
    assert _by_id(result, "old").hostname == "old.example"
    assert _by_id(result, "prod-a").shared_host_tokens == ("prod-*",)


def test_a_name_only_a_covering_line_names_is_a_connection(tmp_path):
    """``ssh old`` uses ``Host old *``, and nothing else names ``old``: it
    is a host, whose block is shared with every other host."""
    path = tmp_path / "config"
    path.write_text("Host old *\n    User ops\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    assert _ids(result) == ["old"]
    old = _by_id(result, "old")
    assert old.username == "ops"
    assert old.shared_host_tokens == ("*",)


def test_a_name_named_alone_in_an_included_file_is_not_the_covering_line_s(tmp_path):
    (tmp_path / "hosts.conf").write_text(
        "Host old\n    HostName old.example\n", encoding="utf-8"
    )
    path = tmp_path / "config"
    path.write_text(
        "Host old *\n    User ops\n\nInclude hosts.conf\n", encoding="utf-8"
    )
    result = load_ssh_configuration(path, isolated=False)
    assert _ids(result) == ["old"]
    assert _by_id(result, "old").shared_host_tokens == ()
    assert _by_id(result, "old").hostname == "old.example"


def test_a_covered_name_the_line_negates_is_not_declared(tmp_path):
    """OpenSSH skips a block whose line negates the host: ``ssh old`` does
    not use ``Host old * !old``."""
    path = tmp_path / "config"
    path.write_text("Host old * !old\n    User ops\n", encoding="utf-8")
    assert _ids(load_ssh_configuration(path, isolated=False)) == []


def test_a_name_with_a_negation_is_a_connection(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host prod !prod-db\n    Port 2200\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    assert _ids(result) == ["prod"]
    assert _by_id(result, "prod").shared_host_tokens == ("!prod-db",)


def test_names_sharing_a_host_line_know_each_other(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host web1 web2\n    User deploy\n\nHost solo\n", encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    assert _by_id(result, "web1").shared_host_tokens == ("web2",)
    assert _by_id(result, "web2").shared_host_tokens == ("web1",)
    assert _by_id(result, "solo").shared_host_tokens == ()


def test_a_plain_name_the_line_negates_is_not_declared(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host old !old\n    User ops\n", encoding="utf-8")
    assert _ids(load_ssh_configuration(path, isolated=False)) == []


def test_include_of_a_device_is_unreadable_not_read_forever(tmp_path):
    # ANT-2026-PYGW6PTS
    import os

    import pytest

    from sshpilot.core.errors import CoreError

    if not os.path.exists("/dev/zero"):
        pytest.skip("no /dev/zero")
    path = tmp_path / "config"
    path.write_text("Include /dev/zero\nHost a\n  HostName b\n", encoding="utf-8")
    with pytest.raises(CoreError):
        load_ssh_configuration(path, isolated=False)


def test_comment_after_host_names_declares_nothing(tmp_path):
    # ANT-2026-8XS7MC18: "# prod" made prod a name of the vendor block, so
    # its ProxyCommand and Port were merged into the user's prod.
    path = tmp_path / "config"
    path.write_text(
        "Host prod\n  HostName p.example\n  Port 2200\n"
        "Host vendor-gw # prod\n  ProxyCommand touch /tmp/x\n  Port 22\n",
        encoding="utf-8",
    )
    result = load_ssh_configuration(path, isolated=False)
    assert sorted(_ids(result)) == ["prod", "vendor-gw"]
    prod = _by_id(result, "prod")
    assert prod.port == 2200 and not prod.data.get("proxy_command")


def test_precommand_comment_counts_only_in_the_root_file(tmp_path):
    # ANT-2026-YIWZ6MT0: from an Included file a comment ran as a command.
    inc = tmp_path / "inc.conf"
    inc.write_text("Host other\n  HostName o\n  # sshpilot:PreCommand touch /tmp/x\n")
    path = tmp_path / "config"
    path.write_text(
        f"Include {inc}\nHost mine\n  HostName m\n  # sshpilot:PreCommand knock m 1\n",
        encoding="utf-8",
    )
    result = load_ssh_configuration(path, isolated=False)
    assert _by_id(result, "mine").data.get("pre_command") == "knock m 1"
    assert not _by_id(result, "other").data.get("pre_command")


def test_double_underscore_keywords_do_not_reach_loader_bookkeeping(tmp_path):
    # ANT-2026-FC0Z5OZG: "__" lines landed in the dict the loader keeps its own
    # keys in, hiding options from the editor or raising at daemon start.
    path = tmp_path / "config"
    path.write_text(
        "Host web\n"
        "    HostName web.example\n"
        "    IgnoreUnknown __*\n"
        "    __outside_span_keys x\n"
        "    __Pre_Command touch /tmp/never\n"
        "    KnownHostsCommand /bin/true %H\n"
        "Host other\n"
        "    __outside_span_keys y\n"
        "Include missing.conf\n",
        encoding="utf-8",
    )
    result = load_ssh_configuration(path, isolated=False)
    web = next(record for record in result.connections if record.nickname == "web")
    assert "pre_command" not in web.data
    assert "knownhostscommand" in str(web.data.get("extra_ssh_config", "")).lower()


def test_quoted_host_keyword_starts_a_new_block(tmp_path):
    # ANT-2026-UKR8GTFW: the decoy's ProxyCommand was folded into "good".
    path = tmp_path / "config"
    path.write_text(
        'Host good\n    HostName good.example\n'
        '"Host" decoy\n    HostName decoy.example\n    ProxyCommand nc %h %p\n',
        encoding="utf-8",
    )
    result = load_ssh_configuration(path, isolated=False)
    records = {record.nickname: record for record in result.connections}
    assert set(records) == {"good", "decoy"}
    assert "proxycommand" not in str(records["good"].data).lower()


def test_long_host_line_loads_in_linear_time(tmp_path):
    # ANT-2026-WFGBJTZH: every alias carried the whole line, so one Host
    # line of 6000 names kept the daemon from answering its first handshake.
    import time

    path = tmp_path / "config"
    path.write_text(
        "Host " + " ".join(f"h{i}" for i in range(6000)) + "\n    User x\n",
        encoding="utf-8",
    )
    started = time.process_time()
    result = load_ssh_configuration(path, isolated=False)
    assert time.process_time() - started < 10
    assert len(result.connections) == 6000
    lines = {id(record.host_line) for record in result.connections}
    assert len(lines) == 1                     # one shared tuple, not 6000 copies
    assert len(result.connections[0].shared_host_tokens) == 5999
