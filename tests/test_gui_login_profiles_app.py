"""Login profiles through the real app: window, daemon, SSH config.

The other login profile tests take one side each: the dialogs over a recorded
controller, the daemon without a window, the editor's save over a fake
client. Here nothing is replaced: each test presses what a user presses and
reads the ``Host`` block and the daemon's own link state back.
"""
from __future__ import annotations

import itertools

import pytest

from sshpilot.api.models.login_profiles import (
    AssignLoginProfileRequest,
    CreateLoginProfileRequest,
    DeleteLoginProfileRequest,
    LoginProfileLinkMode,
    LoginProfileSettings,
    SetGroupLoginProfileRequest,
)
from tests.test_gui_connection_editor_buttons import _buttons, _press, _walk
from tests.test_gui_connection_editor_contracts import (  # noqa: F401 - fixture
    _block,
    _canon,
    _open,
    root_fixture,
)
from tests.test_gui_editor_openssh_roundtrip import _find, _save
from tests.waiting import pump_until

pytestmark = pytest.mark.gui

EXPLICIT, INHERIT = LoginProfileLinkMode.EXPLICIT, LoginProfileLinkMode.INHERIT
_numbers = itertools.count()


class App:
    """The session app and daemon, with what a test made in them."""

    def __init__(self, gui, root):
        self.window, self.root, self.gui = gui.window, root, gui
        self.client = gui.window.client
        self.groups = []
        self.tag = f"lp{next(_numbers)}"

    def hosts(self, *names):
        names = [f"{self.tag}{name}" for name in names]
        # Emptied first: hosts that replace others in one outside edit may be
        # renames, and the daemon refuses changes to them until it is told.
        self.root.write_text("")
        assert pump_until(lambda: not self.client.list_connections())
        self.root.write_text("\n".join(
            f"Host {name}\n    HostName 192.0.2.40\n" for name in names))
        assert pump_until(lambda: all(_find(self.window, name) for name in names))
        return names

    def share(self, name):
        """Give *name* a second name in the file: profiles cannot reach it."""
        text = self.root.read_text()
        self.root.write_text(text.replace(f"Host {name}\n", f"Host {name} {name}twin\n"))
        assert pump_until(lambda: _find(self.window, f"{name}twin"))

    def profile(self, name, **settings):
        return self.client.create_login_profile(CreateLoginProfileRequest(
            LoginProfileSettings(name=f"{self.tag} {name}", **settings)))

    def assign(self, names, profile):
        self.client.assign_login_profile(
            AssignLoginProfileRequest(tuple(names), EXPLICIT, profile.id))

    def group(self, name, *members, parent=""):
        gid = self.client.create_group(f"{self.tag} {name}", parent)
        self.groups.append(gid)
        for member in members:
            self.client.assign_connection_to_group(member, gid)
        return gid

    def link(self, name):
        return self.client.get_login_profiles().link_for(name)

    def settled(self, name, until):
        return pump_until(lambda: until(self.link(name)))


@pytest.fixture
def app(gui, root):
    app = App(gui, root)
    yield app
    for window in _profile_windows():
        window.close()
    while (dialog := app.window.get_visible_dialog()) is not None:
        dialog.force_close()
        pump_until(lambda: app.window.get_visible_dialog() is not dialog)
    for profile in app.client.get_login_profiles().profiles:
        if profile.settings.name.startswith(app.tag):
            app.client.delete_login_profile(DeleteLoginProfileRequest(profile.id))
    for gid in reversed(app.groups):
        app.client.delete_group(gid)


# -- what a user does -----------------------------------------------------------

def _profile_windows():
    from gi.repository import Gtk
    from sshpilot.login_profile_dialogs import LoginProfilesWindow, _ProfileEditorWindow

    return [w for w in Gtk.Window.list_toplevels() if w.get_visible()
            and isinstance(w, (_ProfileEditorWindow, LoginProfilesWindow))]


def _texts(widget):
    from gi.repository import Gtk

    return [w.get_text() for w in _walk(widget) if isinstance(w, Gtk.Label)]


