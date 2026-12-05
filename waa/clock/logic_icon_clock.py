"""HUD-icon stopwatch frame clock integrating 1X-equivalent logical seconds.

Key fixes over legacy `waa/core/logic_clock.py`:
- Eliminates wall-clock `_acc_s / _period_s` division (which caused phantom +9 frame
  jumps when switching from bullet time 0.2X to 2X with a 0.9-frame remainder).
  Instead accumulates 1X-equivalent logical seconds (`_acc_game_s += dt * eff_speed`)
  and ticks every fixed `TICK_S = 1/30` s.
- Adds start-of-battle `arm` gate (`armed=False` refuses to accumulate frames during
  the ~1.75s battle fade-in before frame 0), with optional auto-arm from `tick.bar_strip`.
- Removes duplicate `set_split` and removes internal `WindowsCapture` (consumes
  Channel-A `RoiTick` + `HudSnapshot` from the single global `CaptureBus`).
"""

from __future__ import annotations

import collections
import threading
import time

from waa.domain.state import ClockSnapshot, HudSnapshot, RoiTick
from waa.perception.hud_detector import IconState

from .cost_bar_clock import (
    bar_strip_has_detail,
    looks_like_cost_bar_strip,
    measure_bar_strip,
)
from .lifecycle import BattleLifecycleTracker

LOGIC_HZ = 30.0
TICK_S = 1.0 / LOGIC_HZ
LOGIC_FRAME_S = TICK_S
LOGIC_FRAME_MS = TICK_S * 1000.0

SPEED_1X = 1.0
SPEED_2X = 2.0
SPEED_BULLET = 0.2

_EPS = 1e-9
LONG_GAP_S = 0.15
SPLIT_MAX_GAP_S = 0.1
AUTO_ARM_FILL_MAX_W = 60


def effective_speed(speed_m: float, bullet: bool = False) -> float:
    """Return effective logical speed multiplier: 0.2X bullet, 2.0X fast, 1.0X normal."""
    if bullet:
        return SPEED_BULLET
    return SPEED_2X if float(speed_m) >= 1.5 else SPEED_1X


def logic_period_s(speed_m: float, bullet: bool = False) -> float:
    """Wall-clock duration of one logical frame at the given speed mode."""
    return TICK_S / effective_speed(speed_m, bullet)


def _icon_state_from_hud(hud: HudSnapshot) -> IconState:
    if hud.start_screen or hud.running is None:
        return IconState.UNKNOWN
    return IconState.RUNNING if hud.running else IconState.PAUSED


