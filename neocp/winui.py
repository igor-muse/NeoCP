"""Minimal Windows UI helpers (ctypes only) for the few Cubase buttons that no key command reaches.

Cubase draws its own widgets, so they cannot be pressed through UI Automation or window messages; the only
way is a real mouse click. Every click here is checked first: the point must belong to the expected window,
otherwise nothing is clicked. The mouse cursor is put back where it was.
"""
from __future__ import annotations

import os
import sys
import time
from typing import List, Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:  # pragma: no cover - exercised on Windows only
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("pad", ctypes.c_byte * 32)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.WindowFromPoint.argtypes = [_POINT]
    _user32.WindowFromPoint.restype = wintypes.HWND
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAncestor.restype = wintypes.HWND
    _user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    _user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    _user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    _user32.GetDpiForWindow.restype = wintypes.UINT
    _user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    _user32.IsWindowEnabled.restype = wintypes.BOOL

    _GA_ROOT = 2
    _INPUT_MOUSE = 0
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)


def _process_image(pid: int) -> str:
    h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _kernel32.CloseHandle(h)


def _is_host(image: str) -> bool:
    name = os.path.basename(image).lower()
    return name.startswith("cubase") or name.startswith("nuendo")


def host_windows() -> List[Tuple[int, str]]:
    """Visible top-level windows of Cubase/Nuendo: [(hwnd, title)]."""
    if not IS_WINDOWS:
        return []
    found: List[Tuple[int, str]] = []
    images: dict = {}

    def cb(hwnd, _l):
        if not _user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in images:
            images[pid.value] = _is_host(_process_image(pid.value))
        if images[pid.value]:
            n = _user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            _user32.GetWindowTextW(hwnd, buf, n + 1)
            found.append((int(hwnd), buf.value))
        return True

    _user32.EnumWindows(_WNDENUMPROC(cb), 0)
    return found


def find_host_window(title: str) -> Optional[int]:
    for hwnd, t in host_windows():
        if t == title:
            return hwnd
    return None


def wait_host_window(title: str, present: bool = True, timeout: float = 5.0) -> Optional[int]:
    """Wait until a host window with this title appears (present=True) or disappears."""
    deadline = time.monotonic() + timeout
    while True:
        hwnd = find_host_window(title)
        if (hwnd is not None) == present:
            return hwnd
        if time.monotonic() >= deadline:
            return hwnd
        time.sleep(0.2)


def activate(hwnd: int, timeout: float = 1.5) -> bool:
    """Bring a window to the foreground (a click on an inactive Cubase window only activates it)."""
    if not IS_WINDOWS:
        return False
    if int(_user32.GetForegroundWindow() or 0) == int(hwnd):
        return True
    # Windows lets a background process take the foreground right after a key event; ALT is harmless here.
    _user32.keybd_event(0x12, 0, 0, 0)
    _user32.keybd_event(0x12, 0, 2, 0)
    _user32.SetForegroundWindow(hwnd)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if int(_user32.GetForegroundWindow() or 0) == int(hwnd):
            return True
        time.sleep(0.05)
    return False


def click_from_bottom_right(hwnd: int, dx96: float, dy96: float) -> None:
    """Left-click the point dx96/dy96 (in 96-dpi units) left of/above the window's bottom-right corner.
    Raises RuntimeError without clicking if that point is not on this window (covered or off-screen)."""
    if not IS_WINDOWS:
        raise RuntimeError("clicking Cubase buttons is only implemented on Windows")
    activate(hwnd)
    old_ctx = _user32.SetThreadDpiAwarenessContext(_PER_MONITOR_AWARE_V2)
    try:
        rect = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise RuntimeError("the window is gone")
        scale = (_user32.GetDpiForWindow(hwnd) or 96) / 96.0
        pt = _POINT(int(round(rect.right - dx96 * scale)), int(round(rect.bottom - dy96 * scale)))
        hit = _user32.WindowFromPoint(pt)
        if not hit or int(_user32.GetAncestor(hit, _GA_ROOT) or 0) != int(hwnd):
            raise RuntimeError("the button is covered by another window or off-screen")
        old = _POINT()
        _user32.GetCursorPos(ctypes.byref(old))
        _user32.SetCursorPos(pt.x, pt.y)
        time.sleep(0.05)
        for flag in (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP):
            inp = _INPUT(type=_INPUT_MOUSE)
            inp.u.mi = _MOUSEINPUT(0, 0, 0, flag, 0, 0)
            _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
            time.sleep(0.06)
        _user32.SetCursorPos(old.x, old.y)
    finally:
        if old_ctx:
            _user32.SetThreadDpiAwarenessContext(old_ctx)


_WM_CLOSE = 0x0010


class WindowStillOpen(RuntimeError):
    """A Cubase window that NeoCP closed is still open (it may hold the keyboard focus or a modal state)."""

    def __init__(self, titles: List[str]):
        super().__init__(f"Cubase window(s) {titles} did not close: close them in Cubase (Cancel)")
        self.titles = titles


def watch_supported() -> bool:
    """Whether NeoCP can see Cubase's windows (dialogs, editors) on this system."""
    return IS_WINDOWS


def close_host_windows(prefixes: Tuple[str, ...], settle: float = 0.4) -> List[str]:
    """Close Cubase windows whose title starts with one of prefixes (WM_CLOSE, which Cubase honours for its
    editor windows and treats as Cancel in its dialogs). Returns the titles closed; a window still open 2 s
    later raises WindowStillOpen. Used for the Crossfade/Fade editors that Audio > Crossfade opens when the
    range already holds a crossfade (the editor takes the keyboard focus and Cubase then ignores the following
    key commands) and for the Lock Event Attributes dialog."""
    if not IS_WINDOWS:
        return []
    time.sleep(settle)
    closed = []
    for hwnd, title in host_windows():
        if title.startswith(prefixes):
            _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            closed.append(title)
    if closed:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and any(t.startswith(prefixes) for _h, t in host_windows()):
            time.sleep(0.1)
        left = [t for _h, t in host_windows() if t.startswith(prefixes)]
        if left:
            raise WindowStillOpen(left)
    return closed


def project_window_state() -> dict:
    """The Project window as Windows reports it: found, enabled (False while a modal dialog of Cubase is open)
    and foreground (it receives the key commands). Values are None where they cannot be read."""
    if not IS_WINDOWS:
        return {"found": None, "enabled": None, "foreground": None}
    for hwnd, title in host_windows():
        if title.lower().startswith(("cubase", "nuendo")) and "project" in title.lower():
            return {"found": True, "enabled": bool(_user32.IsWindowEnabled(hwnd)),
                    "foreground": int(_user32.GetForegroundWindow() or 0) == int(hwnd)}
    return {"found": False, "enabled": None, "foreground": None}


def activate_project() -> bool:
    """Give the keyboard focus back to the Project window."""
    for hwnd, title in host_windows():
        if title.lower().startswith(("cubase", "nuendo")) and "project" in title.lower():
            return activate(hwnd)
    return False
