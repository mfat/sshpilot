"""Tests for SSH port-forwarding across all three types (local, remote, dynamic).

Forwarding is not done with per-tunnel ``ssh -L/-R/-D`` subprocesses anymore;
``~/.ssh/config`` is the source of truth (see docs/architecture.md). A rule
travels two code paths, both covered here for every type:

  1. UI -> rule dict:   ``ConnectionDialog._save_rule_from_editor`` turns the
     rule-editor widgets into the ``forwarding_rules`` entry.
  2. rule dict -> config: ``ssh_config_formatter.format_ssh_config_entry``
     writes the ``LocalForward`` / ``RemoteForward`` / ``DynamicForward``
     directive, and the headless loader parses directives back into rules.
"""

from __future__ import annotations

import importlib

import pytest

from sshpilot.core.connections.ssh_config_loader import load_ssh_configuration
from sshpilot.ssh_config_formatter import format_ssh_config_entry


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _forward_lines(entry: str):
    prefixes = ("LocalForward", "RemoteForward", "DynamicForward")
    return [ln.strip() for ln in entry.splitlines() if ln.strip().startswith(prefixes)]


def _entry(rules):
    return format_ssh_config_entry({
        "nickname": "fwd",
        "hostname": "fwd.example.com",
        "forwarding_rules": rules,
    })


def _load_rules(tmp_path, text: str):
    path = tmp_path / "config"
    path.write_text(text, encoding="utf-8")
    result = load_ssh_configuration(path, isolated=False)
    return result.connections[0].data.get("forwarding_rules") or []


# ---------------------------------------------------------------------------
# rule dict -> ~/.ssh/config (ssh_config_formatter.format_ssh_config_entry)
# ---------------------------------------------------------------------------