class LogicIconClock:
    """Stopwatch-style `FrameClock` driven by HUD pause/speed/bullet-time state."""

    def __init__(
        self,
        *,
        split: bool = True,
        auto_arm_from_bar: bool = True,
        require_hud: bool = True,
        lifecycle: BattleLifecycleTracker | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

        self._split = bool(split)
        self._auto_arm_from_bar = bool(auto_arm_from_bar)
        self._lifecycle = (
            lifecycle
            if lifecycle is not None
            else BattleLifecycleTracker(require_hud=require_hud)
        )

        self._armed = False
        self._count = 0
        self._acc_game_s = 0.0
        self._last_ts: float | None = None
        self._last_synced_frame: int | None = None

        self._state = IconState.UNKNOWN
        self._speed_m = SPEED_1X
        self._bullet = False
        self._eff_speed = SPEED_1X

        self._frames = 0
        self._running_s = 0.0
        self._game_time_s = 0.0
        self._paused_s = 0.0
        self._unknown_s = 0.0
        self._long_gaps = 0
        self._regressions = 0
        self._last_regressed = False
        self._last_delta_s = 0.0
        self._max_delta_s = 0.0
        self._intervals: collections.deque[float] = collections.deque(maxlen=120)

        self._snapshot = ClockSnapshot(
            pkt_seq=0,
            sample_ts=0.0,
            frame=0,
            uncertainty=0,
            in_battle=False,
            out_of_battle_s=0.0,
            armed=False,
            running=None,
            speed_m=SPEED_1X,
            bullet=False,
            neg_cost=False,
            phase=None,
            cycle_len=None,
            rate_percent=None,
            bar_width=None,
            warn="",
            source="logic_icon",
        )

    # ---- Diagnostic properties & configuration ----
    @property
    def split(self) -> bool:
        with self._lock:
            return self._split

    def set_split(self, enabled: bool) -> None:
        """Toggle half-frame splitting on RUNNING <-> PAUSED transitions."""
        with self._lock:
            self._split = bool(enabled)

    @property
    def auto_arm_from_bar(self) -> bool:
        with self._lock:
            return self._auto_arm_from_bar

    @property
    def logic_frame_count(self) -> int:
        with self._lock:
            return self._count

    @property
    def accumulated_game_time_s(self) -> float:
        """Sub-frame 1X-equivalent remainder in seconds, always in [0, 1/30)."""
        with self._lock:
            return self._acc_game_s

    @property
    def accumulated_game_time_ms(self) -> float:
        """Sub-frame 1X-equivalent remainder in milliseconds."""
        with self._lock:
            return self._acc_game_s * 1000.0

    @property
    def running_s(self) -> float:
        with self._lock:
            return self._running_s

    @property
    def game_time_s(self) -> float:
        with self._lock:
            return self._game_time_s

    @property
    def regressions(self) -> int:
        with self._lock:
            return self._regressions

    @property
    def long_gaps(self) -> int:
        with self._lock:
            return self._long_gaps

    @property
    def render_fps(self) -> float:
        with self._lock:
            valid = [d for d in self._intervals if d > 0.0]
            if not valid:
                return 0.0
            mean = sum(valid) / len(valid)
            return 1.0 / mean if mean > 0.0 else 0.0

    # ---- FrameClock protocol ----
    def snapshot(self) -> ClockSnapshot:
        with self._lock:
            return self._snapshot

    def wait_settled(self, min_seq: int, timeout_s: float = 0.5) -> ClockSnapshot:
        target = int(min_seq)
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            while self._snapshot.pkt_seq < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                self._cond.wait(timeout=remaining)
            return self._snapshot

    def start_battle(self) -> None:
        """看到开局帧 S：从第 0 帧起积分。"""
        self.arm(0)

    def arm(self, frame: int = 0) -> None:
        """Explicitly arm the clock at ``frame`` and start integrating subsequent ticks."""
        with self._cond:
            self._count = max(0, int(frame))
            self._acc_game_s = 0.0
            self._armed = True
            self._last_ts = None
            self._last_synced_frame = None
            self._last_regressed = False
            self._last_delta_s = 0.0
            self._lifecycle.reset()
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=self._count,
                uncertainty=0,
                in_battle=self._snapshot.in_battle,
                out_of_battle_s=0.0,
                armed=True,
                running=self._snapshot.running,
                speed_m=self._speed_m,
                bullet=self._bullet,
                neg_cost=False,
                phase=None,
                cycle_len=None,
                rate_percent=None,
                bar_width=self._snapshot.bar_width,
                warn="",
                source="logic_icon",
            )
            self._cond.notify_all()

    def disarm(self, frame: int = 0) -> None:
        """Reset to ``frame`` in unarmed state (blocks accumulation until armed)."""
        with self._cond:
            self._count = max(0, int(frame))
            self._acc_game_s = 0.0
            self._armed = False
            self._last_ts = None
            self._last_synced_frame = None
            self._last_regressed = False
            self._last_delta_s = 0.0
            self._lifecycle.reset()
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=self._count,
                uncertainty=0,
                in_battle=False,
                out_of_battle_s=0.0,
                armed=False,
                running=None,
                speed_m=self._speed_m,
                bullet=self._bullet,
                neg_cost=False,
                phase=None,
                cycle_len=None,
                rate_percent=None,
                bar_width=None,
                warn="",
                source="logic_icon",
            )
            self._cond.notify_all()

    def resync(self) -> None:
        """Preserve frame count while resetting sub-frame remainder and time anchor."""
        with self._cond:
            self._acc_game_s = 0.0
            self._last_ts = None
            self._last_synced_frame = None
            self._last_regressed = False
            self._cond.notify_all()

    def rebase(self, timestamp_s: float) -> None:
        """Switch time base without treating the jump between clocks as game time."""
        with self._lock:
            self._last_ts = float(timestamp_s)
            self._last_delta_s = 0.0
            self._last_regressed = False

    def advance_blind(self, frames: int = 1) -> int:
        n = max(0, int(frames))
        with self._cond:
            if n > 0:
                self._count += n
                self._acc_game_s = 0.0
                self._last_synced_frame = None
                self._snapshot = ClockSnapshot(
                    pkt_seq=self._snapshot.pkt_seq,
                    sample_ts=self._snapshot.sample_ts,
                    frame=self._count,
                    uncertainty=0,
                    in_battle=self._snapshot.in_battle,
                    out_of_battle_s=self._snapshot.out_of_battle_s,
                    armed=self._armed,
                    running=self._snapshot.running,
                    speed_m=self._speed_m,
                    bullet=self._bullet,
                    neg_cost=False,
                    phase=None,
                    cycle_len=None,
                    rate_percent=None,
                    bar_width=self._snapshot.bar_width,
                    warn="",
                    source="logic_icon",
                )
                self._cond.notify_all()
            return self._count

    def sync_to(self, frame: int, *, reset_remainder: bool = False) -> ClockSnapshot:
        """Zero-drift calibration hook called by `HybridClock` while master is healthy."""
        target = max(0, int(frame))
        with self._cond:
            self._armed = True
            self._count = target
            if reset_remainder or self._last_synced_frame != target:
                self._acc_game_s = 0.0
                self._last_synced_frame = target
            elif self._acc_game_s >= TICK_S:
                self._acc_game_s = max(0.0, TICK_S - 1e-6)
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=self._count,
                uncertainty=0,
                in_battle=self._snapshot.in_battle,
                out_of_battle_s=self._snapshot.out_of_battle_s,
                armed=True,
                running=self._snapshot.running,
                speed_m=self._speed_m,
                bullet=self._bullet,
                neg_cost=False,
                phase=None,
                cycle_len=None,
                rate_percent=None,
                bar_width=self._snapshot.bar_width,
                warn="",
                source="logic_icon",
            )
            snap = self._snapshot
            self._cond.notify_all()
        return snap

    # ---- Integration internals ----
    def _add_state_time_locked(
        self,
        state: IconState,
        dt: float,
        eff_speed: float,
    ) -> None:
        if dt <= 0.0:
            return
        if state == IconState.RUNNING:
            game_dt = dt * eff_speed
            self._acc_game_s += game_dt
            self._running_s += dt
            self._game_time_s += game_dt
        elif state == IconState.PAUSED:
            self._paused_s += dt
        else:
            self._unknown_s += dt

    def on_tick(self, tick: RoiTick, hud: HudSnapshot) -> ClockSnapshot:
        ts = tick.timespan_s if tick.timespan_s > 0.0 else tick.mono_s
        has_strip = (
            tick.bar_strip is not None
            and getattr(tick.bar_strip, "size", 0) > 0
        )
        width: int | None = None
        cap_bright = False
        bar_visible = False
        has_detail = False
        if has_strip:
            icon_white = getattr(tick, "cost_icon_white", None)
            width, cap_bright, _cap_diff = measure_bar_strip(tick.bar_strip, icon_white)
            bar_visible = looks_like_cost_bar_strip(tick.bar_strip, icon_white)
            has_detail = bar_strip_has_detail(tick.bar_strip)

        state = _icon_state_from_hud(hud)
        speed_m = float(hud.speed_m)
        bullet = bool(hud.bullet)
        cur_eff_speed = effective_speed(speed_m, bullet)

        with self._cond:
            self._frames += 1
            self._last_regressed = False

            lc = self._lifecycle.update(
                hud,
                bar_visible=bar_visible,
                bar_has_detail=has_detail,
                bar_width=width if bar_visible else None,
                now_s=ts,
                armed=self._armed,
            )

            if lc.should_arm_zero:
                self._count = 0
                self._acc_game_s = 0.0
                self._armed = False
                self._last_synced_frame = None
                self._last_ts = ts
            elif lc.should_resync:
                self._acc_game_s = 0.0
                self._last_synced_frame = None
                self._last_ts = ts

            prev_state = self._state
            prev_eff_speed = self._eff_speed
            self._state = state
            self._speed_m = speed_m
            self._bullet = bullet
            self._eff_speed = cur_eff_speed

            if not lc.in_battle:
                self._last_ts = ts
                self._last_delta_s = 0.0
            elif not self._armed:
                # Gate: never accumulate frames before frame-0 arm!
                if (
                    self._auto_arm_from_bar
                    and bar_visible
                    and width is not None
                    and (
                        (width == 0 and cap_bright)
                        or (4 <= width <= AUTO_ARM_FILL_MAX_W)
                    )
                ):
                    self._armed = True
                    self._count = 0
                    self._acc_game_s = 0.0
                    self._last_synced_frame = None
                self._last_ts = ts
                self._last_delta_s = 0.0
            else:
                if self._last_ts is None:
                    self._last_ts = ts
                    self._last_delta_s = 0.0
                else:
                    dt = ts - self._last_ts
                    self._last_ts = ts
                    if dt < 0.0:
                        self._regressions += 1
                        self._last_regressed = True
                        dt = 0.0
                    if dt > LONG_GAP_S:
                        self._long_gaps += 1
                    self._last_delta_s = dt
                    if dt > self._max_delta_s:
                        self._max_delta_s = dt
                    if dt > 0.0:
                        self._intervals.append(dt)

                    do_split = (
                        self._split
                        and prev_state != state
                        and dt <= SPLIT_MAX_GAP_S
                        and prev_state in (IconState.RUNNING, IconState.PAUSED)
                        and state in (IconState.RUNNING, IconState.PAUSED)
                    )
                    if do_split:
                        half = dt * 0.5
                        self._add_state_time_locked(prev_state, half, prev_eff_speed)
                        self._add_state_time_locked(state, half, cur_eff_speed)
                    else:
                        self._add_state_time_locked(state, dt, cur_eff_speed)

                    while self._acc_game_s + _EPS >= TICK_S:
                        self._count += 1
                        self._acc_game_s -= TICK_S
                    if self._acc_game_s < 0.0:
                        self._acc_game_s = 0.0

            snap = ClockSnapshot(
                pkt_seq=int(tick.seq),
                sample_ts=float(ts),
                frame=self._count,
                uncertainty=0,
                in_battle=lc.in_battle,
                out_of_battle_s=lc.out_of_battle_s,
                armed=self._armed,
                running=hud.running if lc.in_battle else None,
                speed_m=speed_m,
                bullet=bullet,
                neg_cost=False,
                phase=None,
                cycle_len=None,
                rate_percent=None,
                bar_width=width if lc.in_battle else None,
                warn="",
                source="logic_icon",
            )
            self._snapshot = snap
            self._cond.notify_all()
        return snap
