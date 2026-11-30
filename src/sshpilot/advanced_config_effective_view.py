"""Advanced Configuration, Effective view: what OpenSSH uses for the host
being checked (``ssh -G``), and where each value comes from.

Each value is counted as set by the block on screen, by another block or
file (Settings ▸ SSH Options included), or left at OpenSSH's default; a
chip per kind shows how many there are and filters the list. A source in
this configuration is a button that shows its line. A value with a problem
(lines of the block on screen that go unused or Settings override, a key
file that is missing or that other users can read) is marked with a warning and says what is wrong.

Showing an answer has to be cheap: one arrives after every click and every
pause in typing. The list keeps one item per option for the life of the
view and changes it in place; ``ssh -G`` prints the same eighty-odd options
every time, and building a row of widgets for each, for every answer, was
the bulk of the delay.
"""
from __future__ import annotations

from dataclasses import dataclass
from gettext import gettext as _
from typing import Dict, List, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from . import advanced_config_fields as fields  # noqa: E402
from .advanced_config_widgets import pill, set_pill  # noqa: E402
from .api.models.connections import (  # noqa: E402
    SshConfigDraftEvaluation,
    SshConfigDraftLineState as State,
)
from .connection_dialog_auth import canonical_keyword  # noqa: E402
from .gtk import advanced_config_messages as messages  # noqa: E402
from .ssh_config_blocks import GLOBAL, Block, LineMap  # noqa: E402

ALL, THIS_BLOCK, OTHER, DEFAULT = "all", "this", "other", "default"
#: The filter of the values that need attention (not a kind: any kind can).
ATTENTION = "attention"

#: How much a problem matters, most first: a file OpenSSH will not use,
#: lines of the block that go unused ("No effect" in Directives), lines
#: Settings override ("Overridden" in Structured).
ERROR, IGNORED, OVERRIDDEN = "error", "ignored", "overridden"
_SEVERITY = (ERROR, IGNORED, OVERRIDDEN)
#: The colour each is shown in: red for what does not take effect as
#: written, purple (as Structured's pill) for what Settings decide.
_STYLE = {ERROR: "error", IGNORED: "error", OVERRIDDEN: "purple"}
_STYLES = ("error", "purple")

def value_problems(key: str, values: List[str], *, default: bool) -> List[str]:
    """What is wrong with the files an option's values name, worded."""
    return [
        messages.value_problem_text(
            fields.home_relative(status.path),
            messages.key_status_text(status.state, status.mode),
        )
        for status in fields.value_file_problems(key, values, default=default)
    ]


@dataclass
class Answer:
    """One evaluation and the draft it was about."""

    evaluation: Optional[SshConfigDraftEvaluation]
    blocks: List[Block]
    lines: LineMap
    user: Optional[str] = None
    host: str = ""
    #: Said in place of the usual hint while there is no evaluation.
    note: str = ""
    #: The lines of the block on screen (header and options).
    block_lines: frozenset = frozenset()

    @property
    def answered(self) -> bool:
        return bool(self.evaluation and self.evaluation.evaluated)


