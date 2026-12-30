#!/usr/bin/env python3
"""Check Cmd+V in a terminal under the Persian layout on a real Mac (GH #1497).

Selects the Persian input source, sends real key events to a real VTE terminal
through GTK's macOS backend, and restores the previous input source. The events
go into this process's own queue, so no accessibility permission is needed.

Needs PyObjC (Cocoa) and Homebrew's GTK, VTE and PyGObject.
"""

from __future__ import annotations

import ctypes
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Vte", "3.91")

import AppKit
import objc
from gi.repository import GLib, Gtk, Vte

from sshpilot import shortcut_utils
from sshpilot.terminal import TerminalWidget

PERSIAN = "com.apple.keylayout.Persian"
KEY_V = 9
COMMAND = AppKit.NSEventModifierFlagCommand

_carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
_carbon.TISCreateInputSourceList.argtypes = [ctypes.c_void_p, ctypes.c_bool]
_carbon.TISCreateInputSourceList.restype = ctypes.c_void_p
_carbon.TISCopyCurrentKeyboardInputSource.argtypes = []
_carbon.TISCopyCurrentKeyboardInputSource.restype = ctypes.c_void_p
for _name in ("TISEnableInputSource", "TISSelectInputSource"):
    getattr(_carbon, _name).argtypes = [ctypes.c_void_p]
    getattr(_carbon, _name).restype = ctypes.c_int32


def pump(seconds: float) -> None:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not context.iteration(False):
            time.sleep(0.005)


def input_source(identifier: str) -> int:
    key = objc.objc_object(
        c_void_p=ctypes.c_void_p.in_dll(_carbon, "kTISPropertyInputSourceID").value)
    wanted = AppKit.NSDictionary.dictionaryWithObject_forKey_(identifier, key)
    found = _carbon.TISCreateInputSourceList(objc.pyobjc_id(wanted), True)
    sources = objc.objc_object(c_void_p=found) if found else []
    if not len(sources):
        raise SystemExit(f"FAIL: this Mac has no input source {identifier}")
    return objc.pyobjc_id(sources[0])


def select(source: int) -> None:
    for call in (_carbon.TISEnableInputSource, _carbon.TISSelectInputSource):
        status = call(source)
        if status:
            raise SystemExit(f"FAIL: could not switch the input source ({status})")
    pump(1.5)  # GTK hears about the change through a notification


def press(app, characters: str, flags: int = 0) -> None:
    windows = [w for w in app.windows() if w.isVisible()]
    window = app.keyWindow() or windows[0]
    for kind in (AppKit.NSEventTypeKeyDown, AppKit.NSEventTypeKeyUp):
        event = AppKit.NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(  # noqa: E501
            kind, (0, 0), flags, AppKit.NSProcessInfo.processInfo().systemUptime(),
            window.windowNumber(), None, characters, characters, False, KEY_V)
        app.postEvent_atStart_(event, False)
        pump(0.1)
    pump(0.4)


def main() -> int:
    Gtk.init()
    typed: list[str] = []
    pasted: list[bool] = []

    terminal = Vte.Terminal()
    terminal.connect("commit", lambda _t, text, _n: typed.append(text))
    # The app's own key handler, on a terminal without the rest of the app.
    owner = SimpleNamespace(
        _latin_fallback_bindings=[("<Meta>v", lambda *_: pasted.append(True))],
        controller_host=lambda: terminal,
    )
    keys = Gtk.EventControllerKey()
    keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    keys.connect(
        "key-pressed",
        lambda *args: TerminalWidget._on_latin_fallback_key(owner, *args))
    terminal.add_controller(keys)

    window = Gtk.Window(title="sshpilot-keyboard-layout")
    window.set_default_size(500, 300)
    window.set_child(terminal)
    window.present()
    app = AppKit.NSApplication.sharedApplication()
    app.activateIgnoringOtherApps_(True)
    pump(2)
    terminal.grab_focus()

    results: list[tuple[str, bool, str]] = []

    def check(name: str, typed_right, wanted_pastes: int, flags: int = 0) -> None:
        typed.clear()
        pasted.clear()
        press(app, "ر", flags)
        got = f"typed {''.join(typed)!r}, pasted {len(pasted)}"
        good = typed_right("".join(typed)) and len(pasted) == wanted_pastes
        results.append((name, good, got))

    before = _carbon.TISCopyCurrentKeyboardInputSource()
    lookup = shortcut_utils.latin_character
    try:
        select(input_source(PERSIAN))
        # Proves the layout is active and that keys arrive at all.
        check("V alone types Persian", lambda text: text == "ر", 0)
        shortcut_utils.latin_character = lambda _keycode: None
        # Any one Persian letter is the bug: with Cmd held a Mac gave "د".
        check(
            "without the fix, Cmd+V types a Persian letter",
            lambda text: len(text) == 1 and "\u0600" <= text <= "\u06ff", 0, COMMAND)
        shortcut_utils.latin_character = lookup
        check("Cmd+V pastes", lambda text: text == "", 1, COMMAND)
    finally:
        shortcut_utils.latin_character = lookup
        _carbon.TISSelectInputSource(before)
        window.destroy()

    for name, good, got in results:
        print(f"{'PASS' if good else 'FAIL'}: {name} ({got})")
    return 0 if all(good for _name, good, _got in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
