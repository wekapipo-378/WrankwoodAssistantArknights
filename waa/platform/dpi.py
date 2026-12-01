"""Process-level Windows DPI awareness setup.

DPI awareness must be declared once at process startup (via `cli.py` or entry point)
so Win32 geometry APIs (`GetClientRect`, `ClientToScreen`, `DwmGetWindowAttribute`)
report physical pixels matching WGC capture frames.

This module intentionally does NOT execute DPI calls on import.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import wintypes

logger = logging.getLogger(__name__)

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
PROCESS_PER_MONITOR_DPI_AWARE = 2
_E_ACCESSDENIED_SIGNED = -2147024891  # 0x80070005
_E_ACCESSDENIED_UNSIGNED = 0x80070005

_lock = threading.Lock()
_initialized = False
_aware = False


def _apply_dpi_awareness() -> bool:
    if sys.platform != "win32":
        return False

    # 1. Windows 10 1703+: Per-Monitor V2
    try:
        user32 = ctypes.windll.user32
        fn = user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wintypes.BOOL
        if fn(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            logger.debug("DPI awareness set via SetProcessDpiAwarenessContext(PMv2)")
            return True
    except Exception:
        logger.debug("SetProcessDpiAwarenessContext unavailable or failed", exc_info=True)

    # 2. Windows 8.1+: Per-Monitor V1 via shcore
    try:
        shcore = ctypes.windll.shcore
        fn = shcore.SetProcessDpiAwareness
        fn.argtypes = [ctypes.c_int]
        fn.restype = ctypes.c_long
        hr = int(fn(PROCESS_PER_MONITOR_DPI_AWARE))
        if hr in (0, _E_ACCESSDENIED_SIGNED, _E_ACCESSDENIED_UNSIGNED):
            logger.debug("DPI awareness set via SetProcessDpiAwareness(2) (hr=%#x)", hr & 0xFFFFFFFF)
            return True
    except Exception:
        logger.debug("SetProcessDpiAwareness unavailable or failed", exc_info=True)

    # 3. Legacy fallback: System DPI aware
    try:
        user32 = ctypes.windll.user32
        fn = user32.SetProcessDPIAware
        fn.argtypes = []
        fn.restype = wintypes.BOOL
        if fn():
            logger.debug("DPI awareness set via SetProcessDPIAware()")
            return True
    except Exception:
        logger.debug("SetProcessDPIAware unavailable or failed", exc_info=True)

    logger.warning("Failed to enable Windows DPI awareness")
    return False


def ensure_dpi_awareness() -> bool:
    """Enable process DPI awareness idempotently (at most once per process).

    Returns ``True`` if DPI awareness was successfully established (or was already
    locked by the executable manifest), ``False`` otherwise.
    """
    global _initialized, _aware
    if _initialized:
        return _aware
    with _lock:
        if _initialized:
            return _aware
        _aware = _apply_dpi_awareness()
        _initialized = True
        return _aware


def is_dpi_awareness_initialized() -> bool:
    """Return whether ``ensure_dpi_awareness()`` has already been called."""
    return _initialized


def _reset_for_testing() -> None:
    """Reset module idempotency state (for unit tests only)."""
    global _initialized, _aware
    with _lock:
        _initialized = False
        _aware = False
