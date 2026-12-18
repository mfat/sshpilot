"""The Username row's login profile picker, against real GTK widgets."""

import pytest

from sshpilot.api.models.login_profiles import (
    LoginProfileSettings,
    LoginProfileSnapshot,
    LoginProfileSummary,
)

pytestmark = pytest.mark.gui

A = "lp-aaaaaaaaaaaaaaaa"
B = "lp-bbbbbbbbbbbbbbbb"

SNAPSHOT = LoginProfileSnapshot(
    available=True,
    profiles=(
        LoginProfileSummary(id=A, settings=LoginProfileSettings(name="Deploy", username="deploy"), revision=1),
        LoginProfileSummary(id=B, settings=LoginProfileSettings(name="Anon"), revision=1),
    ),
)


@pytest.fixture
def gtk():
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"GTK unavailable: {exc}")
    if not isinstance(getattr(Gtk, "MAJOR_VERSION", None), int):
        pytest.skip("gi is stubbed in this environment (no real GTK)")
    if not Gtk.init_check():
        pytest.skip("GTK cannot initialise (no display)")
    Adw.init()
    return Adw, Gtk


def _dialog(gtk):
    Adw, Gtk = gtk
    from sshpilot.connection_dialog_login_profile import ConnectionDialogLoginProfileMixin

    class Dialog(ConnectionDialogLoginProfileMixin):
        is_editing = False

    dialog = Dialog()
    dialog.username_row = Adw.EntryRow(title="Username")
    dialog.username_row.set_text("alice")
    dialog._add_username_profile_button(dialog.username_row)
    dialog._build_login_profile_group()
    dialog.auth_group = Adw.PreferencesGroup()
    return dialog


def _pick(dialog, label):
    dialog._fill_username_profile_list()
    row = dialog._username_profile_list.get_first_child()
    while row is not None:
        if row.get_child().get_first_child().get_label() == label:
            dialog._on_username_profile_activated(dialog._username_profile_list, row)
            return
        row = row.get_next_sibling()
    raise AssertionError(f"no picker entry {label!r}")


def test_button_appears_with_profiles(gtk):
    dialog = _dialog(gtk)
    assert not dialog._username_profile_button.get_visible()
    dialog._on_login_profile_snapshot(SNAPSHOT)
    assert dialog._username_profile_button.get_visible()


def _dimmed(row):
    return row.get_delegate().get_parent().has_css_class("dim-label")


def test_picking_a_profile_links_it_and_greys_out_the_username(gtk):
    dialog = _dialog(gtk)
    dialog._on_login_profile_snapshot(SNAPSHOT)

    _pick(dialog, "Deploy")

    assert dialog.login_profile_row.get_selected() == 1
    assert dialog.username_row.get_text() == "deploy"
    assert not dialog.username_row.get_editable()
    assert dialog.username_row.get_title() == "Username (using a login profile)"
    # The text is greyed out; the picker button stays usable.
    assert _dimmed(dialog.username_row)
    assert dialog._username_profile_button.is_sensitive()
    assert not dialog._username_profile_button.has_css_class("dim-label")
    # A profile applies only what it sets: this one sets a username, so the
    # authentication rows stay the connection's own.
    assert dialog.auth_group.get_sensitive()
    assert dialog.collect_login_profile_change()[1] == A


def test_an_inherited_username_is_not_adopted_or_dimmed_twice(gtk):
    dialog = _dialog(gtk)
    dialog.username_row.add_css_class("dim-label")  # shown as inherited
    adopted = []
    dialog.username_row.connect(
        "changed",
        lambda _r: None if dialog._applying_inherited_value else adopted.append(1),
    )
    dialog._on_login_profile_snapshot(SNAPSHOT)

    _pick(dialog, "Deploy")
    assert not _dimmed(dialog.username_row)  # the row itself is already dim
    _pick(dialog, "Don't use a profile")

    assert dialog.username_row.get_text() == "alice"
    assert adopted == []


def test_switching_profiles_then_back_restores_the_own_username(gtk):
    dialog = _dialog(gtk)
    dialog._on_login_profile_snapshot(SNAPSHOT)

    _pick(dialog, "Deploy")
    assert dialog.username_row.get_text() == "deploy"
    # A profile without a username leaves the connection's own in place,
    # editable: it applies only what it sets.
    _pick(dialog, "Anon")
    assert dialog.username_row.get_text() == "alice"
    assert dialog.username_row.get_editable()
    assert dialog.username_row.get_title() == "Username"
    assert dialog.collect_login_profile_change()[1] == B
    _pick(dialog, "Don't use a profile")

    assert dialog.username_row.get_text() == "alice"
    assert dialog.username_row.get_editable()
    assert dialog.username_row.get_title() == "Username"
    assert not _dimmed(dialog.username_row)
    assert dialog.auth_group.get_sensitive()
    assert dialog.collect_login_profile_change() is None


def test_both_buttons_use_the_bundled_profile_icon(gtk):
    from gi.repository import Gio, Gtk

    dialog = _dialog(gtk)
    images = [
        dialog._username_profile_button.get_child(),
        dialog.login_profile_manage_button.get_child(),
    ]
    for image in images:
        assert isinstance(image, Gtk.Image)
        gicon = image.get_gicon()
        # The bundled file, or its name once the bundled icons are a theme
        # (the app writes that theme at start).
        if isinstance(gicon, Gio.ThemedIcon):
            assert gicon.get_names()[0] == "system-users-symbolic"
        else:
            assert isinstance(gicon, Gio.FileIcon)
            assert gicon.get_file().get_uri().endswith("/actions/system-users-symbolic.svg")


