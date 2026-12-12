"""The editor agrees with OpenSSH about lines not saved yet (real app, daemon).

* A ``Match`` block after the host's own decides a switch once the host's
  line is gone: the checkbox and the "OpenSSH will try" line follow, before
  Save.
* The identity list edits only the host's own ``IdentityFile`` lines; what
  other blocks add is listed read-only, in OpenSSH's order, and saving an
  unrelated field copies none of it into the host's block.
"""
from __future__ import annotations

import getpass
import shutil

import pytest

from tests.test_gui_connection_editor_contracts import (  # noqa: F401 - fixtures
    _block,
    _new_editor,
    _open,
    root_fixture,
)
from tests.test_gui_editor_openssh_roundtrip import _find, _pump, _save, _ssh_g

pytestmark = [
    pytest.mark.gui,
    pytest.mark.skipif(shutil.which("ssh") is None, reason="needs OpenSSH"),
]

USER = getpass.getuser()


def _write(root, gui, name, text):
    root.write_text(text)
    assert _pump(lambda: _find(gui.window, name) is not None), (
        f"the daemon never listed {name}"
    )


def _answered(dialog):
    """OpenSSH has answered for the lines the section holds now."""
    return dialog.auth_policy.policy._draft_current()


def _will_try(dialog):
    return dialog.auth_policy.effective_row.get_subtitle()


def test_dropping_the_hosts_line_shows_what_a_later_match_block_decides(gui, root):
    _write(root, gui, "effmatch", (
        "Host effmatch\n    HostName 192.0.2.40\n    PasswordAuthentication yes\n"
        f"Match localuser {USER}\n    PasswordAuthentication no\n"
    ))
    dialog = _open(gui, "effmatch")
    assert _pump(lambda: _answered(dialog)), "OpenSSH never answered for the draft"
    check = dialog.auth_password_row._check
    assert check.get_active() and "password" in _will_try(dialog)

    section = dialog.auth_policy
    assert section._edit(lambda: section.policy.set_switch("password", None))
    assert _pump(lambda: _answered(dialog)), "the edit was never evaluated"
    assert not check.get_active() and not check.get_inconsistent()
    assert "password" not in _will_try(dialog)

    _save(dialog)
    assert _pump(
        lambda: "PasswordAuthentication yes" not in _block(root, "effmatch"), seconds=5
    )
    assert _ssh_g(root, "effmatch")["passwordauthentication"] == "no"


def test_checking_a_method_a_match_block_also_turns_off_writes_yes(gui, root):
    _write(root, gui, "effboth", (
        "Host effboth\n    HostName 192.0.2.41\n    PasswordAuthentication no\n"
        f"Match localuser {USER}\n    PasswordAuthentication no\n"
    ))
    dialog = _open(gui, "effboth")
    assert _pump(lambda: _answered(dialog))
    check = dialog.auth_password_row._check
    assert not check.get_active()

    check.set_active(True)
    assert _pump(lambda: _answered(dialog))
    assert check.get_active() and "password" in _will_try(dialog)

    _save(dialog)
    assert _pump(
        lambda: "PasswordAuthentication yes" in _block(root, "effboth"), seconds=5
    )
    assert _ssh_g(root, "effboth")["passwordauthentication"] == "yes"


def test_inherited_identity_files_are_listed_but_never_copied(gui, root):
    _write(root, gui, "effkeys", (
        "Host effkeys\n    HostName 192.0.2.42\n    IdentitiesOnly yes\n"
        "    IdentityFile ~/.ssh/effkeys_own\n"
        "Host *\n    IdentityFile ~/.ssh/effkeys_shared\n"
    ))
    dialog = _open(gui, "effkeys")
    assert _pump(lambda: len(dialog._effective_identity_rows) == 2), (
        "the effective identity files never arrived"
    )
    assert [p.rsplit("/", 1)[-1] for p in dialog.key_editor.get_paths()] == [
        "effkeys_own"
    ]
    rows = dialog._effective_identity_rows
    assert [r.get_title().rsplit("/", 1)[-1] for r in rows] == [
        "effkeys_own", "effkeys_shared",
    ]
    # The source is a pill in the line-state colours (keys accumulate: blue).
    assert rows[1]._source_pill.get_label() == "from Host *"
    assert rows[1]._source_pill.has_css_class("accent")
    assert dialog.effective_identity_row.get_subtitle() == "2 keys, tried in this order"

    dialog.port_row.set_text("2222")
    _save(dialog)
    assert _pump(lambda: "Port 2222" in _block(root, "effkeys"), seconds=5)
    assert [
        line for line in _block(root, "effkeys") if line.lower().startswith("identityfile")
    ] == ["IdentityFile ~/.ssh/effkeys_own"]