def _row(widget, title):
    """The row titled *title*, exactly."""
    from gi.repository import Adw

    assert pump_until(lambda: any(
        isinstance(w, Adw.PreferencesRow) and w.get_title() == title
        for w in _walk(widget))), f"no row {title!r}; there is {_texts(widget)}"
    return next(w for w in _walk(widget)
                if isinstance(w, Adw.PreferencesRow) and w.get_title() == title)


def _choose(combo, label):
    model = combo.get_model()
    labels = [model.get_string(i) for i in range(model.get_n_items())]
    combo.set_selected(labels.index(label))


def _press_confirm(widget, label):
    from gi.repository import Gtk

    button = next(b for b in _buttons(widget, label) if isinstance(b, Gtk.Button)
                  and (b.has_css_class("suggested-action")
                       or b.has_css_class("destructive-action")))
    assert button.get_sensitive()
    button.emit("clicked")


def _banner(widget):
    """The text of the error banner once it shows."""
    from gi.repository import Adw

    def shown():
        return [w for w in _walk(widget) if isinstance(w, Adw.Banner) and w.get_revealed()]

    assert pump_until(lambda: bool(shown())), "no error was shown"
    return shown()[0].get_title()


def _dialog(window):
    assert pump_until(lambda: window.get_visible_dialog() is not None), "no dialog opened"
    return window.get_visible_dialog()


def _profiles_window(app):
    window = app.window.show_login_profiles_window()
    assert pump_until(lambda: any(app.tag in text for text in _texts(window)))
    return window


def _edit_profile(app, profile, change):
    """Open the profile from the list, change the form, press Save."""
    window = _profiles_window(app)
    _press(_row(window, profile.settings.name), "Edit")
    return window, _fill(change)


def _fill(change):
    from sshpilot.login_profile_dialogs import _ProfileEditorWindow

    def editors():
        return [w for w in _profile_windows() if isinstance(w, _ProfileEditorWindow)]

    assert pump_until(lambda: bool(editors()))
    editor = editors()[0]
    change(editor)
    _press_confirm(editor, "Save")
    return editor


def _set_extra(text):
    def change(editor):
        from gi.repository import Gtk

        view = next(w for w in _walk(editor) if isinstance(w, Gtk.TextView))
        view.get_buffer().set_text(text)
    return change


def _open_group_dialog(app, gid):
    """Right-click the group in the sidebar and choose Set Login Profile…."""
    from gi.repository import Gdk, Graphene, Gtk

    window = app.window
    window.connection_manager.refresh()
    window.rebuild_connection_list()

    def row():
        return next((r for r in _walk(window.connection_list)
                     if getattr(r, "group_id", None) == gid
                     and not getattr(r, "is_tag_group", False)), None)

    assert pump_until(lambda: row() is not None and row().get_height() > 0), "no group row"
    pump_until(lambda: window._context_menu_popover is None)   # the last one closed
    controllers = window.connection_list.observe_controllers()
    gesture = next(
        c for c in (controllers.get_item(i) for i in range(controllers.get_n_items()))
        if isinstance(c, Gtk.GestureClick) and c.get_button() == Gdk.BUTTON_SECONDARY)

    def opened():
        menu = window._context_menu_popover
        if menu is not None:
            return menu.get_mapped()
        # Not opened yet, or its row was replaced as the list was drawn again:
        # a person clicks once more.
        if row() is not None and row().get_height() > 0:
            found, point = row().compute_point(
                window.connection_list, Graphene.Point().init(20, row().get_height() / 2))
            assert found
            gesture.emit("pressed", 1, point.x, point.y)
        return False

    pump_until(opened)
    label = "Set Login Profile…"
    item = next(w for w in _walk(window._context_menu_popover)
                if isinstance(w, Gtk.Button) and label in _texts(w))
    item.emit("clicked")
    return _dialog(window)


def _check(dialog, title):
    from gi.repository import Gtk

    return next(w for w in _walk(_row(dialog, title)) if isinstance(w, Gtk.CheckButton))


def _member_rows(dialog):
    from gi.repository import Adw, Gtk

    return {w.get_title(): next(c for c in _walk(w) if isinstance(c, Gtk.CheckButton)).get_active()
            for w in _walk(dialog)
            if type(w) is Adw.ActionRow
            and any(isinstance(c, Gtk.CheckButton) for c in _walk(w))}