class EffectiveItem(GObject.Object):
    """One option of ``ssh -G``: what the list shows for it."""

    def __init__(self, key: str) -> None:
        super().__init__()
        self.key = key
        #: The row showing this item, while it has one.
        self.cell: Optional["_EffectiveCell"] = None
        #: The last answer has this option.
        self.present = False
        self.kind = DEFAULT
        self.set([], None, forced=False, default=True, block_lines=frozenset())

    def set(self, values: List[str], source, *, forced: bool, default: bool,
            block_lines: frozenset, unused: int = 0, overridden: int = 0,
            collected: tuple = (), command_line: bool = False) -> None:
        """Take a new answer; the row showing the item follows. *unused*:
        lines of the option that an earlier line beats; *overridden*: lines
        Settings ▸ SSH Options beat; *collected*: ``(line, block)`` of each
        line of an option OpenSSH collects from every line (IdentityFile,
        SendEnv...), which has no one source."""
        told = (tuple(values), source, forced, default, unused, overridden, block_lines,
                collected, command_line)
        if told == getattr(self, "_told", None):
            return
        self._told = told
        self.values = "\n".join(values)
        self.forced = forced
        self.unused = unused
        #: What is wrong with the value: ``(severity, text)``, worst first.
        found = [(ERROR, text) for text in value_problems(self.key, values, default=default)]
        if unused:
            found.append((IGNORED, messages.shadowed_count(unused)))
        if overridden:
            found.append((OVERRIDDEN, messages.overridden_count(overridden)))
        found.sort(key=lambda problem: _SEVERITY.index(problem[0]))
        self.problems = [text for _severity, text in found]
        #: The worst problem's severity; "" when there is none.
        self.severity = found[0][0] if found else ""
        #: The draft's line that supplies the value (0: none of its lines),
        #: or the other file and its line.
        self.line = 0
        self.file, self.file_line = "", 0
        self.tooltip = ""
        if forced:
            self.source = messages.forced_source()
            self.kind = OTHER
        elif command_line:
            # The user of a "user@host" checked: no line supplies it.
            self.source = messages.command_line_source()
            self.kind = OTHER
        elif source is None and collected and not default:
            # Every line counts: the first is the one shown, all are listed.
            line, block = collected[0]
            first = messages.where("", line, block)
            self.source = first if len(collected) == 1 else \
                messages.and_more(first, len(collected) - 1)
            self.line = line
            self.tooltip = "\n".join(messages.where("", n, b) for n, b in collected)
            self.kind = THIS_BLOCK if any(n in block_lines for n, _b in collected) else OTHER
        elif source is None:
            self.source = messages.default_source() if default else messages.unknown_source()
            self.kind = DEFAULT if default else OTHER
        else:
            self.source = messages.where(source.file, source.line, source.block)
            if source.file:
                self.file, self.file_line = source.file, source.line
                self.tooltip = self.source
                self.kind = OTHER
            else:
                self.line = source.line
                self.tooltip = _("Show this line")
                self.kind = THIS_BLOCK if source.line in block_lines else OTHER
        if self.cell is not None:
            self.cell.bind(self)


#: Widths of the fixed columns, in characters, shared by the rows and the
#: header above them so the titles sit over their columns.
_KEY_CHARS = 24
_SOURCE_CHARS = 34


def _header_over(template: Gtk.Widget, title: str, *, in_button: bool = False) -> Gtk.Widget:
    """*title* in a column as wide as *template*, a widget built like the
    rows' (never shown: a stack is as wide as its widest page). In a flat
    button when the rows' text is in one, so the title starts where it does."""
    stack = Gtk.Stack(hhomogeneous=True)
    stack.add_child(template)
    label = Gtk.Label(label=title, xalign=0)
    label.add_css_class("heading")
    shown: Gtk.Widget = label
    if in_button:
        shown = Gtk.Button(child=label, can_target=False, focusable=False)
        shown.add_css_class("flat")
    stack.add_child(shown)
    stack.set_visible_child(shown)
    return stack


def _cell_box() -> Gtk.Box:
    """The padded box a row (or the header) is drawn in."""
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
    box.add_css_class("advcfg-cell")
    return box


def _columns_box() -> Gtk.Box:
    """The columns of a row (or of the header)."""
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18, hexpand=True)


class _Tile:
    """One tile of the summary: a title, a value and where it comes from."""

    def __init__(self, icon: str, title: str, keys) -> None:
        self.keys = keys
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.box.add_css_class("advcfg-tile")
        heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        image = Gtk.Image.new_from_icon_name(icon)
        image.add_css_class("advcfg-tile-icon")
        heading.append(image)
        label = Gtk.Label(label=title, xalign=0)
        label.add_css_class("caption-heading")
        label.add_css_class("advcfg-tile-title")
        heading.append(label)
        self.dot = Gtk.Box(valign=Gtk.Align.CENTER, visible=False)
        self.dot.add_css_class("advcfg-dot")
        heading.append(self.dot)
        self.box.append(heading)
        # Ellipsized, and asking for little width: a long value (a route,
        # a key path) must not widen every tile and push five off one line.
        self.value = Gtk.Label(xalign=0, width_chars=6, max_width_chars=12)
        self.value.add_css_class("monospace")
        self.value.set_ellipsize(Pango.EllipsizeMode.END)
        self.box.append(self.value)
        self.caption = Gtk.Label(xalign=0, width_chars=6, max_width_chars=14)
        self.caption.add_css_class("caption")
        self.caption.add_css_class("dim-label")
        self.caption.set_ellipsize(Pango.EllipsizeMode.END)
        self.box.append(self.caption)
        self.child = Gtk.FlowBoxChild(child=self.box)
        self.child._keys = keys
        self.child.set_tooltip_text(_("Show in the list"))

    def show(self, value: str, caption: str, tooltip: str = "") -> None:
        if self.value.get_label() != value:
            self.value.set_label(value)
        self.value.set_tooltip_text(tooltip or value)
        if self.caption.get_label() != caption:
            self.caption.set_label(caption)
        self.caption.set_tooltip_text(caption or None)

    def set_severity(self, severity: str) -> None:
        """A tile with a problem gets a dot in its colour (and a faint tint)."""
        shown = _STYLE.get(severity, "")
        self.dot.set_visible(bool(shown))
        for style in _STYLES:
            on = style == shown
            for widget in (self.box, self.dot):
                (widget.add_css_class if on else widget.remove_css_class)(f"advcfg-attn-{style}")


