"""WAA v2 frame clock layer: protocols, lifecycle, cost-bar, logic-icon, hybrid, and entry-pause."""

from __future__ import annotations

from typing import Any

from waa.domain.axis import ClockMode

from .cost_bar_clock import (
    ADAPTIVE_MIN_GAP,
    ADAPTIVE_MIN_ROWS,
    CAP_DARK,
    FILL_WIDTHS,
    FULL_MIN,
    STRIP_BAR_X0,
    STRIP_BAR_X1,
    STRIP_BODY_Y0,
    STRIP_BODY_Y1,
    STRIP_CAP_X0,
    STRIP_CAP_X1,
    STRIP_H,
    STRIP_REF_X0,
    STRIP_REF_X1,
    STRIP_W,
    BarMeasurement,
    CostBarClock,
    bar_strip_has_detail,
    classify_bar_strip,
    looks_like_cost_bar_strip,
    measure_bar_strip,
)
from .cost_calib import (
    LiveCalibrator,
    RateCandidate,
    deduped_frame_count,
    infer_rate,
    model_cycle_widths,
    split_cycles,
)
from .cost_model import (
    BAR_W,
    EPS,
    LOGICAL_FPS,
    NEG_SPEED,
    SCALE,
    SPEED,
    build_sequence,
    epsilon_for,
    measured_width,
    parse_declared_speeds,
    rate_from_frames,
    rate_to_frames,
    raw_width,
    required_from_frames,
)
from .cost_sign import (
    SIGN_MIN_RUN,
    SIGN_ROI_REF,
    read_sign,
    read_sign_roi,
    sign_detail,
    sign_detail_roi,
)
from .entry_pause import (
    DEFAULT_DELAY_S,
    EntryPause,
    EntryPauseEvent,
    TriggerMode,
    is_entry_start,
)
from .hybrid_clock import HybridClock
from .lifecycle import (
    OUT_OF_BATTLE_FRAMES,
    RESET_AFTER_OUT_OF_BATTLE_S,
    ZERO_WIDTH_WARN_S,
    BattleLifecycleTracker,
    LifecycleUpdate,
)
from .logic_icon_clock import (
    LOGIC_FRAME_MS,
    LOGIC_FRAME_S,
    LOGIC_HZ,
    SPEED_1X,
    SPEED_2X,
    SPEED_BULLET,
    TICK_S,
    LogicIconClock,
    effective_speed,
    logic_period_s,
)
from .protocol import FrameClock, RateAwareClock


def create_clock(mode: ClockMode = "cost_bar", **kwargs: Any) -> FrameClock:
    """Factory creating a `FrameClock` for ``mode`` (`cost_bar` | `logic_icon` | `hybrid`)."""
    if mode == "cost_bar":
        allowed = {
            "rate_percent",
            "neg_override",
            "neg_speed",
            "neg_declared",
            "rate_candidates",
            "auto_detect",
            "require_hud",
            "lifecycle",
        }
        return CostBarClock(**{k: v for k, v in kwargs.items() if k in allowed})
    if mode == "logic_icon":
        allowed = {
            "split",
            "auto_arm_from_bar",
            "require_hud",
            "lifecycle",
        }
        return LogicIconClock(**{k: v for k, v in kwargs.items() if k in allowed})
    if mode == "hybrid":
        allowed = {
            "cost_clock",
            "logic_clock",
            "rate_percent",
            "neg_override",
            "neg_speed",
            "neg_declared",
            "rate_candidates",
            "auto_detect",
            "require_hud",
            "split",
        }
        return HybridClock(**{k: v for k, v in kwargs.items() if k in allowed})
    raise ValueError(f"Unsupported clock mode: {mode!r}")


__all__ = [
    # Protocols & factory
    "FrameClock",
    "RateAwareClock",
    "create_clock",
    # Lifecycle
    "BattleLifecycleTracker",
    "LifecycleUpdate",
    "OUT_OF_BATTLE_FRAMES",
    "RESET_AFTER_OUT_OF_BATTLE_S",
    "ZERO_WIDTH_WARN_S",
    # Clocks
    "CostBarClock",
    "LogicIconClock",
    "HybridClock",
    # Entry pause
    "EntryPause",
    "EntryPauseEvent",
    "TriggerMode",
    "DEFAULT_DELAY_S",
    "is_entry_start",
    # Bar strip helpers
    "BarMeasurement",
    "STRIP_W",
    "STRIP_H",
    "STRIP_BODY_Y0",
    "STRIP_BODY_Y1",
    "STRIP_REF_X0",
    "STRIP_REF_X1",
    "STRIP_CAP_X0",
    "STRIP_CAP_X1",
    "STRIP_BAR_X0",
    "STRIP_BAR_X1",
    "FILL_WIDTHS",
    "FULL_MIN",
    "CAP_DARK",
    "ADAPTIVE_MIN_GAP",
    "ADAPTIVE_MIN_ROWS",
    "measure_bar_strip",
    "classify_bar_strip",
    "looks_like_cost_bar_strip",
    "bar_strip_has_detail",
    # Logic clock math
    "LOGIC_HZ",
    "TICK_S",
    "LOGIC_FRAME_S",
    "LOGIC_FRAME_MS",
    "SPEED_1X",
    "SPEED_2X",
    "SPEED_BULLET",
    "effective_speed",
    "logic_period_s",
    # Cost math / calib / sign
    "LOGICAL_FPS",
    "SCALE",
    "SPEED",
    "NEG_SPEED",
    "EPS",
    "BAR_W",
    "epsilon_for",
    "rate_to_frames",
    "rate_from_frames",
    "required_from_frames",
    "parse_declared_speeds",
    "raw_width",
    "measured_width",
    "build_sequence",
    "RateCandidate",
    "LiveCalibrator",
    "model_cycle_widths",
    "deduped_frame_count",
    "infer_rate",
    "split_cycles",
    "SIGN_ROI_REF",
    "SIGN_MIN_RUN",
    "sign_detail_roi",
    "read_sign_roi",
    "sign_detail",
    "read_sign",
]
