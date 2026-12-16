"""The dialogs: New workspace, a workspace's details, and EasyEnv's settings.

Widgets only, like page.py; the plugin does the fetching. Logos come through
the page's cache (``page.logo_chip`` and ``page.set_logo``).
"""

from __future__ import annotations

from datetime import datetime, timezone

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango  # noqa: E402

from . import connections, model  # noqa: E402


def _spinner():
    spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=True)
    spinner.set_valign(Gtk.Align.CENTER)
    return spinner


def _suffix_button(label, callback, *classes):
    btn = Gtk.Button(label=label)
    btn.set_valign(Gtk.Align.CENTER)
    for c in classes:
        btn.add_css_class(c)
    btn.connect("clicked", lambda _b: callback())
    return btn


# --- New workspace -----------------------------------------------------------

def _label_then_icon(label, icon):
    """A button's content with the icon after the words ("Next ›")."""
    box = Gtk.Box(spacing=6)
    box.append(Gtk.Label(label=label))
    box.append(Gtk.Image.new_from_icon_name(icon))
    return box


def _logo_strip(page, logos, size=18, limit=4):
    box = Gtk.Box(spacing=3)
    box.set_valign(Gtk.Align.CENTER)
    for title, url in logos[:limit]:
        box.append(page.logo_chip(url, title, size))
    if len(logos) > limit:
        more = Gtk.Label(label=f"+{len(logos) - limit}")
        more.add_css_class("ee-more")
        more.set_valign(Gtk.Align.CENTER)
        box.append(more)
    return box


class StackPicker:
    """The popover behind "Add stack": a searchable list of what fits."""

    def __init__(self, editor, button):
        self.editor = editor
        self.popover = Gtk.Popover()
        self.popover.set_position(Gtk.PositionType.BOTTOM)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(8)
        box.set_margin_end(8)
        self.search = Gtk.SearchEntry(placeholder_text="Search stacks")
        box.append(self.search)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(320)
        scroller.set_max_content_height(420)
        scroller.set_min_content_width(380)
        # A popover sizes to its child's natural width, which the ellipsized
        # descriptions keep small; ask for the width outright.
        scroller.set_size_request(400, -1)
        self.list = Gtk.ListBox()
        self.list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list.add_css_class("navigation-sidebar")
        self.list.set_filter_func(self._filter)
        self.list.set_header_func(self._header)
        self.list.connect("row-activated", self._picked)
        scroller.set_child(self.list)
        box.append(scroller)
        self.empty = Gtk.Label(label="Nothing to add for this recipe.")
        self.empty.add_css_class("dim-label")
        box.append(self.empty)
        self.popover.set_child(box)
        self.search.connect("search-changed", lambda _e: self.list.invalidate_filter())
        self.search.connect("activate", lambda _e: self._pick_first())
        button.set_popover(self.popover)
        button.connect("notify::active", lambda b, _p: b.get_active() and self._fill())

    def _fill(self):
        while (row := self.list.get_row_at_index(0)) is not None:
            self.list.remove(row)
        self.search.set_text("")
        offered = self.editor.addable()
        for s in offered:
            row = Gtk.ListBoxRow()
            row.stack = s
            line = Gtk.Box(spacing=10)
            line.set_margin_top(4)
            line.set_margin_bottom(4)
            chip = self.editor.page.logo_chip(s["logo"], s["title"], 20)
            chip.add_css_class("ee-stack")
            line.append(chip)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            title = Gtk.Label(label=s["title"], xalign=0)
            title.add_css_class("heading")
            text.append(title)
            desc = Gtk.Label(label=s["description"], xalign=0)
            desc.add_css_class("dim-label")
            desc.add_css_class("caption")
            desc.set_ellipsize(Pango.EllipsizeMode.END)
            desc.set_max_width_chars(48)
            desc.set_hexpand(True)
            text.append(desc)
            line.append(text)
            row.set_child(line)
            self.list.append(row)
        self.empty.set_visible(not offered)
        self.search.grab_focus()

    def _filter(self, row):
        query = self.search.get_text().strip().lower()
        s = row.stack
        return not query or query in f"{s['title']} {s['name']} {s['description']}".lower()

    @staticmethod
    def _header(row, before):
        tag = row.stack["tag"]
        if before is not None and before.stack["tag"] == tag:
            row.set_header(None)
            return
        label = Gtk.Label(label=dict(model.STACK_GROUPS).get(tag, tag.title()), xalign=0)
        label.add_css_class("ee-stack-group")
        label.set_margin_top(8)
        label.set_margin_start(6)
        row.set_header(label)

    def _pick_first(self):
        i = 0
        while (row := self.list.get_row_at_index(i)) is not None:
            if row.get_child_visible() and self._filter(row):
                self._picked(self.list, row)
                return
            i += 1

    def _picked(self, _list, row):
        self.popover.popdown()
        self.editor.add_stack(row.stack)


