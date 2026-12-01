"""Low-level Win32 mouse & keyboard observation hook listener for automatic axis recording.

Installs `WH_MOUSE_LL (14)` and `WH_KEYBOARD_LL (13)` on a dedicated daemon thread
running a `GetMessageW` message loop, and shuts down cleanly via
`PostThreadMessageW(WM_QUIT)` with guaranteed `UnhookWindowsHookEx` cleanup.

Hook callbacks strictly return in microseconds:
- Filter only left-down, left-up, right-down, and E / Q / ESC key-down.
- Skip injected events (`LLMHF_INJECTED = 0x01`, `LLKHF_INJECTED = 0x10`) so WAA's
  own synthetic inputs never trigger self-recording.
- Enqueue `RawInputEvent` into a bounded queue with `put_nowait`, offloading callback
  execution to a separate dispatch thread.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import sys
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from typing import Literal

logger = logging.getLogger("waa.platform.input_listener")

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204

PM_NOREMOVE = 0x0000

LLMHF_INJECTED = 0x01
LLKHF_INJECTED = 0x10

VK_ESC = 0x1B
VK_E = 0x45
VK_Q = 0x51

OBSERVED_VKS: frozenset[int] = frozenset({VK_E, VK_Q, VK_ESC})

_MOUSE_WM_TO_KIND: dict[int, Literal["lbutton_down", "lbutton_up", "rbutton_down"]] = {
    WM_LBUTTONDOWN: "lbutton_down",
    WM_LBUTTONUP: "lbutton_up",
    WM_RBUTTONDOWN: "rbutton_down",
}

RawInputKind = Literal["lbutton_down", "lbutton_up", "rbutton_down", "key_down"]


@dataclass(frozen=True)
class RawInputEvent:
    kind: RawInputKind
    x: int = 0
    y: int = 0
    vk: int = 0
    ts: float = 0.0


def filter_mouse_event(
    wparam: int,
    x: int,
    y: int,
    flags: int,
    ts: float,
) -> RawInputEvent | None:
    """Convert raw `WH_MOUSE_LL` fields to `RawInputEvent`, skipping injected/irrelevant events."""
    if flags & LLMHF_INJECTED:
        return None
    kind = _MOUSE_WM_TO_KIND.get(int(wparam))
    if kind is None:
        return None
    return RawInputEvent(kind=kind, x=int(x), y=int(y), vk=0, ts=float(ts))


def filter_keyboard_event(
    wparam: int,
    vk: int,
    flags: int,
    ts: float,
) -> RawInputEvent | None:
    """Convert raw `WH_KEYBOARD_LL` fields to `RawInputEvent`, skipping injected/irrelevant keys."""
    if flags & LLKHF_INJECTED:
        return None
    if int(wparam) not in (WM_KEYDOWN, WM_SYSKEYDOWN):
        return None
    code = int(vk)
    if code not in OBSERVED_VKS:
        return None
    return RawInputEvent(kind="key_down", x=0, y=0, vk=code, ts=float(ts))


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


if sys.platform == "win32":
    _HOOKPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        ctypes.c_int,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )
else:  # pragma: no cover - non-Windows fallback for static typing
    _HOOKPROC = ctypes.CFUNCTYPE(
        ctypes.c_ssize_t,
        ctypes.c_int,
        ctypes.c_ulonglong,
        ctypes.c_longlong,
    )


class LowLevelInputListener:
    """Passive Win32 low-level mouse & keyboard observer with offline `feed_event` support."""

    def __init__(
        self,
        on_event: Callable[[RawInputEvent], None] | None = None,
        *,
        maxsize: int = 512,
        install_hooks: bool = True,
    ) -> None:
        self._lock = threading.Lock()
        self._on_event: Callable[[RawInputEvent], None] | None = on_event
        self._queue: queue.Queue[RawInputEvent | None] = queue.Queue(maxsize=max(1, int(maxsize)))
        self._install_hooks: bool = bool(install_hooks)

        self._running: bool = False
        self._ready = threading.Event()
        self._hook_ok: bool = False
        self._win32_tid: int | None = None
        self._hook_thread: threading.Thread | None = None
        self._dispatch_thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            if not self._running:
                return False
            if not self._install_hooks:
                return True
            return self._hook_thread is not None and self._hook_thread.is_alive()

    def set_callback(self, callback: Callable[[RawInputEvent], None] | None) -> None:
        with self._lock:
            self._on_event = callback

    def __enter__(self) -> LowLevelInputListener:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object | None,
    ) -> None:
        self.stop()

    def _enqueue_nowait(self, evt: RawInputEvent) -> None:
        try:
            self._queue.put_nowait(evt)
        except queue.Full:
            # Drop silently inside hook callback so we never block Windows input delivery
            pass

    def feed_event(self, evt: RawInputEvent) -> None:
        """Synchronously inject a `RawInputEvent` offline (no OS hooks required)."""
        with self._lock:
            cb = self._on_event
        if cb is not None:
            cb(evt)
        else:
            self._enqueue_nowait(evt)

    def get_event(self, timeout: float = 0.0) -> RawInputEvent | None:
        """Pop the next queued event when operating in pull mode (no callback)."""
        try:
            if timeout <= 0.0:
                item = self._queue.get_nowait()
            else:
                item = self._queue.get(timeout=float(timeout))
        except queue.Empty:
            return None
        return item

    def start(self, *, timeout: float = 2.0) -> bool:
        """Start low-level hooks and event dispatch (or mark active when `install_hooks=False`)."""
        with self._lock:
            if self._running:
                return True
            self._running = True
            if not self._install_hooks:
                self._hook_ok = True
                return True
            if sys.platform != "win32":
                self._running = False
                raise RuntimeError("LowLevelInputListener Win32 hooks are only supported on Windows")
            self._ready.clear()
            self._hook_ok = False
            self._win32_tid = None

            # Drain stale items before starting threads
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break

            dispatch_t = threading.Thread(
                target=self._dispatch_loop,
                name="waa-input-dispatch",
                daemon=True,
            )
            hook_t = threading.Thread(
                target=self._hook_loop,
                name="waa-input-hook",
                daemon=True,
            )
            self._dispatch_thread = dispatch_t
            self._hook_thread = hook_t

        dispatch_t.start()
        hook_t.start()
        if not self._ready.wait(timeout=timeout):
            logger.warning("LowLevelInputListener hook thread did not become ready within %.2fs", timeout)
        with self._lock:
            return self._hook_ok

    def stop(self, *, timeout: float = 2.0) -> None:
        """Stop low-level hooks via `PostThreadMessageW(WM_QUIT)` and release all handles."""
        with self._lock:
            if not self._running and self._hook_thread is None and self._dispatch_thread is None:
                return
            self._running = False
            tid = self._win32_tid
            hook_t = self._hook_thread
            dispatch_t = self._dispatch_thread

        if tid is not None and sys.platform == "win32":
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostThreadMessageW.argtypes = [
                    wintypes.DWORD,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                ]
                user32.PostThreadMessageW.restype = wintypes.BOOL
                user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
            except Exception:
                logger.debug("PostThreadMessageW(WM_QUIT) failed for input hook", exc_info=True)

        if hook_t is not None and threading.current_thread() is not hook_t:
            hook_t.join(timeout=timeout)
            if hook_t.is_alive():
                logger.warning("LowLevelInputListener hook thread did not exit within %.2fs", timeout)

        # Wake dispatch thread with sentinel None
        if dispatch_t is not None:
            while True:
                try:
                    self._queue.put_nowait(None)
                    break
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        break
            if threading.current_thread() is not dispatch_t:
                dispatch_t.join(timeout=timeout)

        with self._lock:
            if self._hook_thread is hook_t:
                self._hook_thread = None
                self._win32_tid = None
            if self._dispatch_thread is dispatch_t:
                self._dispatch_thread = None

    def _dispatch_loop(self) -> None:
        while True:
            evt = self._queue.get()
            if evt is None:
                return
            with self._lock:
                cb = self._on_event
                active = self._running
            if not active or cb is None:
                continue
            try:
                cb(evt)
            except Exception:
                logger.exception("Unhandled error in LowLevelInputListener callback")

    def _hook_loop(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL

        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = ctypes.c_int

        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            _HOOKPROC,
            wintypes.HINSTANCE,
            wintypes.DWORD,
        ]
        user32.SetWindowsHookExW.restype = wintypes.HANDLE

        user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL

        user32.CallNextHookEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t

        # Ensure thread message queue exists before publishing tid
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
        tid = int(kernel32.GetCurrentThreadId())

        enqueue = self._enqueue_nowait
        mono = time.monotonic

        def _mouse_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                try:
                    kind = _MOUSE_WM_TO_KIND.get(int(w_param))
                    if kind is not None:
                        info = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                        if not (info.flags & LLMHF_INJECTED):
                            enqueue(
                                RawInputEvent(
                                    kind=kind,
                                    x=int(info.pt.x),
                                    y=int(info.pt.y),
                                    vk=0,
                                    ts=mono(),
                                )
                            )
                except Exception:
                    pass
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

        def _keyboard_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                try:
                    if int(w_param) in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        info = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                        if not (info.flags & LLKHF_INJECTED):
                            vk = int(info.vkCode)
                            if vk in OBSERVED_VKS:
                                enqueue(
                                    RawInputEvent(
                                        kind="key_down",
                                        x=0,
                                        y=0,
                                        vk=vk,
                                        ts=mono(),
                                    )
                                )
                except Exception:
                    pass
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

        # Keep strong references to ctypes callbacks for the entire hook lifetime
        mouse_cb = _HOOKPROC(_mouse_proc)
        kb_cb = _HOOKPROC(_keyboard_proc)

        h_mouse = None
        h_kb = None
        try:
            h_mouse = user32.SetWindowsHookExW(WH_MOUSE_LL, mouse_cb, None, 0)
            if not h_mouse:
                err = ctypes.get_last_error()
                logger.warning("SetWindowsHookExW(WH_MOUSE_LL) failed (err=%s)", err)

            h_kb = user32.SetWindowsHookExW(WH_KEYBOARD_LL, kb_cb, None, 0)
            if not h_kb:
                err = ctypes.get_last_error()
                logger.warning("SetWindowsHookExW(WH_KEYBOARD_LL) failed (err=%s)", err)

            with self._lock:
                self._win32_tid = tid
                self._hook_ok = bool(h_mouse or h_kb)
            self._ready.set()

            if not (h_mouse or h_kb):
                return

            while True:
                res = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if res <= 0:
                    break
        except Exception:
            logger.exception("Unhandled error in LowLevelInputListener hook loop")
        finally:
            if h_mouse:
                try:
                    user32.UnhookWindowsHookEx(h_mouse)
                except Exception:
                    logger.debug("UnhookWindowsHookEx(mouse) failed", exc_info=True)
            if h_kb:
                try:
                    user32.UnhookWindowsHookEx(h_kb)
                except Exception:
                    logger.debug("UnhookWindowsHookEx(keyboard) failed", exc_info=True)
            with self._lock:
                self._win32_tid = None
                self._running = False
            self._ready.set()