def _open_with_profiles(app, name):
    editor = _open(app.gui, name)
    assert pump_until(lambda: bool(editor._login_profile_choices)), "the picker never loaded"
    return editor


# -- the connection editor ------------------------------------------------------

def test_choosing_a_profile_in_the_editor_writes_it_into_the_host(app):
    (name,) = app.hosts("a")
    profile = app.profile("Deploy", username="deploy", identity_agent="/run/x.sock")
    editor = _open_with_profiles(app, name)
    _choose(editor.login_profile_row, profile.settings.name)
    _save(editor)
    assert app.settled(name, lambda link: link and link.profile_id == profile.id)
    assert _canon(_block(app.root, name)) == _canon([
        "HostName 192.0.2.40", "User deploy", "IdentityAgent /run/x.sock"])


def test_dont_use_a_profile_as_the_only_change_unlinks(app):
    (name,) = app.hosts("a")
    app.assign([name], app.profile("Deploy", username="deploy"))
    before = app.root.read_text()
    editor = _open_with_profiles(app, name)
    assert editor.login_profile_row.get_selected() > 0
    _choose(editor.login_profile_row, "Don't use a profile")
    _save(editor)
    assert app.settled(name, lambda link: link is None), "the connection is still linked"
    assert app.root.read_text() == before      # it keeps the profile's values
    reopened = _open_with_profiles(app, name)
    assert reopened.login_profile_row.get_selected() == 0


def test_unlinking_with_an_edit_saves_both(app):
    (name,) = app.hosts("a")
    app.assign([name], app.profile("Deploy", username="deploy"))
    editor = _open_with_profiles(app, name)
    _choose(editor.login_profile_row, "Don't use a profile")
    editor.hostname_row.set_text("192.0.2.41")
    _save(editor)
    assert app.settled(name, lambda link: link is None)
    assert pump_until(lambda: "HostName 192.0.2.41" in _block(app.root, name))
    assert "User deploy" in _block(app.root, name)


@pytest.mark.parametrize("inherited", [False, True], ids=["own", "inherited"])
def test_a_failed_save_leaves_the_connection_linked(app, monkeypatch, inherited):
    (name,) = app.hosts("a")
    profile = app.profile("Deploy", username="deploy")
    if inherited:
        gid = app.group("G", name)
        app.client.set_group_login_profile(
            SetGroupLoginProfileRequest(gid, profile.id, (name,)))
        app.window.connection_manager.refresh()
    else:
        app.assign([name], profile)
    before = app.root.read_text()
    editor = _open_with_profiles(app, name)
    assert pump_until(lambda: editor.login_profile_row.get_selected() > 0)
    _choose(editor.login_profile_row, "Don't use a profile")
    editor.hostname_row.set_text("192.0.2.41")
    assert pump_until(editor.effective_settled)

    tried = []

    def refuse(*args, **_kwargs):
        tried.append(app.link(name))
        raise RuntimeError("the write failed")

    monkeypatch.setattr(app.client, "update_connection", refuse)
    editor.on_save_clicked()
    assert pump_until(lambda: bool(tried))
    assert tried == [None]                     # unlinked before the write
    mode = INHERIT if inherited else EXPLICIT
    assert app.settled(name, lambda link: link and link.mode is mode and link.applied)
    assert app.link(name).effective_profile_id == profile.id
    assert app.root.read_text() == before
    assert editor.get_visible()                # still open, to try again


# -- the profile editor ---------------------------------------------------------

def test_a_typo_is_refused_in_the_form_and_can_be_corrected(app):
    (name,) = app.hosts("a")
    profile = app.profile("Deploy", username="deploy")
    app.assign([name], profile)
    before = app.root.read_text()
    _window, editor = _edit_profile(app, profile, _set_extra("ServerAliveIntervall 30"))
    assert "ServerAliveIntervall" in _banner(editor)
    assert app.root.read_text() == before
    assert _fill(_set_extra("ServerAliveInterval 30")) is editor
    assert pump_until(lambda: "ServerAliveInterval 30" in _block(app.root, name))
    assert pump_until(lambda: not editor.get_visible())