class TestForwardingConfigOutput:
    def test_local_forward_exact_line(self):
        entry = _entry([{
            "type": "local", "listen_addr": "localhost", "listen_port": 8080,
            "remote_host": "localhost", "remote_port": 80,
        }])
        assert _forward_lines(entry) == ["LocalForward localhost:8080 localhost:80"]

    def test_remote_forward_exact_line(self):
        entry = _entry([{
            "type": "remote", "listen_addr": "localhost", "listen_port": 2222,
            "local_host": "localhost", "local_port": 22,
        }])
        assert _forward_lines(entry) == ["RemoteForward localhost:2222 localhost:22"]

    def test_remote_forward_socks_single_arg(self):
        """A RemoteForward with no destination is the SOCKS (single-argument) form."""
        entry = _entry([{
            "type": "remote", "listen_addr": "localhost", "listen_port": 9999,
        }])
        assert _forward_lines(entry) == ["RemoteForward localhost:9999"]

    def test_dynamic_forward_exact_line(self):
        entry = _entry([{
            "type": "dynamic", "listen_addr": "localhost", "listen_port": 1080,
        }])
        assert _forward_lines(entry) == ["DynamicForward localhost:1080"]

    def test_ipv6_bind_address_is_bracketed(self):
        entry = _entry([{
            "type": "local", "listen_addr": "::1", "listen_port": 8080,
            "remote_host": "localhost", "remote_port": 80,
        }])
        assert _forward_lines(entry) == ["LocalForward [::1]:8080 localhost:80"]

    def test_all_three_types_written_together(self):
        entry = _entry([
            {"type": "local", "listen_addr": "localhost", "listen_port": 8080,
             "remote_host": "web", "remote_port": 80},
            {"type": "remote", "listen_addr": "localhost", "listen_port": 2222,
             "local_host": "localhost", "local_port": 22},
            {"type": "dynamic", "listen_addr": "localhost", "listen_port": 1080},
        ])
        assert _forward_lines(entry) == [
            "LocalForward localhost:8080 web:80",
            "RemoteForward localhost:2222 localhost:22",
            "DynamicForward localhost:1080",
        ]

    def test_rule_without_listen_port_is_skipped(self):
        entry = _entry([{"type": "local", "listen_addr": "localhost",
                         "remote_host": "localhost", "remote_port": 80}])
        assert _forward_lines(entry) == []

    def test_remote_with_dest_host_but_no_port_falls_back_to_socks(self):
        """A remote rule missing its destination port must never emit "host:"."""
        entry = _entry([{"type": "remote", "listen_addr": "localhost",
                         "listen_port": 9999, "local_host": "localhost",
                         "local_port": 0}])
        assert _forward_lines(entry) == ["RemoteForward localhost:9999"]

    def test_socks_remote_round_trips_through_parser(self, tmp_path):
        """Parse a single-arg RemoteForward and write it back unchanged.

        The config omits the bind address, so it must NOT be coerced to localhost.
        """
        rules = _load_rules(tmp_path, "Host h\n    HostName h\n    RemoteForward 9999\n")
        rule = rules[0]
        assert rule.get("socks") is True
        assert not rule.get("listen_addr")  # bind preserved as empty, not localhost
        assert _forward_lines(_entry([rule])) == ["RemoteForward 9999"]

    def test_remote_empty_bind_omits_host_prefix(self):
        """An empty remote bind address writes just the port (no localhost prefix)."""
        entry = _entry([{"type": "remote", "listen_addr": "", "listen_port": 2222,
                         "local_host": "localhost", "local_port": 22}])
        assert _forward_lines(entry) == ["RemoteForward 2222 localhost:22"]

    def test_remote_empty_bind_socks_omits_host_prefix(self):
        entry = _entry([{"type": "remote", "listen_addr": "", "listen_port": 9999,
                         "socks": True}])
        assert _forward_lines(entry) == ["RemoteForward 9999"]

    def test_remote_explicit_bind_is_kept(self):
        entry = _entry([{"type": "remote", "listen_addr": "0.0.0.0", "listen_port": 2222,
                         "local_host": "localhost", "local_port": 22}])
        assert _forward_lines(entry) == ["RemoteForward 0.0.0.0:2222 localhost:22"]

    def test_omitted_bind_round_trips_per_type(self, tmp_path):
        """An omitted bind address stays omitted for every type and
        round-trips through the writer. Reading it as "localhost" made an
        unrelated save write "localhost:8080", which binds loopback even
        under GatewayPorts yes."""
        rules = _load_rules(
            tmp_path,
            "Host h\n    HostName h\n"
            "    LocalForward 8080 localhost:80\n"
            "    DynamicForward 1080\n"
            "    RemoteForward 2222 localhost:22\n",
        )
        by_type = {r["type"]: r for r in rules}
        assert by_type["local"]["listen_addr"] == ""
        assert by_type["dynamic"]["listen_addr"] == ""
        assert by_type["remote"]["listen_addr"] == ""
        assert _forward_lines(_entry(rules)) == [
            "LocalForward 8080 localhost:80",
            "RemoteForward 2222 localhost:22",
            "DynamicForward 1080",
        ]


# ---------------------------------------------------------------------------
# rule editor widgets -> rule dict (ConnectionDialog._save_rule_from_editor)
# ---------------------------------------------------------------------------

class _Combo:
    def __init__(self, selected: int):
        self._selected = selected

    def get_selected(self) -> int:
        return self._selected


class _Entry:
    def __init__(self, text: str = ""):
        self._text = text

    def get_text(self) -> str:
        return self._text


class _NoConflictChecker:
    def get_port_conflicts(self, ports, addr):
        return []

    def find_available_port(self, port, addr):
        return None


def _make_dialog(monkeypatch):
    """A ConnectionDialog built via __new__, with the GTK/port-checker bits stubbed."""
    cd_mod = importlib.import_module("sshpilot.connection_dialog")
    pf_mod = importlib.import_module("sshpilot.connection_dialog_port_forwarding")
    # _save_rule_from_editor now lives in the port-forwarding mixin and resolves
    # get_port_checker from that module's namespace, so patch it there.
    monkeypatch.setattr(pf_mod, "get_port_checker", lambda: _NoConflictChecker())
    dialog = cd_mod.ConnectionDialog.__new__(cd_mod.ConnectionDialog)
    dialog.forwarding_rules = []
    dialog.load_port_forwarding_rules = lambda: None
    dialog._save_errors = []
    dialog.show_error = lambda msg: dialog._save_errors.append(msg)
    return dialog


