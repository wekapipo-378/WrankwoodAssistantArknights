"""Battle-entry quick-pause state machine consuming `RoiTick` + `HudSnapshot`.

只有一种触发方式：speed（倍速键跳亮 = 开局帧 S，见 GLOSSARY.md / HANDOFF 4.18）。

- A（暂停键出现，连续 2 帧 RUNNING）只当闸门：防止在菜单里看到倍速键变亮就按键。
- A 之后盯倍速键白字区域的最亮像素：上一帧 < ``SPEED_DARK_MAX``、这一帧
  >= ``SPEED_WHITE_MIN``，就是开局帧 S，立刻按。不预测、不补偿。
- A 之后 ``GIVE_UP_S`` 秒没等到 S 就报"超时：没等到开局帧"，不补按、不兜底。

Zero Win32/WGC/filesystem coupling; the actual key press goes through the injected
`on_pause` callback protected by an atomic single-fire lock.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from waa.domain.state import HudSnapshot, RoiTick

from .cost_bar_clock import classify_bar_strip

logger = logging.getLogger("waa.clock.entry_pause")

TriggerMode = Literal["speed"]

# A 之后这么久还没等到开局帧就放弃（录像里 A->S 最长约 1.73s，实机 1.79s）
GIVE_UP_S = 3.0
# 开局帧判据（跳变）：倍速键白字区域最亮像素，前一帧低于 SPEED_DARK_MAX、
# 这一帧到 SPEED_WHITE_MIN 以上。录像真开局前一帧都在 128~185；
# AFA 的"有 >=245 就算"会被前一帧已是 214~242 的画面误触发。
SPEED_DARK_MAX = 200
SPEED_WHITE_MIN = 245
# 按完多久读落点（要等按键生效 + 图标翻面）
SETTLE_S = 0.45


def is_game_start(prev_peak: int | None, peak: int | None) -> bool:
    """倍速键是否在这一帧从暗跳成纯白（= 开局帧 S）。"""
    return (
        prev_peak is not None
        and peak is not None
        and int(prev_peak) < SPEED_DARK_MAX
        and int(peak) >= SPEED_WHITE_MIN
    )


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
    """State machine: `IDLE -> ICON -> SPEED -> REPORT -> DONE`."""

    def __init__(
        self,
        *,
        trigger: TriggerMode = "speed",
        on_pause: Callable[[], None] | None = None,
        auto_reset: bool = False,
        settle_s: float = SETTLE_S,
    ) -> None:
        if trigger != "speed":
            raise ValueError(f"Unsupported entry_pause trigger: {trigger!r}")
        self.trigger: TriggerMode = trigger
        self._on_pause = on_pause
        self.auto_reset = bool(auto_reset)
        self.settle_s = max(0.0, float(settle_s))

        self._press_lock = threading.Lock()
        self.state: str = "IDLE"
        self.events: list[EntryPauseEvent] = []

        self._pressed = False
        self._run = 0
        self._gap = 99
        self._t_first_run: float | None = None
        self._t_icon: float | None = None
        self._t_press: float | None = None
        self._sp_prev: int | None = None
        self._report_at = 0.0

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

    def reset(self) -> None:
        """Reset state machine for a new stage run."""
        with self._press_lock:
            self._pressed = False
        self.state = "IDLE"
        self._run = 0
        self._gap = 99
        self._t_first_run = None
        self._t_icon = None
        self._t_press = None
        self._sp_prev = None
        self._report_at = 0.0

    def _claim_press(self) -> bool:
        with self._press_lock:
            if self._pressed:
                return False
            self._pressed = True
            return True

    def _trigger_pause(self, t: float) -> None:
        if not self._claim_press():
            return
        self._t_press = float(t)
        self._report_at = self._t_press + self.settle_s
        self.state = "REPORT"
        if self._on_pause is not None:
            try:
                self._on_pause()
            except Exception:
                logger.exception("EntryPause on_pause callback failed")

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
            trigger=self.trigger,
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
                # 上一次 RUNNING 在 2 帧以内就接着数：HUD 淡入期中间掉一帧 UNKNOWN
                # 不该把 A 整个推后。
                if self._gap <= 2:
                    self._run += 1
                else:
                    self._run = 1
                    self._t_first_run = t
                self._gap = 0
                if self._run >= 2:
                    # A 记"第一次看到"的时刻，不是确认的那一帧
                    self._t_icon = self._t_first_run if self._t_first_run is not None else t
                    # 确认 A 的这一帧就开始记倍速键亮度，下一帧才能判跳变。
                    # A 认晚了（倍速键已经是白的）不会触发，只会走超时。
                    self._sp_prev = tick.speed_peak
                    self.state = "SPEED"
            else:
                self._gap += 1
                if self._gap > 2:
                    self._run = 0
            return None

        if self.state == "SPEED":
            peak = tick.speed_peak
            prev, self._sp_prev = self._sp_prev, peak
            if is_game_start(prev, peak):
                self._trigger_pause(t)
                return None
            if t - (self._t_icon if self._t_icon is not None else t) > GIVE_UP_S:
                return self._finish(None, None, False, "超时：没等到开局帧")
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