def _pause(dialog):
    """Stop typing: wait until OpenSSH has answered for the form as it is."""
    _pump(lambda: False, seconds=0.1)
    assert _pump(lambda: dialog._editor_answer is not None and dialog.effective_settled())


def test_an_alias_typed_with_a_pause_is_not_put_in_the_hostname(gui, root):
    """``ssh -G`` echoes the name it is asked about. The first two letters of
    an alias, asked about while it was being typed, stayed as the hostname."""
    root.write_text("")
    dialog = _new_editor(gui)
    dialog.nickname_row.set_text("we")
    _pause(dialog)
    assert dialog.hostname_row.get_text() == ""
    dialog.nickname_row.set_text("web01")
    _pause(dialog)
    assert dialog.hostname_row.get_text() == ""


def _pill(row):
    label = getattr(row, "_sshpilot_override_pill", None)
    if label is None or not label.get_visible():
        return ""
    return label.get_label() if hasattr(label, "get_label") else label.get_text()


def test_the_username_stays_empty_and_a_pill_names_the_account(gui, root):
    """The local user name in the field looked like a value to be saved."""
    root.write_text("Host w?b01\n    User fleet\n")
    dialog = _new_editor(gui)
    dialog.nickname_row.set_text("box")
    _pause(dialog)
    assert dialog.username_row.get_text() == ""
    assert USER in _pill(dialog.username_row)
    dialog.nickname_row.set_text("web01")
    _pause(dialog)
    assert dialog.username_row.get_text() == ""
    assert "fleet" in _pill(dialog.username_row) and "w?b01" in _pill(dialog.username_row)

    dialog.hostname_row.set_text("192.0.2.9")
    _pause(dialog)
    assert dialog._connection_target_text() == "fleet@192.0.2.9"      # the title
    _save(dialog)
    assert _pump(lambda: _block(root, "web01"))
    assert _block(root, "web01") == ["HostName 192.0.2.9"]
    assert _ssh_g(root, "web01")["user"] == "fleet"


def test_the_tooltip_drops_the_default_once_a_username_is_typed(gui, root):
    root.write_text("")
    dialog = _new_editor(gui)
    dialog.nickname_row.set_text("box")
    _pause(dialog)
    assert USER in (dialog.username_row.get_tooltip_text() or "")
    assert dialog._used_row_text("username_row", "user") == USER   # what Test uses
    dialog.username_row.set_text("deploy")
    _pause(dialog)
    assert USER not in (dialog.username_row.get_tooltip_text() or "")


def test_an_inherited_value_follows_the_alias_being_typed(gui, root):
    """A value that only a half-typed alias inherited is corrected, not kept
    as if the user had typed it."""
    root.write_text("Host w?b0\n    HostName gateway.example\n")
    dialog = _new_editor(gui)
    dialog.nickname_row.set_text("web0")
    _pause(dialog)
    assert dialog.hostname_row.get_text() == "gateway.example"
    dialog.nickname_row.set_text("web01")
    _pause(dialog)
    assert dialog.hostname_row.get_text() == ""


def test_typing_into_an_inherited_value_replaces_it(gui, root):
    """The dimmed value reads as a hint: a click and a name must not give
    the two joined together."""
    from sshpilot.connection_dialog import _entry_row_text

    root.write_text("Host w?b01\n    HostName gateway.example\n")
    dialog = _new_editor(gui)
    dialog.nickname_row.set_text("web01")
    _pause(dialog)
    shown = "gateway.example"
    assert dialog.hostname_row.get_text() == shown
    text = _entry_row_text(dialog.hostname_row)
    text.grab_focus()
    text.set_position(-1)      # where a click leaves the cursor
    assert _pump(lambda: text.get_selection_bounds()[-2:] == (0, len(shown)), seconds=3)
    text.emit("delete-from-cursor", 0, 1)
    text.emit("insert-at-cursor", "192.0.2.9")
    assert dialog.hostname_row.get_text() == "192.0.2.9"
    _pause(dialog)
    # Adopted: entering the row again leaves the user's own text alone.
    dialog.nickname_row.grab_focus()
    _pump(lambda: False, seconds=0.2)
    text.grab_focus()
    text.set_position(-1)
    _pump(lambda: False, seconds=0.2)
    assert not text.get_selection_bounds() or not text.get_selection_bounds()[0]
