"""High-resolution Windows timer management and hybrid sleep primitives.

Replaces long pure-Python busy-spin loops with:
- `HighResTimer`: reference-counted `winmm.timeBeginPeriod(1)` / `timeEndPeriod(1)`
- `hybrid_sleep` / `wait_until`: yields CPU/GIL via `time.sleep` until the final
  `spin_threshold_s` window (~2.5ms), then finishes with a short `perf_counter` spin.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from ctypes import wintypes
from types import TracebackType

logger = logging.getLogger(__name__)

_TIMERR_NOERROR = 0
_timer_lock = threading.Lock()
_period_refcounts: dict[int, int] = {}


def _winmm_begin_period(period_ms: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        winmm = ctypes.windll.winmm
        fn = winmm.timeBeginPeriod
        fn.argtypes = [wintypes.UINT]
        fn.restype = wintypes.UINT
        return int(fn(period_ms)) == _TIMERR_NOERROR
    except Exception:
        logger.debug("timeBeginPeriod(%d) failed", period_ms, exc_info=True)
        return False


def _winmm_end_period(period_ms: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        winmm = ctypes.windll.winmm
        fn = winmm.timeEndPeriod
        fn.argtypes = [wintypes.UINT]
        fn.restype = wintypes.UINT
        return int(fn(period_ms)) == _TIMERR_NOERROR
    except Exception:
        logger.debug("timeEndPeriod(%d) failed", period_ms, exc_info=True)
        return False


def active_timer_refcount(period_ms: int = 1) -> int:
    """Return the current active reference count for ``period_ms``."""
    with _timer_lock:
        return _period_refcounts.get(period_ms, 0)


class HighResTimer:
    """Reference-counted context manager for Windows 1ms timer resolution.

    Nested or concurrent `HighResTimer` scopes share a process-wide reference count
    per `period_ms`, calling `timeBeginPeriod` on 0->1 and `timeEndPeriod` on 1->0.
    """

    def __init__(self, period_ms: int = 1) -> None:
        if period_ms < 1:
            raise ValueError(f"period_ms must be >= 1, got {period_ms}")
        self.period_ms = int(period_ms)
        self._active = False

    @property
    def active(self) -> bool:
        return self._active

    def acquire(self) -> bool:
        """Acquire high-resolution timer period (idempotent per instance)."""
        with _timer_lock:
            if self._active:
                return True
            count = _period_refcounts.get(self.period_ms, 0)
            if count == 0:
                if not _winmm_begin_period(self.period_ms):
                    return False
                _period_refcounts[self.period_ms] = 1
            else:
                _period_refcounts[self.period_ms] = count + 1
            self._active = True
            return True

    def release(self) -> None:
        """Release high-resolution timer period (idempotent per instance)."""
        with _timer_lock:
            if not self._active:
                return
            self._active = False
            count = _period_refcounts.get(self.period_ms, 0)
            if count <= 1:
                _period_refcounts.pop(self.period_ms, None)
                _winmm_end_period(self.period_ms)
            else:
                _period_refcounts[self.period_ms] = count - 1

    def __enter__(self) -> HighResTimer:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


def wait_until(target_perf_s: float, spin_threshold_s: float = 0.0025) -> None:
    """Wait until ``time.perf_counter()`` reaches ``target_perf_s``.

    Sleeps via ``time.sleep`` while remaining time exceeds ``spin_threshold_s`` so the
    GIL and CPU are yielded, then finishes the final sub-threshold window with a short
    high-precision ``perf_counter`` spin.
    """
    spin = max(0.0, float(spin_threshold_s))
    while True:
        remaining = target_perf_s - time.perf_counter()
        if remaining <= 0.0:
            return
        if remaining > spin:
            sleep_s = remaining - spin
            if sleep_s > 0.0:
                time.sleep(sleep_s)
        else:
            while time.perf_counter() < target_perf_s:
                pass
            return


def hybrid_sleep(seconds: float, spin_threshold_s: float = 0.0025) -> None:
    """Sleep for ``seconds`` using OS sleep + short precision spin tail.

    Returns immediately for zero or negative durations.
    """
    if seconds <= 0.0:
        return
    wait_until(time.perf_counter() + float(seconds), spin_threshold_s=spin_threshold_s)