def _save(dialog, *, kind, listen_addr="localhost", listen_port="8080",
          dest_host="localhost", dest_port="22"):
    """Drive _save_rule_from_editor for a given type with fake editor widgets."""
    type_idx = {"local": 0, "remote": 1, "dynamic": 2, "remote_socks": 3}[kind]
    dialog._save_rule_from_editor(
        None,
        _Combo(type_idx),
        _Entry(listen_addr),
        _Entry(listen_port),
        _Entry(dest_host),
        _Entry(dest_port),
    )


class TestSaveRuleFromEditor:
    def test_local_rule_shape(self, monkeypatch):
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="local", listen_port="8080", dest_host="web", dest_port="80")
        assert dialog.forwarding_rules == [{
            "type": "local", "enabled": True,
            "listen_addr": "localhost", "listen_port": 8080,
            "remote_host": "web", "remote_port": 80,
        }]
        assert dialog._save_errors == []

    def test_remote_rule_shape(self, monkeypatch):
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="remote", listen_port="2222", dest_host="localhost", dest_port="22")
        assert dialog.forwarding_rules == [{
            "type": "remote", "enabled": True,
            "listen_addr": "localhost", "listen_port": 2222,
            "local_host": "localhost", "local_port": 22,
        }]
        assert dialog._save_errors == []

    def test_dynamic_rule_shape(self, monkeypatch):
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="dynamic", listen_port="1080")
        # Dynamic carries no destination host/port keys.
        assert dialog.forwarding_rules == [{
            "type": "dynamic", "enabled": True,
            "listen_addr": "localhost", "listen_port": 1080,
        }]
        assert dialog._save_errors == []

    def test_invalid_listen_port_is_rejected(self, monkeypatch):
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="local", listen_port="0")
        assert dialog.forwarding_rules == []
        assert dialog._save_errors  # an error was surfaced to the user

    def test_remote_empty_bind_is_preserved(self, monkeypatch):
        """Leaving the (optional) remote bind address blank stores it empty."""
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="remote", listen_addr="", listen_port="2222",
              dest_host="localhost", dest_port="22")
        assert dialog.forwarding_rules == [{
            "type": "remote", "enabled": True,
            "listen_addr": "", "listen_port": 2222,
            "local_host": "localhost", "local_port": 22,
        }]
        assert dialog._save_errors == []

    def test_remote_socks_choice_is_the_single_arg_form(self, monkeypatch):
        """The Remote SOCKS type writes OpenSSH's one-argument RemoteForward;
        whatever the hidden destination fields hold is not used."""
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="remote_socks", listen_port="9999",
              dest_host="stale", dest_port="22")
        assert dialog.forwarding_rules == [{
            "type": "remote", "enabled": True,
            "listen_addr": "localhost", "listen_port": 9999, "socks": True,
        }]
        assert dialog._save_errors == []
        assert _forward_lines(_entry(dialog.forwarding_rules)) == [
            "RemoteForward localhost:9999",
        ]

    @pytest.mark.parametrize("kind", ["local", "remote"])
    @pytest.mark.parametrize("dest_port", ["", "0", "-5", "abc", "22"])
    def test_empty_destination_host_is_rejected(self, monkeypatch, kind, dest_port):
        """A fixed destination without a host is an error: never a reverse
        SOCKS proxy (#1443), never quietly localhost."""
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind=kind, listen_port="9999", dest_host="", dest_port=dest_port)
        assert dialog.forwarding_rules == []
        assert dialog._save_errors

    @pytest.mark.parametrize("dest_port", ["", "-5", "abc", "65536"])
    def test_remote_invalid_destination_port_text_is_rejected(self, monkeypatch, dest_port):
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="remote", listen_port="9999", dest_host="db", dest_port=dest_port)
        assert dialog.forwarding_rules == []
        assert dialog._save_errors

    def test_remote_invalid_destination_port_is_rejected(self, monkeypatch):
        """A remote rule with a destination host but a bad port is rejected, not corrupted."""
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="remote", listen_port="9999", dest_host="db", dest_port="0")
        assert dialog.forwarding_rules == []
        assert dialog._save_errors

    def test_local_invalid_destination_port_is_rejected(self, monkeypatch):
        dialog = _make_dialog(monkeypatch)
        _save(dialog, kind="local", listen_port="8080", dest_host="web", dest_port="0")
        assert dialog.forwarding_rules == []
        assert dialog._save_errors

    def test_editing_socks_rule_preserves_it(self, monkeypatch):
        """Opening a parsed SOCKS rule (blank destination) and saving keeps it SOCKS.

        Mirrors the dialog's populate step, which leaves the destination fields
        blank for a single-arg rule.
        """
        dialog = _make_dialog(monkeypatch)
        socks = {"type": "remote", "enabled": True, "listen_addr": "localhost",
                 "listen_port": 9999, "socks": True}
        dialog.forwarding_rules = [socks]
        dialog._save_rule_from_editor(
            socks, _Combo(3), _Entry("localhost"), _Entry("9999"),
            _Entry(""), _Entry(""),
        )
        assert dialog.forwarding_rules == [{
            "type": "remote", "enabled": True,
            "listen_addr": "localhost", "listen_port": 9999, "socks": True,
        }]
        assert dialog._save_errors == []

    def test_editing_existing_rule_replaces_in_place(self, monkeypatch):
        dialog = _make_dialog(monkeypatch)
        existing = {"type": "local", "enabled": True, "listen_addr": "localhost",
                    "listen_port": 8080, "remote_host": "old", "remote_port": 80}
        other = {"type": "dynamic", "enabled": True, "listen_addr": "localhost",
                 "listen_port": 1080}
        dialog.forwarding_rules = [existing, other]

        dialog._save_rule_from_editor(
            existing, _Combo(0), _Entry("localhost"), _Entry("8080"),
            _Entry("new"), _Entry("443"),
        )

        assert len(dialog.forwarding_rules) == 2
        assert dialog.forwarding_rules[0]["remote_host"] == "new"
        assert dialog.forwarding_rules[0]["remote_port"] == 443
        assert dialog.forwarding_rules[1] is other  # untouched


