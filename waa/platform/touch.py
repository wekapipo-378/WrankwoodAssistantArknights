"""Synthetic touch input device backed by Windows Pointer Injection API.

Arknights PC ignores standard mouse drag for operator deployment; synthetic touch
events (`CreateSyntheticPointerDevice` / `InjectSyntheticPointerInput`) are required.
Coordinates are physical screen pixels.
"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Sequence
from ctypes import wintypes
from types import TracebackType

from .timing import hybrid_sleep

PT_TOUCH = 2
POINTER_FEEDBACK_NONE = 3

POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_CONFIDENCE = 0x00000400
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000

DOWN_FLAGS = (
    POINTER_FLAG_DOWN
    | POINTER_FLAG_INRANGE
    | POINTER_FLAG_INCONTACT
    | POINTER_FLAG_CONFIDENCE
)
UPDATE_FLAGS = (
    POINTER_FLAG_UPDATE
    | POINTER_FLAG_INRANGE
    | POINTER_FLAG_INCONTACT
    | POINTER_FLAG_CONFIDENCE
)
UP_FLAGS = POINTER_FLAG_UP

TOUCH_MASK = 0x1 | 0x2 | 0x4  # CONTACTAREA | ORIENTATION | PRESSURE


class POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerType", wintypes.DWORD),
        ("pointerId", wintypes.UINT),
        ("frameId", wintypes.UINT),
        ("pointerFlags", wintypes.DWORD),
        ("sourceDevice", wintypes.HANDLE),
        ("hwndTarget", wintypes.HWND),
        ("ptPixelLocation", wintypes.POINT),
        ("ptHimetricLocation", wintypes.POINT),
        ("ptPixelLocationRaw", wintypes.POINT),
        ("ptHimetricLocationRaw", wintypes.POINT),
        ("dwTime", wintypes.DWORD),
        ("historyCount", wintypes.UINT),
        ("InputData", wintypes.INT),
        ("dwKeyStates", wintypes.DWORD),
        ("PerformanceCount", ctypes.c_uint64),
        ("ButtonChangeType", wintypes.INT),
    ]


class POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("touchFlags", wintypes.DWORD),
        ("touchMask", wintypes.DWORD),
        ("rcContact", wintypes.RECT),
        ("rcContactRaw", wintypes.RECT),
        ("orientation", wintypes.UINT),
        ("pressure", wintypes.UINT),
    ]


class POINTER_PEN_INFO(ctypes.Structure):
    # Placeholder union branch for POINTER_TYPE_INFO alignment; only touchInfo is used.
    _fields_ = [("raw", ctypes.c_byte * 200)]


class POINTER_TYPE_INFO(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("touchInfo", POINTER_TOUCH_INFO), ("penInfo", POINTER_PEN_INFO)]

    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


_user32: ctypes.WinDLL | None = None


def _get_user32() -> ctypes.WinDLL:
    global _user32
    if _user32 is None:
        if sys.platform != "win32":
            raise RuntimeError("Synthetic touch input is only supported on Windows")
        dll = ctypes.WinDLL("user32", use_last_error=True)
        dll.CreateSyntheticPointerDevice.argtypes = [
            wintypes.DWORD,
            wintypes.ULONG,
            wintypes.DWORD,
        ]
        dll.CreateSyntheticPointerDevice.restype = wintypes.HANDLE
        dll.InjectSyntheticPointerInput.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(POINTER_TYPE_INFO),
            wintypes.UINT,
        ]
        dll.InjectSyntheticPointerInput.restype = wintypes.BOOL
        dll.DestroySyntheticPointerDevice.argtypes = [wintypes.HANDLE]
        dll.DestroySyntheticPointerDevice.restype = None
        _user32 = dll
    return _user32


def build_touch_info(
    screen_x: int,
    screen_y: int,
    flags: int,
    *,
    pointer_id: int = 1,
) -> POINTER_TYPE_INFO:
    """Construct a populated ``POINTER_TYPE_INFO`` structure for a touch contact."""
    ix = int(screen_x)
    iy = int(screen_y)
    info = POINTER_TYPE_INFO()
    info.type = PT_TOUCH
    ti = info.u.touchInfo
    ti.pointerInfo.pointerType = PT_TOUCH
    ti.pointerInfo.pointerId = int(pointer_id)
    ti.pointerInfo.pointerFlags = int(flags)
    ti.pointerInfo.ptPixelLocation.x = ix
    ti.pointerInfo.ptPixelLocation.y = iy
    ti.touchFlags = 0
    ti.touchMask = TOUCH_MASK
    ti.rcContact.left = ix - 2
    ti.rcContact.top = iy - 2
    ti.rcContact.right = ix + 2
    ti.rcContact.bottom = iy + 2
    ti.rcContactRaw = ti.rcContact
    ti.orientation = 90
    ti.pressure = 32000
    return info


class TouchDevice:
    """Managed synthetic pointer touch device."""

    def __init__(self, pointer_id: int = 1, max_contacts: int = 11) -> None:
        self.pointer_id = int(pointer_id)
        self._user32 = _get_user32()
        handle = self._user32.CreateSyntheticPointerDevice(
            PT_TOUCH,
            int(max_contacts),
            POINTER_FEEDBACK_NONE,
        )
        if not handle:
            err = ctypes.get_last_error()
            raise RuntimeError(f"CreateSyntheticPointerDevice failed: {err}")
        self.device: int | None = handle

    def __enter__(self) -> TouchDevice:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self.device:
            handle = self.device
            self.device = None
            self._user32.DestroySyntheticPointerDevice(handle)

    def inject(self, screen_x: int, screen_y: int, flags: int) -> bool:
        if not self.device:
            raise RuntimeError("TouchDevice is closed")
        info = build_touch_info(screen_x, screen_y, flags, pointer_id=self.pointer_id)
        arr = (POINTER_TYPE_INFO * 1)(info)
        ok = self._user32.InjectSyntheticPointerInput(self.device, arr, 1)
        if not ok:
            err = ctypes.get_last_error()
            raise RuntimeError(f"InjectSyntheticPointerInput failed: {err}")
        return True

    def touch_down(self, screen_x: int, screen_y: int) -> None:
        self.inject(screen_x, screen_y, DOWN_FLAGS)

    def touch_move(self, screen_x: int, screen_y: int) -> None:
        self.inject(screen_x, screen_y, UPDATE_FLAGS)

    def touch_up(self, screen_x: int, screen_y: int) -> None:
        self.inject(screen_x, screen_y, UP_FLAGS)

    def click(self, screen_x: int, screen_y: int, hold_ms: int = 50) -> None:
        self.touch_down(screen_x, screen_y)
        hybrid_sleep(max(0.0, hold_ms / 1000.0))
        self.touch_up(screen_x, screen_y)
        hybrid_sleep(0.05)

    def tap(self, screen_x: int, screen_y: int) -> None:
        """Near-instant tap without hold sleep.

        Pause-select sequences may require multiple taps within a single logic frame;
        a 50ms hold would spill across frames.
        """
        self.touch_down(screen_x, screen_y)
        self.inject(screen_x, screen_y, UPDATE_FLAGS)
        self.touch_up(screen_x, screen_y)

    def drag(self, points: Sequence[tuple[int, int]], step_ms: int = 12) -> None:
        if len(points) < 2:
            raise ValueError("drag requires at least 2 points")
        step_s = max(0.0, step_ms / 1000.0)
        x, y = points[0]
        self.touch_down(x, y)
        hybrid_sleep(step_s)
        for x, y in points[1:]:
            self.touch_move(x, y)
            hybrid_sleep(step_s)
        self.touch_up(x, y)
        hybrid_sleep(0.05)
