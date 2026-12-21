# Header bar context buttons

The main window's header bar carries buttons that belong to **what is on
screen**, not to the window: the transfer pie and the one/two pane switch for
a Files tab, Command Snippets and the terminal colours for a terminal. They
appear with the tab (or view) they serve and leave with it. This page is how
they work and what to do when a new kind of tab or view needs one.

## The two conditions

A context button shows only when both hold:

1. **The user allows it** (a preference). Each button has a
   `ui.headerbar_show_*` setting, a switch in Settings ▸ Interface ▸ Header Bar
   Buttons and a check in the View menu.
2. **The context wants it** (runtime). The tab in front is of the right
   kind, or (for transfers) something elsewhere needs attention.

`MainWindow.update_headerbar_buttons()` (`window.py`) applies the preferences
first, then the context, so a preference refresh can never bring a button
back onto a tab where it does not belong.

## "The tab in front": `_shown_tab_page()`

`WindowTabsMixin._shown_tab_page()` (`window_tabs.py`) is the selected tab
**while the tabs are on screen**, and `None` while another rail view
(Configuration, EasyEnv, any plugin's) covers them. Every context decision
starts from it, never from `tab_view.get_selected_page()` directly: the tab
stays selected underneath another view, and its buttons must not show there.

A split tab can hold several panels of one kind (a Files panel per
terminal). `_active_file_manager(candidates)` picks the one the user is in:
the one holding the keyboard focus, else the one beside the focused terminal,
else the last one used. Header buttons that act on "the panel in use" call
`set_focus_on_click(False)`, so clicking them does not move the focus away
from that panel.

## One refresh entry point

`_update_command_snippets_button_visibility()` (`window_tabs.py`) refreshes
**all** context buttons, despite its name: Command Snippets itself, then the
terminal colours (`_update_terminal_theme_button_visibility`) and the
transfer pie with the pane switch (`update_transfers_header_button`, which
also calls `update_layout_header_switch`). It is called whenever the context
can change:

| When | Where |
| --- | --- |
| a tab is attached, detached or selected | `window_tabs.py` (`on_tab_attached`, `on_tab_detached`, `on_tab_selected`) |
| another rail view is shown or the tabs come back | `sidebar_views.show_view` |
| preferences change | `update_headerbar_buttons` (`window.py`) |
| the tab view is shown, the layout changes | `window.py` |

A tab whose own state changes the buttons (a transfer starts or fails) calls
the window back itself: `FileManagerWindow._tell_header_about_transfers()`
calls `update_transfers_header_button()` on its root window, and only when
the overall state changes (running / failed / idle), not on every progress
tick, because the update walks every tab's widgets.

## Two kinds of context button

**A window-owned button** is created once in the window and only shown or
hidden: Command Snippets (`_cmd_blocks_toggle_btn`), Broadcast Command
(`_broadcast_toggle_btn`, on any tab while some tab has an SSH terminal), terminal colours
(`_terminal_theme_menu_button`), the pane switch (`_headerbar_layout_box`).
Its updater decides visibility from `_shown_tab_page()` and acts on the tab
in front when clicked.

**A tab-owned widget in a slot** belongs to the tab and is *moved* into the
header while it applies. The transfer pie is one: each file manager owns its
`TransferIndicator` (its list, its rows); the window keeps an empty box,
`_headerbar_transfers_slot`, and `update_transfers_header_button` moves the
right file manager's pie into it (the tab in front, or on other tabs one whose
transfer runs or failed). The tab hands the widget over through a method
(`FileManagerWindow.transfer_indicator_widget()`), which also takes it out of
the tab's own header bar. A file manager in a window of its own keeps the pie
in that window's header bar. Use a slot when the control carries state of its
own that must survive switching tabs (a popover list, progress); use a
window-owned button when it only triggers an action on the tab in front.

## Spacing

`_headerbar_end_box` has no spacing: its buttons are flat and their padding
separates them. A **boxed** control (a linked pair such as the pane switch)
needs `set_margin_start(6)` and `set_margin_end(6)`, or it touches its
neighbours whenever they fill (a pressed or pulsing button).

## Adding a context button for a new kind of tab

1. Create it in `MainWindow` (`window.py`, beside the others in the header
   bar setup), hidden (`set_visible(False)`), and append it to
   `_headerbar_end_box` in the order it should appear. Initialise its
   attribute to `None` in `__init__` with the others.
2. Preference: add `headerbar_show_<name>` to `ui` in
   `core/settings/defaults.py`; a row to `HEADERBAR_VISIBILITY_ACTIONS`
   (`actions.py`, the View menu); a switch in
   `preferences.py` (`_add_headerbar_switch`); and the attribute to the
   mapping in `update_headerbar_buttons` (`window.py`).
3. Context: write `_update_<name>_button_visibility()` in `window_tabs.py`
   that reads the preference and decides from `_shown_tab_page()`, and call
   it from `_update_command_snippets_button_visibility()` so every refresh
   above reaches it.
4. If the tab's own state changes the button, call the window back when that
   state changes (not on every tick), as the file manager does.
5. Text: the button's tooltip and accessible label, the View menu label and
   the Settings switch are user-visible; translate them
   (`docs/development/localization.md`).
6. Tests: the header tests in `tests/test_file_manager_redesign.py` drive the
   updaters with stand-in tabs (`_header`, `_Slot`), including "another view
   covers the tabs"; `tests/gui/test_transfer_pie_in_header.py` checks the real
   window.

## Rail views

A rail view (`sidebar_views.py`; plugins through `RailView`, see
`docs/PLUGIN_SDK.md`) does not use context buttons. Showing it hides the tab
buttons through `show_view`, and its own buttons go in `RailView(header=...)`,
which shares the title row while the view is shown.

## Known gaps

- There is no registration API: a new context button means editing
  `window.py`, `window_tabs.py`, `actions.py`, `preferences.py` and the
  defaults, as above. Plugins cannot add one to a tab of theirs.
- The refresh entry point is named after one of its buttons
  (`_update_command_snippets_button_visibility`).