class _FakeRuleEditor:
    def __init__(self):
        self.destroyed = False

    def destroy(self):
        self.destroyed = True


def test_invalid_rule_keeps_nested_editor_open(monkeypatch):
    dialog = _make_dialog(monkeypatch)
    editor = _FakeRuleEditor()

    dialog._finish_rule_editor_save(
        editor, None, _Combo(0), _Entry("localhost"), _Entry("0"),
        _Entry("web"), _Entry("80"),
    )

    assert editor.destroyed is False
    assert dialog.forwarding_rules == []
    assert dialog._save_errors


def test_valid_rule_closes_nested_editor(monkeypatch):
    dialog = _make_dialog(monkeypatch)
    editor = _FakeRuleEditor()

    dialog._finish_rule_editor_save(
        editor, None, _Combo(0), _Entry("localhost"), _Entry("8080"),
        _Entry("web"), _Entry("80"),
    )

    assert editor.destroyed is True
    assert len(dialog.forwarding_rules) == 1
    assert dialog._save_errors == []


def test_occupied_port_does_not_block_saving_configuration(monkeypatch):
    dialog = _make_dialog(monkeypatch)
    editor = _FakeRuleEditor()

    class OccupiedPort:
        process_name = "listener"
        pid = 42

    class ConflictChecker:
        def get_port_conflicts(self, ports, addr):
            return [(8080, OccupiedPort())]

        def find_available_port(self, port, addr):
            return 8081

    pf_mod = importlib.import_module("sshpilot.connection_dialog_port_forwarding")
    monkeypatch.setattr(pf_mod, "get_port_checker", ConflictChecker)

    dialog._finish_rule_editor_save(
        editor, None, _Combo(0), _Entry("localhost"), _Entry("8080"),
        _Entry("web"), _Entry("80"),
    )

    assert editor.destroyed is True
    assert len(dialog.forwarding_rules) == 1
    assert dialog._save_errors == []


