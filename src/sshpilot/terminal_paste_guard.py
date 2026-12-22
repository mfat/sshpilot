"""Ask before pasting several lines that would each run at once.

A program that knows bracketed paste (a current bash or zsh) takes a paste as
one piece and waits for Enter. One that does not (a router's command line, an
old shell) reads every line break as Enter. Only the second is asked about, so
an ordinary shell never sees the question.

Scope, on purpose:

* It is about several lines. One command copied with its line break is not
  asked about: it is pasted without the line break, so that it waits for Enter
  as it does in a shell with bracketed paste (Windows Terminal does the same).
* Only sessions of the daemon: VTE does not tell what a local shell asked for.
* ALWAYS_SETTING asks about several lines everywhere, local shells included.
* tmux asks for bracketed paste itself, whatever the shell inside does with
  it, and looks like an editor from here. A shell without bracketed paste
  inside tmux is therefore not asked about; Insert Only does ask there.
"""

from __future__ import annotations

import logging
import re
from gettext import gettext as _, ngettext
from typing import Callable

from gi.repository import Adw, Gtk

logger = logging.getLogger(__name__)

SETTING = "terminal.warn_multiline_paste"
ALWAYS_SETTING = "terminal.warn_multiline_paste_always"
#: Far more than anyone reads; beyond it the dialog says what is left out.
PREVIEW_CHARACTERS = 100_000
#: The preview ends inside a longer line: GTK needs seconds to wrap one of
#: 100,000 characters.
_LONG_LINE = re.compile(r"[^\n]{5000}")


def preview_of(lines: str) -> str:
    """The beginning of *lines* that the dialog can show without a delay."""
    long_line = _LONG_LINE.search(lines, 0, PREVIEW_CHARACTERS)
    return lines[:long_line.end() if long_line else PREVIEW_CHARACTERS]


def has_several_lines(text: str) -> bool:
    """Whether a line break is left once the ones at the end are ignored:
    copying a single line often takes its line break along."""
    body = text.rstrip("\r\n")
    return "\n" in body or "\r" in body


def ask_before_paste(parent, text: str, config, on_paste: Callable[[], None],
                     on_closed: Callable[[], None], *, setting: str = SETTING,
                     may_run: bool = True) -> Adw.AlertDialog:
    """Show *text* and paste only when told to; Enter and Escape cancel.

    Without *config* there is no "Don't ask again": the question is then not
    the one that setting is about. *setting* is what it switches off, and
    *may_run* whether the text can run before Enter is pressed.
    """
    dialog = Adw.AlertDialog.new(
        _("Paste Multiple Lines?"),
        _("Pasting this text may run commands right away.") if may_run else None,
    )
    lines = text.replace("\r\n", "\n").replace("\r", "\n")
    shown = preview_of(lines)
    # A text view lays out only what is in sight, a label all of it.
    preview = Gtk.TextView(
        editable=False, cursor_visible=False, focusable=False, monospace=True,
        wrap_mode=Gtk.WrapMode.WORD_CHAR,
        top_margin=9, bottom_margin=9, left_margin=9, right_margin=9,
    )
    # A NUL would end the text here, but not what is pasted.
    preview.get_buffer().set_text(shown.replace("\0", "\u2400"))
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scrolled.set_propagate_natural_height(True)
    scrolled.set_max_content_height(220)
    scrolled.set_child(preview)
    scrolled.add_css_class("card")
    never = Gtk.CheckButton(label=_("Don't ask again"))
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.append(scrolled)
    if len(shown) < len(lines):
        count = len(lines.rstrip("\n").split("\n"))
        left_out = Gtk.Label(
            label=ngettext(
                "Only the beginning is shown. {count} line will be pasted.",
                "Only the beginning is shown. {count} lines will be pasted.",
                count,
            ).format(count=count),
            xalign=0, wrap=True,
        )
        left_out.add_css_class("dim-label")
        box.append(left_out)
    if config is not None:
        box.append(never)
    dialog.set_extra_child(box)

    dialog.add_response("cancel", _("Cancel"))
    dialog.add_response("paste", _("Paste"))
    dialog.set_response_appearance("paste", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")

    def on_response(_dialog, response: str) -> None:
        if response == "paste":
            # Only with Paste: cancelling must not switch the question off.
            if config is not None and never.get_active():
                config.set_setting(setting, False)
            on_paste()
        on_closed()

    dialog.connect("response", on_response)
    dialog.present(parent)
    return dialog
