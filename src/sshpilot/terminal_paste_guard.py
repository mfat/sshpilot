"""Ask before pasting several lines that would each run at once.

A program that knows bracketed paste (a current bash or zsh) takes a paste as
one piece and waits for Enter. One that does not (a router's command line, an
old shell) reads every line break as Enter. Only the second is asked about, so
an ordinary shell never sees the question.
"""

from __future__ import annotations

import logging
from gettext import gettext as _
from typing import Callable

from gi.repository import Adw, Gtk, Pango

logger = logging.getLogger(__name__)

SETTING = "terminal.warn_multiline_paste"
#: Enough to recognise the text; a whole log would only slow the dialog down.
PREVIEW_CHARACTERS = 5000


def has_several_lines(text: str) -> bool:
    """Whether a line break is left once the ones at the end are ignored:
    copying a single line often takes its line break along."""
    body = text.rstrip("\r\n")
    return "\n" in body or "\r" in body


def ask_before_paste(parent, text: str, config, on_paste: Callable[[], None],
                     on_closed: Callable[[], None], *,
                     certain: bool = True) -> Adw.AlertDialog:
    """Show *text* and paste only when told to; Enter and Escape cancel.

    Without *config* there is no "Don't ask again": the question is then not
    the one that setting is about. *certain* is whether the lines are known to
    run, not only suspected.
    """
    dialog = Adw.AlertDialog.new(
        _("Paste Multiple Lines?"),
        _("Each line will run as soon as it is pasted.") if certain
        else _("Each line may run as soon as it is pasted."),
    )
    preview = text[:PREVIEW_CHARACTERS]
    if len(text) > PREVIEW_CHARACTERS:
        preview += "\n…"
    label = Gtk.Label(label=preview.replace("\r\n", "\n").replace("\r", "\n"), xalign=0)
    label.add_css_class("monospace")
    label.set_wrap(True)
    label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_valign(Gtk.Align.START)
    for side in ("top", "bottom", "start", "end"):
        getattr(label, f"set_margin_{side}")(9)
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scrolled.set_propagate_natural_height(True)
    scrolled.set_max_content_height(220)
    scrolled.set_child(label)
    scrolled.add_css_class("card")
    never = Gtk.CheckButton(label=_("Don't ask again"))
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.append(scrolled)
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
                config.set_setting(SETTING, False)
            on_paste()
        on_closed()

    dialog.connect("response", on_response)
    dialog.present(parent)
    return dialog