def test_editing_disabled_rule_keeps_it_disabled(monkeypatch):
    dialog = _make_dialog(monkeypatch)
    rule = {"type": "local", "enabled": False, "listen_addr": "", "listen_port": 8080,
            "remote_host": "old", "remote_port": 80}
    dialog.forwarding_rules = [rule]
    assert dialog._save_rule_from_editor(
        rule, _Combo(0), _Entry(""), _Entry("8080"), _Entry("new"), _Entry("443"),
    )
    assert dialog.forwarding_rules[0]["enabled"] is False
    assert dialog.forwarding_rules[0]["remote_host"] == "new"


def test_toggle_updates_draft_without_deleting_rule(monkeypatch):
    dialog = _make_dialog(monkeypatch)
    rule = {"type": "dynamic", "enabled": True, "listen_port": 1080}
    dialog.forwarding_rules = [rule]
    refreshes = []
    dialog._autosave_forwarding_changes = lambda: refreshes.append(True)
    dialog._set_forwarding_rule_enabled(rule, False)
    assert dialog.forwarding_rules == [dict(rule, enabled=False)]
    dialog._set_forwarding_rule_enabled(rule, True)
    assert rule["enabled"] is True
    assert len(refreshes) == 2


def _identical_pair():
    rule = {"type": "local", "enabled": True, "listen_addr": "", "listen_port": 8080,
            "remote_host": "localhost", "remote_port": 80}
    return dict(rule), dict(rule)


def test_delete_removes_only_the_clicked_identical_rule(monkeypatch):
    """Two equal rules are two rows: delete takes the clicked one only."""
    dialog = _make_dialog(monkeypatch)
    dialog._autosave_forwarding_changes = lambda: None
    first, second = _identical_pair()
    dialog.forwarding_rules = [first, second]
    dialog.on_delete_forwarding_rule_clicked(None, second)
    assert len(dialog.forwarding_rules) == 1
    assert dialog.forwarding_rules[0] is first


def test_edit_replaces_the_selected_identical_rule(monkeypatch):
    dialog = _make_dialog(monkeypatch)
    dialog._autosave_forwarding_changes = lambda: None
    first, second = _identical_pair()
    dialog.forwarding_rules = [first, second]
    assert dialog._save_rule_from_editor(
        second, _Combo(0), _Entry(""), _Entry("8081"), _Entry("localhost"), _Entry("80"),
    )
    assert dialog.forwarding_rules[0] is first
    assert [r["listen_port"] for r in dialog.forwarding_rules] == [8080, 8081]


# -- what OpenSSH opens besides the page's own rules (#1443) ------------------

class _SwitchRow:
    def __init__(self):
        self.subtitle = None

    def set_use_markup(self, _value):
        pass

    def set_subtitle(self, text):
        self.subtitle = text


class _Answer:
    """The EditorAnswer calls the switch notes make."""

    available = True

    def __init__(self, own=(), defaults=(), notes=None, verdicts=None):
        self._own, self._defaults = set(own), set(defaults)
        self._notes, self._verdicts = notes or {}, verdicts or {}

    def sets(self, keyword):
        return keyword in self._own

    def is_default(self, keyword):
        return keyword in self._defaults

    def source_note(self, keyword):
        return self._notes.get(keyword, "")

    def line_verdict(self, keyword):
        from types import SimpleNamespace
        return SimpleNamespace(note=self._verdicts.get(keyword, ""))


def _switch_dialog(monkeypatch):
    dialog = _make_dialog(monkeypatch)
    dialog.port_forwarding_only_row = _SwitchRow()
    dialog.exit_on_forward_failure_row = _SwitchRow()
    return dialog


def test_inherited_exit_on_failure_is_said_on_the_switch(monkeypatch):
    """Host * ExitOnForwardFailure yes: the switch is off (no line here) but
    OpenSSH exits on failure, and the row says so."""
    dialog = _switch_dialog(monkeypatch)
    dialog._show_forward_switch_notes(_Answer(
        defaults={"sessiontype"},
        notes={"exitonforwardfailure": "OpenSSH uses yes from line 3 (Host *)"},
    ))
    subtitle = dialog.exit_on_forward_failure_row.subtitle
    assert subtitle.startswith("Terminate the connection")
    assert subtitle.endswith("\nOpenSSH uses yes from line 3 (Host *)")
    assert dialog.port_forwarding_only_row.subtitle == ""


