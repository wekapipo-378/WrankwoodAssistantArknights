"""Cost-bar visual frame clock (fp24 DP accumulator + adaptive strip measurement).

Consumes compact Channel-A `RoiTick.bar_strip` (10x195 uint8, reference x=1725..1920,
y=809..819) and `RoiTick.sign_roi` (11x85 uint8). Zero full-frame resizing, zero
module-level mutable scale globals, and strictly read-only on all input buffers.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from waa.domain.axis import RateEvent
from waa.domain.state import ClockSnapshot, HudSnapshot, RoiTick

from .cost_calib import infer_rate, split_cycles
from .cost_model import BAR_W, EPS, SCALE, SPEED, measured_width, raw_width
from .cost_sign import read_sign_roi
from .lifecycle import BattleLifecycleTracker

logger = logging.getLogger("waa.clock.cost_bar")

# Reference coordinates inside CaptureBus bar_strip (10x195, origin at ref x=1725, y=809)
STRIP_X_OFFSET = 1725
STRIP_Y_OFFSET = 809
STRIP_W = 195
STRIP_H = 10

STRIP_BODY_Y0 = 2   # ref y=811
STRIP_BODY_Y1 = 8   # ref y=817 (6 rows)

STRIP_REF_X0, STRIP_REF_X1 = 3, 8      # ref x=1728..1733
STRIP_CAP_X0, STRIP_CAP_X1 = 12, 14    # ref x=1737..1739
STRIP_BAR_X0, STRIP_BAR_X1 = 15, 195   # ref x=1740..1920 (180px slot)

# Empirical 100% DP bar widths for phases 2/30..29/30
FILL_WIDTHS: tuple[int, ...] = (
    5, 12, 18, 24, 30, 37, 43, 49, 55, 62,
    68, 74, 80, 86, 93, 99, 105, 111, 118, 124,
    130, 136, 143, 149, 155, 161, 168, 174,
)

FULL_MIN = 178
FULL_BRIGHT = 230.0
# 选方向时底部 UI 调暗约 0.6 倍：满条门槛按费用图标白度等比降（图标平常 255 → 门槛 230 不变）。
# 图标读不到或太暗（画面切走 / 被挡）就照旧用 230，门槛只会比原来低、不会比原来高。
ICON_WHITE_MIN = 120


def _full_bright(white: float | None) -> float:
    if white is None or white < ICON_WHITE_MIN:
        return FULL_BRIGHT
    return FULL_BRIGHT * min(255.0, float(white)) / 255.0
CAP_DARK = 5.0
ADAPTIVE_MIN_GAP = 12.0
ADAPTIVE_MIN_ROWS = 4


@dataclass(frozen=True)
class BarMeasurement:
    """Single-tick visual measurement of the DP cost bar strip."""

    cap_diff: float
    width: int
    cap_bright: bool
    phase: int | None
    kind: str  # "0/30" | "1/30" | "fill" | "full"


def _to_gray_2d(arr: np.ndarray) -> np.ndarray:
    """Convert BGR/BGRA/gray array to a 2D float/uint8 view without mutating input."""
    if arr.ndim == 2:
        return arr
    return (
        0.114 * arr[:, :, 0]
        + 0.587 * arr[:, :, 1]
        + 0.299 * arr[:, :, 2]
    )


def _extract_strip_body(bar_strip: np.ndarray | None) -> np.ndarray:
    """Slice the 6-row bar body (rows 2..8 of the 10x195 strip) without mutation."""
    if bar_strip is None or getattr(bar_strip, "size", 0) == 0:
        return np.empty((0, 0), dtype=np.uint8)
    arr = np.asarray(bar_strip)
    if arr.ndim < 2 or arr.shape[0] <= 0 or arr.shape[1] < STRIP_BAR_X1:
        return np.empty((0, 0), dtype=np.uint8)
    gray = _to_gray_2d(arr)
    if gray.shape[0] >= STRIP_BODY_Y1:
        return gray[STRIP_BODY_Y0:STRIP_BODY_Y1, :]
    return gray


def _run_from_slot_start(
    body: np.ndarray,
    threshold: float,
    min_rows: int = 3,
) -> int:
    """Measure contiguous bright run starting within the left 3 columns of the slot."""
    sub = body[:, STRIP_BAR_X0:STRIP_BAR_X1]
    if sub.size == 0:
        return 0
    eff_min_rows = min(min_rows, max(1, int(sub.shape[0])))
    cols = (sub > threshold).sum(axis=0) >= eff_min_rows
    n = len(cols)
    start: int | None = None
    for i in range(min(3, n)):
        if cols[i]:
            start = i
            break
    if start is None:
        return 0
    end = start
    while end + 1 < n and cols[end + 1]:
        end += 1
    return end + 1


def _track_level_strip(body: np.ndarray) -> float:
    """Robust empty-slot luminance estimate from the median of the rightmost 6 columns."""
    sub = body[:, STRIP_BAR_X0:STRIP_BAR_X1]
    if sub.size == 0:
        return 0.0
    cm = sub.mean(axis=0)
    return float(np.median(cm[-6:]))


def _otsu_threshold(values: np.ndarray) -> int:
    """1D Otsu threshold over [0, 255] values."""
    vals = np.clip(np.rint(np.asarray(values, dtype=np.float32)), 0, 255).astype(np.int32)
    if vals.size == 0:
        return 128
    hist = np.bincount(vals, minlength=256).astype(np.float64)
    total = float(hist.sum())
    if total <= 0.0:
        return 128
    prob = hist / total
    omega = np.cumsum(prob)
    mu = np.cumsum(prob * np.arange(256, dtype=np.float64))
    mu_total = float(mu[-1])
    denom = omega * (1.0 - omega)
    sigma = np.zeros(256, dtype=np.float64)
    valid = denom > 1e-12
    sigma[valid] = ((mu_total * omega[valid] - mu[valid]) ** 2) / denom[valid]
    return int(np.argmax(sigma[1:255]) + 1)


def _adaptive_levels_strip(
    body: np.ndarray,
    white: float | None = None,
) -> tuple[float | None, float, float, float, bool]:
    """Dual-level adaptive threshold returning (threshold, track, low, high, is_full)."""
    sub = body[:, STRIP_BAR_X0:STRIP_BAR_X1]
    if sub.size == 0:
        return None, 0.0, 0.0, 0.0, False
    cm = sub.mean(axis=0).astype(np.float32)
    track = float(np.median(cm[-6:]))

    full_width = _run_from_slot_start(body, _full_bright(white), min_rows=ADAPTIVE_MIN_ROWS)
    if full_width >= FULL_MIN:
        med = float(np.median(cm))
        return None, track, med, med, True

    if track < 20.0:
        return None, track, track, track, False

    cut = _otsu_threshold(cm)
    low = cm[cm <= cut]
    high = cm[cm > cut]
    if low.size == 0 or high.size == 0:
        return None, track, track, track, False
    lo = float(np.median(low))
    hi = float(np.median(high))
    if hi - lo < ADAPTIVE_MIN_GAP:
        return None, track, lo, hi, False

    threshold = lo + 0.5 * (hi - lo)
    threshold = max(lo + 2.0, min(hi - 2.0, threshold))
    return threshold, track, lo, hi, False


def _adaptive_width_strip(body: np.ndarray, white: float | None = None) -> int:
    """Measure cost bar fill width using dual-level adaptive thresholding."""
    threshold, _track, _lo, _hi, full = _adaptive_levels_strip(body, white)
    if full:
        return STRIP_BAR_X1 - STRIP_BAR_X0
    if threshold is None:
        return 0
    return _run_from_slot_start(body, threshold, min_rows=ADAPTIVE_MIN_ROWS)


def measure_bar_strip(
    bar_strip: np.ndarray | None, white: float | None = None
) -> tuple[int, bool, float]:
    """Measure `(width, cap_bright, cap_diff)` from a 10x195 `bar_strip` ROI."""
    body = _extract_strip_body(bar_strip)
    if body.size == 0:
        return 0, False, 0.0
    ref = float(body[:, STRIP_REF_X0:STRIP_REF_X1].mean())
    cap = float(body[:, STRIP_CAP_X0:STRIP_CAP_X1].mean())
    cap_diff = cap - ref
    width = _adaptive_width_strip(body, white)
    return width, cap_diff >= CAP_DARK, cap_diff


def classify_bar_strip(bar_strip: np.ndarray | None, white: float | None = None) -> BarMeasurement:
    """Classify a 10x195 `bar_strip` ROI into 100%-rate phase/kind（white = 费用图标白度）."""
    width, cap_bright, cap_diff = measure_bar_strip(bar_strip, white)
    if width >= FULL_MIN:
        return BarMeasurement(cap_diff, BAR_W, cap_bright, 30, "full")
    if width >= 4:
        idx = min(range(len(FILL_WIDTHS)), key=lambda i: abs(FILL_WIDTHS[i] - width))
        return BarMeasurement(cap_diff, width, cap_bright, idx + 2, "fill")
    if not cap_bright:
        return BarMeasurement(cap_diff, width, False, 0, "0/30")
    return BarMeasurement(cap_diff, width, True, 1, "1/30")


def bar_strip_has_detail(bar_strip: np.ndarray | None) -> bool:
    """Return True if the bar strip has luminance variance (not a solid-color screen)."""
    body = _extract_strip_body(bar_strip)
    if body.size == 0:
        return False
    return float(body.max()) - float(body.min()) >= 5.0


def looks_like_cost_bar_strip(bar_strip: np.ndarray | None, white: float | None = None) -> bool:
    """Heuristic check for whether `bar_strip` resembles an in-battle cost bar."""
    body = _extract_strip_body(bar_strip)
    if body.shape[0] < 6 or body.shape[1] < STRIP_BAR_X1:
        return False
    width, _cap_bright, _cap_diff = measure_bar_strip(bar_strip, white)
    if width >= FULL_MIN or width >= 174:
        return True
    track = _track_level_strip(body)
    if not (25.0 <= track <= 235.0):
        return False
    right = body[:, STRIP_BAR_X1 - 6 : STRIP_BAR_X1]
    return 25.0 <= float(right.mean()) <= 240.0 and float(right.std()) < 35.0


class CostBarClock:
    """Master battle frame clock driven by the DP cost bar fp24 visual state machine.

    Implements `RateAwareClock`. Thread-safe for concurrent `snapshot()`,
    `wait_settled()`, `advance_blind()`, `arm()`, `resync()`, and `set_rate_events()`.
    """

    MAX_JUMP = 12
    MATCH_TOL = 1
    MAX_JUMP_CAP = 120
    FRAME_RATE_MAX = 60.0
    FAIL_RELOCK_COUNT = 3
    NEG_CONFIRM_FRAMES = 2
    # 暂停图标稳定这么久没见过「运行」，就认定游戏停着、帧号不往前推。
    # 实机：按暂停 / 子弹步进停下后，游戏最多再走帧 0.15 秒；
    # 误读（回费那一帧空条、进子弹时间时条帽闪亮被认成下一帧）都在暂停 0.38 秒以后。
    PAUSED_HOLD_S = 0.3

    def __init__(
        self,
        rate_percent: float = 100.0,
        *,
        neg_override: bool | None = None,
        neg_speed: int | None = None,
        neg_declared: bool = True,
        rate_candidates: list[float] | None = None,
        auto_detect: bool = True,
        require_hud: bool = True,
        lifecycle: BattleLifecycleTracker | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

        self._base_rate_percent = float(rate_percent)
        self._rate_percent = float(rate_percent)
        self._neg_override = neg_override
        self._base_neg_declared = bool(neg_declared)
        self._neg_declared = bool(neg_declared)

        self._rate_candidates = self._normalize_candidates(rate_candidates, self._rate_percent)
        self._auto_detect = bool(auto_detect and self._rate_candidates)

        self._required = SCALE
        self._eps = EPS
        self._base_normal_speed = (
            max(1, int(round(SPEED * self._base_rate_percent / 100.0)))
            if self._base_rate_percent > 0.0
            else 0
        )
        self._base_neg_speed = (
            int(neg_speed)
            if neg_speed is not None and int(neg_speed) > 0
            else (max(1, self._base_normal_speed // 2) if self._base_normal_speed > 0 else 0)
        )
        self._normal_speed = self._base_normal_speed
        self._neg_speed = self._base_neg_speed
        self._speed = self._normal_speed
        self._neg = False

        self._acc = 0
        self._since = 0
        self._frame = 0
        self._uncertainty = 0
        self._last_delta = 0
        self._manual_rate: float | None = None
        self._warn = ""

        self._need_anchor = True
        self._arm_pending = True
        self._armed = False
        self._reanchored_on_last_tick = False
        self._last_update_t: float | None = None
        self._fail_streak = 0

        self._neg_pending: bool | None = None
        self._neg_hits = 0

        self._pending_rate: float | None = None
        self._pending_hits = 0
        self._rate_samples: list[tuple[int, bool, bool | None]] = []
        self._cycle_pending_rate: float | None = None
        self._cycle_pending_hits = 0

        self._rate_events: list[RateEvent] = []
        self._rate_callback: Callable[[RateEvent], None] | None = None

        self._lifecycle = (
            lifecycle
            if lifecycle is not None
            else BattleLifecycleTracker(require_hud=require_hud)
        )
        self._running: bool | None = None
        self._last_running_t: float | None = None

        self._snapshot = ClockSnapshot(
            pkt_seq=0,
            sample_ts=0.0,
            frame=0,
            uncertainty=0,
            in_battle=False,
            out_of_battle_s=0.0,
            armed=False,
            running=None,
            speed_m=1.0,
            bullet=False,
            neg_cost=False,
            phase=None,
            cycle_len=None,
            rate_percent=self._rate_percent,
            bar_width=None,
            warn="",
            source="cost_bar",
        )

    @staticmethod
    def _normalize_candidates(
        values: list[float] | tuple[float, ...] | set[float] | float | None,
        fallback: float,
    ) -> list[float]:
        if values is None:
            raw_list: list[object] = []
        elif isinstance(values, (list, tuple, set)):
            raw_list = list(values)
        else:
            raw_list = [values]
        out: list[float] = []
        seen: set[float] = set()
        for v in [*raw_list, fallback]:
            try:
                rate = float(v)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if rate <= 0.0:
                continue
            rate = round(rate, 4)
            if rate in seen:
                continue
            seen.add(rate)
            out.append(rate)
        return sorted(out)

    # ---- Diagnostic properties ----
    @property
    def frame(self) -> int:
        with self._lock:
            return self._frame

    @property
    def frame_hi(self) -> int:
        with self._lock:
            return self._frame + self._uncertainty

    @property
    def last_delta(self) -> int:
        with self._lock:
            return self._last_delta

    @property
    def reanchored_on_last_tick(self) -> bool:
        with self._lock:
            return self._reanchored_on_last_tick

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

    def arm(self, frame: int = 0) -> None:
        with self._cond:
            self._reset_counter_locked(max(0, int(frame)))
            self._arm_pending = True
            self._armed = False
            self._lifecycle.reset()
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=self._frame,
                uncertainty=0,
                in_battle=False,
                out_of_battle_s=0.0,
                armed=False,
                running=self._running,
                speed_m=self._snapshot.speed_m,
                bullet=self._snapshot.bullet,
                neg_cost=self._neg,
                phase=None,
                cycle_len=None,
                rate_percent=self._rate_percent,
                bar_width=None,
                warn="",
                source="cost_bar",
            )
            self._cond.notify_all()

    def start_battle(self) -> None:
        """看到开局帧 S：从第 0 帧、相位 0 起数。

        不走起锚：起锚只定相位、不加帧号，S 那一帧若已读到 1/30 就会少算 1 帧。
        """
        self.arm(0)  # arm 自己会拿锁（不可重入），不能放进 with 里
        with self._cond:
            # 淡入干扰可能已把回费自动认错（如 100% 认成 50%），恢复成轴里填的
            self._set_rate_override_locked(None)
            if self._speed > 0:
                self._need_anchor = False

    def resync(self) -> None:
        with self._cond:
            self._need_anchor = True
            self._arm_pending = True
            self._armed = False
            self._fail_streak = 0
            self._uncertainty = 0
            self._last_update_t = None
            self._warn = ""
            self._cond.notify_all()

    def advance_blind(self, frames: int = 1) -> int:
        n = max(0, int(frames))
        with self._cond:
            if n > 0:
                if self._speed > 0:
                    for _ in range(n):
                        self._acc, self._since, _ = self._advance(
                            self._acc, self._since, self._speed
                        )
                        self._frame += 1
                else:
                    self._frame += n
                self._uncertainty = max(0, self._uncertainty - n)
                self._last_delta = n
                self._warn = ""
                self._last_update_t = None
                self._snapshot = ClockSnapshot(
                    pkt_seq=self._snapshot.pkt_seq,
                    sample_ts=self._snapshot.sample_ts,
                    frame=self._frame,
                    uncertainty=self._uncertainty,
                    in_battle=self._snapshot.in_battle,
                    out_of_battle_s=self._snapshot.out_of_battle_s,
                    armed=self._armed,
                    running=self._snapshot.running,
                    speed_m=self._snapshot.speed_m,
                    bullet=self._snapshot.bullet,
                    neg_cost=self._neg,
                    phase=self._since if self._armed else None,
                    cycle_len=self._current_cycle_len() if self._armed else None,
                    rate_percent=self._rate_percent,
                    bar_width=self._snapshot.bar_width,
                    warn="",
                    source="cost_bar",
                )
                self._cond.notify_all()
            return self._frame

    def rebase_frame(self, frame: int) -> ClockSnapshot:
        """Realign the integer frame count while keeping the locked fp24 phase.

        Used by `HybridClock` when recovering from a blind/zero-rate outage so
        frame numbers never jump backward and scheduled `RateEvent`s fire on time.
        """
        callbacks: list[RateEvent] = []
        with self._cond:
            self._frame = max(0, int(frame))
            callbacks = self._apply_rate_events_locked()
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=self._frame,
                uncertainty=self._uncertainty,
                in_battle=self._snapshot.in_battle,
                out_of_battle_s=self._snapshot.out_of_battle_s,
                armed=self._armed,
                running=self._snapshot.running,
                speed_m=self._snapshot.speed_m,
                bullet=self._snapshot.bullet,
                neg_cost=self._neg,
                phase=self._since if self._armed else None,
                cycle_len=self._current_cycle_len() if self._armed else None,
                rate_percent=self._rate_percent,
                bar_width=self._snapshot.bar_width,
                warn=self._warn,
                source="cost_bar",
            )
            snap = self._snapshot
            self._cond.notify_all()
        self._fire_rate_callbacks(callbacks)
        return snap

    # ---- RateAwareClock protocol ----
    def set_rate_events(self, events: list[RateEvent]) -> None:
        with self._lock:
            self._rate_events = sorted(events, key=lambda e: int(e.frame))
            self._set_rate_override_locked(None)

    def rate_events_done(self) -> bool:
        with self._lock:
            return not self._rate_events

    def set_rate_callback(self, cb: Callable[[RateEvent], None] | None) -> None:
        with self._lock:
            self._rate_callback = cb

    def _fire_rate_callbacks(self, events: list[RateEvent]) -> None:
        if not events:
            return
        with self._lock:
            cb = self._rate_callback
        if cb is None:
            return
        for ev in events:
            if ev.action_id is None:
                continue
            try:
                cb(ev)
            except Exception:
                logger.exception("Rate callback failed for %r", ev)

    # ---- Internal state resets & rate overrides ----
    def _reset_counter_locked(self, frame: int) -> None:
        self._frame = int(frame)
        self._acc = 0
        self._since = 0
        self._uncertainty = 0
        self._last_delta = 0
        self._neg = False
        self._speed = self._normal_speed
        self._pending_rate = None
        self._pending_hits = 0
        self._rate_samples.clear()
        self._cycle_pending_rate = None
        self._cycle_pending_hits = 0
        self._need_anchor = True
        self._reanchored_on_last_tick = False
        self._warn = ""
        self._last_update_t = None
        self._fail_streak = 0
        self._neg_pending = None
        self._neg_hits = 0
        self._last_running_t = None

    def _held_paused(self, running: bool | None, ts: float) -> bool:
        """暂停图标是暂停，且已经 ``PAUSED_HOLD_S`` 秒没见过运行（没见过就不算）。"""
        return (
            running is False
            and self._last_running_t is not None
            and ts - self._last_running_t > self.PAUSED_HOLD_S
        )

    def _set_rate_override_locked(self, value: float | None) -> None:
        if value is None:
            self._rate_percent = self._base_rate_percent
            self._required = SCALE
            self._eps = EPS
            self._normal_speed = self._base_normal_speed
            self._neg_speed = self._base_neg_speed
            self._neg_declared = self._base_neg_declared
            self._manual_rate = None
            self._auto_detect = bool(self._rate_candidates)
        else:
            rate = float(value)
            self._rate_percent = rate
            self._required = SCALE
            self._eps = EPS
            if rate <= 0.0:
                self._normal_speed = 0
                self._neg_speed = 0
            else:
                normal = max(1, int(round(SPEED * rate / 100.0)))
                self._normal_speed = normal
                self._neg_speed = max(1, normal // 2)
            self._neg_declared = True
            self._manual_rate = rate
            self._auto_detect = False

        self._reset_pending_locked()
        self._rate_samples.clear()
        self._cycle_pending_rate = None
        self._cycle_pending_hits = 0
        self._speed = self._neg_speed if self._neg else self._normal_speed
        self._uncertainty = 0
        self._warn = ""
        if self._armed and self._speed > 0:
            self._need_anchor = False
        elif self._speed <= 0:
            self._need_anchor = True

    def _apply_rate_events_locked(self) -> list[RateEvent]:
        due: list[RateEvent] = []
        while self._rate_events and self._frame >= int(self._rate_events[0].frame):
            due.append(self._rate_events.pop(0))
        for ev in due:
            self._set_rate_override_locked(ev.rate_percent)
        return due

    # ---- fp24 state machine ----
    def _width_at(self, acc: int) -> int:
        if self._required <= 0:
            return 0
        return measured_width(raw_width(acc / float(self._required)))

    def _cap_at(self, acc: int, speed: int) -> bool:
        nxt = acc + speed
        if nxt + self._eps >= self._required:
            nxt -= self._required
        return self._width_at(nxt) > 0

    def _error(self, acc: int, width: int, cap_bright: bool, speed: int) -> int:
        model = self._width_at(acc)
        obs_full = width >= FULL_MIN
        if model >= FULL_MIN:
            return 0 if obs_full else 40 + abs(model - width)
        if obs_full:
            return 40 + abs(model - width)
        if model == 0:
            if width != 0:
                return 40 + width
            return 0 if self._cap_at(acc, speed) == cap_bright else 30
        return abs(model - width)

    def _state_ok(self, acc: int, width: int, cap_bright: bool, speed: int) -> bool:
        return self._error(acc, width, cap_bright, speed) <= self.MATCH_TOL

    def _advance(self, acc: int, since: int, speed: int) -> tuple[int, int, bool]:
        acc += speed
        grant = acc + self._eps >= self._required
        if grant:
            acc -= self._required
            since = 0
        else:
            since += 1
        return acc, since, grant

    def _search(
        self,
        width: int,
        cap_bright: bool,
        limit: int,
        speed: int,
    ) -> tuple[int, int, int, int, int] | None:
        """Find minimum-error state in [0..limit] frames ahead.

        Returns `(k, acc, since, uncertainty, best_err)` or None if no state
        matches within `MATCH_TOL`.
        """
        if speed <= 0:
            return None
        acc, since = self._acc, self._since
        states: list[tuple[int, int, int, int]] = []
        for k in range(limit + 1):
            err = self._error(acc, width, cap_bright, speed)
            states.append((k, acc, since, err))
            if k == limit:
                break
            acc, since, _ = self._advance(acc, since, speed)
        best_err = min(s[3] for s in states)
        if best_err > self.MATCH_TOL:
            return None
        tied = [s for s in states if s[3] == best_err]
        k, best_acc, best_since, _ = min(tied, key=lambda s: s[0])
        k_max = max(s[0] for s in tied)
        return (k, best_acc, best_since, k_max - k, best_err)

    def _candidate_speeds(self, negative: bool) -> list[tuple[float, int, int]]:
        out: list[tuple[float, int, int]] = []
        for rate in self._rate_candidates:
            normal = max(1, int(round(SPEED * rate / 100.0)))
            speed = max(1, normal // 2) if negative else normal
            out.append((float(rate), normal, speed))
        return out

    def _active_speeds(self, negative: bool) -> list[tuple[float, int, int]]:
        if self._auto_detect:
            return self._candidate_speeds(negative)
        speed = self._neg_speed if negative else self._normal_speed
        if speed <= 0:
            return []
        return [(float(self._rate_percent), int(self._normal_speed), int(speed))]

    def _apply_rate_locked(self, rate: float, negative: bool) -> None:
        old = float(self._rate_percent)
        rate = float(rate)
        normal = max(1, int(round(SPEED * rate / 100.0)))
        self._rate_percent = rate
        self._normal_speed = normal
        self._neg_speed = max(1, normal // 2)
        self._neg = bool(negative)
        self._speed = self._neg_speed if self._neg else self._normal_speed
        self._reset_pending_locked()
        self._rate_samples.clear()
        self._cycle_pending_rate = None
        self._cycle_pending_hits = 0
        if abs(old - rate) > 1e-9:
            logger.info(
                "Auto-switched DP rate: %g%% -> %g%%%s",
                old,
                rate,
                " (neg)" if negative else "",
            )

    def _best_candidate(
        self,
        width: int,
        cap_bright: bool,
        negative: bool,
        limit: int | None = None,
    ) -> tuple[float, int, int, tuple[int, int, int, int, int]] | None:
        win = self.MAX_JUMP if limit is None else int(limit)
        best: tuple[
            tuple[int, float, float],
            float,
            int,
            int,
            tuple[int, int, int, int, int],
        ] | None = None
        for rate, normal, speed in self._candidate_speeds(negative):
            if speed == self._speed:
                continue
            found = self._search(width, cap_bright, win, speed)
            if found is None:
                continue
            err = found[4]
            key = (err, abs(rate - self._rate_percent), rate)
            if best is None or key < best[0]:
                best = (key, rate, normal, speed, found)
        if best is None:
            return None
        return best[1], best[2], best[3], best[4]

    def _confirm_candidate_locked(self, rate: float) -> bool:
        if self._pending_rate is not None and abs(self._pending_rate - rate) < 1e-9:
            self._pending_hits += 1
        else:
            self._pending_rate = float(rate)
            self._pending_hits = 1
        return self._pending_hits >= 2

    def _reset_pending_locked(self) -> None:
        self._pending_rate = None
        self._pending_hits = 0

    def _feed_rate_samples_locked(
        self,
        width: int,
        cap_bright: bool,
        neg_obs: bool | None,
    ) -> None:
        if not self._auto_detect or len(self._rate_candidates) <= 1:
            self._rate_samples.clear()
            return
        self._rate_samples.append((int(width), bool(cap_bright), neg_obs))
        if len(self._rate_samples) > 2000:
            del self._rate_samples[:-1200]
        widths = [s[0] for s in self._rate_samples]
        caps = [s[1] for s in self._rate_samples]
        negs = [s[2] for s in self._rate_samples]
        cycles = split_cycles(widths, caps, negs)
        if not cycles:
            return
        seg, cneg, _seg_caps, _start, _end = cycles[-1]
        if cneg is None or len(seg) < 10 or int(seg[0]) > 12:
            return
        cands = infer_rate(seg, cneg, rates=self._rate_candidates)
        if not cands or not cands[0].ok or cands[0].extra > 0:
            return
        rate = float(cands[0].rate)
        if abs(rate - self._rate_percent) < 1e-9:
            self._cycle_pending_rate = None
            self._cycle_pending_hits = 0
            return
        if (
            self._cycle_pending_rate is not None
            and abs(self._cycle_pending_rate - rate) < 1e-9
        ):
            self._cycle_pending_hits += 1
        else:
            self._cycle_pending_rate = rate
            self._cycle_pending_hits = 1
        if self._cycle_pending_hits >= 2:
            self._apply_rate_locked(rate, cneg)

    def _period(self, speed: int) -> int:
        if self._required <= 0 or speed <= 0:
            return 0
        acc = 0
        for n in range(1, 10001):
            acc += speed
            if acc + self._eps >= self._required:
                return n
        return 10000

    def _frames_until_grant(self, speed: int) -> int:
        if self._required <= 0 or speed <= 0:
            return 0
        acc, since = self._acc, self._since
        for n in range(1, 10001):
            acc, since, grant = self._advance(acc, since, speed)
            if grant:
                return n
        return 0

    def _current_cycle_len(self) -> int | None:
        if self._speed <= 0:
            return None
        return self._since + self._frames_until_grant(self._speed)

    def _jump_limit(self, dt: float | None, speed: int) -> int:
        period = self._period(speed)
        cap = self.MAX_JUMP_CAP
        if period > 1:
            cap = min(cap, period - 1)
        cap = max(self.MAX_JUMP, cap)
        if dt is None or dt <= 0.0:
            return min(self.MAX_JUMP, cap)
        est = int(math.ceil(dt * self.FRAME_RATE_MAX)) + 2
        return max(self.MAX_JUMP, min(est, cap))

    def _gap_ambiguous(
        self,
        dt: float | None,
        k: int,
        limit: int,
        speed: int,
    ) -> bool:
        if dt is None or dt <= 0.0 or k <= 1:
            return False
        period = self._period(speed)
        if period <= 1:
            return False
        est = int(math.ceil(dt * self.FRAME_RATE_MAX)) + 2
        if est <= limit:
            return False
        return (est - k) >= period - 2

    def _confirmed_neg_locked(self, neg_obs: bool | None) -> bool | None:
        if neg_obs is None:
            return None
        obs = bool(neg_obs)
        if self._neg_pending is not None and obs == self._neg_pending:
            self._neg_hits += 1
        else:
            self._neg_pending = obs
            self._neg_hits = 1
        if self._neg_hits >= self.NEG_CONFIRM_FRAMES:
            return obs
        return None

    def _update_fp24_locked(
        self,
        width: int,
        cap_bright: bool,
        neg_raw: bool | None,
        ts: float,
    ) -> None:
        dt = None if self._last_update_t is None else max(0.0, ts - self._last_update_t)
        self._last_update_t = ts
        self._reanchored_on_last_tick = False

        if self._rate_percent <= 0.0 or self._speed <= 0 or self._required <= 0:
            self._warn = "回费速度为 0：费用条不增长，帧号不可用；请检查回费速度设置"
            self._last_delta = 0
            self._uncertainty = 0
            return

        if self._neg_override is not None:
            neg_obs: bool | None = bool(self._neg_override)
        else:
            neg_obs = self._confirmed_neg_locked(neg_raw)

        self._feed_rate_samples_locked(width, cap_bright, neg_obs)

        if self._need_anchor:
            neg_state = self._neg if neg_obs is None else bool(neg_obs)
            best: tuple[
                tuple[int, float, float],
                float,
                int,
                tuple[int, int, int, int, int],
            ] | None = None
            for rate, _normal, speed in self._active_speeds(neg_state):
                period = max(1, self._period(speed))
                found = self._search(width, cap_bright, period, speed)
                if found is None and width >= FULL_MIN:
                    for start_acc in (self._required - 1, self._required - speed // 2):
                        if self._state_ok(start_acc, width, cap_bright, speed):
                            found = (0, start_acc, max(0, period - 1), 0, 0)
                            break
                if found is None:
                    continue
                err = found[4]
                key = (err, abs(rate - self._rate_percent), rate)
                if best is None or key < best[0]:
                    best = (key, rate, speed, found)
            if best is None:
                self._warn = (
                    f"费用条起锚失败（width={width}）：帧号不可用；"
                    "请检查费用条是否被遮挡、游戏 UI 是否为 100%"
                )
                self._last_delta = 0
                self._uncertainty = 0
                return
            _, rate, _speed, found = best
            self._apply_rate_locked(rate, neg_state)
            _, acc, since, unc, _ = found
            self._acc = acc
            self._since = since
            self._uncertainty = unc
            self._need_anchor = False
            self._reanchored_on_last_tick = True
            self._fail_streak = 0
            self._warn = ""
            self._last_delta = 0
            return

        use_neg = self._neg if neg_obs is None else bool(neg_obs)
        switched = False
        limit = self._jump_limit(dt, self._speed)
        found: tuple[int, int, int, int, int] | None = None
        if neg_obs is not None and bool(neg_obs) != self._neg:
            # Because negative-cost confirmation requires 2 consecutive matching frames,
            # the transition from the previous tick to this tick already ran at alt_speed.
            alt_speed = self._neg_speed if neg_obs else self._normal_speed
            if alt_speed > 0 and alt_speed != self._speed:
                found = self._search(
                    width,
                    cap_bright,
                    self._jump_limit(dt, alt_speed),
                    alt_speed,
                )
                if found is not None:
                    self._apply_rate_locked(self._rate_percent, use_neg)
                    switched = True
        if found is None:
            found = self._search(width, cap_bright, limit, self._speed)

        if found is None and self._auto_detect:
            best_cand = self._best_candidate(width, cap_bright, use_neg, limit)
            if best_cand is not None:
                rate, _normal, _speed, candidate_found = best_cand
                if self._confirm_candidate_locked(rate):
                    self._apply_rate_locked(rate, use_neg)
                    found = candidate_found
                    switched = True
                else:
                    self._warn = f"检测到回费速度 {rate:g}%，确认中"
                    self._last_delta = 0
                    self._uncertainty = 0
                    return

        if found is None:
            self._reset_pending_locked()
            self._fail_streak += 1
            if self._fail_streak >= self.FAIL_RELOCK_COUNT:
                self._need_anchor = True
            self._warn = (
                f"费用条匹配失败（width={width}）：帧号暂时冻结；"
                f"窗口 {limit} 帧内没有对得上的状态（条被遮挡或画面切换）"
            )
            self._last_delta = 0
            self._uncertainty = 0
            return

        k, acc, since, unc, _err = found
        if self._gap_ambiguous(dt, k, limit, self._speed):
            self._reset_pending_locked()
            self._need_anchor = True
            self._warn = (
                f"漏采 {(dt or 0.0) * 1000:.0f}ms 可能超过一个回费周期："
                f"无法唯一反推帧数，帧号冻结在 {self._frame}；请 resync 后重跑"
            )
            self._last_delta = 0
            self._uncertainty = 0
            return

        self._reset_pending_locked()
        self._fail_streak = 0
        self._acc = acc
        self._since = since
        self._uncertainty = unc
        self._frame += k
        self._last_delta = k
        self._warn = ""
        if neg_obs is not None:
            neg_changed = use_neg != self._neg
            self._neg = use_neg
            if not switched:
                self._speed = self._neg_speed if self._neg else self._normal_speed
                if neg_changed and k == 0 and self._speed > 0:
                    refound = self._search(
                        width,
                        cap_bright,
                        self._jump_limit(dt, self._speed),
                        self._speed,
                    )
                    if refound is not None:
                        self._uncertainty = refound[3]

    # ---- Tick ingestion ----
    def on_tick(self, tick: RoiTick, hud: HudSnapshot) -> ClockSnapshot:
        ts = tick.timespan_s if tick.timespan_s > 0.0 else tick.mono_s
        icon_white = getattr(tick, "cost_icon_white", None)
        width, cap_bright, _cap_diff = measure_bar_strip(tick.bar_strip, icon_white)
        bar_visible = looks_like_cost_bar_strip(tick.bar_strip, icon_white)
        has_detail = bar_strip_has_detail(tick.bar_strip)
        neg_raw = (
            read_sign_roi(tick.sign_roi)
            if (self._neg_override is None and tick.sign_roi is not None)
            else None
        )

        due_events: list[RateEvent] = []
        with self._cond:
            if hud.running is not None:
                self._running = hud.running
            if hud.running is not False:
                self._last_running_t = ts

            lc = self._lifecycle.update(
                hud,
                bar_visible=bar_visible,
                bar_has_detail=has_detail,
                bar_width=width if bar_visible else None,
                now_s=ts,
                armed=self._armed,
            )

            if lc.should_arm_zero:
                self._reset_counter_locked(0)
                self._arm_pending = True
                self._armed = False
            elif lc.should_resync:
                self._need_anchor = True
                self._arm_pending = True
                self._armed = False
                self._fail_streak = 0
                self._uncertainty = 0
                self._last_update_t = None

            if not lc.in_battle:
                self._last_delta = 0
                self._reanchored_on_last_tick = False
                eff_warn = self._warn
            else:
                if self._arm_pending:
                    # Apply any carry-over rate events due at the starting frame before anchoring.
                    due_events.extend(self._apply_rate_events_locked())
                    if bar_visible:
                        self._update_fp24_locked(width, cap_bright, neg_raw, ts)
                        if not self._need_anchor:
                            self._armed = True
                            self._arm_pending = False
                    else:
                        self._last_delta = 0
                        self._reanchored_on_last_tick = False
                else:
                    if not bar_visible:
                        self._reset_pending_locked()
                        self._fail_streak += 1
                        if self._fail_streak >= self.FAIL_RELOCK_COUNT:
                            self._need_anchor = True
                        self._warn = "费用条不可见（被遮挡或画面异常）：帧号暂时冻结"
                        self._last_delta = 0
                        self._uncertainty = 0
                        self._reanchored_on_last_tick = False
                    elif self._held_paused(hud.running, ts):
                        # 游戏停着不会走帧：不拿条帽闪烁去推帧号，也不因此重锚
                        self._last_update_t = ts
                        self._last_delta = 0
                        self._reanchored_on_last_tick = False
                    else:
                        self._update_fp24_locked(width, cap_bright, neg_raw, ts)
                        if not self._need_anchor:
                            self._armed = True

                due_events.extend(self._apply_rate_events_locked())
                eff_warn = self._warn
                if lc.zero_width_warn and not eff_warn:
                    eff_warn = "费用条连续 2s 宽度为 0（疑似遮挡、0%回费或 UI 缩放非 100%）"

            snap = ClockSnapshot(
                pkt_seq=int(tick.seq),
                sample_ts=float(ts),
                frame=self._frame,
                uncertainty=self._uncertainty,
                in_battle=lc.in_battle,
                out_of_battle_s=lc.out_of_battle_s,
                armed=self._armed,
                running=self._running if lc.in_battle else hud.running,
                speed_m=float(hud.speed_m),
                bullet=bool(hud.bullet),
                neg_cost=self._neg,
                phase=self._since if self._armed else None,
                cycle_len=self._current_cycle_len() if self._armed else None,
                rate_percent=self._rate_percent,
                bar_width=width if lc.in_battle else None,
                warn=eff_warn,
                source="cost_bar",
            )
            self._snapshot = snap
            self._cond.notify_all()

        self._fire_rate_callbacks(due_events)
        return snap
