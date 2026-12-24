"""The App Startup cards on Settings › General (see layout_presets.py)."""

from gettext import gettext as _

import gi

gi.require_version('Gtk', '4.0')
from gi.repository import Gtk, Pango

from . import icon_utils
from .layout_presets import (
    HIDE_SIDEBAR_KEY,
    RESTORE,
    START_PAGE,
    TERMINAL,
    choose_startup,
    startup_choice,
)

SKETCH_WIDTH, SKETCH_HEIGHT = 136, 96  # minimum width: the widest content

# Group colours of the sidebar sketch: (dot colour, connection rows below it).
_SKETCH_GROUPS = (('#ed333b', 1), ('#ff7800', 1), ('#9141ac', 0), ('#f6d32d', 0))


def _bar(css_class, width=-1, height=3, halign=Gtk.Align.FILL):
    bar = Gtk.Box()
    bar.add_css_class(css_class)
    bar.set_size_request(width, height)
    bar.set_halign(halign)
    return bar


def _start_page_sketch():
    """App logo, search entry and a few result lines."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
    box.set_valign(Gtk.Align.CENTER)
    box.set_hexpand(True)
    box.set_vexpand(True)
    box.set_margin_start(10)
    box.set_margin_end(10)
    logo = icon_utils.new_image_from_icon_name('io.github.mfat.sshpilot', 18)
    box.append(logo)
    box.append(_bar('layout-sketch-search', 56, 7, Gtk.Align.CENTER))
    lines = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    lines.set_halign(Gtk.Align.CENTER)
    for _i in range(3):
        lines.append(_bar('layout-sketch-faint', 64, 2))
    box.append(lines)
    return box


def _sidebar_sketch():
    sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
    sidebar.add_css_class('layout-sketch-sidebar')
    sidebar.set_size_request(40, -1)
    sidebar.append(_bar('layout-sketch-strong', 16, 3, Gtk.Align.CENTER))
    for color, children in _SKETCH_GROUPS:
        row = Gtk.Box(spacing=3)
        dot = _bar('layout-sketch-dot', 4, 4, Gtk.Align.CENTER)
        dot.add_css_class(f'layout-sketch-dot-{color[1:]}')
        row.append(dot)
        row.append(_bar('layout-sketch-line', 18, 3, Gtk.Align.CENTER))
        sidebar.append(row)
        for _i in range(children):
            child = _bar('layout-sketch-faint', 16, 3, Gtk.Align.START)
            child.set_margin_start(6)
            sidebar.append(child)
    return sidebar


def _header_sketch(*widgets, center=False):
    header = Gtk.Box(spacing=4)
    header.set_size_request(-1, 12)
    header.set_margin_start(7)
    header.set_margin_end(7)
    header.set_halign(Gtk.Align.CENTER if center else Gtk.Align.FILL)
    for widget in widgets:
        widget.set_valign(Gtk.Align.CENTER)
        header.append(widget)
    return header


def _terminal_sketch(prompt):
    terminal = Gtk.Label(xalign=0, yalign=0)
    terminal.add_css_class('layout-sketch-terminal')
    host, colon, rest = prompt.rpartition(':')
    terminal.set_markup(
        f'<span foreground="#4e9a06">{host}</span>'
        f'<span foreground="#d3d7cf">{colon}{rest}</span>'
    )
    terminal.set_vexpand(True)
    terminal.set_hexpand(True)
    terminal.set_ellipsize(Pango.EllipsizeMode.END)
    return terminal


def _restored_sketch():
    """A split view: the tabs somebody left open."""
    panes = Gtk.Box(spacing=0, homogeneous=True)
    panes.set_vexpand(True)
    panes.append(_terminal_sketch('~$ ▯'))
    panes.append(_terminal_sketch('~$'))
    return panes


def _sketch(choice, sidebar):
    """A miniature of the main window as *choice* opens it."""
    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    content.set_hexpand(True)
    if choice == START_PAGE:
        content.append(_header_sketch(
            _bar('layout-sketch-button', 6, 5), _bar('layout-sketch-button', 6, 5)
        ))
        content.append(_start_page_sketch())
    elif choice == TERMINAL:
        content.append(_header_sketch(_bar('layout-sketch-tab', 32, 7), center=True))
        content.append(_terminal_sketch('user@laptop:~$ ▯'))
    else:
        content.append(_header_sketch(
            *(_bar('layout-sketch-tab', 20, 7) for _i in range(3)), center=True))
        content.append(_restored_sketch())
    frame = Gtk.Box()
    frame.add_css_class('layout-sketch')
    frame.set_overflow(Gtk.Overflow.HIDDEN)
    if sidebar:
        frame.append(_sidebar_sketch())
    frame.append(content)
    # One size floor for every sketch, so swapping what a sketch shows
    # never resizes the cards; vexpand off so the terminal cannot stretch them.
    frame.set_size_request(SKETCH_WIDTH, SKETCH_HEIGHT)
    frame.set_vexpand(False)
    frame.set_hexpand(True)
    return frame


class StartupChooser(Gtk.Box):
    """Three cards: what the main window opens with."""

    def __init__(self, config):
        super().__init__(spacing=12, homogeneous=True)
        self.add_css_class('layout-presets')
        self._config = config
        self._syncing = False
        self._cards = {}
        self._indicators = {}
        self._contents = {}
        self._sidebar = self._shows_sidebar()
        choices = (
            (START_PAGE, _("Start Page"), _("Default")),
            (TERMINAL, _("Terminal"), _("Opens a local shell")),
            (RESTORE, _("Restore Session"), _("Brings your tabs back")),
        )
        first_card = first_indicator = None
        for choice, title, caption in choices:
            card = Gtk.ToggleButton()
            card.add_css_class('layout-card')
            card.set_tooltip_text(caption)
            indicator = Gtk.CheckButton()
            indicator.set_can_target(False)
            indicator.set_can_focus(False)
            indicator.set_valign(Gtk.Align.START)
            if first_card is None:
                first_card, first_indicator = card, indicator
            else:
                card.set_group(first_card)
                indicator.set_group(first_indicator)

            title_label = Gtk.Label(label=title, xalign=0, wrap=True)
            title_label.add_css_class('heading')
            caption_label = Gtk.Label(label=caption, xalign=0, wrap=True)
            caption_label.add_css_class('caption')
            caption_label.add_css_class('dim-label')
            labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            labels.append(title_label)
            labels.append(caption_label)
            footer = Gtk.Box(spacing=8)
            footer.set_margin_start(4)
            footer.set_margin_end(4)
            footer.set_margin_bottom(4)
            footer.append(indicator)
            footer.append(labels)

            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            # Top-aligned, so a wrapped title elsewhere cannot shift this sketch.
            content.set_valign(Gtk.Align.START)
            content.append(_sketch(choice, self._sidebar))
            self._contents[choice] = content
            content.append(footer)
            card.set_child(content)
            card.update_property([Gtk.AccessibleProperty.LABEL], [title])
            card.update_property([Gtk.AccessibleProperty.DESCRIPTION], [caption])
            card.connect('toggled', self._on_card_toggled, choice)
            self.append(card)
            self._cards[choice] = card
            self._indicators[choice] = indicator
        self.sync()

    def _shows_sidebar(self) -> bool:
        return not self._config.get_setting(HIDE_SIDEBAR_KEY, False)

    def sync(self):
        """Show the stored settings."""
        sidebar = self._shows_sidebar()
        if sidebar != self._sidebar:
            self._sidebar = sidebar
            for choice, content in self._contents.items():
                content.remove(content.get_first_child())
                content.prepend(_sketch(choice, sidebar))
        selected = startup_choice(self._config)
        self._syncing = True
        try:
            for choice, card in self._cards.items():
                card.set_active(choice == selected)
                self._indicators[choice].set_active(choice == selected)
        finally:
            self._syncing = False

    def _on_card_toggled(self, card, choice):
        self._indicators[choice].set_active(card.get_active())
        if not self._syncing and card.get_active():
            choose_startup(self._config, choice)
