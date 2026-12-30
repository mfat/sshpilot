"""What a physical key types in the user's Latin keyboard layout, on macOS.

GTK's macOS keymap holds the active layout only, so under Persian or Russian
it cannot say which key is "v" (GH #1497). macOS itself remembers the Latin
layout the user last used, and the key is looked up there.

Call from the main thread: Text Input Sources requires it.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import sys
from typing import Optional

logger = logging.getLogger(__name__)

_CARBON = "/System/Library/Frameworks/Carbon.framework/Carbon"
_CORE_FOUNDATION = (
    "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
)
_KEY_ACTION_DISPLAY = 3  # kUCKeyActionDisplay
_NO_DEAD_KEYS = 1  # kUCKeyTranslateNoDeadKeysMask
_KEYCODES = 128


@functools.lru_cache(maxsize=1)
def _libraries():
    carbon = ctypes.CDLL(_CARBON)
    core = ctypes.CDLL(_CORE_FOUNDATION)

    carbon.TISCopyCurrentASCIICapableKeyboardLayoutInputSource.argtypes = []
    carbon.TISCopyCurrentASCIICapableKeyboardLayoutInputSource.restype = ctypes.c_void_p
    carbon.TISGetInputSourceProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    carbon.TISGetInputSourceProperty.restype = ctypes.c_void_p
    carbon.LMGetKbdType.argtypes = []
    carbon.LMGetKbdType.restype = ctypes.c_uint8
    carbon.UCKeyTranslate.argtypes = [
        ctypes.c_void_p,  # keyLayoutPtr
        ctypes.c_uint16,  # virtualKeyCode
        ctypes.c_uint16,  # keyAction
        ctypes.c_uint32,  # modifierKeyState
        ctypes.c_uint32,  # keyboardType
        ctypes.c_uint32,  # keyTranslateOptions
        ctypes.POINTER(ctypes.c_uint32),  # deadKeyState
        ctypes.c_ulong,  # maxStringLength
        ctypes.POINTER(ctypes.c_ulong),  # actualStringLength
        ctypes.POINTER(ctypes.c_uint16),  # unicodeString
    ]
    carbon.UCKeyTranslate.restype = ctypes.c_int32

    core.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
    core.CFDataGetBytePtr.restype = ctypes.c_void_p
    core.CFRelease.argtypes = [ctypes.c_void_p]
    core.CFRelease.restype = None

    layout_data = ctypes.c_void_p.in_dll(carbon, "kTISPropertyUnicodeKeyLayoutData")
    return carbon, core, layout_data


def latin_character(keycode: int) -> Optional[str]:
    """The unshifted ASCII character *keycode* types in the Latin layout.

    None off macOS, for keys that type nothing printable, and on any failure.
    """
    if sys.platform != "darwin" or not 0 <= keycode < _KEYCODES:
        return None
    try:
        carbon, core, layout_data = _libraries()
        source = carbon.TISCopyCurrentASCIICapableKeyboardLayoutInputSource()
        if not source:
            return None
        try:
            # Borrowed from the source, so it is read before the release.
            data = carbon.TISGetInputSourceProperty(source, layout_data)
            layout = core.CFDataGetBytePtr(data) if data else None
            if not layout:
                return None
            dead_state = ctypes.c_uint32(0)
            length = ctypes.c_ulong(0)
            text = (ctypes.c_uint16 * 4)()
            status = carbon.UCKeyTranslate(
                layout, keycode, _KEY_ACTION_DISPLAY, 0, carbon.LMGetKbdType(),
                _NO_DEAD_KEYS, ctypes.byref(dead_state), len(text),
                ctypes.byref(length), text,
            )
        finally:
            core.CFRelease(source)
    except Exception:
        logger.debug("Could not read the Latin keyboard layout", exc_info=True)
        return None
    if status != 0 or length.value != 1 or not 0x20 < text[0] < 0x7F:
        return None
    return chr(text[0])


__all__ = ["latin_character"]