class _EffectiveCell:
    """The widgets of one visible row; bound to whichever item scrolls in."""

    def __init__(self, controller) -> None:
        self.controller = controller
        self.item: Optional[EffectiveItem] = None
        #: The row's content, padded here rather than by the list: a problem
        #: tints it edge to edge. (Classes are never set on the list's own
        #: row widget while binding: GTK aborts on the restyle mid-layout.)
        self.outer = _cell_box()
        self.box = _columns_box()
        self.outer.append(self.box)
        # Kept in place when hidden, so the keys stay in one column.
        self.warning = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        self.warning.set_valign(Gtk.Align.START)
        self.warning.set_opacity(0)
        self.box.append(self.warning)
        self.key = Gtk.Label(xalign=0)
        self.key.add_css_class("monospace")
        self.key.set_width_chars(_KEY_CHARS)
        self.key.set_max_width_chars(_KEY_CHARS)
        self.key.set_ellipsize(Pango.EllipsizeMode.END)
        self.key.set_valign(Gtk.Align.START)
        self.box.append(self.key)
        self.value = Gtk.Label(xalign=0, selectable=True, wrap=True)
        self.value.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.value.add_css_class("monospace")
        self.value.set_hexpand(True)
        self.value.set_valign(self.key.get_valign())
        self.box.append(self.value)
        self.problem = pill(style="warning")
        self.box.append(self.problem)
        # A source in this configuration is a button that shows the line,
        # in this file or in another of its files; a source elsewhere (the
        # system-wide file) is the same button, inert.
        self.source = Gtk.Button()
        self.source.add_css_class("flat")
        self.source.add_css_class("caption")
        self.source.set_valign(Gtk.Align.CENTER)
        self.label = Gtk.Label(xalign=0)
        self.label.set_ellipsize(Pango.EllipsizeMode.START)
        self.label.set_width_chars(_SOURCE_CHARS)
        self.label.set_max_width_chars(_SOURCE_CHARS)
        self.source.set_child(self.label)
        self.source.connect("clicked", self._on_source_clicked)
        self.box.append(self.source)

    def _on_source_clicked(self, *_args) -> None:
        item = self.item
        if item is None:
            return
        if item.forced:
            self.controller.show_forced_setting(item.key)
        elif item.line:
            self.controller.reveal_line(item.line)
        elif item.file:
            self.controller.reveal_source(item.file, item.file_line)

    def bind(self, item: EffectiveItem) -> None:
        if self.item is not None and self.item is not item and self.item.cell is self:
            self.item.cell = None
        self.item = item
        item.cell = self
        self.key.set_label(item.key)
        self.key.set_tooltip_text(item.key)
        self.value.set_label(item.values or "—")
        # Bold: what the block on screen sets itself.
        explicit = item.kind == THIS_BLOCK
        for label in (self.key, self.value):
            (label.add_css_class if explicit else label.remove_css_class)("advcfg-explicit")
        # A problem colours the row (tint and edge), the icon, the name and
        # the note, by the worst of its problems; the icon and the note say
        # it without colour too.
        problems, severity = item.problems, item.severity
        self.warning.set_opacity(1 if problems else 0)
        self.warning.set_from_icon_name(
            "settings-symbolic" if severity == OVERRIDDEN      # Settings decide it
            else "dialog-error-symbolic"
        )
        shown = _STYLE.get(severity, "")
        for style in _STYLES:
            on = style == shown
            for widget in (self.warning, self.key):
                (widget.add_css_class if on else widget.remove_css_class)(f"advcfg-attn-{style}")
            (self.outer.add_css_class if on else self.outer.remove_css_class)(
                f"advcfg-attn-{style}"
            )
        # One problem is said in full; several are counted, and listed in
        # the tooltip.
        text = problems[0] if len(problems) == 1 else (
            messages.problem_count(len(problems)) if problems else ""
        )
        set_pill(self.problem, text, shown or "error", "\n".join(problems))
        self.label.set_label(item.source)
        self.source.set_tooltip_text(
            messages.open_settings_text() if item.forced else item.tooltip or None
        )
        reachable = item.forced or bool(item.line) or (
            bool(item.file) and self.controller.source_file(item.file) is not None
        )
        # A source that cannot be shown (OpenSSH's default, the system-wide
        # file) is plain text: not clickable, but not greyed out either, as
        # an insensitive button would be.
        self.source.set_can_target(reachable)
        self.source.set_focusable(reachable)


