"""Docker Console tab: Images."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from .dialogs import TextViewDialog, prompt_text  # noqa: E402
from . import registry  # noqa: E402
from . import widgets as w  # noqa: E402

from gettext import gettext as _, ngettext  # noqa: E402


def image_key(ref: str) -> Optional[tuple]:
    """A comparable form of an image reference: ``nginx:alpine`` and
    ``docker.io/library/nginx:alpine`` are the same image."""
    return registry.parse_reference(ref)


class ImagesTabMixin:
    def _build_images_section(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._images_search = w.filter_entry(
            _("Filter by repository / tag / id…"), self._filter_images)
        toolbar.append(self._images_search)
        pull = Gtk.Button(label=_("Pull image"))
        pull.set_tooltip_text(_("docker pull — progress shown in a terminal tab"))
        pull.add_css_class("suggested-action")
        pull.connect("clicked", lambda _b: self._pull_image())
        toolbar.append(pull)
        self._check_updates_btn = Gtk.Button(label=_("Check for updates"))
        self._check_updates_btn.set_tooltip_text(
            _("Ask each image's registry whether its tag points to a newer image. "
              "Nothing is downloaded."))
        self._check_updates_btn.connect("clicked", lambda _b: self._check_image_updates())
        toolbar.append(self._check_updates_btn)
        # The three prune commands share one menu: they are rare, destructive,
        # and each still asks for confirmation.
        cleanup = Gtk.MenuButton(label=_("Clean up"))
        cleanup.set_tooltip_text(_("Remove unused images, containers, networks or volumes"))
        w.add_row_menu_to(cleanup, [
            (_("Prune images"), self._image_prune),
            (_("System prune"), self._system_prune),
            (_("Prune volumes"), self._volume_prune),
        ])
        toolbar.append(cleanup)
        self._images_bulk = w.BulkSelection([
            (_("Remove"), self._remove_images, True),
        ])
        toolbar.append(self._images_bulk.toggle)
        box.append(toolbar)

        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        self._images_list = Gtk.ListBox()
        self._images_list.add_css_class("boxed-list")
        self._images_list.set_selection_mode(Gtk.SelectionMode.NONE)
        scroller.set_child(self._images_list)
        self._images_placeholder = self._make_loading_placeholder(_("Loading images…"))
        box.append(w.wrap_with_overlay(scroller, self._images_placeholder))
        box.append(self._images_bulk.bar)
        return box

    def _filter_images(self) -> None:
        self._filter_listing(self._images_list, self._images_placeholder,
                             self._images_search, _("No matching images"))

    def _refresh_images(self) -> None:
        client = self._client()
        if client is None:
            return
        self._set_placeholder_loading(self._images_placeholder, _("Loading images…"))
        self._run_for_current_host(client.images, self._on_images)

    def _on_images(self, rows: Optional[List[dict]], err: Optional[Exception],
                   from_host: bool = True) -> None:
        w.clear_listbox(self._images_list)
        note = getattr(self, "_note_host_reply", None)
        if from_host and callable(note):
            # Only a real reply settles the host dot, not a cached repaint.
            note(err)
        if err is not None:
            self._cached_images = []
            self._set_placeholder_idle(self._images_placeholder, w.error_text(err),
                                       error=True)
            return
        self._cached_images = rows or []
        self._images_bulk.retain(w.field(i, "ID", "Id") for i in self._cached_images)
        if not rows:
            self._set_placeholder_idle(self._images_placeholder, _("No images"))
            return
        self._hide_placeholder(self._images_placeholder)
        for img in rows:
            iid = w.field(img, "ID", "Id")
            repo = w.field(img, "Repository", default="<none>")
            tag = w.field(img, "Tag", default="<none>")
            size = w.field(img, "Size")

            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row.set_margin_top(6)
            row.set_margin_bottom(6)
            row.set_margin_start(8)
            row.set_margin_end(8)
            row.append(self._images_bulk.check_for(iid))
            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            t = Gtk.Label(label=f"{repo}:{tag}", xalign=0)
            t.add_css_class("heading")
            info.append(t)
            sub = Gtk.Label(label=" · ".join(p for p in (iid[:12], size) if p), xalign=0)
            sub.add_css_class("dim-label")
            sub.add_css_class("caption")
            info.append(sub)
            row.append(info)

            ref = f"{repo}:{tag}" if repo != "<none>" else iid
            if self._image_update_state(ref) == registry.UPDATE:
                badge = w.update_badge()
                row.append(badge)
                pull_btn = Gtk.Button(icon_name="folder-download-symbolic")
                pull_btn.set_tooltip_text(_("Pull the newer image"))
                pull_btn.add_css_class("flat")
                pull_btn.connect("clicked", lambda _b, r=ref: self._pull_ref(r))
                row.append(pull_btn)
            hist = Gtk.Button(icon_name="document-open-recent-symbolic")
            hist.set_tooltip_text(_("Image history (layers)"))
            hist.add_css_class("flat")
            hist.connect("clicked", lambda _b, r=ref: self._image_history(r))
            row.append(hist)

            rm = Gtk.Button(icon_name="user-trash-symbolic")
            rm.set_tooltip_text(_("Remove image"))
            rm.add_css_class("flat")
            rm.connect("clicked", lambda _b, i=iid, r=f"{repo}:{tag}": self._remove_image(i, r))
            row.append(rm)
            self._images_list.append(w.listbox_wrap(row, f"{repo}:{tag}", iid))
        self._filter_images()

    def _pull_image(self) -> None:
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            self._toast(_("Select a host first"))
            return

        def on_ok(ref: str) -> None:
            self._pull_ref(ref)

        prompt_text(
            self._window(),
            _("Pull image"),
            _("Image reference to pull (e.g. nginx:latest)."),
            "nginx:latest",
            _("Pull"),
            on_ok,
        )

    def _image_prune(self) -> None:
        client = self._client()
        if client is None:
            return

        def do(_force: bool) -> None:
            self._run_async(client.image_prune,
                            lambda res, err: self._on_prune(res, err))

        self._confirm(
            heading=_("Prune unused images?"),
            body=_("Removes all dangling images (untagged layers not used by a container)."),
            destructive_label=_("Prune"),
            on_confirm=do,
        )

    def _image_history(self, ref: str) -> None:
        client = self._client()
        if client is None:
            return

        def render(rows: List[dict]) -> str:
            lines = []
            for layer in rows:
                created = w.field(layer, "CreatedSince", "CreatedAt", default="")
                size = w.field(layer, "Size", default="")
                by = w.field(layer, "CreatedBy", "Comment", default="").strip()
                lines.append(f"{created}  {size}\n  {by}")
            return "\n\n".join(lines) or _("(no layers)")

        def done(rows: Optional[List[dict]], err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(
                    _("History for {reference} failed: {detail}").format(
                        reference=ref,
                        detail=err,
                    )
                )
                return
            TextViewDialog(
                self._window(),
                _("{reference} — history").format(reference=ref),
                render(rows or []),
            ).present()

        self._run_async(lambda: client.image_history(ref), done)

    def _pull_ref(self, ref: str) -> None:
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return
        ok = self._open_command_terminal(
            nick,
            client.pull_command(ref),
            title=_("Pull: {reference}").format(reference=ref),
        )
        if not ok:
            self._toast(_("Could not start pull"))
            return
        # A newer image is now (being) pulled: its badge is stale.
        updates = getattr(self, "_image_updates", None)
        key = image_key(ref)
        if updates is not None and key is not None:
            updates.pop(key, None)

    # --- update checks ---------------------------------------------------
    def _image_update_state(self, ref: str) -> Optional[str]:
        key = image_key(ref)
        if key is None:
            return None
        return (getattr(self, "_image_updates", None) or {}).get(key)

    def _check_image_updates(self) -> None:
        client = self._client()
        if client is None:
            return
        cached = self._cached_images or []
        images = [i for i in cached
                  if image_key(f"{w.field(i, 'Repository')}:{w.field(i, 'Tag')}")]
        # Images from a registry on the server's own localhost cannot be asked
        # from here; they count as not checked instead of vanishing from the
        # result (which then read as "all up to date").
        server_local = sum(
            1 for i in cached if registry.is_server_local_registry(
                f"{w.field(i, 'Repository')}:{w.field(i, 'Tag')}"))
        if not images:
            self._toast(_("No image could be checked: the registry cannot be "
                          "reached from this computer") if server_local
                        else _("No images from a registry to check"))
            return
        self._check_updates_btn.set_sensitive(False)
        self._check_updates_btn.set_label(_("Checking…"))
        gen = self._load_gen

        def work() -> Dict[tuple, str]:
            digests = client.image_digests(
                sorted({w.field(i, "ID", "Id") for i in images}))
            by_id = {}
            for d in digests:
                by_id[str(d.get("ID", "")).replace("sha256:", "")[:12]] = \
                    d.get("RepoDigests") or []
            jobs = []
            for img in images:
                ref = f"{w.field(img, 'Repository')}:{w.field(img, 'Tag')}"
                iid = w.field(img, "ID", "Id").replace("sha256:", "")[:12]
                jobs.append((ref, by_id.get(iid, [])))
            # A handful of registries answer in parallel; each check is a
            # HEAD request or two.
            with ThreadPoolExecutor(max_workers=6) as pool:
                states = pool.map(lambda job: registry.check(*job), jobs)
            return {image_key(ref): state for (ref, _d), state in zip(jobs, states)}

        def done(result: Optional[Dict[tuple, str]], err: Optional[Exception]) -> None:
            self._check_updates_btn.set_sensitive(True)
            self._check_updates_btn.set_label(_("Check for updates"))
            if gen != self._load_gen:
                return  # the host changed meanwhile
            if err is not None:
                self._toast(_("Update check failed: {detail}").format(
                    detail=w.describe_docker_failure(str(err))))
                return
            self._image_updates = result or {}
            found = sum(1 for s in self._image_updates.values() if s == registry.UPDATE)
            current = sum(1 for s in self._image_updates.values()
                          if s == registry.UP_TO_DATE)
            unknown = server_local + sum(
                1 for s in self._image_updates.values() if s == registry.UNKNOWN)
            if found:
                msg = ngettext("{count} image has a newer version",
                               "{count} images have a newer version",
                               found).format(count=found)
            elif current:
                msg = _("All checked images are up to date")
            else:
                msg = _("No image could be checked: the registry cannot be "
                        "reached from this computer")
                unknown = 0  # the sentence already says it
            if unknown:
                msg += " · " + ngettext(
                    "{count} could not be checked", "{count} could not be checked",
                    unknown).format(count=unknown)
            self._toast(msg)
            self._on_images(self._cached_images, None, from_host=False)
            self._sync_containers_list()

        self._run_async(work, done)

    def _remove_images(self, image_ids: List[str]) -> None:
        client = self._client()
        if client is None or not image_ids:
            return

        def do(force: bool) -> None:
            self._bulk_run(
                image_ids,
                lambda iid: client.remove_image(iid, force=force),
                self._refresh_images,
                self._images_bulk)

        count = len(image_ids)
        self._confirm(
            heading=ngettext("Remove {count} image?", "Remove {count} images?",
                             count).format(count=count),
            body=_("Images used by a container are kept unless you force it."),
            destructive_label=_("Remove"),
            on_confirm=do,
            force_label=_("Force (-f)"),
        )

    def _remove_image(self, image_id: str, label: str) -> None:
        client = self._client()
        if client is None:
            return

        def do(force: bool) -> None:
            self._run_async(
                lambda: client.remove_image(image_id, force=force),
                lambda res, err: self._on_action(
                    _("Remove {name}").format(name=label),
                    res,
                    err,
                    self._refresh_images,
                ),
            )

        self._confirm(
            heading=_("Remove image?"),
            body=_("This will remove “{name}”.").format(name=label),
            destructive_label=_("Remove"),
            on_confirm=do,
            force_label=_("Force (-f)"),
        )

    def _system_prune(self) -> None:
        client = self._client()
        if client is None:
            return

        def do(_force: bool) -> None:
            self._run_async(
                client.system_prune,
                lambda res, err: self._on_prune(res, err),
            )

        self._confirm(
            heading=_("Run system prune?"),
            body=_("Removes all dangling images, stopped containers, and unused networks."),
            destructive_label=_("Prune"),
            on_confirm=do,
        )

    def _volume_prune(self) -> None:
        client = self._client()
        if client is None:
            return

        def do(_force: bool) -> None:
            self._run_async(
                client.volume_prune,
                lambda res, err: self._on_prune(res, err),
            )

        self._confirm(
            heading=_("Prune unused volumes?"),
            body=_("Removes ALL volumes not used by a container — this can delete "
                  "orphaned database data permanently. Type PRUNE to confirm."),
            destructive_label=_("Prune"),
            on_confirm=do,
            confirm_word="PRUNE",
        )

    def _on_prune(self, res: Any, err: Optional[Exception]) -> None:
        if err is not None or (res is not None and getattr(res, "exit_code", 0) != 0):
            self._toast(
                _("Prune failed: {detail}").format(
                    detail=err or getattr(res, "stderr", ""),
                )
            )
            return
        out = (getattr(res, "stdout", "") or "").strip()
        # Show the full output (what was deleted + reclaimed space) in a dialog,
        # not just the one reclaimed line — the detail matters for a destructive op.
        if out:
            TextViewDialog(self._window(), _("Prune result"), out).present()
        else:
            self._toast(_("Prune complete"))
        self._refresh_images()
        refresh_disk = getattr(self, "_refresh_disk", None)
        if callable(refresh_disk):
            refresh_disk()
