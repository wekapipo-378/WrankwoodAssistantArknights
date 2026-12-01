"""Global Windows hotkey listener backed by RegisterHotKey + Win32 message loop.

Runs a dedicated daemon thread that owns all `RegisterHotKey` / `UnregisterHotKey`
registrations and dispatches callbacks with strict exception isolation. Shuts down
cleanly via `PostThreadMessageW(WM_QUIT)`.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import sys
import threading
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)

WM_QUIT = 0x0012
WM_HOTKEY = 0x0312
WM_APP_SYNC = 0x8001
PM_NOREMOVE = 0x0000

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_MODIFIER_MAP: dict[str, int] = {
    "ALT": MOD_ALT,
    "CTRL": MOD_CONTROL,
    "CONTROL": MOD_CONTROL,
    "SHIFT": MOD_SHIFT,
    "WIN": MOD_WIN,
    "SUPER": MOD_WIN,
    "META": MOD_WIN,
}

_NAMED_VK_MAP: dict[str, int] = {
    "BACKSPACE": 0x08,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "PAUSE": 0x13,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "SPACE": 0x20,
    "PAGEUP": 0x21,
    "PAGEDOWN": 0x22,
    "END": 0x23,
    "HOME": 0x24,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "DEL": 0x2E,
}
for _i in range(1, 25):
    _NAMED_VK_MAP[f"F{_i}"] = 0x6F + _i  # F1=0x70 .. F24=0x87


def parse_hotkey(spec: str, *, no_repeat: bool = True) -> tuple[int, int]:
    """Parse a human-readable hotkey string such as ``'F6'`` or ``'Ctrl+Shift+S'``.

    Returns ``(modifiers, vk)``.
    """
    parts = [p.strip().upper() for p in spec.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Empty hotkey spec: {spec!r}")

    modifiers = MOD_NOREPEAT if no_repeat else 0
    for token in parts[:-1]:
        mod = _MODIFIER_MAP.get(token)
        if mod is None:
            raise ValueError(f"Unknown hotkey modifier {token!r} in {spec!r}")
        modifiers |= mod

    key = parts[-1]
    if key in _NAMED_VK_MAP:
        vk = _NAMED_VK_MAP[key]
    elif len(key) == 1 and ("A" <= key <= "Z" or "0" <= key <= "9"):
        vk = ord(key)
    else:
        raise ValueError(f"Unknown hotkey key {key!r} in {spec!r}")
    return modifiers, vk


class HotkeyBackend(Protocol):
    """Minimal Win32 hotkey message-loop abstraction (allows clean unit testing)."""

    def get_current_thread_id(self) -> int: ...
    def ensure_message_queue(self) -> None: ...
    def register_hotkey(self, hotkey_id: int, modifiers: int, vk: int) -> bool: ...
    def unregister_hotkey(self, hotkey_id: int) -> bool: ...
    def get_message(self) -> tuple[int, int] | None: ...
    def post_thread_message(self, thread_id: int, msg: int) -> bool: ...


class _Win32HotkeyBackend:
    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32 hotkey backend is only supported on Windows")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        self._kernel32.GetCurrentThreadId.argtypes = []
        self._kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        self._user32.RegisterHotKey.argtypes = [
            wintypes.HWND,
            ctypes.c_int,
            wintypes.UINT,
            wintypes.UINT,
        ]
        self._user32.RegisterHotKey.restype = wintypes.BOOL

        self._user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        self._user32.UnregisterHotKey.restype = wintypes.BOOL

        self._user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        self._user32.PeekMessageW.restype = wintypes.BOOL

        self._user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        self._user32.GetMessageW.restype = ctypes.c_int

        self._user32.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        self._user32.PostThreadMessageW.restype = wintypes.BOOL

    def get_current_thread_id(self) -> int:
        return int(self._kernel32.GetCurrentThreadId())

    def ensure_message_queue(self) -> None:
        msg = wintypes.MSG()
        self._user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        return bool(self._user32.RegisterHotKey(None, int(hotkey_id), int(modifiers), int(vk)))

    def unregister_hotkey(self, hotkey_id: int) -> bool:
        return bool(self._user32.UnregisterHotKey(None, int(hotkey_id)))

    def get_message(self) -> tuple[int, int] | None:
        msg = wintypes.MSG()
        res = int(self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
        if res <= 0:
            return None
        return int(msg.message), int(msg.wParam)

    def post_thread_message(self, thread_id: int, msg: int) -> bool:
        return bool(self._user32.PostThreadMessageW(int(thread_id), int(msg), 0, 0))


@dataclass
class _HotkeyEntry:
    hotkey_id: int
    spec: str
    modifiers: int
    vk: int
    callback: Callable[[], None]
    active: bool = False


@dataclass
class _SyncCommand:
    op: str  # "register" | "unregister"
    hotkey_id: int
    modifiers: int = 0
    vk: int = 0
    done: threading.Event = None  # type: ignore[assignment]
    ok: bool = False


class GlobalHotkeyManager:
    """Thread-safe global hotkey manager using a dedicated Win32 message-loop thread."""

    def __init__(self, *, backend: HotkeyBackend | None = None) -> None:
        self._backend = backend
        self._lock = threading.Lock()
        self._entries: dict[int, _HotkeyEntry] = {}
        self._next_id = 1
        self._commands: queue.Queue[_SyncCommand] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._thread_ident: int | None = None
        self._win32_tid: int | None = None
        self._ready = threading.Event()
        self._running = False

    def _get_backend(self) -> HotkeyBackend:
        if self._backend is None:
            self._backend = _Win32HotkeyBackend()
        return self._backend

    @property
    def running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def register(
        self,
        spec: str,
        callback: Callable[[], None],
        *,
        no_repeat: bool = True,
    ) -> int | None:
        """Register a hotkey string (e.g. ``'F5'``, ``'Ctrl+Shift+S'``).

        May be called either before ``start()`` or dynamically while running.
        Returns the integer hotkey ID if registered/queued, or ``None`` if immediate
        OS registration failed while the listener is running.
        """
        modifiers, vk = parse_hotkey(spec, no_repeat=no_repeat)
        return self.register_vk(modifiers, vk, callback, label=spec)

    def __enter__(self) -> GlobalHotkeyManager:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object | None,
    ) -> None:
        self.stop()

    def register_vk(
        self,
        modifiers: int,
        vk: int,
        callback: Callable[[], None],
        *,
        label: str | None = None,
    ) -> int | None:
        """Register a hotkey by raw Win32 ``(modifiers, vk)``."""
        with self._lock:
            hotkey_id = self._next_id
            self._next_id += 1
            entry = _HotkeyEntry(
                hotkey_id=hotkey_id,
                spec=label or f"mod={modifiers:#x},vk={vk:#x}",
                modifiers=int(modifiers),
                vk=int(vk),
                callback=callback,
                active=False,
            )
            self._entries[hotkey_id] = entry
            is_running = self._running
            tid = self._win32_tid
            on_worker = threading.get_ident() == self._thread_ident

        if not is_running:
            return hotkey_id

        if on_worker:
            ok = self._get_backend().register_hotkey(hotkey_id, entry.modifiers, entry.vk)
            with self._lock:
                if ok:
                    entry.active = True
                else:
                    self._entries.pop(hotkey_id, None)
            return hotkey_id if ok else None

        if tid is None:
            return None

        cmd = _SyncCommand(
            op="register",
            hotkey_id=hotkey_id,
            modifiers=entry.modifiers,
            vk=entry.vk,
            done=threading.Event(),
        )
        self._commands.put(cmd)
        self._get_backend().post_thread_message(tid, WM_APP_SYNC)
        cmd.done.wait(timeout=2.0)
        if not cmd.ok:
            with self._lock:
                self._entries.pop(hotkey_id, None)
            return None
        return hotkey_id

    def unregister(self, hotkey_id: int) -> bool:
        """Unregister a previously registered hotkey ID."""
        with self._lock:
            entry = self._entries.pop(hotkey_id, None)
            if entry is None:
                return False
            is_running = self._running
            tid = self._win32_tid
            on_worker = threading.get_ident() == self._thread_ident

        if not is_running:
            return True

        if on_worker:
            return self._get_backend().unregister_hotkey(hotkey_id)

        if tid is None:
            return True

        cmd = _SyncCommand(
            op="unregister",
            hotkey_id=hotkey_id,
            done=threading.Event(),
        )
        self._commands.put(cmd)
        self._get_backend().post_thread_message(tid, WM_APP_SYNC)
        cmd.done.wait(timeout=2.0)
        return cmd.ok

    def start(self, *, timeout: float = 2.0) -> dict[int, bool]:
        """Start the daemon Win32 message-loop thread and register pending hotkeys.

        Returns a mapping of ``{hotkey_id: registered_ok}`` for all pre-registered entries.
        """
        with self._lock:
            if self._running:
                return {eid: e.active for eid, e in self._entries.items()}
            self._ready.clear()
            self._running = True
            t = threading.Thread(
                target=self._run_loop,
                name="waa-hotkey-loop",
                daemon=True,
            )
            self._thread = t

        t.start()
        if not self._ready.wait(timeout=timeout):
            logger.warning("GlobalHotkeyManager thread did not become ready within %.2fs", timeout)
        with self._lock:
            return {eid: e.active for eid, e in self._entries.items()}

    def stop(self, *, timeout: float = 2.0) -> None:
        """Gracefully stop the message-loop thread via ``WM_QUIT`` and unregister all hotkeys."""
        with self._lock:
            if not self._running and self._thread is None:
                return
            self._running = False
            tid = self._win32_tid
            t = self._thread
            worker_ident = self._thread_ident

        if tid is not None:
            try:
                self._get_backend().post_thread_message(tid, WM_QUIT)
            except Exception:
                logger.debug("PostThreadMessageW(WM_QUIT) failed", exc_info=True)

        if t is not None and threading.get_ident() != worker_ident:
            t.join(timeout=timeout)
            if t.is_alive():
                logger.warning("GlobalHotkeyManager thread did not exit within %.2fs", timeout)

        with self._lock:
            if self._thread is t:
                self._thread = None
                self._thread_ident = None
                self._win32_tid = None

    def _drain_commands(self, backend: HotkeyBackend) -> None:
        while True:
            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                return
            if cmd.op == "register":
                ok = backend.register_hotkey(cmd.hotkey_id, cmd.modifiers, cmd.vk)
                with self._lock:
                    entry = self._entries.get(cmd.hotkey_id)
                    if entry is not None:
                        entry.active = ok
                if not ok:
                    logger.warning("Failed to register hotkey id=%d", cmd.hotkey_id)
                cmd.ok = ok
            elif cmd.op == "unregister":
                ok = backend.unregister_hotkey(cmd.hotkey_id)
                cmd.ok = ok
            cmd.done.set()

    def _run_loop(self) -> None:
        backend = self._get_backend()
        self._thread_ident = threading.get_ident()
        backend.ensure_message_queue()
        with self._lock:
            self._win32_tid = backend.get_current_thread_id()
            pending = list(self._entries.values())

        for entry in pending:
            ok = backend.register_hotkey(entry.hotkey_id, entry.modifiers, entry.vk)
            entry.active = ok
            if ok:
                logger.info("Registered global hotkey %s (id=%d)", entry.spec, entry.hotkey_id)
            else:
                logger.warning(
                    "Global hotkey %s (id=%d) registration failed (may be in use)",
                    entry.spec,
                    entry.hotkey_id,
                )

        self._ready.set()

        try:
            while True:
                item = backend.get_message()
                if item is None:
                    break
                msg, wparam = item
                if msg == WM_APP_SYNC:
                    self._drain_commands(backend)
                elif msg == WM_HOTKEY:
                    self._dispatch_hotkey(wparam)
        except Exception:
            logger.exception("Unhandled error in GlobalHotkeyManager message loop")
        finally:
            self._cancel_pending_commands()
            with self._lock:
                entries = list(self._entries.values())
                self._running = False
            for entry in entries:
                if entry.active:
                    try:
                        backend.unregister_hotkey(entry.hotkey_id)
                    except Exception:
                        logger.debug("UnregisterHotKey failed for id=%d", entry.hotkey_id)
                    entry.active = False

    def _cancel_pending_commands(self) -> None:
        while True:
            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                return
            cmd.ok = False
            cmd.done.set()

    def _dispatch_hotkey(self, hotkey_id: int) -> None:
        with self._lock:
            entry = self._entries.get(hotkey_id)
        if entry is None:
            return
        try:
            entry.callback()
        except Exception:
            logger.exception(
                "Exception in global hotkey callback for %s (id=%d)",
                entry.spec,
                hotkey_id,
            )
