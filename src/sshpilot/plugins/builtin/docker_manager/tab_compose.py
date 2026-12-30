"""Docker Console tab: Compose."""

from __future__ import annotations

import ntpath
import posixpath
from typing import Callable, List, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk, Pango  # noqa: E402

from .client import DockerClient  # noqa: E402
from .dialogs import (  # noqa: E402
    ComposeFileDialog, ComposeUpDialog, NewStackDialog, TextViewDialog)
from . import widgets as w  # noqa: E402

from gettext import gettext as _  # noqa: E402


# How many projects "New Stack" remembers per host.
_RECENT_STACKS = 5


class ComposeTabMixin:
    def _build_compose_section(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._compose_search = w.filter_entry(
            _("Filter by project name / status…"), self._filter_compose)
        self._compose_search.set_hexpand(True)
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        toolbar.append(self._compose_search)
        new_stack = Gtk.Button()
        new_stack.set_child(Adw.ButtonContent(icon_name="list-add-symbolic",
                                              label=_("New Stack")))
        new_stack.add_css_class("suggested-action")
        new_stack.connect("clicked", lambda _b: self._new_stack())
        toolbar.append(new_stack)
        box.append(toolbar)

        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        self._compose_list = Gtk.ListBox()
        self._compose_list.add_css_class("boxed-list")
        self._compose_list.set_selection_mode(Gtk.SelectionMode.NONE)
        scroller.set_child(self._compose_list)
        self._compose_placeholder = self._make_loading_placeholder(
            _("Loading compose projects…")
        )
        box.append(w.wrap_with_overlay(scroller, self._compose_placeholder))
        return box

    def _filter_compose(self) -> None:
        self._filter_listing(self._compose_list, self._compose_placeholder,
                             self._compose_search, _("No matching compose projects"))

    def _refresh_compose(self) -> None:
        client = self._client()
        if client is None:
            return
        self._set_placeholder_loading(
            self._compose_placeholder, _("Loading compose projects…")
        )
        gen = self._load_gen

        def done(rows, err):
            # An answer from the host the user has since left must not list
            # its projects (and their compose file paths) for the new one.
            if gen != self._load_gen:
                return
            self._on_compose(rows, err)

        self._run_async(client.compose_ls, done)

    def _on_compose(self, rows: Optional[List[dict]], err: Optional[Exception]) -> None:
        w.clear_listbox(self._compose_list)
        note = getattr(self, "_note_host_reply", None)
        if callable(note):
            # A host without Compose is still reachable.
            note(err if err is not None and not w.is_compose_missing(str(err))
                 else None)
        if err is not None:
            msg = w.error_text(err)
            # Only a missing Compose gets the install hint; any other failure
            # (a stopped daemon or Podman API socket, permissions, …) keeps
            # its own output, which the placeholder summarises.
            if w.is_compose_missing(str(err)):
                msg = _(
                    "Docker Compose is not available on this host.\n"
                    "Install the Compose plugin to manage stacks here."
                )
            self._set_placeholder_idle(self._compose_placeholder, msg, error=True)
            return
        if not rows:
            self._set_placeholder_idle(
                self._compose_placeholder, _("No compose projects")
            )
            return
        self._hide_placeholder(self._compose_placeholder)
        for proj in rows:
            self._compose_list.append(self._compose_row(proj))
        self._filter_compose()

    def _compose_row(self, proj: dict) -> Gtk.Widget:
        name = w.field(proj, "Name", default="?")
        status = w.field(proj, "Status")
        config = w.field(proj, "ConfigFiles", "ConfigFile")

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row.set_margin_top(6)
        row.set_margin_bottom(6)
        row.set_margin_start(8)
        row.set_margin_end(8)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        t = Gtk.Label(label=name, xalign=0)
        t.add_css_class("heading")
        info.append(t)
        sub = Gtk.Label(label=" · ".join(p for p in (status, config) if p), xalign=0)
        sub.add_css_class("dim-label")
        sub.add_css_class("caption")
        sub.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        info.append(sub)
        row.append(info)

        # Up/redeploy is streamed (needs the config file); start/stop/restart are
        # captured; down is destructive (confirm) and streamed.
        config_files = DockerClient.split_config_files(config)
        row.append(self._compose_up_button(name, config_files))
        w.add_row_action(row, "media-playback-start-symbolic", _("Start"),
                         lambda: self._compose_action(name, "start", config_files))
        w.add_row_action(row, "media-playback-stop-symbolic", _("Stop"),
                         lambda: self._compose_action(name, "stop", config_files))
        w.add_row_action(row, "view-paged-symbolic", _("Logs"),
                         lambda: self._open_stack_logs(name), refreshes=False)
        more = [
            (_("Restart"), lambda: self._compose_action(name, "restart", config_files)),
            (_("Services"), lambda: self._compose_services(name)),
        ]
        for path in config_files:
            label = (_("Edit compose file") if len(config_files) == 1
                     else _("Edit {file}").format(file=path.rsplit("/", 1)[-1]))
            more.append((label, lambda f=path: self._compose_edit_file(
                name, config_files, f)))
        more.append((_("Down (stop & remove)…"), lambda: self._compose_down(name)))
        w.add_row_menu(row, _("More actions"), more)
        return w.listbox_wrap(row, name, status, config)

    def _compose_up_button(self, name: str, config_files: List[str]) -> Gtk.Widget:
        """Up as a split button: a click runs plain ``compose up -d``, the arrow
        offers "Up with options…" (#1457) without adding another row button."""
        group = Gio.SimpleActionGroup()
        action = Gio.SimpleAction.new("up-options", None)
        action.connect("activate",
                       lambda *_a: self._compose_up_with_options(name, config_files))
        group.add_action(action)
        menu = Gio.Menu()
        menu.append(_("Up with options…"), "compose.up-options")

        btn = Adw.SplitButton(icon_name="view-refresh-symbolic", menu_model=menu)
        btn.add_css_class("flat")
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_tooltip_text(_("Up / redeploy (compose up -d)"))
        btn.set_dropdown_tooltip(_("Options"))
        btn.insert_action_group("compose", group)

        def clicked(_b: Adw.SplitButton) -> None:
            # Same double-click guard as the row's other buttons: one terminal.
            btn.set_sensitive(False)
            GLib.timeout_add(800, lambda: btn.set_sensitive(True) or False)
            self._compose_up(name, config_files)

        btn.connect("clicked", clicked)
        return btn

    def _compose_services(self, project: str) -> None:
        client = self._client()
        if client is None:
            return

        def render(rows: List[dict]) -> str:
            lines = []
            for s in rows:
                svc = w.field(s, "Service", "Name", default="?")
                # Status carries the exit code and health ("Exited (3) 2
                # minutes ago", "Up 5 minutes (healthy)"); State is the bare word.
                state = w.readable_status(w.field(s, "Status", "State", default=""))
                ports = w.compose_ports(s)
                lines.append(" · ".join(p for p in (svc, state, ports) if p))
            return "\n".join(lines) or _("(no services)")

        def done(rows: Optional[List[dict]], err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(
                    _("compose ps {project} failed: {detail}").format(
                        project=project, detail=err
                    )
                )
                return
            TextViewDialog(self._window(), _("{project} — services").format(project=project),
                           render(rows or [])).present()

        self._run_async(lambda: client.compose_ps(project), done)

    def _compose_action(self, project: str, action: str,
                        config_files: Optional[List[str]] = None) -> None:
        client = self._client()
        if client is None:
            return
        action_label = {
            "start": _("Start {name}"),
            "stop": _("Stop {name}"),
            "restart": _("Restart {name}"),
        }.get(action, _("Run {action} on {name}")).format(
            action=action, name=project
        )
        self._run_async(
            lambda: client.compose(project, action, config_files),
            lambda res, err: self._on_action(action_label, res, err,
                                             self._refresh_compose),
        )

    # --- a new stack from a project folder or compose file ---------------
    def _new_stack(self) -> None:
        """Start a stack from files on the host (#1489). The projects used
        before and the folder holding them are remembered for each host."""
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return
        stored = self.ctx.settings.get(f"recent_stacks:{nick}", None)
        recent = [p for p in stored if isinstance(p, str)] if isinstance(
            stored, list) else []

        def list_dir(path: str, done: Callable) -> None:
            self._run_async(lambda: client.compose_folder(path), done)

        def list_services(files: List[str], done: Callable) -> None:
            self._run_async(lambda: client.compose_services(files), done)

        def deploy(info: dict, argv: List[str], pull: bool) -> None:
            folder, files = info["path"], info["files"]
            pathmod = ntpath if "\\" in folder else posixpath
            if self._compose_up(None, files, pull=pull, extra_args=argv,
                                title_name=pathmod.basename(folder) or folder):
                used = files[0] if info["is_file"] else folder
                self.ctx.settings.set(
                    f"recent_stacks:{nick}",
                    [used, *(p for p in recent if p != used)][:_RECENT_STACKS])
                self.ctx.settings.set(f"stacks_folder:{nick}",
                                      info["parent"] or folder)

        NewStackDialog(
            self._window(), list_dir=list_dir, list_services=list_services,
            on_deploy=deploy,
            recent=tuple(recent[:_RECENT_STACKS]),
            browse_from=str(self.ctx.settings.get(f"stacks_folder:{nick}", "") or ""),
        ).present()

    def _compose_up_with_options(self, project: str, config_files: List[str]) -> None:
        if not config_files:
            self._toast(_("No compose file path for this project"))
            return
        ComposeUpDialog(
            self._window(), project,
            lambda force, argv, pull: self._compose_up(
                project, config_files, force_recreate=force, extra_args=argv,
                pull=pull),
            pull=self._project_has_updates(project),
        ).present()

    def _compose_up(self, project: Optional[str], config_files: List[str], *,
                    force_recreate: bool = False, pull: bool = False,
                    extra_args: Optional[List[str]] = None,
                    title_name: Optional[str] = None) -> bool:
        """Run ``compose up -d`` in a terminal tab. Without a *project* (a new
        stack) Compose names it itself, as it does in the project folder."""
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return False
        if not config_files:
            self._toast(_("No compose file path for this project"))
            return False
        ok = self._open_command_terminal(
            nick,
            client.compose_up_command(config_files, project,
                                      force_recreate=force_recreate, pull=pull,
                                      extra_args=extra_args or ()),
            title=_("compose up: {project}").format(project=title_name or project),
        )
        if not ok:
            self._toast(_("Could not start compose up"))
        return bool(ok)

    def _compose_down(self, project: str) -> None:
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return

        def do(_force: bool) -> None:
            ok = self._open_command_terminal(
                nick,
                client.compose_down_command(project),
                title=_("compose down: {project}").format(project=project),
            )
            if not ok:
                self._toast(_("Could not start compose down"))

        self._confirm(
            heading=_("Tear down stack?"),
            body=_("This stops and removes all containers, networks for “{name}”.").format(name=project),
            destructive_label=_("Down"),
            on_confirm=do,
        )

    def _project_has_updates(self, project: str) -> bool:
        """Whether an update check found a newer image for one of *project*'s
        containers (the Up dialog then starts with "Pull newer images" on)."""
        return any(
            w.field(c, "Project") == project and self._container_has_update(c)
            for c in getattr(self, "_containers", []) or [])

    def _compose_edit_file(self, project: str, config_files: List[str],
                           path: str) -> None:
        client = self._client()
        if client is None:
            return

        def save(text: str, deploy: bool, done) -> None:
            def finished(_res, err: Optional[Exception]) -> None:
                if err is not None:
                    done(w.strip_ssh_noise(str(err)) or str(err))
                    return
                done(None)
                self._toast(_("Saved {path}").format(path=path))
                if deploy:
                    self._compose_up(project, config_files)
                self._refresh_compose()

            self._run_async(
                lambda: client.save_compose_file(project, config_files, path, text),
                finished)

        def loaded(text: Optional[str], err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(
                    _("Read {path} failed: {detail}").format(
                        path=path, detail=err
                    )
                )
                return
            ComposeFileDialog(self._window(), path, text or "",
                              save if client.can_write_files else None).present()

        self._run_async(lambda: client.read_file(path), loaded)
