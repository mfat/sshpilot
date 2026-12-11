"""Server-chosen text in the Properties dialog is never parsed as markup."""

import re
from pathlib import Path

import sshpilot.file_manager.properties_dialog as dialog


def test_every_row_turns_markup_off():
    # ANT-2026-U0R7VB92: Adw rows parse subtitles as Pango markup, and two
    # nested folder names made a clickable link of any URI scheme.
    source = Path(dialog.__file__).read_text(encoding="utf-8")
    rows = re.findall(r"^\s*(\w+) = Adw\.(?:ActionRow|SwitchRow|ComboRow)\(", source, re.M)
    assert rows
    assert source.count(".set_use_markup(False)") >= len(rows)


def test_confirmed_download_never_resolves_to_a_folder_of_that_name():
    # ANT-2026-YZ6JRI4A: the server controls the listing that arrives while
    # the dialog is open.
    from types import SimpleNamespace

    from sshpilot.file_manager.pane import FilePane

    pane = SimpleNamespace(_entries=[
        SimpleNamespace(name="notes.txt", is_dir=True),
        SimpleNamespace(name="other", is_dir=False),
    ])
    assert FilePane._row_of_entry_named(pane, "notes.txt", 0) is None
    pane._entries.append(SimpleNamespace(name="notes.txt", is_dir=False))
    assert FilePane._row_of_entry_named(pane, "notes.txt", 0) == 2