class EffectiveView(Gtk.Box):
    """*controller* supplies ``reveal_line``, ``reveal_source``,
    ``source_file``, ``check_host`` and ``show_forced_setting``."""

    def __init__(self, controller) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.controller = controller
        # The page scrolls as one, as Directives does: the host field, the
        # summary, the table and Matching Order. The filter chips are
        # pinned: scrolled past the top, they move to a bar over the page
        # (see _sync_pinned) and back when scrolled down to again.
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(self.content, f"set_margin_{side}")(16)
        self.page = Gtk.ScrolledWindow(vexpand=True)
        self.page.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.page.set_child(self.content)
        self.page.get_vadjustment().connect("value-changed", lambda *_a: self._sync_pinned())
        self.pinned_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.START)
        self.pinned_bar.add_css_class("advcfg-pinned")
        self.pinned_bar.set_visible(False)
        overlay = Gtk.Overlay(vexpand=True)
        overlay.set_child(self.page)
        overlay.add_overlay(self.pinned_bar)
        Gtk.Box.append(self, overlay)
        self._answer = Answer(None, [], LineMap({}, {}))
        self._items: Dict[str, EffectiveItem] = {}
        self._stale = True
        self._shown = False
        #: True while the window puts its own host in the field.
        self._setting_host = False

        # The host OpenSSH is asked about: the selected block's own, or one
        # typed here (any host, for a block that names none: Host *, a
        # pattern, a Match rule, the global options).
        self.host_entry = Gtk.Entry(
            placeholder_text=_("Host to check, e.g. server or user@server"),
            hexpand=True,
        )
        self.host_entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.PRIMARY, "network-server-symbolic"
        )
        self.host_entry.update_property(
            [Gtk.AccessibleProperty.LABEL], [_("Host to check")]
        )
        self.host_entry.connect("changed", self._on_host_changed)
        self.content.append(self.host_entry)

        self.summary = self._build_summary()
        self.content.append(self.summary)
        self.search = Gtk.SearchEntry(placeholder_text=_("Search options or values"))
        self.search.set_width_chars(24)
        self.search.connect("search-changed", lambda *_a: self._refilter())

        self._filter_kind = ALL
        self._filter = Gtk.CustomFilter.new(self._match)
        self.chips = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._chips: Dict[str, Gtk.ToggleButton] = {}
        group = None
        for kind in (ALL, THIS_BLOCK, OTHER, DEFAULT, ATTENTION):
            chip = Gtk.ToggleButton(group=group)
            chip.add_css_class("advcfg-chip")
            chip.connect("toggled", self._on_chip)
            group = group or chip
            self._chips[kind] = chip
            self.chips.append(chip)
        self._chips[ALL].set_active(True)
        self._filter_kind = ALL
        spacer = Gtk.Box(hexpand=True)
        self.chips.append(spacer)
        self.chips.append(self.search)              # the controls, together
        #: Where the chips sit while not pinned; it keeps their height
        #: while they are, so the page does not jump.
        self.chips_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.chips_slot.append(self.chips)
        self.content.append(self.chips_slot)

        self.store = Gio.ListStore(item_type=EffectiveItem)
        self.model = Gtk.FilterListModel(model=self.store, filter=self._filter)
        # Every row built (some hundred at most), so the page, not the
        # list, scrolls: a ListView only lays out the rows in its own view.
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class("advcfg-effective-list")
        self.list.bind_model(self.model, self._create_row)
        # The table: column titles over the list, in one card.
        self.table = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.table.add_css_class("card")
        self.table.append(self._build_header())
        self.table.append(Gtk.Separator())
        self.table.append(self.list)
        self.content.append(self.table)
        self.order = self._build_order()
        self.content.append(self.order)
        self.note = Adw.StatusPage(icon_name="system-search-symbolic")
        self.note.set_vexpand(True)
        self.content.append(self.note)
        # Offered only while some value needs attention.
        self._chips[ATTENTION].add_css_class("advcfg-chip-attention")
        self._chips[ATTENTION].set_visible(False)
        self._set_chip_labels({ALL: 0, THIS_BLOCK: 0, OTHER: 0, DEFAULT: 0, ATTENTION: 0})

    # -- the host checked -----------------------------------------------------------

    def _on_host_changed(self, entry) -> None:
        if not self._setting_host:
            self.controller.check_host(entry.get_text())

    def set_host(self, host: str, typed: str = "") -> None:
        """Show the host the window asks about (*typed*: the one typed
        here, if any). What is being typed is left alone: a field cleared
        while focused keeps empty, not filled with the selected block's own
        host under the cursor. Focus alone keeps nothing: the field has it
        whenever the page opens, and a host the window put there goes when
        another block is selected."""
        entry = self.host_entry
        text = entry.get_text().strip()
        if text == host:
            return
        if entry.get_state_flags() & Gtk.StateFlags.FOCUS_WITHIN and text == typed:
            return
        self._setting_host = True
        try:
            entry.set_text(host)
        finally:
            self._setting_host = False

    # -- the order OpenSSH reads the configuration in ----------------------------

    def _build_order(self) -> Gtk.Widget:
        """A section under the table, folded until opened: the forced
        options, every block in file order with whether it applies to the
        host, then the system-wide file. Opened, it stays open from one
        answer to the next."""
        box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        box.add_css_class("boxed-list")
        self.order_row = Adw.ExpanderRow(
            title=_("Matching Order"),
            subtitle=GLib.markup_escape_text(_(
                "The order OpenSSH reads the configuration in for this host. "
                "The first value it obtains for an option is the one it keeps."
            )),
        )
        self.order_row.set_icon_name("view-list-symbolic")
        box.append(self.order_row)
        self._order_rows: List[Gtk.Widget] = []
        return box

    def _add_order_row(self, title: str, subtitle: str, suffix=None, line: int = 0,
                       on_activate=None) -> None:
        row = Adw.ActionRow(title=GLib.markup_escape_text(title))
        row.set_subtitle(GLib.markup_escape_text(subtitle))
        if suffix is not None:
            row.add_suffix(suffix)
        if line and on_activate is None:
            # A block is a link to where it is written.
            on_activate = lambda n=line: self.controller.reveal_line(n)  # noqa: E731
        if on_activate is not None:
            row.set_activatable(True)
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect("activated", lambda _r: on_activate())
        self.order_row.add_row(row)
        self._order_rows.append(row)

    def _fill_order(self, answer: Answer) -> None:
        for row in self._order_rows:
            self.order_row.remove(row)
        self._order_rows = []
        evaluation = answer.evaluation
        states = {item.line: item.state for item in evaluation.lines}
        matched = set(evaluation.matched_blocks)
        if evaluation.forced:
            keys = list(dict.fromkeys(item.key for item in evaluation.forced))
            # One option: its control; several: the page.
            key = keys[0] if len(keys) == 1 else ""
            self._add_order_row(
                messages.forced_source(),
                ", ".join(f"{item.key}={item.value}" for item in evaluation.forced),
                pill(_("First"), "purple"),
                on_activate=lambda: self.controller.show_forced_setting(key),
            )
        for index, block in enumerate(answer.blocks):
            header = answer.lines.headers.get(block.uid, 0)
            is_global = block.kind == GLOBAL
            applies = None if block.disabled else (is_global or header in matched)
            label, style, tip = messages.block_status(block.disabled, applies, is_global)
            counts: Dict[State, int] = {}
            for option in block.options:
                state = states.get(answer.lines.options.get(option.uid, 0))
                if state is not None:
                    counts[state] = counts.get(state, 0) + 1
            parts = [
                f"{messages.state_label(state)}: {counts[state]}"
                for state in (State.APPLIED, State.ACCUMULATED, State.INCLUDE,
                              State.SHADOWED, State.FORCED)
                if counts.get(state)
            ]
            if applies is False:
                parts = [messages.order_skipped_text()]
            badge = pill(label, style) if label else None
            if badge is not None and tip:
                badge.set_tooltip_text(tip)
            first_line = header or next(
                (answer.lines.options.get(option.uid, 0) for option in block.options
                 if answer.lines.options.get(option.uid, 0)), 0,
            )
            self._add_order_row(
                f"#{index + 1}  {messages.block_title(block.kind, block.patterns)}",
                " · ".join(parts), badge, first_line,
            )
        if evaluation.system_config:
            supplied = sum(1 for s in evaluation.sources if s.file == evaluation.system_config)
            self._add_order_row(
                _("System-wide configuration"),
                f"{evaluation.system_config} · {messages.state_label(State.APPLIED)}: {supplied}",
                pill(_("Last"), "muted"),
            )

    # -- the summary ---------------------------------------------------------------

    def _build_summary(self) -> Gtk.Widget:
        """What the answer comes to: what OpenSSH was asked, and a tile per
        thing that matters."""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        # No card of its own: the line and the tiles sit on the page.
        card.add_css_class("advcfg-summary")
        asked = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.asked = Gtk.Label(xalign=0)
        self.asked.add_css_class("caption")
        self.asked.add_css_class("dim-label")
        asked.append(self.asked)
        #: The question put to OpenSSH, as a command (``ssh -G host``).
        self.command = Gtk.Label(xalign=0)
        self.command.add_css_class("monospace")
        self.command.add_css_class("caption")
        self.command.add_css_class("dim-label")
        asked.append(self.command)
        card.append(asked)
        self.tiles = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True)
        self.tiles.set_min_children_per_line(2)
        self.tiles.set_max_children_per_line(5)
        self.tiles.set_column_spacing(8)
        self.tiles.set_row_spacing(8)
        self.tiles.set_activate_on_single_click(True)
        self.tiles.connect("child-activated", lambda _box, child: self.reveal_item(child._keys[0]))
        self._tiles: Dict[str, _Tile] = {}
        for name, icon, title, keys in (
            ("host", "network-server-symbolic", _("Connects To"), ("hostname",)),
            ("user", "system-users-symbolic", _("User"), ("user",)),
            ("port", "connector-symbolic", _("Port"), ("port",)),
            ("route", "execute-to-symbolic", _("Route"), ("proxyjump", "proxycommand")),
            ("key", "dialog-password-symbolic", _("Key"), ("identityfile", "identitiesonly")),
        ):
            tile = _Tile(icon, title, keys)
            self._tiles[name] = tile
            self.tiles.append(tile.child)
        card.append(self.tiles)
        return card

    def _fill_summary(self, answer: Answer, values: Dict[str, List[str]], defaults) -> None:
        summary = fields.connection_summary(values, defaults)
        self.asked.set_label(messages.asked_text(answer.host))
        items = self._items

        def source(*keys) -> str:
            seen: List[str] = []
            for key in keys:
                item = items.get(key)
                if item is not None and item.present and item.source not in seen:
                    seen.append(item.source)
            return " · ".join(seen)

        tiles = self._tiles
        tiles["host"].show(
            summary.hostname,
            messages.alias_text(answer.host) if summary.hostname != answer.host
            else source("hostname"),
        )
        tiles["user"].show(summary.user, source("user"))
        tiles["port"].show(summary.port, source("port"))
        if summary.hops:
            route = " → ".join([messages.route_start()] + summary.hops + [answer.host])
            tiles["route"].show(route, source("proxyjump"))
        elif summary.proxy_command:
            tiles["route"].show("ProxyCommand", summary.proxy_command)
        else:
            tiles["route"].show(messages.direct_route(), messages.no_jump_host())
        if summary.keys:
            key = summary.keys[0] if len(summary.keys) == 1 else \
                messages.and_more(summary.keys[0], len(summary.keys) - 1)
            caption = "IdentitiesOnly" if summary.identities_only else source("identityfile")
            tiles["key"].show(key, caption, "\n".join(summary.keys))
        else:
            tiles["key"].show(messages.default_keys(), source("identityfile"))
        for tile in tiles.values():
            severities = [items[key].severity for key in tile.keys
                          if key in items and items[key].present and items[key].severity]
            tile.set_severity(min(severities, key=_SEVERITY.index) if severities else "")

    def reveal_item(self, key: str) -> None:
        """Scroll to the row of option *key*, and flash it."""
        item = self._items.get(key)
        if item is None or not item.present:
            return
        if not self._match(item):                   # filtered out: show all
            self.search.set_text("")
            self.select_filter(ALL)
            self._refilter()
        for position in range(self.model.get_n_items()):
            if self.model.get_item(position) is item:
                GLib.idle_add(self._scroll_to_row, position, item)
                return

    def _scroll_to_row(self, position: int, item: "EffectiveItem") -> bool:
        """Bring row *position* into view below the pinned chips, then
        flash it (once the list has its rows after a filter change)."""
        row = self.list.get_row_at_index(position)
        if row is not None:
            found, bounds = row.compute_bounds(self.content)
            if found:
                adjustment = self.page.get_vadjustment()
                top, bottom = bounds.get_y(), bounds.get_y() + bounds.get_height()
                above = self.chips_slot.get_height() + 12      # under the pinned chips
                if top - above < adjustment.get_value():
                    adjustment.set_value(top - above)
                elif bottom > adjustment.get_value() + adjustment.get_page_size():
                    adjustment.set_value(bottom - adjustment.get_page_size())
        self._flash(item)
        return False

    @staticmethod
    def _flash(item: "EffectiveItem") -> bool:
        cell = item.cell
        if cell is not None:
            outer = cell.outer
            outer.add_css_class("advcfg-row-flash")
            GLib.timeout_add(1200, lambda: (outer.remove_css_class("advcfg-row-flash"), False)[1])
        return False

    def _build_header(self) -> Gtk.Widget:
        """Titles over the columns of the rows: each laid out as a row's is."""
        cell = _EffectiveCell(self.controller)
        header = _columns_box()
        cell.box.remove(cell.warning)
        cell.warning.set_opacity(0)
        header.append(cell.warning)                     # the icon's column
        cell.box.remove(cell.key)
        header.append(_header_over(cell.key, _("Directive")))
        value = Gtk.Label(label=_("Effective Value"), xalign=0, hexpand=True)
        value.add_css_class("heading")
        header.append(value)
        cell.box.remove(cell.source)
        cell.source.set_can_target(False)
        header.append(_header_over(cell.source, _("Comes From"), in_button=True))
        # Padded and spaced as a row is: the titles sit over the columns.
        holder = _cell_box()
        holder.add_css_class("advcfg-table-header")
        holder.append(header)
        return holder

    def _create_row(self, item: EffectiveItem) -> Gtk.Widget:
        cell = _EffectiveCell(self.controller)
        cell.bind(item)
        # A row filtered out goes; shown again, it is built again.
        return Gtk.ListBoxRow(activatable=False, child=cell.outer)

    # -- the pinned chips ------------------------------------------------------

    def _sync_pinned(self) -> None:
        """Move the chips to the bar over the page once the page scrolls
        past where they sit, and back when it no longer does."""
        offset = self.page.get_vadjustment().get_value()
        found, bounds = self.chips_slot.compute_bounds(self.content)
        stuck = found and self.chips_slot.get_visible() and offset > bounds.get_y()
        pinned = self.chips.get_parent() is self.pinned_bar
        if stuck == pinned:
            return
        # Typing in the search moves no focus: it stays where it was.
        typing = bool(self.search.get_state_flags() & Gtk.StateFlags.FOCUS_WITHIN)
        position = self.search.get_position()
        if stuck:
            self.chips_slot.set_size_request(-1, self.chips_slot.get_height())
            self.chips_slot.remove(self.chips)
            self.pinned_bar.append(self.chips)
        else:
            self.pinned_bar.remove(self.chips)
            self.chips_slot.append(self.chips)
            self.chips_slot.set_size_request(-1, -1)
        self.pinned_bar.set_visible(stuck)
        if typing:
            self.search.grab_focus()
            self.search.select_region(position, position)

    # -- filters ---------------------------------------------------------------

    def _on_chip(self, chip) -> None:
        if not chip.get_active():
            return
        self._filter_kind = next(kind for kind, button in self._chips.items() if button is chip)
        self._refilter()

    def _match(self, item: EffectiveItem) -> bool:
        if not item.present:
            return False
        if self._filter_kind == ATTENTION:
            if not item.severity:
                return False
        elif self._filter_kind != ALL and item.kind != self._filter_kind:
            return False
        needle = self.search.get_text().strip().lower()
        return not needle or needle in item.key or needle in item.values.lower()

    def _refilter(self) -> None:
        self._filter.changed(Gtk.FilterChange.DIFFERENT)

    def _set_chip_labels(self, counts: Dict[str, int]) -> None:
        names = {
            ALL: _("All"),
            # Translators: a filter: values this block sets itself.
            THIS_BLOCK: _("Explicit"),
            # Translators: a filter: values set by another block or file
            # (Host *, an included file, Settings), not by this block.
            OTHER: _("Inherited"),
            DEFAULT: _("OpenSSH default"),
            ATTENTION: _("Needs attention"),
        }
        for kind, chip in self._chips.items():
            # Translators: a filter and how many options it keeps, e.g. "All 84".
            label = _("{name} {count}").format(name=names[kind], count=counts.get(kind, 0))
            if chip.get_label() != label:
                chip.set_label(label)
        attention = self._chips[ATTENTION]
        needed = counts.get(ATTENTION, 0) > 0
        if attention.get_visible() != needed:
            attention.set_visible(needed)
            if not needed and attention.get_active():
                self._chips[ALL].set_active(True)       # nothing left to show there

    def items(self) -> List[EffectiveItem]:
        """The options listed now, after the filters."""
        return [self.model.get_item(index) for index in range(self.model.get_n_items())]

    def select_filter(self, kind: str) -> None:
        self._chips[kind].set_active(True)

    # -- answers -----------------------------------------------------------------

    def set_shown(self, shown: bool) -> None:
        """The view is on screen (or not): it is filled only while it is."""
        self._shown = shown
        if shown and self._stale:
            self.fill()

    def show(self, answer: Answer) -> None:
        self._answer = answer
        self._stale = True
        if self._shown:
            self.fill()

    def fill(self) -> None:
        self._stale = False
        answer = self._answer
        evaluation = answer.evaluation
        command = "ssh -G " + (f"-l {answer.user} " if answer.user else "") + answer.host
        self.command.set_label(command if answer.host else "ssh -G")
        for widget in (self.summary, self.order, self.chips_slot, self.table):
            widget.set_visible(answer.answered)
        self.note.set_visible(not answer.answered)
        self._sync_pinned()
        if not answer.answered:
            if evaluation is None:
                self.note.set_title(_("No Host Checked"))
                self.note.set_description(answer.note or messages.no_host_text())
            elif evaluation.pending_exec:
                self.note.set_title(_("Waiting for Consent"))
                self.note.set_description(GLib.markup_escape_text(
                    messages.pending_exec_text(evaluation, answer.host)
                ))
            else:
                self.note.set_title(_("OpenSSH Rejects This Configuration"))
                self.note.set_description(GLib.markup_escape_text(
                    "\n".join(messages.error_text(e) for e in evaluation.errors)
                ))
            return
        self._fill_order(answer)
        values: Dict[str, List[str]] = {}
        for item in evaluation.values:
            values.setdefault(item.key, []).append(item.value)
        sources = {source.key: source for source in evaluation.sources}
        forced = {item.key for item in evaluation.forced}
        defaults = set(evaluation.defaults)
        unused: Dict[str, int] = {}
        overridden: Dict[str, int] = {}
        option_at = {number: uid for uid, number in answer.lines.options.items()}
        keywords = {
            option.uid: canonical_keyword(option.keyword)
            for block in answer.blocks for option in block.options
        }
        block_of = {
            option.uid: (block.header_text("") or "").strip()
            for block in answer.blocks for option in block.options
        }
        collected: Dict[str, list] = {}
        for item in evaluation.lines:
            # Only the block on screen's own lines: a Host * fallback that a
            # host's block beats is how fallbacks work, not a problem.
            if item.state in (State.SHADOWED, State.FORCED) and item.line in answer.block_lines:
                name = keywords.get(option_at.get(item.line))
                if name:
                    tally = unused if item.state is State.SHADOWED else overridden
                    tally[name] = tally.get(name, 0) + 1
            elif item.state is State.ACCUMULATED:
                uid = option_at.get(item.line)
                name = keywords.get(uid)
                if name:
                    collected.setdefault(name, []).append((item.line, block_of[uid]))
        # One item per option, kept for the life of the view: an item is
        # added the first time its option appears, and merely hidden when
        # an answer lacks it.
        added = [key for key in sorted(values) if key not in self._items]
        for key in added:
            self._items[key] = EffectiveItem(key)
        counts = {ALL: 0, THIS_BLOCK: 0, OTHER: 0, DEFAULT: 0, ATTENTION: 0}
        presence_changed = kind_changed = False
        for key, item in self._items.items():
            kind = item.kind, bool(item.severity)
            present = key in values
            presence_changed = presence_changed or (present != item.present and key not in added)
            item.present = present
            if item.present:
                item.set(
                    values[key], sources.get(key), forced=key in forced,
                    default=key in defaults, block_lines=answer.block_lines,
                    unused=unused.get(key, 0), overridden=overridden.get(key, 0),
                    collected=tuple(collected.get(key, ())),
                    command_line=key in evaluation.command_line,
                )
                counts[ALL] += 1
                counts[item.kind] += 1
                counts[ATTENTION] += bool(item.severity)
                kind_changed = kind_changed or (item.kind, bool(item.severity)) != kind
        self._set_chip_labels(counts)
        self._fill_summary(answer, values, defaults)
        self._add_items(added)
        # Refiltering makes every row anew: only when what is listed may
        # have changed. Otherwise only the texts of the rows change.
        filtering = self._filter_kind != ALL or bool(self.search.get_text().strip())
        if presence_changed or (kind_changed and filtering) or (added and filtering):
            self._refilter()

    def _add_items(self, keys: List[str]) -> None:
        if not keys:
            return
        if self.store.get_n_items():
            order = sorted(self._items)
            for key in keys:                      # a late-comer, in its place
                self.store.insert(min(order.index(key), self.store.get_n_items()), self._items[key])
            return
        for key in keys:
            self.store.append(self._items[key])