class MachineEditor:
    """One machine in the New workspace dialog: recipe, size, stacks."""

    def __init__(self, dialog, recipe_index, preset_stacks=()):
        self.dialog = dialog
        self.page = dialog.page
        self.group = Adw.PreferencesGroup()
        self.remove = Gtk.Button.new_from_icon_name("user-trash-symbolic")
        self.remove.add_css_class("flat")
        self.remove.set_tooltip_text("Remove this machine")
        self.remove.connect("clicked", lambda _b: dialog.remove_machine(self))
        self.group.set_header_suffix(self.remove)
        self._rows = []
        # name -> {title, logo, version, vars, stack (catalog item or None)}
        self.chosen = {}

        self.recipe_row = Adw.ComboRow(title="Recipe")
        self.recipe_row.set_factory(dialog.recipe_factory)
        self.recipe_row.set_enable_search(True)
        self.recipe_row.set_expression(
            Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        if hasattr(self.recipe_row, "set_search_match_mode"):
            self.recipe_row.set_search_match_mode(Gtk.StringFilterMatchMode.SUBSTRING)
        self.recipe_row.set_model(Gtk.StringList.new(dialog.recipe_labels))
        self.recipe_row.set_selected(recipe_index)

        # Size: always in sight, since it is one of the three things a machine is.
        self.size_row = Adw.ActionRow(title="Size")
        self.size_row.add_prefix(Gtk.Image.new_from_icon_name("drive-harddisk-symbolic"))
        self.size_button = Gtk.ToggleButton(label="Change")
        self.size_button.set_valign(Gtk.Align.CENTER)
        self.size_button.add_css_class("flat")
        self.size_button.connect("toggled", lambda _b: self._layout())
        self.size_row.add_suffix(self.size_button)
        # On a plan that fixes sizes, as on the dashboard: Change is there but
        # off, and the way out is next to it.
        self.size_locked = Gtk.Box(spacing=6)
        self.size_locked.set_valign(Gtk.Align.CENTER)
        locked_change = Gtk.Button(label="Change")
        locked_change.add_css_class("flat")
        locked_change.set_sensitive(False)
        self.size_locked.append(locked_change)
        # Not suggested: Create and start is this dialog's one main action.
        upgrade = Gtk.Button(label="Upgrade account")
        upgrade.set_tooltip_text("Machine sizes are fixed on this account's plan")
        upgrade.connect("clicked", lambda _b: self.page.open_upgrade())
        self.size_locked.append(upgrade)
        self.size_row.add_suffix(self.size_locked)
        self.cpu = Adw.SpinRow.new_with_range(1, 64, 1)
        self.cpu.set_title("vCPU")
        self.ram = Adw.SpinRow.new_with_range(1, 512, 1)
        self.ram.set_title("RAM (GB)")
        self.disk = Adw.SpinRow.new_with_range(1, 2000, 1)
        self.disk.set_title("Disk (GB)")
        for row in (self.cpu, self.ram, self.disk):
            row.connect("notify::value", lambda *_a: self._size_changed())

        self.add_row = Adw.ActionRow(title="Stacks")
        self.add_row.add_prefix(Gtk.Image.new_from_icon_name("view-grid-symbolic"))
        add = Gtk.MenuButton()
        add.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Add stack"))
        add.set_valign(Gtk.Align.CENTER)
        self.add_button = add
        self.add_row.add_suffix(add)
        self.add_row.set_activatable_widget(add)
        self.picker = StackPicker(self, add)

        self.recipe_row.connect("notify::selected", lambda *_a: self._recipe_changed())
        self._reset_size()
        by_name = {s["name"]: s for s in dialog.stacks}
        for name, title, vars_ in preset_stacks:
            self._choose(by_name.get(name), name, title, vars_)
        self._layout()
        self._check_recipe()

    # --- layout ---

    def _layout(self):
        for row in self._rows:
            self.group.remove(row)
        rows = [self.recipe_row, self.size_row]
        if self.size_button.get_active() and self.size_button.get_visible():
            rows += [self.cpu, self.ram, self.disk]
        self.size_button.set_label("Done" if self.size_button.get_active() else "Change")
        # The heading row with "Add stack" first, then what has been added.
        rows.append(self.add_row)
        rows += [self._stack_row(name, c) for name, c in self.chosen.items()]
        for row in rows:
            self.group.add(row)
        self._rows = rows
        self.add_button.set_sensitive(bool(self.addable()))
        if not self.dialog.stacks:
            self.add_row.set_subtitle("No stack catalog on this account")
        elif self.chosen:
            count = len(self.chosen)
            self.add_row.set_subtitle(f"{count} added" if count > 1 else "1 added")
        else:
            self.add_row.set_subtitle("Nothing extra yet. Add languages and tools.")

    def _stack_row(self, name, c):
        row = Adw.ActionRow(title=c["title"])
        chip = self.page.logo_chip(c["logo"], c["title"], 22)
        chip.add_css_class("ee-stack")
        row.add_prefix(chip)
        stack = c["stack"]
        if stack and stack["version"]:
            options = stack["version"]["options"]
            version = Gtk.DropDown.new_from_strings(options)
            version.set_valign(Gtk.Align.CENTER)
            version.set_tooltip_text("Version")
            if c["version"] in options:
                version.set_selected(options.index(c["version"]))

            def picked(dd, _pspec, c=c, options=options):
                c["version"] = options[dd.get_selected()]

            version.connect("notify::selected", picked)
            row.add_suffix(version)
        elif stack is None:
            row.set_subtitle("From the template")
        remove = Gtk.Button.new_from_icon_name("window-close-symbolic")
        remove.add_css_class("flat")
        remove.set_valign(Gtk.Align.CENTER)
        remove.set_tooltip_text(f"Remove {c['title']}")
        remove.connect("clicked", lambda _b, name=name: self.remove_stack(name))
        row.add_suffix(remove)
        return row

    # --- recipe ---

    def recipe(self):
        item = self.recipe_row.get_selected_item()
        return self.dialog.recipes_by_label.get(item.get_string()) if item is not None else None

    def _check_recipe(self):
        r = self.recipe()
        if r is not None and not r["available"]:
            self.recipe_row.set_subtitle(r["reason"] or "Not available on this account")
        else:
            self.recipe_row.set_subtitle("")

    def _recipe_changed(self):
        r = self.recipe()
        # Keep the stacks that still fit; a Helm stack does not go on Debian.
        self.chosen = {n: c for n, c in self.chosen.items()
                       if c["stack"] is not None and model.stack_fits(c["stack"], r)}
        self._check_recipe()
        self._reset_size()
        self._layout()
        self.dialog.changed()

    # --- stacks ---

    def addable(self):
        r = self.recipe()
        return [s for s in self.dialog.stacks
                if s["name"] not in self.chosen and (r is None or model.stack_fits(s, r))]

    def _choose(self, stack, name, title, vars_=None):
        vars_ = dict(vars_ or {})
        version = ""
        if stack and stack["version"]:
            version = str(vars_.get(stack["version"]["key"]) or stack["version"]["default"])
        self.chosen[name] = {
            "title": stack["title"] if stack else title,
            "logo": stack["logo"] if stack else model.stack_logo(name, self.dialog.web),
            "version": version, "vars": vars_, "stack": stack,
        }

    def add_stack(self, stack):
        self._choose(stack, stack["name"], stack["title"])
        self._layout()
        self.dialog.changed()

    def remove_stack(self, name):
        self.chosen.pop(name, None)
        self._layout()
        self.dialog.changed()

    # --- size ---

    def _reset_size(self):
        recipe = self.recipe() or {}
        size = recipe.get("size") or model.recipe_size(None)
        limits = self.dialog.limits
        ram_min = max(1, -(-size["ram_mb"] // 1024))
        caps = ((self.cpu, size["cpu"], limits["cpu"]),
                (self.ram, ram_min, limits["ram_mb"] // 1024),
                (self.disk, size["storage_gb"], limits["storage_gb"]))
        # The backend's rule: a recipe that needs more than the cap keeps what
        # it needs and goes no further.
        growable = limits["custom"] and any(high > low for _r, low, high in caps)
        for row, low, high in caps:
            adj = row.get_adjustment()
            adj.set_lower(low)
            adj.set_upper(max(low, high) if limits["custom"] else low)
            row.set_value(low)
        self.size_button.set_visible(growable)
        self.size_locked.set_visible(not limits["custom"])
        if not growable:
            self.size_button.set_active(False)
        self._size_changed()

    def size(self):
        return {"cpu": int(self.cpu.get_value()),
                "ram_mb": int(self.ram.get_value()) * 1024,
                "storage_gb": int(self.disk.get_value())}

    def _default_size(self):
        default = (self.recipe() or {}).get("size") or model.recipe_size(None)
        return {"cpu": default["cpu"],
                "ram_mb": max(1, -(-default["ram_mb"] // 1024)) * 1024,
                "storage_gb": default["storage_gb"]}

    def _size_changed(self):
        size = self.size()
        same = size == self._default_size()
        if not self.dialog.limits["custom"]:
            self.size_row.set_subtitle(model.size_text(size) + "  (fixed on this plan)")
            return
        self.size_row.set_subtitle(model.size_text(size) + ("  (recipe default)" if same else ""))

    def spec(self):
        r = self.recipe()
        size = self.size()
        if size == self._default_size():
            size = None       # unchanged: let the recipe decide, and the plan not be asked
        stacks = []
        for name, c in self.chosen.items():
            vars_ = dict(c["vars"])
            if c["stack"] and c["stack"]["version"]:
                vars_[c["stack"]["version"]["key"]] = c["version"]
            stacks.append((name, vars_))
        return {"recipe": r, "stacks": stacks, "size": size}

    def ok(self):
        r = self.recipe()
        return r is not None and r["available"]


class TemplateGrid:
    """Step 1 of New lab: "Start from", a search, and every template as a
    tile in a scrolling grid, Blank and the account's own first, then
    EasyEnv's. The pick shows at the bottom; Next (or double-clicking a
    tile) goes on to the name and machines."""

    def __init__(self, dialog):
        self.dialog = dialog
        self.page = dialog.page
        self.selected = None
        self._picked = False
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        _pad(self.box, 24)

        top = Gtk.Box(spacing=12)
        heading = Gtk.Label(label="Start from", xalign=0)
        heading.add_css_class("heading")
        heading.set_hexpand(True)
        top.append(heading)
        self.search = Gtk.SearchEntry(placeholder_text="Templates, recipes, stacks")
        self.search.set_size_request(320, -1)
        self.search.set_sensitive(False)
        self.search.connect("search-changed", lambda _e: self._filter())
        top.append(self.search)
        self.box.append(top)
        self.box.append(Gtk.Separator())

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.set_margin_end(4)
        self.loading = Gtk.Box(spacing=8)
        self.loading.append(_spinner())
        self.loading.append(Gtk.Label(label="Loading templates"))
        body.append(self.loading)
        self.sections = []
        for title in ("Your templates", "EasyEnv templates"):
            label = Gtk.Label(label=title, xalign=0)
            label.add_css_class("caption-heading")
            label.add_css_class("dim-label")
            label.set_visible(False)
            flow = Gtk.FlowBox()
            flow.add_css_class("ee-templates")
            flow.set_homogeneous(True)
            flow.set_min_children_per_line(2)
            flow.set_max_children_per_line(4)
            flow.set_column_spacing(8)
            flow.set_row_spacing(8)
            flow.set_selection_mode(Gtk.SelectionMode.SINGLE)
            flow.set_activate_on_single_click(False)
            flow.set_valign(Gtk.Align.START)
            flow.set_filter_func(self._visible)
            flow.connect("selected-children-changed", self._selection_changed)
            flow.connect("child-activated", lambda _f, _c: self.dialog.next())
            flow.set_visible(False)
            body.append(label)
            body.append(flow)
            self.sections.append((label, flow))
        self.empty = Gtk.Label(label="No template matches.", xalign=0)
        self.empty.add_css_class("dim-label")
        self.empty.set_visible(False)
        body.append(self.empty)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(body)
        self.box.append(scroller)

        self.box.append(Gtk.Separator())
        self.footer = Gtk.Box(spacing=10)
        self.footer_logo = Gtk.Box()
        self.footer.append(self.footer_logo)
        self.footer_text = Gtk.Label(xalign=0)
        self.footer_text.set_ellipsize(Pango.EllipsizeMode.END)
        self.footer_text.set_hexpand(True)
        self.footer.append(self.footer_text)
        self.footer.set_visible(False)
        self.box.append(self.footer)

    def fill(self, templates):
        self.loading.set_visible(False)
        yours = [None] + [t for t in templates if t["owned"]]
        theirs = [t for t in templates if not t["owned"]]
        first = None
        for (label, flow), items in zip(self.sections, (yours, theirs)):
            for t in items:
                child = self._tile(t)
                flow.append(child)
                if first is None:
                    first = (flow, child)
            label.set_visible(bool(items))
            flow.set_visible(bool(items))
        if first is not None:
            first[0].select_child(first[1])
        self.search.set_sensitive(bool(templates))
        self.search.grab_focus()

    def stop(self, text):
        self.loading.set_visible(False)
        self.empty.set_label(text)
        self.empty.set_wrap(True)
        self.empty.set_visible(True)

    def _tile(self, template):
        child = Gtk.FlowBoxChild()
        child.template = template
        tile = Gtk.Box(spacing=10)
        tile.add_css_class("ee-tile")
        if template is None:
            icon = Gtk.Image.new_from_icon_name("list-add-symbolic")
            icon.add_css_class("ee-blank")
            icon.set_valign(Gtk.Align.CENTER)
            tile.append(icon)
            title, sub, child.haystack = "Blank", "Pick each machine yourself", "blank"
        else:
            tile.append(_logo_strip(self.page, template["logos"], 20, 1))
            title = template["title"]
            sub = model.template_summary(template)
            child.haystack = " ".join([template["title"], template["description"]]
                                      + [n for n, _u in template["logos"]]).lower()
            child.set_tooltip_text(template["description"] or template["title"])
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text.set_valign(Gtk.Align.CENTER)
        text.set_hexpand(True)
        name = Gtk.Label(label=title, xalign=0)
        name.add_css_class("heading")
        name.set_ellipsize(Pango.EllipsizeMode.END)
        text.append(name)
        caption = Gtk.Label(label=sub, xalign=0)
        caption.add_css_class("caption")
        caption.add_css_class("dim-label")
        caption.set_ellipsize(Pango.EllipsizeMode.END)
        text.append(caption)
        tile.append(text)
        child.check = Gtk.Image.new_from_icon_name("object-select-symbolic")
        child.check.add_css_class("accent")
        child.check.set_valign(Gtk.Align.CENTER)
        child.check.set_visible(False)
        tile.append(child.check)
        child.set_child(tile)
        return child

    def _selection_changed(self, flow):
        picked = flow.get_selected_children()
        if not picked:
            return
        # One pick across both grids.
        for _label, other in self.sections:
            if other is not flow:
                other.unselect_all()
        for _label, f in self.sections:
            child = f.get_first_child()
            while child is not None:
                child.check.set_visible(child is picked[0])
                child = child.get_next_sibling()
        self.selected = picked[0].template
        self._picked = True
        self._show_pick()
        self.dialog.picked()

    def _show_pick(self):
        t = self.selected
        child = self.footer_logo.get_first_child()
        if child is not None:
            self.footer_logo.remove(child)
        if t is None:
            icon = Gtk.Image.new_from_icon_name("list-add-symbolic")
            self.footer_logo.append(icon)
            text = "<b>Blank</b>  <span alpha='70%'>·  machines of your choosing</span>"
        else:
            self.footer_logo.append(_logo_strip(self.page, t["logos"], 18, 1))
            text = (f"<b>{GLib.markup_escape_text(t['title'])}</b>  <span alpha='70%'>·  "
                    f"{GLib.markup_escape_text(model.template_summary(t))}</span>")
        self.footer_text.set_markup(text)
        self.footer.set_visible(True)

    def _query(self):
        return self.search.get_text().strip().lower()

    def _visible(self, child):
        query = self._query()
        return not query or query in getattr(child, "haystack", "")

    def _filter(self):
        query = self._query()
        shown_any = False
        for label, flow in self.sections:
            flow.invalidate_filter()
            shown = 0
            child = flow.get_first_child()
            while child is not None:
                if not query or query in child.haystack:
                    shown += 1
                child = child.get_next_sibling()
            label.set_visible(shown > 0)
            flow.set_visible(shown > 0)
            shown_any = shown_any or shown > 0
        self.empty.set_label("No template matches.")
        self.empty.set_visible(bool(query) and not shown_any)


def _pad(widget, px):
    widget.set_margin_top(px)
    widget.set_margin_bottom(px)
    widget.set_margin_start(px)
    widget.set_margin_end(px)


class _MachineForm:
    """What a MachineEditor needs from its dialog: the account's limits, the
    recipes by label (and how a recipe shows in its list), the stacks.
    New workspace and Add machine both are one."""

    def _init_catalog(self, page):
        self.page = page
        state = page.state or {}
        account = state.get("account") or {}
        self.limits = account.get("limits") or dict(model.FALLBACK_LIMITS)
        self.max_machines = min(self.limits.get("max_machines") or model.MAX_MACHINES,
                                model.MAX_MACHINES)
        self.web = page.plugin.web_url()
        self.recipes_by_label = {}
        self.recipe_labels = []
        self.default_index = 0
        self.stacks = []
        self.recipe_factory = Gtk.SignalListItemFactory()
        self.recipe_factory.connect("setup", self._setup_item)
        self.recipe_factory.connect("bind", self._bind_recipe)

    @staticmethod
    def _setup_item(_f, item):
        box = Gtk.Box(spacing=8)
        image = Gtk.Image()
        chip = Gtk.Box()
        chip.add_css_class("ee-logo")
        chip.append(image)
        box.append(chip)
        text = Gtk.Label(xalign=0)
        text.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(text)
        box.image, box.text = image, text
        item.set_child(box)

    def _bind_recipe(self, _f, item):
        box = item.get_child()
        label = item.get_item().get_string()
        r = self.recipes_by_label.get(label) or {}
        box.text.set_text(label)
        self.page.set_logo(box.image, r.get("logo", ""), 18)

    def _fill_recipes(self, recipes, stacks, templates=()):
        """The recipes in their list order, labelled (a template may use a
        recipe the plain list leaves out). False when there are none."""
        ordered = model.recipe_choices(recipes or [])
        known = {r["uuid"] for r in ordered}
        for t in templates or []:
            for m in t["machines"]:
                if m["recipe"]["uuid"] not in known:
                    ordered.append(m["recipe"])
                    known.add(m["recipe"]["uuid"])
        self._label_of = {}
        for r in ordered:
            label = r["title"] if r["available"] else f"{r['title']} (unavailable)"
            if label in self.recipes_by_label:
                label = f"{label} ({r['uuid']})"
            self.recipes_by_label[label] = r
            self.recipe_labels.append(label)
            self._label_of[r["uuid"]] = len(self.recipe_labels) - 1
        self.default_index = model.default_choice(ordered)
        self.stacks = stacks or []
        return bool(self.recipe_labels)


class NewWorkspaceDialog(_MachineForm):
    """New lab, in two steps: choose a template (or Blank) from a searchable
    grid, then Next to the name, how long it runs and its machines, laid out
    from the template; Create and start."""

    def __init__(self, page):
        self._init_catalog(page)
        self.templates = []
        self.template = None
        self.machines = []
        self._applying = False
        self._ready = False
        self._laid_out = False

        self.dialog = Adw.Dialog(title="New lab", content_width=960, content_height=760)
        self.nav = Adw.NavigationView()
        self.dialog.set_child(self.nav)

        # --- step 1: choose a template ---
        start = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda _b: self.dialog.close())
        header.pack_start(cancel)
        header.set_title_widget(Adw.WindowTitle(title="New lab", subtitle="Choose a template"))
        self.next_btn = Gtk.Button()
        self.next_btn.set_child(_label_then_icon("Next", "go-next-symbolic"))
        self.next_btn.add_css_class("suggested-action")
        self.next_btn.set_sensitive(False)
        self.next_btn.connect("clicked", lambda _b: self.next())
        header.pack_end(self.next_btn)
        start.add_top_bar(header)
        self.gallery = TemplateGrid(self)
        start.set_content(self.gallery.box)
        self.start_page = Adw.NavigationPage(title="New lab", tag="start")
        self.start_page.set_child(start)
        self.nav.add(self.start_page)

        # --- step 2: name and machines ---
        form = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False,
                               show_back_button=False)
        back = Gtk.Button()
        back.set_child(Adw.ButtonContent(icon_name="go-previous-symbolic", label="Back"))
        back.connect("clicked", lambda _b: self.nav.pop())
        header.pack_start(back)
        header.set_title_widget(Adw.WindowTitle(title="New lab", subtitle="Name and machines"))
        self.create = Gtk.Button(label="Create and start")
        self.create.add_css_class("suggested-action")
        self.create.set_sensitive(False)
        self.create.connect("clicked", lambda _b: self._create())
        header.pack_end(self.create)
        form.add_top_bar(header)

        self.prefs = Adw.PreferencesPage()
        chosen = Adw.PreferencesGroup()
        self.chosen_row = Adw.ActionRow(title="Template")
        self.chosen_row.add_css_class("property")
        self.chosen_logo = Gtk.Box()
        self.chosen_logo.set_valign(Gtk.Align.CENTER)
        self.chosen_row.add_prefix(self.chosen_logo)
        change = Gtk.Button(label="Change")
        change.set_valign(Gtk.Align.CENTER)
        change.connect("clicked", lambda _b: self.nav.pop())
        self.chosen_row.add_suffix(change)
        chosen.add(self.chosen_row)
        self.prefs.add(chosen)

        about = Adw.PreferencesGroup()
        self.name_row = Adw.EntryRow(title="Name")
        self.name_row.connect("changed", lambda _r: self.changed())
        self.duration_row = Adw.ComboRow(title="Stops after")
        self.duration_row.set_model(Gtk.StringList.new([d[0] for d in model.DURATIONS]))
        self.duration_row.set_selected(model.duration_index(page.plugin.default_duration()))
        about.add(self.name_row)
        about.add(self.duration_row)
        self.about = about
        self.prefs.add(about)

        self.add_group = Adw.PreferencesGroup()
        self.add_button = Gtk.Button()
        self.add_button.set_child(Adw.ButtonContent(icon_name="list-add-symbolic",
                                                    label="Add machine"))
        self.add_button.add_css_class("pill")
        self.add_button.set_halign(Gtk.Align.CENTER)
        self.add_button.connect("clicked", lambda _b: self.add_machine())
        self.add_group.add(self.add_button)
        self.prefs.add(self.add_group)

        form.set_content(self.prefs)
        self.form_page = Adw.NavigationPage(title="New lab", tag="machines")
        self.form_page.set_child(form)

        self._note_text()

    def present(self):
        self.dialog.present(self.page.root)
        self.page.plugin.load_catalog(self._loaded)

    def _note_text(self):
        """What the hours allow, under the name: one line, said only when
        there is something to say."""
        credit = ((self.page.state or {}).get("account") or {}).get("credit") or {}
        if credit.get("state") == "empty":
            text = "This account has no hours left, so the lab will not start."
        elif credit.get("text") and credit.get("state") != "unlimited":
            text = f"This account has {credit['text']}."
        else:
            text = None
        self._hours_note = text
        self.about.set_description(text)

    # --- loading ---

    def _loaded(self, recipes, stacks, templates, error):
        if error:
            self._stop(f"Could not load recipes: {error}")
            return
        has_recipes = self._fill_recipes(recipes, stacks, templates)
        self.templates = templates or []
        if not has_recipes:
            self._stop("No recipes on this account yet. Add one on the dashboard first.")
            return
        self._ready = True
        self.gallery.fill(self.templates)

    def _stop(self, text):
        self.gallery.stop(text)
        self.next_btn.set_sensitive(False)

    def picked(self):
        """A tile is selected in step 1: Next may go on."""
        self.next_btn.set_sensitive(self._ready)

    def next(self):
        """To step 2 with the selected template. Going back and on with the
        same one keeps what was edited; another one starts from it afresh."""
        if not self._ready or not self.gallery._picked:
            return
        t = self.gallery.selected
        if not self._laid_out or t is not self.template:
            self.template_picked(t)
        self.nav.push(self.form_page)

    # --- templates ---

    def template_picked(self, t):
        """Lay out the machines of ``t`` (or one blank machine) for step 2.

        Anything edited for another template is dropped, as the choice says
        it should be."""
        if not self._ready:
            return
        previous = self.template
        self.template = t
        name = self.name_row.get_text().strip()
        if t is not None and (not name or (previous and name == previous["title"])):
            self.name_row.set_text(t["title"])
        elif t is None and previous and name == previous["title"]:
            self.name_row.set_text("")
        self._applying = True
        for m in list(self.machines):
            self.remove_machine(m)
        if t is None:
            self.add_machine(self.default_index)
        else:
            for m in t["machines"]:
                self.add_machine(self._label_of.get(m["recipe"]["uuid"], self.default_index),
                                 m["stacks"])
        self._applying = False
        self._laid_out = True
        self._show_choice()
        self.changed()

    def _show_choice(self):
        """The Template row at the top of step 2."""
        t = self.template
        child = self.chosen_logo.get_first_child()
        if child is not None:
            self.chosen_logo.remove(child)
        # The title stays "Template"; changed() writes the choice under it.
        if t is None:
            self.chosen_logo.append(Gtk.Image.new_from_icon_name("list-add-symbolic"))
        else:
            self.chosen_logo.append(_logo_strip(self.page, t["logos"], 22, 1))

    def _template_still_applies(self):
        """The machines are still the template's recipes, in its order; the
        dashboard drops the template link once they are edited, and so does
        this."""
        t = self.template
        if t is None:
            return False
        picked = [(m.recipe() or {}).get("uuid") for m in self.machines]
        return picked == [m["recipe"]["uuid"] for m in t["machines"]]

    # --- machines ---

    def add_machine(self, index=None, stacks=()):
        if index is None:
            index = (self.machines[-1].recipe_row.get_selected() if self.machines
                     else self.default_index)
        editor = MachineEditor(self, index, stacks)
        self.machines.append(editor)
        # Keep "Add machine" last.
        self.prefs.remove(self.add_group)
        self.prefs.add(editor.group)
        self.prefs.add(self.add_group)
        self._renumber()
        self.changed()

    def remove_machine(self, editor):
        self.prefs.remove(editor.group)
        self.machines.remove(editor)
        self._renumber()
        self.changed()

    def _renumber(self):
        for i, m in enumerate(self.machines):
            m.group.set_title(f"Machine {i + 1}")
            m.remove.set_visible(len(self.machines) > 1)
        self.add_button.set_sensitive(len(self.machines) < self.max_machines)

    def changed(self):
        if self._applying or not hasattr(self, "create"):
            return
        too_many = len(self.machines) > self.max_machines
        if too_many:
            self.add_group.set_description(
                f"This account's plan allows {self.max_machines} machines per lab.")
        else:
            self.add_group.set_description(None)
        ok = (bool(self.name_row.get_text().strip()) and bool(self.machines)
              and not too_many and all(m.ok() for m in self.machines))
        self.create.set_sensitive(ok)
        self.about.set_description(self._hours_note)
        t = self.template
        if t is None:
            sub = "Blank  ·  machines of your choosing"
        elif self._template_still_applies():
            sub = f"{t['title']}  ·  {model.template_summary(t)}"
        else:
            sub = f"{t['title']}  ·  changed, so it is created as a plain lab"
        self.chosen_row.set_subtitle(GLib.markup_escape_text(sub))

    def _create(self):
        specs = [m.spec() for m in self.machines]
        d = model.DURATIONS[max(0, self.duration_row.get_selected())]
        template = self.template["uuid"] if self._template_still_applies() else None
        self.dialog.close()
        self.page.plugin.create(self.name_row.get_text().strip(), specs, d[1], d[2], template)


class AddMachineDialog(_MachineForm):
    """One more machine for a workspace that exists: the same recipe, size
    and stacks as New workspace, then Add. Running, the workspace starts it
    at once; not started, it starts with the rest."""

    def __init__(self, page, view):
        self._init_catalog(page)
        self.view = view
        self.editor = None
        self.dialog = Adw.Dialog(title="Add machine", content_width=560, content_height=620)
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda _b: self.dialog.close())
        header.pack_start(cancel)
        self.add = Gtk.Button(label="Add")
        self.add.add_css_class("suggested-action")
        self.add.set_sensitive(False)
        self.add.connect("clicked", lambda _b: self._add())
        header.pack_end(self.add)
        toolbar.add_top_bar(header)
        self.prefs = Adw.PreferencesPage()
        self.about = Adw.PreferencesGroup(title=f"To {view['title']}")
        if view["state"] == model.RUNNING:
            self.about.set_description(
                "It starts right away. Adding a machine also adds time to the lab.")
        else:
            self.about.set_description("It starts with the lab.")
        self.prefs.add(self.about)
        self.loading = Adw.PreferencesGroup()
        row = Adw.ActionRow(title="Loading recipes")
        row.add_suffix(_spinner())
        self.loading.add(row)
        self.prefs.add(self.loading)
        toolbar.set_content(self.prefs)
        self.dialog.set_child(toolbar)

    def present(self):
        self.dialog.present(self.page.root)
        self.page.plugin.load_catalog(self._loaded)

    def _loaded(self, recipes, stacks, _templates, error):
        self.prefs.remove(self.loading)
        if error or not self._fill_recipes(recipes, stacks):
            self.about.set_description(f"Could not load recipes: {error}" if error
                                       else "No recipes on this account yet.")
            return
        self.editor = MachineEditor(self, self.default_index)
        self.editor.group.set_title("New machine")
        self.editor.remove.set_visible(False)
        self.prefs.add(self.editor.group)
        self.changed()

    # What MachineEditor calls back.
    def changed(self):
        self.add.set_sensitive(self.editor is not None and self.editor.ok())

    def remove_machine(self, _editor):
        pass

    def _add(self):
        spec = self.editor.spec()
        self.dialog.close()
        self.page.plugin.add_machine(self.view, spec)


# --- Details -----------------------------------------------------------------

class _WidePage:
    """What Adw.PreferencesPage gives the details (groups, scrolling), with
    a wider limit: its own stops at 600px, which wrapped the ssh command in
    two however much room the window had. Narrower than the limit, the
    content follows the window, and long lines still wrap."""

    MAX_WIDTH = 880

    def __init__(self):
        self.widget = Gtk.ScrolledWindow()
        self.widget.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.widget.set_vexpand(True)
        clamp = Adw.Clamp(maximum_size=self.MAX_WIDTH, tightening_threshold=self.MAX_WIDTH)
        self._box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        for side in ("top", "bottom", "start", "end"):
            getattr(self._box, f"set_margin_{side}")(24)
        clamp.set_child(self._box)
        self.widget.set_child(clamp)

    def add(self, group):
        self._box.append(group)

    def remove(self, group):
        self._box.remove(group)


def _eyebrow(icon, text):
    """The small capital label that says which level a block is: WORKSPACE
    or MACHINES."""
    box = Gtk.Box(spacing=6)
    box.add_css_class("dim-label")
    image = Gtk.Image.new_from_icon_name(icon)
    image.set_pixel_size(14)
    box.append(image)
    label = Gtk.Label(label=text.upper(), xalign=0)
    label.add_css_class("ee-eyebrow")
    box.append(label)
    return box


def _chip(text, css):
    label = Gtk.Label(label=text)
    label.add_css_class(css)
    label.set_valign(Gtk.Align.CENTER)
    return label


class DetailsPane:
    """A workspace and the machines in it, one inside the other.

    The workspace is a card (WORKSPACE): its name, Stop, status, time left
    and when it stops, the bar of time left, who made it and from which
    template. Inside it, a shaded MACHINES area holds one tile per machine:
    its logo, name, address and size, Files and SSH, then its ssh command
    and stacks. With several machines the first is open and the others fold.

    ``widget`` goes in a dialog (the page layout, ``header=False``: the
    dialog's title names the workspace) or in the content area beside the
    sidebar's list (the rail view). ``on_ssh`` runs before a machine is
    opened, e.g. to close the dialog."""

    def __init__(self, page, view, on_ssh=None, header=True):
        self.page = page
        self.view = view
        self.on_ssh = on_ssh
        self.prefs = _WidePage()
        self.widget = self.prefs.widget
        self.created = None
        now = datetime.now(timezone.utc)

        self.machines = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.machines.add_css_class("ee-machines")
        _pad(self.machines, 18)
        head = Gtk.Box(spacing=8)
        head.append(_eyebrow("ee-machine-symbolic", "Machines"))
        self.count = Gtk.Label(label="")
        self.count.add_css_class("ee-eyebrow")
        self.count.add_css_class("dim-label")
        head.append(self.count)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        head.append(spacer)
        addable = model.can_add_machine(view, now, self._max_machines())
        if addable is not None:
            ok, why = addable
            add = Gtk.Button()
            add.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Add machine"))
            add.add_css_class("ee-outline")
            add.add_css_class("ee-compact")
            add.set_sensitive(ok)
            add.set_tooltip_text(why or "Add another machine to this lab")
            add.connect("clicked", lambda _b: AddMachineDialog(page, view).present())
            head.append(add)
        self.machines.append(head)
        self.loading = Gtk.Box(spacing=8)
        self.loading.append(_spinner())
        self.loading.append(Gtk.Label(label="Loading machines"))
        self.machines.append(self.loading)

        if header:
            self.prefs.add(self._workspace(view, now))
        else:
            summary = Gtk.Label(xalign=0, wrap=True)
            summary.add_css_class("dim-label")
            parts = [view["label"], model.time_text(view, now), model.subtitle(view, now)]
            summary.set_label("  ·  ".join(p for p in parts if p))
            self.prefs.add(summary)
            self.prefs.add(self.machines)

    def _max_machines(self):
        account = (self.page.state or {}).get("account") or {}
        limits = account.get("limits") or {}
        return min(limits.get("max_machines") or model.MAX_MACHINES, model.MAX_MACHINES)

    def _workspace(self, view, now):
        """The WORKSPACE card."""
        page = self.page
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("ee-ws-card")
        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        top.set_margin_top(26)
        top.set_margin_bottom(28)
        top.set_margin_start(28)
        top.set_margin_end(28)
        card.append(top)

        top.append(_eyebrow("ee-workspace-symbolic", "Lab"))

        line = Gtk.Box(spacing=10)
        line.set_margin_top(10)
        title = Gtk.Label(label=view["title"], xalign=0)
        title.add_css_class("ee-ws-title")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title.set_selectable(True)
        title.set_hexpand(True)
        title.set_valign(Gtk.Align.CENTER)
        line.append(title)
        if view["uuid"] in page._busy:
            line.append(_spinner())
        else:
            self._actions(line, view)
        menu = page._card_menu(view, stop=False)
        menu.set_valign(Gtk.Align.CENTER)
        line.append(menu)
        top.append(line)

        status = Gtk.Box(spacing=12)
        status.set_margin_top(14)
        badge = Gtk.Box(spacing=8)
        badge.add_css_class("ee-state")
        badge.add_css_class(view["style"])
        badge.set_valign(Gtk.Align.CENTER)
        if view["state"] == model.STARTING:
            spinner = _spinner()
            spinner.set_size_request(12, 12)
            badge.append(spinner)
        else:
            dot = Gtk.Box()
            dot.add_css_class("ee-dot")
            dot.add_css_class(view["style"])
            dot.set_valign(Gtk.Align.CENTER)
            badge.append(dot)
        badge.append(Gtk.Label(label=view["label"]))
        status.append(badge)
        times = Gtk.Box(spacing=6)
        times.set_valign(Gtk.Align.CENTER)
        when = Gtk.Label(label=model.time_text(view, now), xalign=0)
        when.add_css_class("ee-ws-time")
        times.append(when)
        page._timers.append((when, view))
        stops = model.ends_at(view, now)
        if stops is not None:
            at = Gtk.Label(label=f"· stops by itself at {stops.astimezone():%H:%M}", xalign=0)
            at.add_css_class("ee-ws-time")
            at.add_css_class("dim-label")
            times.append(at)
        status.append(times)
        top.append(status)

        fraction = model.time_fraction(view, now)
        if fraction is not None:
            bar = Gtk.ProgressBar(fraction=fraction)
            bar.add_css_class("ee-timebar")
            bar.set_margin_top(18)
            if fraction < 0.25:
                bar.add_css_class("ee-low")
            top.append(bar)

        self.created = Gtk.Label(label=model.created_line(view, now), xalign=0, wrap=True)
        self.created.add_css_class("ee-created")
        self.created.add_css_class("dim-label")
        self.created.set_margin_top(14)
        top.append(self.created)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        inner.set_margin_top(20)
        top.append(inner)
        inner.append(self._padded_machines())
        return card

    def _padded_machines(self):
        """The shaded MACHINES area, its padding inside its own background."""
        self.machines.set_margin_top(18)
        self.machines.set_margin_bottom(18)
        self.machines.set_margin_start(18)
        self.machines.set_margin_end(18)
        self.machines.remove_css_class("ee-machines")
        area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        area.add_css_class("ee-machines")
        area.append(self.machines)
        return area

    def _actions(self, box, v):
        """Stop, outlined, with its icon; Start, Cancel or Run again when the
        workspace is not running."""
        page = self.page
        if v["state"] == model.RUNNING:
            running = page._running_machines(v)
            if len(running) > 1:
                # Every machine at once, as the dashboard opens a console
                # for each: one split view, a pane per machine.
                ssh = Gtk.Button()
                ssh.set_child(Adw.ButtonContent(icon_name="utilities-terminal-symbolic", label="SSH"))
                ssh.add_css_class("suggested-action")
                ssh.add_css_class("ee-ssh-big")
                ssh.set_valign(Gtk.Align.CENTER)
                ssh.set_tooltip_text(f"Open all {len(running)} machines, a pane each")
                ssh.connect("clicked", lambda _b: page.plugin.ssh_lab(v))
                box.append(ssh)
            stop = Gtk.Button()
            face = Gtk.Box(spacing=8)
            square = Gtk.Box()          # the outlined square of the design
            square.add_css_class("ee-stop-square")
            square.set_valign(Gtk.Align.CENTER)
            face.append(square)
            face.append(Gtk.Label(label="Stop"))
            stop.set_child(face)
            stop.add_css_class("ee-outline")
            stop.set_valign(Gtk.Align.CENTER)
            stop.set_tooltip_text("Shut the machines down and remove them")
            stop.connect("clicked", lambda _b: page._confirm_stop(v))
            box.append(stop)
            return
        before = box.get_last_child()
        page._start_action(box, v)
        child = before.get_next_sibling() if before is not None else box.get_first_child()
        while child is not None:
            child.add_css_class("ee-outline")
            child.set_valign(Gtk.Align.CENTER)
            child = child.get_next_sibling()

    def load(self):
        self.page.plugin.details(self.view, self._loaded)

    def _loaded(self, fresh, error):
        # A pane the sidebar has since replaced is filled all the same: it is
        # off screen and goes when the last reference does.
        self.machines.remove(self.loading)
        if error:
            label = Gtk.Label(label=f"Could not load the machines: {error}", xalign=0, wrap=True)
            label.add_css_class("dim-label")
            self.machines.append(label)
            return
        self._name_template(fresh)
        machines = fresh["machines"]
        self.count.set_label(str(len(machines)))
        several = len(machines) > 1
        running = fresh["state"] == model.RUNNING
        for i, m in enumerate(machines):
            self.machines.append(self._machine(fresh, m, running, several, open_=(i == 0)))
        if not machines:
            label = Gtk.Label(label="No machines yet", xalign=0)
            label.add_css_class("dim-label")
            self.machines.append(label)

    def _name_template(self, fresh):
        """Add "from the template X" once the details say which template."""
        if self.created is None:
            return
        catalog = getattr(self.page.plugin, "_recipes", None)
        # (recipes, stacks, templates) once New workspace loaded them.
        templates = catalog[2] if isinstance(catalog, tuple) and len(catalog) > 2 else ()
        name = model.template_name(fresh["raw"], templates)
        if name:
            self.created.set_label(model.created_line(fresh, datetime.now(timezone.utc), name))

    def _machine(self, fresh, m, running, several, open_=True):
        """One machine's tile: logo, name, address and size, Files and SSH;
        then its command and stacks, folded away for all but the first of
        several machines."""
        tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        tile.add_css_class("ee-machine")
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        inner.set_margin_top(20)
        inner.set_margin_bottom(20)
        inner.set_margin_start(20)
        inner.set_margin_end(20)
        tile.append(inner)

        head = Gtk.Box(spacing=16)
        # A square: nothing in it may ask to expand, or the row widens it.
        logo_tile = Gtk.CenterBox()
        logo_tile.add_css_class("ee-logo-tile")
        logo_tile.set_size_request(46, 46)
        logo_tile.set_hexpand(False)
        logo_tile.set_valign(Gtk.Align.CENTER)
        logo = self.page.logo_chip(m["logo"], m["recipe"], 28)
        logo.remove_css_class("ee-logo")
        logo.set_valign(Gtk.Align.CENTER)
        logo_tile.set_center_widget(logo)
        head.append(logo_tile)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        text.set_hexpand(True)
        text.set_valign(Gtk.Align.CENTER)
        names = Gtk.Box(spacing=8)
        name = Gtk.Label(label=m["title"], xalign=0)
        name.add_css_class("ee-machine-name")
        name.set_ellipsize(Pango.EllipsizeMode.END)
        names.append(name)
        if m["recipe"] and m["recipe"] != m["title"]:
            recipe = Gtk.Label(label=m["recipe"], xalign=0)
            recipe.add_css_class("dim-label")
            recipe.set_ellipsize(Pango.EllipsizeMode.END)
            names.append(recipe)
        text.append(names)
        facts = Gtk.Box(spacing=6)
        host = _chip(m["uuid"], "ee-host")
        host.set_tooltip_text(connections.host(m["uuid"]))
        host.set_selectable(True)
        facts.append(host)
        for part in model.size_parts(m["size"]):
            facts.append(_chip(part, "ee-spec"))
        text.append(facts)
        head.append(text)

        up = running and m["state"] in (model.RUNNING, None)
        if up:
            def go(files=False):
                if self.on_ssh is not None:
                    self.on_ssh()
                if files:
                    self.page.plugin.files(fresh, m)
                else:
                    self.page.plugin.ssh(fresh, m)

            buttons = Gtk.Box(spacing=12)
            buttons.set_valign(Gtk.Align.CENTER)
            if self.page.plugin.can_open_files():
                files = Gtk.Button()
                files.set_child(Adw.ButtonContent(icon_name="folder-symbolic", label="Files"))
                files.add_css_class("ee-outline")
                files.set_tooltip_text(f"Browse the files on {m['title']}")
                files.connect("clicked", lambda _b: go(files=True))
                buttons.append(files)
            ssh = Gtk.Button()
            ssh.set_child(Adw.ButtonContent(icon_name="utilities-terminal-symbolic", label="SSH"))
            ssh.add_css_class("suggested-action")
            ssh.add_css_class("ee-ssh-big")
            ssh.set_tooltip_text(f"Open a terminal on {m['title']}")
            ssh.connect("clicked", lambda _b: go())
            buttons.append(ssh)
            head.append(buttons)
        elif m["state"] in model.LABELS:
            state = _chip(model.LABELS[m["state"]], "caption")
            state.add_css_class("dim-label")
            head.append(state)
        inner.append(head)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        body.set_margin_top(20)
        body.append(self._command(m))
        body.append(self._stacks(m))
        if several:
            revealer = Gtk.Revealer(reveal_child=open_)
            revealer.set_child(body)
            fold = Gtk.Button.new_from_icon_name("pan-down-symbolic" if open_ else "pan-end-symbolic")
            fold.add_css_class("flat")
            fold.set_valign(Gtk.Align.CENTER)
            fold.set_tooltip_text("Command and stacks")

            def toggle(_b):
                shown = not revealer.get_reveal_child()
                revealer.set_reveal_child(shown)
                fold.set_icon_name("pan-down-symbolic" if shown else "pan-end-symbolic")

            fold.connect("clicked", toggle)
            head.append(fold)
            inner.append(revealer)
        else:
            inner.append(body)
        return tile

    def _command(self, m):
        """The command itself, as the dashboard gives it: what someone
        pastes into a terminal of their own."""
        box = Gtk.Box(spacing=10)
        box.add_css_class("ee-command")
        icon = Gtk.Image.new_from_icon_name("utilities-terminal-symbolic")
        icon.add_css_class("dim-label")
        icon.set_margin_start(14)
        box.append(icon)
        line = Gtk.Label(label=connections.ssh_command_line(m["uuid"], m["user"]), xalign=0)
        line.set_selectable(True)
        line.set_ellipsize(Pango.EllipsizeMode.END)
        line.set_hexpand(True)
        line.set_margin_top(16)
        line.set_margin_bottom(16)
        line.set_tooltip_text("Paste this into a terminal of your own")
        box.append(line)
        copy = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        copy.add_css_class("flat")
        copy.set_tooltip_text("Copy ssh command")
        copy.set_valign(Gtk.Align.CENTER)
        copy.set_margin_end(14)
        copy.connect("clicked", lambda _b: self.page.copy_command(m))
        box.append(copy)
        return box

    def _stacks(self, m):
        row = Gtk.Box(spacing=28)
        label = Gtk.Label(label="Stacks", xalign=0)
        label.add_css_class("ee-stacks-label")
        label.add_css_class("dim-label")
        label.set_valign(Gtk.Align.CENTER)
        row.append(label)
        if m["stacks"]:
            chips = Gtk.FlowBox()
            chips.set_selection_mode(Gtk.SelectionMode.NONE)
            chips.set_max_children_per_line(8)
            chips.set_column_spacing(6)
            chips.set_row_spacing(6)
            chips.set_hexpand(True)
            for s in m["stacks"]:
                chips.append(self._stack_chip(s))
            row.append(chips)
        else:
            none = Gtk.Label(label="No extra stacks, only what the recipe brings", xalign=0)
            none.add_css_class("ee-stacks-text")
            row.append(none)
        return row

    def _stack_chip(self, s):
        chip = Gtk.Box(spacing=6)
        chip.add_css_class("ee-chip")
        logo = self.page.logo_chip(s["logo"], s["title"], 16)
        logo.add_css_class("ee-stack")
        chip.append(logo)
        chip.append(Gtk.Label(label=s["title"]))
        if s["version"]:
            version = Gtk.Label(label=str(s["version"]))
            version.add_css_class("dim-label")
            chip.append(version)
        return chip


class DetailsDialog:
    """The details of a workspace in a dialog, for the page layout."""

    def __init__(self, page, view):
        self.page = page
        self.view = view
        self.dialog = Adw.Dialog(title=view["title"], content_width=560, content_height=640)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        self.pane = DetailsPane(page, view, on_ssh=self.dialog.close, header=False)
        toolbar.set_content(self.pane.widget)
        self.dialog.set_child(toolbar)

    def present(self):
        self.dialog.present(self.page.root)
        self.pane.load()


class SettingsDialog:
    """EasyEnv's own settings, behind the gear beside Refresh: which machines
    are listed in Connections, and how long a new workspace runs."""

    def __init__(self, page):
        self.page = page
        plugin = page.plugin
        self.dialog = Adw.PreferencesDialog(title="EasyEnv Settings")
        prefs = Adw.PreferencesPage()

        shown = Adw.PreferencesGroup(title="Show in main connection list")
        shown.set_description("Show your EasyEnv hosts in the main connection list")
        mode = plugin.connections_mode()
        first = None
        for value, title, subtitle in (
                (connections.ALL_RUNNING, "All running machines",
                 "Listed in the EasyEnv group while their lab runs"),
                (connections.NONE, "None",
                 "Machines open from here without being saved")):
            check = Gtk.CheckButton(active=(mode == value))
            check.set_valign(Gtk.Align.CENTER)
            if first is None:
                first = check
            else:
                check.set_group(first)
            check.connect("toggled",
                          lambda b, v=value: b.get_active() and plugin.set_connections_mode(v))
            row = Adw.ActionRow(title=title, subtitle=subtitle)
            row.add_prefix(check)
            row.set_activatable_widget(check)
            shown.add(row)
        prefs.add(shown)

        new = Adw.PreferencesGroup(title="New labs")
        duration = Adw.ComboRow(title="Stop after")
        duration.set_model(Gtk.StringList.new([d[0] for d in model.DURATIONS]))
        duration.set_selected(model.duration_index(plugin.default_duration()))
        duration.connect("notify::selected", lambda row, _p: plugin.set_default_duration(
            model.DURATIONS[max(0, row.get_selected())][0]))
        new.add(duration)
        prefs.add(new)

        self.dialog.add(prefs)

    def present(self):
        self.dialog.present(self.page.root)