def test_manage_opens_the_profiles_window_over_the_dialog_and_reloads_on_close(gtk):
    Adw, Gtk = gtk
    dialog = _dialog(gtk)
    opened = []
    profiles_window = Gtk.Window()
    profiles_window.present()

    class Parent:
        def show_login_profiles_window(self, transient_for=None):
            opened.append(transient_for)
            return profiles_window

    dialog.parent_window = Parent()
    reloads = []
    dialog.start_login_profile_load = lambda: reloads.append(1)
    assert dialog.login_profile_manage_button.get_tooltip_text() == "Manage Profiles…"

    dialog.login_profile_manage_button.emit("clicked")
    dialog.login_profile_manage_button.emit("clicked")  # already open
    assert opened == [dialog, dialog]

    profiles_window.close()
    assert reloads == [1]


def test_status_page_paintable_comes_from_the_bundled_icon(gtk):
    from sshpilot.icon_utils import new_paintable_from_icon_name

    paintable = new_paintable_from_icon_name("system-users-symbolic", 128)
    assert paintable.get_file().get_uri().endswith("/actions/system-users-symbolic.svg")


class _FakeController:
    def __init__(self, snapshot):
        self.snapshot = snapshot

    def refresh(self):
        return SNAPSHOT


def _pump_until(predicate, timeout=2.0):
    from gi.repository import GLib

    loop = GLib.MainLoop()

    def _check():
        if predicate():
            loop.quit()
            return False
        return True

    GLib.timeout_add(20, _check)
    GLib.timeout_add(int(timeout * 1000), lambda: (loop.quit(), False)[1])
    loop.run()
    return predicate()


def test_profiles_window_never_opens_on_the_empty_page(gtk):
    Adw, Gtk = gtk
    from sshpilot.login_profile_dialogs import LoginProfilesWindow

    # No cached profiles yet: blank until the refresh lands, then the list.
    window = LoginProfilesWindow(Gtk.Window(), _FakeController(None))
    assert window._stack.get_visible_child_name() == "loading"
    assert _pump_until(lambda: window._stack.get_visible_child_name() == "list")

    # Cached profiles: the list straight away.
    window = LoginProfilesWindow(Gtk.Window(), _FakeController(SNAPSHOT))
    assert window._stack.get_visible_child_name() == "list"
    _pump_until(lambda: False, timeout=0.3)  # let the background refresh land


def _dialog_with_groups(gtk, *, editing=False):
    """A dialog with the Group row: "No group", Production (profile Deploy)
    and Staging (no profile)."""
    import types

    Adw, Gtk = gtk
    dialog = _dialog(gtk)
    dialog.is_editing = editing
    dialog.parent_window = types.SimpleNamespace(group_manager=types.SimpleNamespace(
        groups={"prod": {"parent_id": None}, "stage": {"parent_id": None}},
        get_connection_groups=lambda _c: []))
    dialog._group_choices = ["", "prod", "stage"]
    dialog.group_row = Adw.ComboRow(title="Group")
    names = Gtk.StringList()
    for name in ("No group", "Production", "Staging"):
        names.append(name)
    dialog.group_row.set_model(names)
    dialog.group_row.connect(
        "notify::selected", lambda *_a: dialog._on_login_profile_group_changed())
    return dialog


def _shown_choice(dialog):
    return dialog._login_profile_choices[dialog.login_profile_row.get_selected()].label


GROUPED = LoginProfileSnapshot(
    available=True, profiles=SNAPSHOT.profiles,
    group_links=(__import__("sshpilot.api.models.login_profiles", fromlist=["x"])
                 .GroupProfileLink(group_id="prod", profile_id=A),))


def test_a_new_connection_follows_the_group_picked_in_the_dialog(gtk):
    """New Connection read the group only from an existing membership, so a
    connection created in a group with a profile got no "Inherit from group"
    and connected without the group's login."""
    dialog = _dialog_with_groups(gtk)
    dialog.group_row.set_selected(1)                 # Production, before the load
    dialog._on_login_profile_snapshot(GROUPED)
    assert _shown_choice(dialog) == "Inherit from group (Deploy)"

    dialog.group_row.set_selected(2)                 # Staging has no profile
    labels = [c.label for c in dialog._login_profile_choices]
    assert not any(label.startswith("Inherit") for label in labels)
    assert _shown_choice(dialog) == "Don't use a profile"

    dialog.group_row.set_selected(1)                 # back: inherits again
    assert _shown_choice(dialog) == "Inherit from group (Deploy)"


def test_a_profile_picked_by_hand_survives_a_group_change(gtk):
    dialog = _dialog_with_groups(gtk)
    dialog._on_login_profile_snapshot(GROUPED)       # No group
    for i, choice in enumerate(dialog._login_profile_choices):
        if choice.label == "Anon":
            dialog.login_profile_row.set_selected(i)
    dialog.group_row.set_selected(1)
    assert _shown_choice(dialog) == "Anon"


def test_an_edited_connection_is_not_switched_by_a_group_change(gtk):
    """Moving an existing connection keeps its own choice; the group's
    profile is offered, not forced."""
    dialog = _dialog_with_groups(gtk, editing=True)
    dialog.connection = __import__("types").SimpleNamespace(nickname="app09")
    dialog._on_login_profile_snapshot(GROUPED)
    assert _shown_choice(dialog) == "Don't use a profile"
    dialog.group_row.set_selected(1)
    assert "Inherit from group (Deploy)" in [c.label for c in dialog._login_profile_choices]
    assert _shown_choice(dialog) == "Don't use a profile"
