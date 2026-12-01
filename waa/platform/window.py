"""Win32 window discovery, geometry queries, foreground focusing, and single-instance mutex.

This module sits in the `waa.platform` layer and only imports `waa.domain` (never
`waa.perception` or `waa.clock`). DPI awareness is NOT set on import — it is
managed exclusively by `waa.platform.dpi.ensure_dpi_awareness()`.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import time
from collections.abc import Sequence
from ctypes import wintypes
from types import TracebackType

import numpy as np

from waa.domain.geometry import ViewportGeometry

logger = logging.getLogger(__name__)

DWMWA_EXTENDED_FRAME_BOUNDS = 9
GA_ROOT = 2
SW_RESTORE = 9
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x0002
ERROR_ALREADY_EXISTS = 183

_EXCLUDED_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "consolewindowclass",
        "cascadia_hosting_window_class",
        "pseudoconsolewindow",
        "mintty",
        "chrome_widgetwin_0",
        "chrome_widgetwin_1",
        "mozillawindowclass",
        "applicationframewindow",
        "cabinetwclass",
        "explorewclass",
    }
)

_EXCLUDED_TITLE_SUBSTRINGS: tuple[str, ...] = (
    "waa",
    "powershell",
    "cmd.exe",
    "命令提示符",
    "终端",
    "windows terminal",
    "chrome",
    "microsoft edge",
    "edge",
    "firefox",
    "opera",
    "brave",
    "浏览器",
    "browser",
    "zoom",
    "teams",
    "腾讯会议",
    "飞书",
    "钉钉",
    "discord",
    "wechat",
    "微信",
    "obs ",
    "visual studio",
    "vscode",
    "bilibili",
    "youtube",
)

_user32: ctypes.WinDLL | None = None
_dwmapi: ctypes.WinDLL | None = None
_kernel32: ctypes.WinDLL | None = None

_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def _get_user32() -> ctypes.WinDLL:
    global _user32
    if _user32 is None:
        if sys.platform != "win32":
            raise RuntimeError("Win32 window APIs are only supported on Windows")
        dll = ctypes.WinDLL("user32", use_last_error=True)

        dll.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        dll.GetWindowRect.restype = wintypes.BOOL

        dll.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        dll.GetClientRect.restype = wintypes.BOOL

        dll.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        dll.ClientToScreen.restype = wintypes.BOOL

        dll.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        dll.FindWindowW.restype = wintypes.HWND

        dll.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
        dll.EnumWindows.restype = wintypes.BOOL

        dll.IsWindowVisible.argtypes = [wintypes.HWND]
        dll.IsWindowVisible.restype = wintypes.BOOL

        dll.IsIconic.argtypes = [wintypes.HWND]
        dll.IsIconic.restype = wintypes.BOOL

        dll.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        dll.GetWindowTextLengthW.restype = ctypes.c_int

        dll.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        dll.GetWindowTextW.restype = ctypes.c_int

        dll.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        dll.GetClassNameW.restype = ctypes.c_int

        dll.GetForegroundWindow.argtypes = []
        dll.GetForegroundWindow.restype = wintypes.HWND

        dll.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        dll.GetAncestor.restype = wintypes.HWND

        dll.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        dll.ShowWindow.restype = wintypes.BOOL

        dll.BringWindowToTop.argtypes = [wintypes.HWND]
        dll.BringWindowToTop.restype = wintypes.BOOL

        dll.SetForegroundWindow.argtypes = [wintypes.HWND]
        dll.SetForegroundWindow.restype = wintypes.BOOL

        dll.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        dll.GetWindowThreadProcessId.restype = wintypes.DWORD

        dll.AttachThreadInput.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.BOOL,
        ]
        dll.AttachThreadInput.restype = wintypes.BOOL

        dll.keybd_event.argtypes = [
            wintypes.BYTE,
            wintypes.BYTE,
            wintypes.DWORD,
            ctypes.c_size_t,
        ]
        dll.keybd_event.restype = None

        _user32 = dll
    return _user32


def _get_dwmapi() -> ctypes.WinDLL:
    global _dwmapi
    if _dwmapi is None:
        if sys.platform != "win32":
            raise RuntimeError("DWM APIs are only supported on Windows")
        dll = ctypes.WinDLL("dwmapi", use_last_error=True)
        dll.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dll.DwmGetWindowAttribute.restype = ctypes.c_long
        _dwmapi = dll
    return _dwmapi


def _get_kernel32() -> ctypes.WinDLL:
    global _kernel32
    if _kernel32 is None:
        if sys.platform != "win32":
            raise RuntimeError("Kernel32 APIs are only supported on Windows")
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.GetCurrentThreadId.argtypes = []
        dll.GetCurrentThreadId.restype = wintypes.DWORD

        dll.CreateMutexW.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        dll.CreateMutexW.restype = wintypes.HANDLE

        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL

        _kernel32 = dll
    return _kernel32


def visible_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Return DWM visible window bounds ``(left, top, right, bottom)`` in screen pixels.

    Uses ``DWMWA_EXTENDED_FRAME_BOUNDS`` to exclude invisible Win10/11 drop-shadow
    borders, falling back to ``GetWindowRect`` if DWM fails.
    """
    rect = wintypes.RECT()
    try:
        hr = int(
            _get_dwmapi().DwmGetWindowAttribute(
                int(hwnd),
                DWMWA_EXTENDED_FRAME_BOUNDS,
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
        )
        if hr == 0:
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        logger.debug("DwmGetWindowAttribute failed for hwnd=%s; falling back", hwnd, exc_info=True)

    user32 = _get_user32()
    if not user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
        err = ctypes.get_last_error()
        raise OSError(f"GetWindowRect failed for hwnd={hwnd}: error={err}")
    return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)