def test_a_host_an_edit_does_not_reach_is_named(app):
    reached, shared = app.hosts("a", "b")
    profile = app.profile("Deploy", username="deploy")
    app.assign([reached, shared], profile)
    app.share(shared)
    window, _editor = _edit_profile(
        app, profile, lambda editor: _row(editor, "Username").set_text("ops"))
    alert = _dialog(window)
    assert alert.get_body().endswith(f": {shared}")
    assert "User ops" in _block(app.root, reached)
    assert app.link(reached).applied and not app.link(shared).applied
    alert.force_close()
    assert pump_until(lambda: any("not applied to 1 connection" in t for t in _texts(window)))


# -- groups, from the sidebar ----------------------------------------------------

def test_the_group_dialog_covers_the_nested_members_it_reaches(app):
    direct, nested, apart = app.hosts("a", "b", "c")
    profile, other = app.profile("Deploy", username="deploy"), app.profile("Own")
    top = app.group("Top", direct)
    app.group("Nested", nested, parent=top)
    own = app.group("Own", apart, parent=top)
    app.client.set_group_login_profile(SetGroupLoginProfileRequest(own, other.id, (apart,)))

    dialog = _open_group_dialog(app, top)
    assert pump_until(lambda: len(_member_rows(dialog)) == 2)
    # A nested member is offered, not assumed; the group with a profile of
    # its own is left out.
    assert _member_rows(dialog) == {direct: True, nested: False}
    _choose(_row(dialog, "Login profile"), profile.settings.name)
    _check(dialog, nested).set_active(True)
    _press_confirm(dialog, "Apply")
    for name in (direct, nested):
        assert app.settled(name, lambda link: link and link.mode is INHERIT and link.applied)
        assert "User deploy" in _block(app.root, name)
    assert app.link(apart).effective_profile_id == other.id
    assert pump_until(lambda: app.window.get_visible_dialog() is None)

    # Unchecked while the profile is cleared: it does not come back with the
    # group's next one.
    dialog = _open_group_dialog(app, top)
    assert pump_until(lambda: _member_rows(dialog) == {direct: True, nested: True})
    _choose(_row(dialog, "Login profile"), "None")
    _check(dialog, nested).set_active(False)
    _press_confirm(dialog, "Apply")
    assert app.settled(nested, lambda link: link is None)
    assert app.link(direct).mode is INHERIT


def test_a_member_the_group_profile_cannot_reach_is_named(app):
    reached, shared = app.hosts("a", "b")
    profile = app.profile("Deploy", username="deploy")
    gid = app.group("G", reached, shared)
    app.share(shared)
    dialog = _open_group_dialog(app, gid)
    _choose(_row(dialog, "Login profile"), profile.settings.name)
    _press_confirm(dialog, "Apply")
    assert _banner(dialog).endswith(f": {shared}")
    assert app.link(reached) is None
    _check(dialog, shared).set_active(False)
    _press_confirm(dialog, "Apply")
    assert app.settled(reached, lambda link: link and link.applied)


# -- deleting --------------------------------------------------------------------

def test_a_replacement_that_cannot_reach_a_host_is_refused_by_name(app):
    reached, shared = app.hosts("a", "b")
    old, new = app.profile("Old", username="old"), app.profile("New", username="new")
    app.assign([reached, shared], old)
    app.share(shared)
    window = _profiles_window(app)
    _press(_row(window, old.settings.name), "Delete")
    dialog = _dialog(window)
    _choose(_row(dialog, "Apply to all"), new.settings.name)
    _press_confirm(dialog, "Delete")
    assert _banner(dialog).endswith(f": {shared}")
    assert app.link(reached).profile_id == old.id == app.link(shared).profile_id

    _choose(_row(dialog, shared), "Detach (keep current values)")
    _press_confirm(dialog, "Delete")
    assert app.settled(reached, lambda link: link and link.profile_id == new.id)
    assert "User new" in _block(app.root, reached)
    assert app.link(shared) is None
