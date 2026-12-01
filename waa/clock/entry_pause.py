"""Battle-entry quick-pause state machine consuming `RoiTick` + `HudSnapshot`.

Streamlined from `tools/quick_pause.py` with zero Win32/WGC/filesystem coupling.
Supports all three trigger modes (`bar`, `cap`, `predict`) and executes the actual
pause via an injected `on_pause` callback protected by an atomic single-fire lock.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from waa.domain.state import HudSnapshot, RoiTick

from .cost_bar_clock import BarMeasurement, classify_bar_strip, measure_bar_strip

logger = logging.getLogger("waa.clock.entry_pause")

TriggerMode = Literal["bar", "cap", "predict"]

SCAN_DELAY_S = 1.0
GIVE_UP_S = 3.0
CAP_DIFF_RISE = 12.0
CAP_BASE_FAR = 6
CAP_BASE_SPAN = 20
DEFAULT_DELAY_S = 1.65
SETTLE_S = 0.45
HISTORY = 8
START_MAX_W = 60


def is_entry_start(width: int, history: Sequence[int]) -> bool:
    """Return True when ``width`` represents the first clean cost-bar fill at entry.

    Before frame 2, bar width is either empty (0..2) or a semi-transparent HUD fade-in
    artifact (>=100). A clean fill of 4..60 preceded by empty/artifact history marks start.
    """
    if not (4 <= int(width) <= START_MAX_W):
        return False
    if len(history) < 3:
        return False
    return max(history) >= 100 or max(history) <= 2


@dataclass(frozen=True)
class EntryPauseEvent:
    """Outcome summary emitted once the post-press landing frame is observed."""

    trigger: str
    t_icon: float | None
    t_press: float | None
    gap_s: float | None
    landing_frame: int | None
    landing_width: int | None
    paused: bool
    note: str


class EntryPause:
    """State machine: `IDLE -> ICON -> (START | CAP | WAIT) -> REPORT -> DONE`."""

    def __init__(
        self,
        *,
        trigger: TriggerMode = "cap",
        delay_s: float | None = None,
        on_pause: Callable[[], None] | None = None,
        auto_reset: bool = False,
        settle_s: float = SETTLE_S,
        fallback_cap: bool = True,
    ) -> None:
        if trigger not in ("bar", "cap", "predict"):
            raise ValueError(f"Unsupported entry_pause trigger: {trigger!r}")
        self.trigger: TriggerMode = trigger
        self.delay_s = float(DEFAULT_DELAY_S if delay_s is None else delay_s)
        self._on_pause = on_pause
        self.auto_reset = bool(auto_reset)
        self.settle_s = max(0.0, float(settle_s))
        self.fallback_cap = bool(fallback_cap)

        self._press_lock = threading.Lock()
        self.state: str = "IDLE"
        self.events: list[EntryPauseEvent] = []

        self._pressed = False
        self._press_why: str = trigger
        self._run = 0
        self._gap = 99
        self._t_first_run: float | None = None
        self._t_icon: float | None = None
        self._t_press: float | None = None
        self._ts_offset: float | None = None
        self._report_at = 0.0
        self._widths: deque[int] = deque(maxlen=HISTORY)
        self._diffs: deque[float] = deque(maxlen=CAP_BASE_SPAN + 10)

    @property
    def done(self) -> bool:
        return self.state == "DONE"

    @property
    def pressed(self) -> bool:
        with self._press_lock:
            return self._pressed

    @property
    def last_event(self) -> EntryPauseEvent | None:
        return self.events[-1] if self.events else None

    def set_delay(self, delay_s: float) -> None:
        self.delay_s = float(delay_s)

    def reset(self) -> None:
        """Reset state machine for a new stage run."""
        with self._press_lock:
            self._pressed = False
        self.state = "IDLE"
        self._press_why = self.trigger
        self._run = 0
        self._gap = 99
        self._t_first_run = None
        self._t_icon = None
        self._t_press = None
        self._ts_offset = None
        self._report_at = 0.0
        self._widths.clear()
        self._diffs.clear()

    def press_deadline(self) -> float | None:
        """Return target ``perf_counter`` press timestamp once icon appears in `predict` mode."""
        if (
            self.trigger != "predict"
            or self._t_icon is None
            or self.state != "WAIT"
            or self.pressed
        ):
            return None
        offset = self._ts_offset if self._ts_offset is not None else 0.0
        return self._t_icon + self.delay_s + offset

    def note_external_press(self, t: float | None = None, why: str = "predict/timer") -> bool:
        """Atomically record a pause triggered by an external high-precision timer."""
        if not self._claim_press():
            return False
        raw_t = time.perf_counter() if t is None else float(t)
        offset = self._ts_offset if self._ts_offset is not None else 0.0
        self._t_press = raw_t - offset
        self._press_why = why
        self._report_at = self._t_press + self.settle_s
        self.state = "REPORT"
        return True

    def _claim_press(self) -> bool:
        with self._press_lock:
            if self._pressed:
                return False
            self._pressed = True
            return True

    def _trigger_pause(self, t: float, why: str) -> None:
        if not self._claim_press():
            return
        self._t_press = float(t)
        self._press_why = why
        self._report_at = self._t_press + self.settle_s
        self.state = "REPORT"
        if self._on_pause is not None:
            try:
                self._on_pause()
            except Exception:
                logger.exception("EntryPause on_pause callback failed")

    def _cap_started(self, bar: BarMeasurement) -> bool:
        diff = float(bar.cap_diff)
        started = False
        if bar.phase is not None and bar.width <= 40 and len(self._diffs) >= CAP_BASE_FAR + 2:
            hist = list(self._diffs)
            base = float(np.median(hist[-CAP_BASE_SPAN:-CAP_BASE_FAR]))
            started = (diff - base) >= CAP_DIFF_RISE
        self._diffs.append(diff)
        return started

    def _finish(
        self,
        landing_frame: int | None,
        landing_width: int | None,
        paused: bool,
        note: str,
    ) -> EntryPauseEvent:
        gap = (
            (self._t_press - self._t_icon)
            if (self._t_press is not None and self._t_icon is not None)
            else None
        )
        ev = EntryPauseEvent(
            trigger=self._press_why,
            t_icon=self._t_icon,
            t_press=self._t_press,
            gap_s=gap,
            landing_frame=landing_frame,
            landing_width=landing_width,
            paused=paused,
            note=note,
        )
        self.events.append(ev)
        if self.auto_reset:
            self.reset()
        else:
            self.state = "DONE"
        return ev

    def on_tick(self, tick: RoiTick, hud: HudSnapshot) -> EntryPauseEvent | None:
        """Consume one ordered `RoiTick` + `HudSnapshot`.

        Returns an `EntryPauseEvent` once the sequence completes (or times out),
        otherwise `None`.
        """
        if self.state == "DONE":
            return None

        if tick.timespan_s > 0.0 and tick.mono_s > 0.0:
            offset = float(tick.mono_s) - float(tick.timespan_s)
            if self._ts_offset is None or offset < self._ts_offset:
                self._ts_offset = offset

        t = tick.timespan_s if tick.timespan_s > 0.0 else tick.mono_s
        running = None if hud.start_screen else hud.running

        if self.state == "IDLE":
            # Require UNKNOWN -> RUNNING transition so resuming from PAUSED mid-battle
            # is never misclassified as entering a new stage.
            if running is None:
                self.state = "ICON"
                self._run = 0
                self._gap = 99
            return None

        if self.state == "ICON":
            if running is True:
                if self._gap <= 2:
                    self._run += 1
                else:
                    self._run = 1
                    self._t_first_run = t
                self._gap = 0
                need = 1 if self.trigger == "cap" else 2
                if self._run >= need:
                    self._t_icon = self._t_first_run if self._t_first_run is not None else t
                    self._widths.clear()
                    self._diffs.clear()
                    if self.trigger == "predict":
                        self.state = "WAIT"
                    elif self.trigger == "cap":
                        self.state = "CAP"
                    else:
                        self.state = "START"
            else:
                self._gap += 1
                if self._gap > 2:
                    self._run = 0
            return None

        if self.state == "CAP":
            bar = classify_bar_strip(tick.bar_strip)
            if self._cap_started(bar):
                self._trigger_pause(t, "cap")
                return None
            if t - (self._t_icon if self._t_icon is not None else t) > GIVE_UP_S:
                return self._finish(None, None, False, "超时：没等到条帽亮")
            return None

        if self.state == "WAIT":
            if self.pressed:
                return None
            if self.fallback_cap and tick.bar_strip is not None:
                bar = classify_bar_strip(tick.bar_strip)
                if self._cap_started(bar):
                    self._trigger_pause(t, "predict+cap")
                    return None
            if t - (self._t_icon if self._t_icon is not None else t) >= self.delay_s:
                self._trigger_pause(t, "predict")
            return None

        if self.state == "START":
            width = max(0, measure_bar_strip(tick.bar_strip)[0])
            elapsed = t - (self._t_icon if self._t_icon is not None else t)
            hist = list(self._widths)
            hit = elapsed >= SCAN_DELAY_S and is_entry_start(width, hist[:-1] if hist else [])
            self._widths.append(width)
            if hit:
                self._trigger_pause(t, "bar")
                return None
            if elapsed > GIVE_UP_S:
                return self._finish(None, None, False, "超时：没等到费用条动")
            return None

        if self.state == "REPORT":
            if t < self._report_at:
                return None
            bar = classify_bar_strip(tick.bar_strip)
            if running is False:
                return self._finish(bar.phase, bar.width, True, "已停住")
            if running is True:
                return self._finish(None, None, False, "没停住（被吞）")
            return self._finish(bar.phase, bar.width, False, "图标读不到")

        return None
