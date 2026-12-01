"""Win32 SendInput keyboard/mouse injection and privilege elevation helpers.

Mouse input must remain available alongside synthetic touch:
- Clicking "Start Operation" on the squad screen requires real Win32 mouse input.
- Parking the cursor away from hovered UI elements (`_park_cursor`) uses `set_cursor`.
"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
from ctypes import wintypes

from .timing import hybrid_sleep

logger = logging.getLogger(__name__)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_KEYUP = 0x0002

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


_user32: ctypes.WinDLL | None = None


def _get_user32() -> ctypes.WinDLL:
    global _user32
    if _user32 is None:
        if sys.platform != "win32":
            raise RuntimeError("Win32 SendInput is only supported on Windows")
        dll = ctypes.WinDLL("user32", use_last_error=True)
        dll.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        dll.SendInput.restype = wintypes.UINT
        dll.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        dll.SetCursorPos.restype = wintypes.BOOL
        dll.GetSystemMetrics.argtypes = [ctypes.c_int]
        dll.GetSystemMetrics.restype = ctypes.c_int
        dll.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
        dll.MapVirtualKeyW.restype = wintypes.UINT
        _user32 = dll
    return _user32


def screen_to_abs_coords(
    screen_x: int,
    screen_y: int,
    *,
    width: int,
    height: int,
    origin_x: int = 0,
    origin_y: int = 0,
) -> tuple[int, int]:
    """Convert physical screen coordinates to SendInput [0, 65535] normalized space.

    Works for both primary-monitor (`origin=(0, 0)`, `SM_CXSCREEN/SM_CYSCREEN`) and
    multi-monitor virtual desktop (`SM_XVIRTUALSCREEN`, `SM_YVIRTUALSCREEN`,
    `SM_CXVIRTUALSCREEN`, `SM_CYVIRTUALSCREEN`).
    """
    denom_x = max(1, int(width) - 1)
    denom_y = max(1, int(height) - 1)
    nx = int(round((int(screen_x) - int(origin_x)) * 65535 / denom_x))
    ny = int(round((int(screen_y) - int(origin_y)) * 65535 / denom_y))
    nx = max(0, min(65535, nx))
    ny = max(0, min(65535, ny))
    return nx, ny


def _send(*inputs: INPUT) -> int:
    user32 = _get_user32()
    array = (INPUT * len(inputs))(*inputs)
    return int(user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT)))


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    item = INPUT()
    item.type = INPUT_MOUSE
    item.u.mi = MOUSEINPUT(dx, dy, data, flags, 0, 0)
    return item


def _keybd_input(vk: int, scan: int, flags: int = 0) -> INPUT:
    item = INPUT()
    item.type = INPUT_KEYBOARD
    item.u.ki = KEYBDINPUT(int(vk), int(scan), int(flags), 0, 0)
    return item


def set_cursor(x: int, y: int) -> None:
    """Move the cursor directly via ``SetCursorPos`` in physical screen pixels."""
    _get_user32().SetCursorPos(int(x), int(y))


def mouse_down(button: str = "left", *, after_s: float = 0.02) -> None:
    if button == "left":
        flags = MOUSEEVENTF_LEFTDOWN
    elif button == "right":
        flags = MOUSEEVENTF_RIGHTDOWN
    else:
        raise ValueError(f"Unsupported mouse button: {button!r}")
    _send(_mouse_input(flags))
    hybrid_sleep(after_s)


def mouse_up(button: str = "left", *, after_s: float = 0.02) -> None:
    if button == "left":
        flags = MOUSEEVENTF_LEFTUP
    elif button == "right":
        flags = MOUSEEVENTF_RIGHTUP
    else:
        raise ValueError(f"Unsupported mouse button: {button!r}")
    _send(_mouse_input(flags))
    hybrid_sleep(after_s)


def mouse_move_abs(
    screen_x: int,
    screen_y: int,
    *,
    virtual_desktop: bool = True,
) -> None:
    """Move the cursor using absolute ``SendInput`` coordinates.

    Uses the virtual desktop metrics (`MOUSEEVENTF_VIRTUALDESK`) by default so
    multi-monitor high-DPI setups (including negative monitor origins) map cleanly.
    """
    user32 = _get_user32()
    flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
    if virtual_desktop:
        vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        if vw > 0 and vh > 0:
            nx, ny = screen_to_abs_coords(
                screen_x,
                screen_y,
                width=vw,
                height=vh,
                origin_x=vx,
                origin_y=vy,
            )
            flags |= MOUSEEVENTF_VIRTUALDESK
            _send(_mouse_input(flags, nx, ny))
            return

    sw = int(user32.GetSystemMetrics(SM_CXSCREEN))
    sh = int(user32.GetSystemMetrics(SM_CYSCREEN))
    nx, ny = screen_to_abs_coords(screen_x, screen_y, width=sw, height=sh)
    _send(_mouse_input(flags, nx, ny))


def mouse_click(
    x: int,
    y: int,
    button: str = "left",
    *,
    move_delay_s: float = 0.06,
    hold_s: float = 0.05,
) -> None:
    """Move cursor to ``(x, y)`` and perform a Win32 mouse click."""
    set_cursor(x, y)
    hybrid_sleep(move_delay_s)
    mouse_down(button)
    hybrid_sleep(hold_s)
    mouse_up(button)


def key_down(vk: int) -> None:
    user32 = _get_user32()
    scan = int(user32.MapVirtualKeyW(int(vk), 0))
    _send(_keybd_input(vk, scan, 0))


def key_up(vk: int) -> None:
    user32 = _get_user32()
    scan = int(user32.MapVirtualKeyW(int(vk), 0))
    _send(_keybd_input(vk, scan, KEYEVENTF_KEYUP))


def press_key(vk: int, *, hold_s: float = 0.03, after_s: float = 0.05) -> None:
    """Press and release a virtual key code with hybrid timing."""
    key_down(vk)
    hybrid_sleep(hold_s)
    key_up(vk)
    hybrid_sleep(after_s)


def is_admin() -> bool:
    """Return ``True`` if the current process runs with Administrator privileges."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        logger.debug("IsUserAnAdmin check failed", exc_info=True)
        return False


def relaunch_as_admin(
    args: list[str] | None = None,
    *,
    cwd: str | None = None,
) -> bool:
    """Request UAC elevation by relaunching the current executable via ``runas``.

    Returns ``True`` if the elevated child process launch was accepted (caller should
    exit shortly after), ``False`` if cancelled or failed.
    """
    if sys.platform != "win32":
        return False
    if args is None:
        if getattr(sys, "frozen", False):
            argv = list(sys.argv[1:])
        elif sys.argv:
            argv = [os.path.abspath(sys.argv[0]), *sys.argv[1:]]
        else:
            argv = []
    else:
        argv = [str(a) for a in args]

    params = subprocess.list2cmdline(argv)
    work_dir = cwd if cwd is not None else os.getcwd()
    try:
        shell32 = ctypes.windll.shell32
        rc = int(shell32.ShellExecuteW(None, "runas", sys.executable, params, work_dir, 1))
        return rc > 32
    except Exception:
        logger.warning("Failed to relaunch as administrator", exc_info=True)
        return False
