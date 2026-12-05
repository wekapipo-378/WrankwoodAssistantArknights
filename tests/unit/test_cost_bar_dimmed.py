"""选方向时游戏把底部 UI 调暗（约 0.6 倍）：暗的满条也要认成满条。

实机 1-7 第 1110 帧（29/30 满条）芬放 F9 选方向，暗满条被量成宽度 0，记帧当成加费，
帧号多 1，之后整把快 1 帧。门槛跟着费用图标（不透明的白，不受地图背景影响）一起变暗。
素材是实机截图里裁的小块：费用条 10×195、图标 50×50 灰度。
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from tests.unit.test_clocks import (
    make_bar_strip,
    make_hud,
    make_sign_roi,
    make_tick,
    simulate_fp24_frames,
)
from waa.clock.cost_bar_clock import CostBarClock, classify_bar_strip, looks_like_cost_bar_strip
from waa.domain.geometry import ViewportGeometry
from waa.platform.capture_bus import cost_icon_white, extract_roi_tick

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "cost_bar"


def _gray(name: str) -> np.ndarray:
    return cv2.imdecode(np.fromfile(str(FIX / name), np.uint8), cv2.IMREAD_GRAYSCALE)


@pytest.mark.parametrize(
    ("name", "white", "kind", "width"),
    [
        ("full", 255, "full", 180),
        ("dim_full", 155, "full", 180),
        ("empty", 255, "0/30", 0),
        ("dim_empty", 155, "0/30", 0),
        ("or8_fill30", 255, "fill", 30),
    ],
)
def test_real_strips_with_icon_white(name: str, white: int, kind: str, width: int) -> None:
    assert cost_icon_white(_gray(f"{name}_icon.png")) == white
    m = classify_bar_strip(_gray(f"{name}_strip.png"), white=white)
    assert (m.kind, m.width) == (kind, width)
    assert looks_like_cost_bar_strip(_gray(f"{name}_strip.png"), white=white)


def test_without_icon_keeps_old_threshold() -> None:
    # 图标读不到（None 或太暗）照旧按 230 判，暗满条量不出来
    strip = _gray("dim_full_strip.png")
    assert classify_bar_strip(strip).width == 0
    assert classify_bar_strip(strip, white=60).width == 0


def test_extract_rois_reads_cost_icon_white() -> None:
    geom = ViewportGeometry.from_16_9(1920, 1080)
    bgr = np.zeros((1080, 1920, 3), np.uint8)
    icon = _gray("dim_full_icon.png")
    bgr[750:800, 1745:1795] = icon[:, :, None]
    tick = extract_roi_tick(bgr, seq=1, timespan_s=1.0, mono_s=1.0, geom=geom)
    assert tick.cost_icon_white == 155


def test_dimmed_full_bar_in_direction_select_does_not_advance_frame() -> None:
    states = simulate_fp24_frames([(90, 100.0, False)])
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    clock.start_battle()
    dim_strip = _gray("dim_full_strip.png")
    dim_strip.setflags(write=False)
    seq, t = 0, 1.0

    def feed(w: int, cap: bool, *, running: bool | None, bullet: bool = False, dim: bool = False):
        nonlocal seq, t
        seq += 1
        t += 1 / 30
        # 暗满条用实机裁的那条：条帽区比参考区亮 20，旧门槛下会被当成「宽 0 + 条帽亮」的加费帧
        strip = dim_strip if dim else make_bar_strip(w, cap_bright=cap)
        tick = make_tick(seq, t, bar_strip=strip, sign_roi=make_sign_roi(negative=False))
        tick = tick.__class__(**{**tick.__dict__, "cost_icon_white": 155 if dim else 255})
        return clock.on_tick(tick, make_hud(seq, t, running=running, bullet=bullet))

    for f in range(0, 30):  # 跑到第 29 帧：满条
        snap = feed(*states[f][:2], running=True)
    assert snap.frame == 29
    for _ in range(10):  # 暂停中点卡进子弹时间（暂停键读不到）
        snap = feed(*states[29][:2], running=None, bullet=True)
    for _ in range(11):  # 放下去选方向：底部 UI 调暗，满条变灰
        snap = feed(*states[29][:2], running=None, dim=True)
        assert snap.frame == 29
    for _ in range(5):  # 选完方向，条亮回来
        snap = feed(*states[29][:2], running=None, bullet=True)
        assert snap.frame == 29
    for f in range(30, 90):  # 恢复运行：第 30 帧加费
        snap = feed(*states[f][:2], running=True)
        assert snap.frame == f