def test_own_switch_line_without_effect_is_said(monkeypatch):
    dialog = _switch_dialog(monkeypatch)
    dialog._show_forward_switch_notes(_Answer(
        own={"sessiontype"}, defaults={"exitonforwardfailure"},
        verdicts={"sessiontype": "OpenSSH uses default from line 2 (Host *)"},
    ))
    assert dialog.port_forwarding_only_row.subtitle == (
        "OpenSSH uses default from line 2 (Host *)"
    )
    assert "\n" not in dialog.exit_on_forward_failure_row.subtitle


def test_no_answer_leaves_only_the_switch_text(monkeypatch):
    dialog = _switch_dialog(monkeypatch)
    dialog._show_forward_switch_notes(None)
    assert dialog.port_forwarding_only_row.subtitle == ""
    assert dialog.exit_on_forward_failure_row.subtitle.startswith("Terminate")


class _Group:
    visible = None

    def set_visible(self, value):
        self.visible = value


def _group_dialog(monkeypatch):
    dialog = _switch_dialog(monkeypatch)
    dialog.other_forwards_group = _Group()
    dialog.other_forwards_list = object()
    dialog._forwarding_server_name = lambda: "production"
    dialog.filled, dialog.reloads = [], 0
    dialog._fill_inherited_forwards = lambda box, items: dialog.filled.append(
        [f.directive for f in items]
    )

    def reload():
        dialog.reloads += 1
    dialog.load_port_forwarding_rules = reload
    return dialog


def _answer(cleared=False):
    from sshpilot.connection_dialog_forward_answer import EffectiveForward, ForwardAnswer

    return ForwardAnswer((
        EffectiveForward("dynamicforward", "1080", "block", "Host *", 2),
        EffectiveForward("localforward", "8080 localhost:80", "host", "Host production", 7,
                         editable=True),
        EffectiveForward("remoteforward", "0 localhost:22", "host", "Host production", 8),
    ), cleared)


def test_inherited_rules_go_to_their_group_and_kept_ones_to_the_list(monkeypatch):
    dialog = _group_dialog(monkeypatch)
    dialog._show_forward_answer(_answer())
    assert dialog.filled == [["DynamicForward 1080"]]
    assert dialog.other_forwards_group.visible is True
    assert [f.directive for f in dialog._kept_forwards] == ["RemoteForward 0 localhost:22"]
    assert dialog.reloads == 1
    dialog._show_forward_answer(_answer())  # the same answer is not redrawn
    assert (len(dialog.filled), dialog.reloads) == (1, 1)


def test_no_answer_shows_nothing_inherited_or_kept(monkeypatch):
    dialog = _group_dialog(monkeypatch)
    dialog._show_forward_answer(_answer())
    dialog._show_forward_answer(None)
    assert dialog.other_forwards_group.visible is False
    assert dialog._kept_forwards == ()


def test_clear_all_forwardings_redraws_the_rule_list(monkeypatch):
    dialog = _group_dialog(monkeypatch)
    dialog._show_forward_answer(_answer())
    dialog._show_forward_answer(_answer(cleared=True))
    assert dialog._forwards_cleared is True
    assert dialog.reloads == 2


@pytest.mark.parametrize("origin,line,block,chip", [
    ("block", 12, "Host *", "line 12 (Host *)"),
    ("block", 1, "", "line 1 (global options)"),
    ("host", 8, "Host production", "line 8 (Host production)"),
    ("forced", 0, "", "Settings ▸ SSH Options"),
    ("", 0, "", "Included or system-wide file"),
])
def test_source_chips_say_what_the_extra_options_chips_say(monkeypatch, origin, line, block, chip):
    from sshpilot.connection_dialog_forward_answer import EffectiveForward

    dialog = _make_dialog(monkeypatch)
    item = EffectiveForward("dynamicforward", "1080", origin, block, line)
    assert dialog._forward_origin_text(item) == chip
