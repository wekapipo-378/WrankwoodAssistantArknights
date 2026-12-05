"""Immutable runtime state snapshots and capture packets.

Zero Win32 / OpenCV / numpy runtime dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .geometry import ViewportGeometry


@dataclass(frozen=True)
class RoiTick:
    seq: int
    timespan_s: float
    mono_s: float
    geom: ViewportGeometry
    pause_roi: Any
    speed_roi: Any
    bar_strip: Any
    sign_roi: Any
    speed_white: bool = False
    # 倍速键白字区域（SPEED_WHITE_ROI）里最亮的灰度值 0..255；None = 没取到。
    # 开局暂停的 speed 触发用它判"单帧从暗跳成纯白"（开局帧 S）。
    speed_peak: int | None = None
    # 费用图标（白色菱形「C」，不透明）的白度 0..255；None = 没取到。
    # 选方向时游戏把底部 UI 调暗，费用条认满条的门槛跟着它变。
    cost_icon_white: int | None = None


@dataclass(frozen=True)
class FramePacket:
    seq: int
    timespan_s: float
    mono_s: float
    bgr: Any
    geom: ViewportGeometry


@dataclass(frozen=True)
class HudSnapshot:
    pkt_seq: int
    sample_ts: float
    running: bool | None
    pause_drawn: bool
    speed_m: float
    bullet: bool
    speed_drawn: bool
    start_screen: bool = False


@dataclass(frozen=True)
class ClockSnapshot:
    pkt_seq: int
    sample_ts: float
    frame: int
    uncertainty: int = 0
    in_battle: bool = False
    out_of_battle_s: float = 0.0
    armed: bool = False
    running: bool | None = None
    speed_m: float = 1.0
    bullet: bool = False
    neg_cost: bool = False
    phase: int | None = None
    cycle_len: int | None = None
    rate_percent: float | None = None
    bar_width: int | None = None
    warn: str = ""
    source: str = "cost_bar"


@dataclass(frozen=True)
class OcrSnapshot:
    seq: int = 0
    ts: float = 0.0
    name: str | None = None
    hp_cur: int | None = None
    hp_max: int | None = None
    attack: int | None = None
    defense: int | None = None
    resist: int | None = None
    block: int | None = None
    cost: int | None = None
    deploy_left: int | None = None


@dataclass(frozen=True)
class DeployedUnit:
    unit: str
    alias: str | None = None
    pos: str | None = None
    tile_pos: tuple[int, int] | None = None
    view_front: tuple[float, float] | None = None
    view_side: tuple[float, float] | None = None
    direction: str | None = None


@dataclass(frozen=True)
class ActionRuntimeResult:
    action_id: str
    status: str  # pending | running | ok | failed | skipped
    actual_frame: int | None = None
    note: str = ""


@dataclass(frozen=True)
class BattleState:
    phase: str
    clock: ClockSnapshot
    hud: HudSnapshot
    ocr: OcrSnapshot
    deployed: tuple[DeployedUnit, ...] = ()
    selected_unit: str | None = None
    current_action_id: str | None = None
    results: dict[str, ActionRuntimeResult] = field(default_factory=dict)
    error: str = ""
    manual_paused: bool = False
