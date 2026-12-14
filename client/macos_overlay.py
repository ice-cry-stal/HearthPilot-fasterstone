"""Style the process's own Tk windows and read the overlay hotkeys on macOS."""

import ctypes
from functools import lru_cache
import sys


MAC_VK_F8 = 100
MAC_VK_F9 = 101


@lru_cache(maxsize=1)
def _appkit_runtime():
    appkit = ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ptr = ctypes.c_void_p
    objc.objc_getClass.argtypes = (ctypes.c_char_p,)
    objc.objc_getClass.restype = ptr
    objc.sel_registerName.argtypes = (ctypes.c_char_p,)
    objc.sel_registerName.restype = ptr
    address = ctypes.cast(objc.objc_msgSend, ptr).value
    return appkit, objc, address


def _own_windows(*, configure=False, passthrough=False):
    if sys.platform != "darwin":
        return False
    try:
        _, objc, address = _appkit_runtime()
    except OSError:
        return False

    ptr = ctypes.c_void_p
    nsbool = ctypes.c_bool
    nsuint = ctypes.c_ulong

    def sender(result, *args):
        # A fixed signature keeps Objective-C calls safe on arm64.
        return ctypes.CFUNCTYPE(result, ptr, ptr, *args)(address)

    selector = objc.sel_registerName
    get = sender(ptr)
    app_class = objc.objc_getClass(b"NSApplication")
    app = get(app_class, selector(b"sharedApplication"))
    windows = get(app, selector(b"windows"))
    if not windows:
        return False

    if configure:
        sender(nsbool, ctypes.c_long)(app, selector(b"setActivationPolicy:"), 1)

    count = sender(nsuint)(windows, selector(b"count"))
    window_at = sender(ptr, nsuint)
    set_bool = sender(None, nsbool)
    for index in range(count):
        window = window_at(windows, selector(b"objectAtIndex:"), index)
        if configure:
            # CanJoinAllSpaces | FullScreenAuxiliary.
            sender(None, nsuint)(window, selector(b"setCollectionBehavior:"), 1 | (1 << 8))
            sender(None, ctypes.c_long)(window, selector(b"setLevel:"), 1000)
            set_bool(window, selector(b"setHidesOnDeactivate:"), False)
            sender(None)(window, selector(b"orderFrontRegardless"))
        else:
            set_bool(window, selector(b"setIgnoresMouseEvents:"), passthrough)
    return count > 0


def configure_macos_overlay_window():
    """Keep the Tk overlay visible across Spaces and when unfocused."""
    return _own_windows(configure=True)


def set_macos_overlay_passthrough(enabled):
    """Toggle mouse passthrough on the process's own windows."""
    return _own_windows(passthrough=bool(enabled))


@lru_cache(maxsize=1)
def _key_reader():
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    read = cg.CGEventSourceKeyState
    read.argtypes = (ctypes.c_int32, ctypes.c_uint16)
    read.restype = ctypes.c_bool
    return read


def macos_key_down(keycode):
    """Read the current F8 or F9 state without installing a global event handler."""
    if sys.platform != "darwin" or keycode not in (MAC_VK_F8, MAC_VK_F9):
        return False
    try:
        return bool(_key_reader()(0, keycode))  # Combined session state.
    except OSError:
        return False