def client_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Return the window client area as ``(left, top, width, height)`` in screen pixels."""
    user32 = _get_user32()
    pt = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(int(hwnd), ctypes.byref(pt)):
        err = ctypes.get_last_error()
        raise OSError(f"ClientToScreen failed for hwnd={hwnd}: error={err}")
    rect = wintypes.RECT()
    if not user32.GetClientRect(int(hwnd), ctypes.byref(rect)):
        err = ctypes.get_last_error()
        raise OSError(f"GetClientRect failed for hwnd={hwnd}: error={err}")
    return int(pt.x), int(pt.y), int(rect.right - rect.left), int(rect.bottom - rect.top)


def client_offset(hwnd: int) -> tuple[int, int]:
    """Return client top-left offset relative to the DWM visible window origin."""
    wl, wt, _, _ = visible_window_rect(hwnd)
    user32 = _get_user32()
    pt = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(int(hwnd), ctypes.byref(pt)):
        err = ctypes.get_last_error()
        raise OSError(f"ClientToScreen failed for hwnd={hwnd}: error={err}")
    return int(pt.x) - wl, int(pt.y) - wt


def detect_content_rect(img_bgr: np.ndarray) -> tuple[int, int, int, int]:
    """Detect the active 16:9 game content area ``(x, y, w, h)`` within a client frame.

    - 16:9 inputs (within 0.012 aspect tolerance) are returned as-is without scanning.
    - 16:10 (or other non-16:9) letterboxed/pillarboxed frames with black bars are
      snapped to an exact 16:9 content rectangle centered on the detected region.
    - Stretched 16:10 frames without black bars are returned unmodified ``(0, 0, w, h)``.
    """
    if img_bgr is None or img_bgr.size == 0:
        return (0, 0, 0, 0)
    h, w = int(img_bgr.shape[0]), int(img_bgr.shape[1])
    if w <= 0 or h <= 0:
        return (0, 0, max(w, 0), max(h, 0))
    if abs(w / h - 16.0 / 9.0) <= 0.012:
        return (0, 0, w, h)

    import cv2

    sw = 192
    sh = max(1, int(round(h * sw / w)))
    small = cv2.resize(img_bgr, (sw, sh), interpolation=cv2.INTER_AREA)
    if small.ndim == 2:
        gray = small
    elif small.shape[2] == 4:
        gray = cv2.cvtColor(small, cv2.COLOR_BGRA2GRAY)
    else:
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    thr = 14
    rows = np.flatnonzero(gray.max(axis=1) >= thr)
    cols = np.flatnonzero(gray.max(axis=0) >= thr)
    if rows.size == 0 or cols.size == 0:
        return (0, 0, w, h)

    sx, sy = w / sw, h / sh
    x0 = int(round(int(cols[0]) * sx))
    y0 = int(round(int(rows[0]) * sy))
    x1 = int(round((int(cols[-1]) + 1) * sx))
    y1 = int(round((int(rows[-1]) + 1) * sy))

    min_bar = max(4, int(0.004 * max(w, h)))
    top, bottom = y0, h - y1
    left, right = x0, w - x1
    if max(top, bottom, left, right) < min_bar:
        return (0, 0, w, h)

    if (top + bottom) >= (left + right):
        ch = int(round(w * 9 / 16))
        if 0 < ch <= h:
            cy = (y0 + y1) // 2
            cy0 = max(0, min(h - ch, cy - ch // 2))
            return (0, cy0, w, ch)
    else:
        cw = int(round(h * 16 / 9))
        if 0 < cw <= w:
            cx = (x0 + x1) // 2
            cx0 = max(0, min(w - cw, cx - cw // 2))
            return (cx0, 0, cw, h)

    return (0, 0, w, h)


def _get_window_title(user32: ctypes.WinDLL, hwnd: int) -> str:
    length = int(user32.GetWindowTextLengthW(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


def _get_window_class(user32: ctypes.WinDLL, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = int(user32.GetClassNameW(hwnd, buf, 256))
    return buf.value[:n].strip() if n > 0 else ""


def _is_excluded_window(title: str, class_name: str) -> bool:
    cls_low = class_name.strip().lower()
    if cls_low in _EXCLUDED_WINDOW_CLASSES:
        return True
    title_low = title.strip().lower()
    return any(tok in title_low for tok in _EXCLUDED_TITLE_SUBSTRINGS)


def find_game_window(
    title_keywords: Sequence[str] = ("明日方舟", "Arknights"),
) -> int | None:
    """Locate the visible top-level Arknights game window handle.

    Prefers ``UnityWndClass`` matches and filters out consoles, browsers, meeting
    clients, and editors whose titles happen to contain a matching keyword.
    """
    if sys.platform != "win32":
        return None
    keywords = tuple(k.strip() for k in title_keywords if k and k.strip())
    if not keywords:
        return None

    user32 = _get_user32()

    # Fast path: exact UnityWndClass window match.
    for kw in keywords:
        hwnd = int(user32.FindWindowW("UnityWndClass", kw) or 0)
        if hwnd and user32.IsWindowVisible(hwnd):
            return hwnd

    keywords_low = tuple(k.lower() for k in keywords)
    candidates: list[tuple[int, int, int]] = []  # (priority, area, hwnd)

    def _visit(hwnd_raw: int, _lparam: int) -> bool:
        hwnd = int(hwnd_raw or 0)
        if not hwnd or not user32.IsWindowVisible(hwnd):
            return True
        title = _get_window_title(user32, hwnd)
        if not title:
            return True
        cls_name = _get_window_class(user32, hwnd)
        if _is_excluded_window(title, cls_name):
            return True

        title_low = title.lower()
        if not any(kw in title_low for kw in keywords_low):
            return True

        is_unity = cls_name.lower() == "unitywndclass"
        exact = title_low in keywords_low
        iconic = bool(user32.IsIconic(hwnd))

        area = 0
        if not iconic:
            rect = wintypes.RECT()
            if user32.GetClientRect(hwnd, ctypes.byref(rect)):
                cw = int(rect.right - rect.left)
                ch = int(rect.bottom - rect.top)
                if not is_unity and (cw < 200 or ch < 120):
                    return True
                area = max(0, cw) * max(0, ch)

        priority = 0
        if is_unity:
            priority += 4
        if exact:
            priority += 2
        if not iconic:
            priority += 1
        candidates.append((priority, area, hwnd))
        return True

    user32.EnumWindows(_WNDENUMPROC(_visit), 0)
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def is_foreground(hwnd: int) -> bool:
    """Return ``True`` if ``hwnd`` (or any child of its root window) is foreground."""
    if sys.platform != "win32" or int(hwnd) <= 0:
        return False
    user32 = _get_user32()
    fg = int(user32.GetForegroundWindow() or 0)
    if fg == 0:
        return False
    target = int(hwnd)
    if fg == target:
        return True
    fg_root = int(user32.GetAncestor(fg, GA_ROOT) or fg)
    target_root = int(user32.GetAncestor(target, GA_ROOT) or target)
    return fg_root == target or fg_root == target_root


def focus_window(hwnd: int, *, timeout: float = 0.6) -> bool:
    """Bring ``hwnd`` to the foreground using a 3-stage Windows foreground-lock bypass.

    Never maximizes the window; only invokes ``SW_RESTORE`` when the window is minimized.
    Polls ``is_foreground(hwnd)`` to verify the asynchronous foreground transition.
    """
    if sys.platform != "win32" or int(hwnd) <= 0:
        return False
    target = int(hwnd)
    if is_foreground(target):
        return True

    user32 = _get_user32()
    kernel32 = _get_kernel32()

    def _settle(until: float) -> bool:
        while time.monotonic() < until:
            if is_foreground(target):
                return True
            time.sleep(0.01)
        return is_foreground(target)

    if user32.IsIconic(target):
        user32.ShowWindow(target, SW_RESTORE)
    try:
        user32.BringWindowToTop(target)
    except Exception:
        logger.debug("BringWindowToTop failed for hwnd=%s", target, exc_info=True)

    now = time.monotonic()
    total = max(0.05, float(timeout))
    deadline = now + total

    # Stage 1: Direct SetForegroundWindow
    user32.SetForegroundWindow(target)
    if _settle(min(deadline, now + min(0.20, total * 0.40))):
        return True

    # Stage 2: AttachThreadInput to current foreground thread, then SetForegroundWindow
    try:
        fg = int(user32.GetForegroundWindow() or 0)
        if fg:
            pid = wintypes.DWORD(0)
            tid_fg = int(user32.GetWindowThreadProcessId(fg, ctypes.byref(pid)))
            tid_me = int(kernel32.GetCurrentThreadId())
            if tid_fg and tid_fg != tid_me:
                attached = bool(user32.AttachThreadInput(tid_me, tid_fg, True))
                try:
                    user32.BringWindowToTop(target)
                    user32.SetForegroundWindow(target)
                finally:
                    if attached:
                        user32.AttachThreadInput(tid_me, tid_fg, False)
            else:
                user32.SetForegroundWindow(target)
        if _settle(min(deadline, time.monotonic() + min(0.20, total * 0.35))):
            return True
    except Exception:
        logger.debug("Stage-2 AttachThreadInput focus bypass failed", exc_info=True)

    # Stage 3: Tap ALT (VK_MENU) to release Windows foreground lock, then retry
    try:
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.02)
        user32.BringWindowToTop(target)
        user32.SetForegroundWindow(target)
    except Exception:
        logger.debug("Stage-3 ALT focus bypass failed", exc_info=True)

    return _settle(deadline)


class SingleInstanceMutex:
    """Named Windows Mutex guarding against running multiple WAA instances simultaneously."""

    def __init__(
        self,
        name: str = "Local\\WAA_V2_INSTANCE",
        *,
        retries: int = 1,
        retry_delay_s: float = 0.0,
    ) -> None:
        if not name:
            raise ValueError("Mutex name must be non-empty")
        self.name = str(name)
        self._retries = max(1, int(retries))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._handle: int | None = None

    @property
    def acquired(self) -> bool:
        return self._handle is not None

    def acquire(
        self,
        *,
        retries: int | None = None,
        retry_delay_s: float | None = None,
    ) -> bool:
        """Attempt to acquire the named mutex; returns ``False`` if another holder exists."""
        if self._handle is not None:
            return True
        if sys.platform != "win32":
            return True

        kernel32 = _get_kernel32()
        attempts = self._retries if retries is None else max(1, int(retries))
        delay = self._retry_delay_s if retry_delay_s is None else max(0.0, float(retry_delay_s))

        for attempt in range(attempts):
            handle = kernel32.CreateMutexW(None, False, self.name)
            err = ctypes.get_last_error()
            if handle and err != ERROR_ALREADY_EXISTS:
                self._handle = int(handle)
                return True
            if handle:
                kernel32.CloseHandle(handle)
            if attempt + 1 < attempts and delay > 0.0:
                time.sleep(delay)
        return False

    def release(self) -> None:
        """Release the held mutex handle (idempotent)."""
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        if sys.platform == "win32":
            try:
                _get_kernel32().CloseHandle(handle)
            except Exception:
                logger.debug("CloseHandle failed for mutex %s", self.name, exc_info=True)

    def __enter__(self) -> SingleInstanceMutex:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass


def build_viewport_geometry(
    hwnd: int,
    content_rect: tuple[int, int, int, int] | None = None,
) -> ViewportGeometry:
    """Build an immutable ``ViewportGeometry`` snapshot for ``hwnd``."""
    cl, ct, cw, ch = client_rect(hwnd)
    if content_rect is None:
        return ViewportGeometry(
            client_left=cl,
            client_top=ct,
            client_w=cw,
            client_h=ch,
            content_x=0,
            content_y=0,
            content_w=cw,
            content_h=ch,
        )

    cx, cy, rw, rh = (int(v) for v in content_rect)
    if cw > 0 and ch > 0:
        cx = max(0, min(cx, cw - 1))
        cy = max(0, min(cy, ch - 1))
        rw = max(1, min(rw, cw - cx))
        rh = max(1, min(rh, ch - cy))
    else:
        cx, cy, rw, rh = 0, 0, max(0, cw), max(0, ch)

    return ViewportGeometry(
        client_left=cl,
        client_top=ct,
        client_w=cw,
        client_h=ch,
        content_x=cx,
        content_y=cy,
        content_w=rw,
        content_h=rh,
    )


def refresh_client_origin(hwnd: int, geom: ViewportGeometry) -> ViewportGeometry:
    """Lightweight ``ClientToScreen(0, 0)`` refresh after a window drag without full rebuild."""
    user32 = _get_user32()
    pt = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(int(hwnd), ctypes.byref(pt)):
        err = ctypes.get_last_error()
        raise OSError(f"ClientToScreen failed for hwnd={hwnd}: error={err}")
    return geom.with_client_origin(int(pt.x), int(pt.y))
