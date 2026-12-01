"""Unit tests for WAA v2 frame clocks, lifecycle tracker, and entry-pause state machine."""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from waa.clock import (
    BattleLifecycleTracker,
    CostBarClock,
    EntryPause,
    FrameClock,
    HybridClock,
    LogicIconClock,
    RateAwareClock,
    create_clock,
    measure_bar_strip,
)
from waa.clock.cost_model import EPS, SCALE, SPEED, measured_width, raw_width
from waa.domain.axis import EntryPauseConfig, RateEvent
from waa.domain.geometry import ViewportGeometry
from waa.domain.state import HudSnapshot, RoiTick

GEOM_1080 = ViewportGeometry.from_16_9(1920, 1080)


# ---------------------------------------------------------------------------
# Synthetic ROI builders (strictly read-only buffers to guard Red Line #2)
# ---------------------------------------------------------------------------


def make_bar_strip(
    width: int,
    *,
    cap_bright: bool = False,
    track: int = 80,
    fill_val: int = 245,
    border_val: int = 30,
    cap_delta: int = 60,
    occluded: bool = False,
) -> np.ndarray:
    """Build a read-only (10, 195) uint8 bar_strip matching CaptureBus geometry."""
    if occluded:
        arr = np.full((10, 195), 5, dtype=np.uint8)
        arr.setflags(write=False)
        return arr

    arr = np.full((10, 195), track, dtype=np.uint8)
    # Reference area x=3..8, cap x=12..14, border x=14, slot x=15..195
    arr[:, 14] = border_val
    if cap_bright:
        arr[2:8, 12:14] = min(255, track + cap_delta)
    w = max(0, min(180, int(width)))
    if w > 0:
        arr[2:8, 15 : 15 + w] = fill_val
    arr.setflags(write=False)
    return arr


def make_sign_roi(*, negative: bool | None) -> np.ndarray:
    """Build a read-only (11, 85) uint8 sign_roi matching CaptureBus geometry."""
    if negative is None:
        arr = np.full((11, 85), 60, dtype=np.uint8)
        arr.setflags(write=False)
        return arr

    arr = np.full((11, 85), 50, dtype=np.uint8)
    # Bright digit stroke (6px wide) on right side so p99 == 255
    arr[:, 75:81] = 255
    if negative:
        # 31px horizontal minus stroke (>= SIGN_MIN_RUN=27)
        arr[4:8, 10:41] = 255
    arr.setflags(write=False)
    return arr


def make_tick(
    seq: int,
    ts: float,
    *,
    bar_strip: np.ndarray | None = None,
    sign_roi: np.ndarray | None = None,
) -> RoiTick:
    return RoiTick(
        seq=seq,
        timespan_s=ts,
        mono_s=ts,
        geom=GEOM_1080,
        pause_roi=None,
        speed_roi=None,
        bar_strip=bar_strip,
        sign_roi=sign_roi,
        speed_white=False,
    )


def make_hud(
    seq: int,
    ts: float,
    *,
    running: bool | None = True,
    pause_drawn: bool = True,
    speed_m: float = 1.0,
    bullet: bool = False,
    speed_drawn: bool = True,
    start_screen: bool = False,
) -> HudSnapshot:
    return HudSnapshot(
        pkt_seq=seq,
        sample_ts=ts,
        running=running,
        pause_drawn=pause_drawn,
        speed_m=speed_m,
        bullet=bullet,
        speed_drawn=speed_drawn,
        start_screen=start_screen,
    )


def simulate_fp24_frames(
    rate_schedule: list[tuple[int, float, bool]],
) -> list[tuple[int, bool, bool]]:
    """Simulate exact fp24 cost-bar states `(width, cap_bright, negative)`.

    `rate_schedule` is a list of `(num_frames, rate_percent, negative)` segments
    that preserve accumulator continuity across rate/neg transitions.
    """
    out: list[tuple[int, bool, bool]] = []
    acc = 0
    for count, rate_percent, negative in rate_schedule:
        normal = max(1, int(round(SPEED * rate_percent / 100.0))) if rate_percent > 0 else 0
        speed = (max(1, normal // 2) if negative else normal) if normal > 0 else 0
        for _ in range(count):
            w = measured_width(raw_width(acc / float(SCALE)))
            if speed > 0:
                nxt = acc + speed
                if nxt + EPS >= SCALE:
                    nxt -= SCALE
                nw = measured_width(raw_width(nxt / float(SCALE)))
                cap = (w == 0) and (nw > 0)
            else:
                nxt = acc
                cap = False
            out.append((w, cap, negative))
            acc = nxt
    return out


# ---------------------------------------------------------------------------
# 1. Protocols & Factory
# ---------------------------------------------------------------------------


def test_protocols_and_factory():
    c_bar = create_clock("cost_bar", rate_percent=100.0)
    c_logic = create_clock("logic_icon", split=True)
    c_hybrid = create_clock("hybrid", rate_percent=100.0)

    assert isinstance(c_bar, CostBarClock)
    assert isinstance(c_bar, FrameClock)
    assert isinstance(c_bar, RateAwareClock)

    assert isinstance(c_logic, LogicIconClock)
    assert isinstance(c_logic, FrameClock)

    assert isinstance(c_hybrid, HybridClock)
    assert isinstance(c_hybrid, FrameClock)
    assert isinstance(c_hybrid, RateAwareClock)

    with pytest.raises(ValueError):
        create_clock("invalid_mode")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. LogicIconClock (P0 speed-switch math fix + arm gate + split + settle)
# ---------------------------------------------------------------------------


def test_logic_icon_clock_bullet_to_2x_20_switches_no_phantom_jump():
    """2X <-> bullet time 20x with 0.9-frame bullet remainder: zero +9 phantom jumps, err <= 1."""
    clock = LogicIconClock(split=True, auto_arm_from_bar=False)
    clock.arm(0)

    dt = 1.0 / 60.0
    seq = 1
    t = 0.0

    # Anchor timestamp at t=0.0
    clock.on_tick(make_tick(seq, t), make_hud(seq, t, running=True, speed_m=2.0, bullet=False))
    prev_frame = 0
    max_single_step = 0

    cycles = 20
    # Each cycle:
    # - 9 render frames in bullet time (0.2X): 9 * (1/60) * 0.2 * 30 = 0.90 logic frame
    #   (leaves exact 0.9-frame remainder right before switching back to 2X!)
    # - 10 render frames in 2X: 10 * (1/60) * 2.0 * 30 = 10.00 logic frames
    # Exact total over 20 cycles = 20 * 10.9 = 218.0 logic frames.
    for _ in range(cycles):
        for _ in range(9):
            seq += 1
            t += dt
            snap = clock.on_tick(
                make_tick(seq, t),
                make_hud(seq, t, running=True, speed_m=2.0, bullet=True),
            )
            step = snap.frame - prev_frame
            max_single_step = max(max_single_step, step)
            prev_frame = snap.frame

        # Critical transition tick: 0.9-frame bullet remainder -> 2X must NOT jump +9!
        for _ in range(10):
            seq += 1
            t += dt
            snap = clock.on_tick(
                make_tick(seq, t),
                make_hud(seq, t, running=True, speed_m=2.0, bullet=False),
            )
            step = snap.frame - prev_frame
            max_single_step = max(max_single_step, step)
            prev_frame = snap.frame

    expected = 218
    assert max_single_step <= 2, f"Phantom jump detected: single tick advanced {max_single_step}"
    assert abs(clock.snapshot().frame - expected) <= 1
    assert clock.snapshot().frame == expected


def test_logic_icon_clock_unarmed_gate_blocks_2s_running():
    """Before arm(), 2.0s of RUNNING ticks must strictly keep frame == 0."""
    clock = LogicIconClock(split=True, auto_arm_from_bar=True)
    dt = 1.0 / 60.0
    empty_strip = make_bar_strip(0, cap_bright=False)

    for i in range(1, 125):  # > 2.0 seconds @ 60fps
        t = i * dt
        snap = clock.on_tick(
            make_tick(i, t, bar_strip=empty_strip),
            make_hud(i, t, running=True, speed_m=2.0, bullet=False),
        )
        assert snap.armed is False
        assert snap.frame == 0

    # Fade-in fake wide bar (140px) also must NOT trigger auto-arm
    fake_strip = make_bar_strip(140, cap_bright=False)
    snap = clock.on_tick(
        make_tick(125, 125 * dt, bar_strip=fake_strip),
        make_hud(125, 125 * dt, running=True, speed_m=2.0, bullet=False),
    )
    assert snap.armed is False
    assert snap.frame == 0

    # First bright cap triggers auto-arm at frame 0, then counting begins on subsequent ticks
    cap_strip = make_bar_strip(0, cap_bright=True)
    snap = clock.on_tick(
        make_tick(126, 126 * dt, bar_strip=cap_strip),
        make_hud(126, 126 * dt, running=True, speed_m=1.0, bullet=False),
    )
    assert snap.armed is True
    assert snap.frame == 0

    # Next 60 ticks @ 60fps 1X = 1.0s = 30 logic frames
    fill_strip = make_bar_strip(12, cap_bright=False)
    for k in range(1, 61):
        seq = 126 + k
        t = seq * dt
        snap = clock.on_tick(
            make_tick(seq, t, bar_strip=fill_strip),
            make_hud(seq, t, running=True, speed_m=1.0, bullet=False),
        )
    assert snap.frame == 30


def test_logic_icon_clock_split_pause_transitions_and_regression():
    clock_split = LogicIconClock(split=True, auto_arm_from_bar=False)
    clock_strict = LogicIconClock(split=False, auto_arm_from_bar=False)
    clock_split.arm(0)
    clock_strict.arm(0)

    # 1X, dt=1/30s per tick: t=0 RUNNING -> t=1/30 PAUSED -> t=2/30 RUNNING
    # split=True gets 0.5 frame (running->paused) + 0.5 frame (paused->running) = 1.0 frame
    # split=False gets 0 frame (paused) + 1.0 frame (running) = 1.0 frame
    # Better contrast: single transition RUNNING -> PAUSED at 2X (dt=1/30s = 2 logic frames):
    # split=True gets half (1 logic frame); split=False gets 0 logic frames.
    t0 = 1.0
    dt = 1.0 / 30.0
    for c in (clock_split, clock_strict):
        c.on_tick(make_tick(1, t0), make_hud(1, t0, running=True, speed_m=2.0))
        c.on_tick(make_tick(2, t0 + dt), make_hud(2, t0 + dt, running=False, speed_m=2.0))

    assert clock_split.snapshot().frame == 1
    assert clock_strict.snapshot().frame == 0

    # set_split works cleanly (no duplicate-method bug)
    clock_split.set_split(False)
    assert clock_split.split is False

    # Timestamp regression does not subtract frames
    before = clock_split.snapshot().frame
    clock_split.on_tick(
        make_tick(3, t0 - 0.5),
        make_hud(3, t0 - 0.5, running=True, speed_m=2.0),
    )
    assert clock_split.snapshot().frame == before
    assert clock_split.regressions == 1


# ---------------------------------------------------------------------------
# 3. BattleLifecycleTracker (transient loss / 3.5s reset / 2s zero-width warn)
# ---------------------------------------------------------------------------


def test_lifecycle_tracker_transient_loss_reset_and_zero_width_warn():
    lc = BattleLifecycleTracker(require_hud=True)

    # 0) Lobby before ever entering battle: out_of_battle_s stays 0.0
    for i in range(1, 50):
        t = i * 0.1
        u = lc.update(
            make_hud(i, t, running=None, pause_drawn=False, speed_drawn=False),
            bar_visible=False,
            bar_has_detail=False,
            bar_width=None,
            now_s=t,
            armed=False,
        )
        assert u.in_battle is False
        assert u.out_of_battle_s == 0.0
        assert u.should_arm_zero is False
        assert u.should_resync is False

    # 1) Enter battle at t=10.0
    t = 10.0
    u = lc.update(
        make_hud(50, t, running=True, pause_drawn=True),
        bar_visible=True,
        bar_has_detail=True,
        bar_width=12,
        now_s=t,
        armed=True,
    )
    assert u.in_battle is True
    assert u.out_of_battle_s == 0.0
    assert u.should_arm_zero is False
    assert u.should_resync is False

    # 2) Lose HUD for 1.0s (< 3.0s) -> frame preserved (should_resync=True, should_arm_zero=False)
    seq = 50
    for k in range(1, 61):  # 60 ticks @ 60fps = 1.0s
        seq += 1
        t = 10.0 + k / 60.0
        u = lc.update(
            make_hud(seq, t, running=None, pause_drawn=False, speed_drawn=False),
            bar_visible=False,
            bar_has_detail=False,
            bar_width=0,
            now_s=t,
            armed=True,
        )
    assert u.in_battle is False
    assert 0.5 <= u.out_of_battle_s < 3.0

    seq += 1
    t = 11.02
    u = lc.update(
        make_hud(seq, t, running=True, pause_drawn=True),
        bar_visible=True,
        bar_has_detail=True,
        bar_width=18,
        now_s=t,
        armed=True,
    )
    assert u.in_battle is True
    assert u.should_resync is True
    assert u.should_arm_zero is False

    # 3) Lose HUD for 3.5s (>= 3.0s) -> reset to 0 on re-entry (should_arm_zero=True)
    t_leave = 12.0
    for k in range(1, 211):  # 210 ticks @ 60fps = 3.5s
        seq += 1
        t = t_leave + k / 60.0
        u = lc.update(
            make_hud(seq, t, running=None, pause_drawn=False, speed_drawn=False),
            bar_visible=False,
            bar_has_detail=False,
            bar_width=0,
            now_s=t,
            armed=True,
        )
    assert u.in_battle is False
    assert u.out_of_battle_s >= 3.0

    seq += 1
    t = t_leave + 3.55
    u = lc.update(
        make_hud(seq, t, running=True, pause_drawn=True),
        bar_visible=True,
        bar_has_detail=True,
        bar_width=5,
        now_s=t,
        armed=True,
    )
    assert u.in_battle is True
    assert u.should_arm_zero is True
    assert u.should_resync is False

    # 4) Sustained bar_width == 0 for 2.0s while running triggers zero_width_warn
    t_zero = 20.0
    for k in range(25):  # 0.0s .. 2.4s in 0.1s steps
        seq += 1
        t = t_zero + k * 0.1
        u = lc.update(
            make_hud(seq, t, running=True, pause_drawn=True),
            bar_visible=True,
            bar_has_detail=True,
            bar_width=0,
            now_s=t,
            armed=True,
        )
        if k * 0.1 < 2.0 - 1e-9:
            assert u.zero_width_warn is False
        else:
            assert u.zero_width_warn is True

    # Paused at width == 0 clears warning
    seq += 1
    u = lc.update(
        make_hud(seq, 25.0, running=False, pause_drawn=True),
        bar_visible=True,
        bar_has_detail=True,
        bar_width=0,
        now_s=25.0,
        armed=True,
    )
    assert u.zero_width_warn is False


# ---------------------------------------------------------------------------
# 4. CostBarClock (100% / 50% / 75% / neg switch / advance_blind / rate_events)
# ---------------------------------------------------------------------------


def test_bar_strip_measurement_readonly_accuracy():
    for w in (0, 5, 12, 37, 80, 124, 174, 180):
        strip = make_bar_strip(w, cap_bright=(w == 0))
        measured_w, cap_bright, _diff = measure_bar_strip(strip)
        assert measured_w == w
        assert cap_bright is (w == 0)


@pytest.mark.parametrize(
    ("rate", "n_frames"),
    [
        (100.0, 120),
        (50.0, 120),
        (75.0, 80),
    ],
)
def test_cost_bar_clock_exact_counting_rates(rate: float, n_frames: int):
    states = simulate_fp24_frames([(n_frames, rate, False)])
    clock = CostBarClock(rate_percent=rate, require_hud=True)
    clock.arm(0)

    sign_pos = make_sign_roi(negative=False)
    dt = 1.0 / 30.0
    for idx, (w, cap, _neg) in enumerate(states):
        t = idx * dt
        strip = make_bar_strip(w, cap_bright=cap)
        snap = clock.on_tick(
            make_tick(idx + 1, t, bar_strip=strip, sign_roi=sign_pos),
            make_hud(idx + 1, t, running=True, speed_m=1.0),
        )
        assert snap.in_battle is True
        assert snap.armed is True
        assert snap.warn == ""
        # When consecutive frames share identical visual state (e.g. 50% dark 0-width),
        # true frame lies strictly within [snap.frame, snap.frame + snap.uncertainty].
        assert snap.frame <= idx <= snap.frame + snap.uncertainty, (
            f"rate={rate}% mismatch at frame {idx}: "
            f"got [{snap.frame}, {snap.frame + snap.uncertainty}]"
        )
    assert clock.snapshot().frame + clock.snapshot().uncertainty >= n_frames - 1
    assert clock.snapshot().frame <= n_frames - 1


def test_cost_bar_clock_negative_cost_two_frame_confirm_and_switch():
    """Single noisy minus-sign frame is ignored; real 2+ frame neg switch halves DP speed cleanly."""
    # 30 normal frames (100%) + 60 negative-cost frames (100% + neg = 60 frames/cost) + 30 normal
    states = simulate_fp24_frames([
        (30, 100.0, False),
        (60, 100.0, True),
        (30, 100.0, False),
    ])
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    clock.arm(0)

    sign_pos = make_sign_roi(negative=False)
    sign_neg = make_sign_roi(negative=True)
    dt = 1.0 / 30.0

    for idx, (w, cap, neg) in enumerate(states):
        t = idx * dt
        # Inject a single-frame false minus sign at frame 10 (must be rejected by 2-frame confirm)
        if idx == 10:
            sign = sign_neg
        else:
            sign = sign_neg if neg else sign_pos
        strip = make_bar_strip(w, cap_bright=cap)
        snap = clock.on_tick(
            make_tick(idx + 1, t, bar_strip=strip, sign_roi=sign),
            make_hud(idx + 1, t, running=True, speed_m=1.0),
        )
        if idx == 10:
            assert snap.neg_cost is False
        assert snap.frame <= idx <= snap.frame + snap.uncertainty, (
            f"neg switch mismatch at idx={idx}: "
            f"got [{snap.frame}, {snap.frame + snap.uncertainty}]"
        )

    assert clock.snapshot().frame == len(states) - 1
    assert clock.snapshot().neg_cost is False


def test_cost_bar_clock_advance_blind_and_rate_events():
    """Scheduled RateEvents switch 100% -> 50% -> default (100%) and honor action_id callback rule."""
    # Frame 30 triggers 50% (so frame 30..89 advance at 50% speed), frame 90 restores 100%
    states = simulate_fp24_frames([
        (30, 100.0, False),  # frames 0..29 advance at 100%
        (60, 50.0, False),   # frames 30..89 advance at 50%
        (30, 100.0, False),  # frames 90..119 advance at 100%
    ])
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    clock.arm(0)

    fired: list[RateEvent] = []
    clock.set_rate_callback(fired.append)
    clock.set_rate_events([
        RateEvent(frame=0, rate_percent=100.0, action_id=None),   # synthetic carry-over: no callback
        RateEvent(frame=30, rate_percent=50.0, action_id="act_half"),
        RateEvent(frame=90, rate_percent=None, action_id="act_default"),
    ])
    assert clock.rate_events_done() is False

    sign_pos = make_sign_roi(negative=False)
    dt = 1.0 / 30.0
    for idx, (w, cap, _neg) in enumerate(states):
        t = idx * dt
        strip = make_bar_strip(w, cap_bright=cap)
        snap = clock.on_tick(
            make_tick(idx + 1, t, bar_strip=strip, sign_roi=sign_pos),
            make_hud(idx + 1, t, running=True, speed_m=1.0),
        )
        assert snap.frame <= idx <= snap.frame + snap.uncertainty, (
            f"rate_event mismatch at idx={idx}: "
            f"got [{snap.frame}, {snap.frame + snap.uncertainty}]"
        )
        if idx == 30:
            assert snap.rate_percent == pytest.approx(50.0)
        if idx == 90:
            assert snap.rate_percent == pytest.approx(100.0)

    assert clock.rate_events_done() is True
    assert [ev.action_id for ev in fired] == ["act_half", "act_default"]

    # advance_blind advances model cleanly without visual ticks
    cur = clock.snapshot().frame
    advanced = clock.advance_blind(2)
    assert advanced == cur + 2
    assert clock.snapshot().frame == cur + 2


def test_cost_bar_clock_wait_settled_threaded():
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    clock.arm(0)
    sign_pos = make_sign_roi(negative=False)

    def producer() -> None:
        time.sleep(0.03)
        for seq in range(1, 6):
            t = seq / 30.0
            strip = make_bar_strip(0 if seq <= 2 else 5, cap_bright=(seq == 2))
            clock.on_tick(
                make_tick(seq, t, bar_strip=strip, sign_roi=sign_pos),
                make_hud(seq, t, running=True),
            )

    th = threading.Thread(target=producer, daemon=True)
    th.start()
    snap = clock.wait_settled(5, timeout_s=1.0)
    th.join(timeout=1.0)
    assert snap.pkt_seq >= 5


# ---------------------------------------------------------------------------
# 5. HybridClock (master CostBarClock -> fallback LogicIconClock -> recovery)
# ---------------------------------------------------------------------------


def test_hybrid_clock_occlusion_fallback_and_seamless_recovery():
    """Master bar -> occluded 2.0s (seamless logic fallback) -> bar returns (master re-acquires)."""
    # Full ground-truth 100% DP bar sequence for 120 frames (4.0s @ 1X)
    states = simulate_fp24_frames([(120, 100.0, False)])
    clock = HybridClock(rate_percent=100.0, require_hud=True)
    clock.arm(0)

    sign_pos = make_sign_roi(negative=False)
    dt = 1.0 / 30.0
    prev_frame = 0
    saw_cost_before = False
    saw_logic_during = False
    saw_cost_after = False

    for idx, (w, cap, _neg) in enumerate(states):
        t = idx * dt
        occluded = 30 <= idx < 90  # 60 frames (2.0s) bar occlusion!
        strip = make_bar_strip(0, occluded=True) if occluded else make_bar_strip(w, cap_bright=cap)
        snap = clock.on_tick(
            make_tick(idx + 1, t, bar_strip=strip, sign_roi=sign_pos),
            make_hud(idx + 1, t, running=True, speed_m=1.0),
        )
        # Monotonicity: frame must NEVER jump backward on recovery!
        assert snap.frame >= prev_frame, f"Backward jump at idx={idx}: {prev_frame} -> {snap.frame}"
        prev_frame = snap.frame

        if idx < 30:
            assert snap.source == "hybrid:cost_bar"
            assert snap.frame == idx
            saw_cost_before = True
        elif 30 <= idx < 90:
            assert snap.source == "hybrid:logic"
            assert abs(snap.frame - idx) <= 1
            saw_logic_during = True
        else:
            assert snap.source == "hybrid:cost_bar"
            assert abs(snap.frame - idx) <= 1
            saw_cost_after = True

    assert saw_cost_before and saw_logic_during and saw_cost_after
    assert abs(clock.snapshot().frame - 119) <= 1


def test_hybrid_clock_zero_rate_fallback_and_scheduled_restore():
    """0% DP rate phase via RateEvent falls back to hybrid:logic and restores master at frame 60."""
    states_p1 = simulate_fp24_frames([(31, 100.0, False)])  # 0..30
    states_p3 = simulate_fp24_frames([(30, 100.0, False)])  # 60..89

    clock = HybridClock(rate_percent=100.0, require_hud=True)
    clock.arm(0)
    clock.set_rate_events([
        RateEvent(frame=30, rate_percent=0.0, action_id="zero_dp"),
        RateEvent(frame=60, rate_percent=100.0, action_id="restore_dp"),
    ])

    sign_pos = make_sign_roi(negative=False)
    dt = 1.0 / 30.0
    seq = 0

    # Phase 1: 100% healthy (frames 0..30)
    for idx, (w, cap, _) in enumerate(states_p1):
        seq += 1
        t = (seq - 1) * dt
        snap = clock.on_tick(
            make_tick(seq, t, bar_strip=make_bar_strip(w, cap_bright=cap), sign_roi=sign_pos),
            make_hud(seq, t, running=True, speed_m=1.0),
        )
        assert snap.frame == idx
        if idx < 30:
            assert snap.source == "hybrid:cost_bar"

    # Phase 2: 0% DP (frames 31..59): bar frozen at width=0, hybrid switches to logic fallback
    frozen_strip = make_bar_strip(0, cap_bright=False)
    for idx in range(31, 60):
        seq += 1
        t = (seq - 1) * dt
        snap = clock.on_tick(
            make_tick(seq, t, bar_strip=frozen_strip, sign_roi=sign_pos),
            make_hud(seq, t, running=True, speed_m=1.0),
        )
        assert snap.source == "hybrid:logic"
        assert abs(snap.frame - idx) <= 1

    # Frame 60 triggers RateEvent(60, 100.0) -> Phase 3 resumes on master CostBarClock
    for offset, (w, cap, _) in enumerate(states_p3):
        seq += 1
        t = (seq - 1) * dt
        snap = clock.on_tick(
            make_tick(seq, t, bar_strip=make_bar_strip(w, cap_bright=cap), sign_roi=sign_pos),
            make_hud(seq, t, running=True, speed_m=1.0),
        )
        expected = 60 + offset
        assert abs(snap.frame - expected) <= 1
        if offset >= 2:
            assert snap.source == "hybrid:cost_bar"

    assert clock.rate_events_done() is True


def test_hybrid_clock_uncertain_same_width_plateau_uses_logic():
    """During multi-frame identical-width segments (uncertainty > 0), hybrid uses logic fallback."""
    # 50% + neg = 120 frames/cost: multiple consecutive frames have width == 0 (dark cap) -> uncertainty > 0
    states = simulate_fp24_frames([(20, 50.0, True)])
    clock = HybridClock(rate_percent=50.0, neg_override=True, require_hud=True)
    clock.arm(0)

    dt = 1.0 / 30.0
    sources: list[str] = []
    # First get one unique-width frame (anchor on fill width) then verify plateau behavior
    # Simulate from frame 0: frames 0..2 are dark-cap width=0 (uncertainty > 0), then fill starts
    # Start on a unique fill frame first so logic_clock is armed & synced, then enter next cycle's 0-width plateau
    full_states = simulate_fp24_frames([(135, 50.0, True)])
    for idx, (w, cap, _) in enumerate(full_states):
        t = idx * dt
        snap = clock.on_tick(
            make_tick(idx + 1, t, bar_strip=make_bar_strip(w, cap_bright=cap)),
            make_hud(idx + 1, t, running=True, speed_m=1.0),
        )
        if idx >= 115:
            sources.append(snap.source)
    assert "hybrid:cost_bar" in sources
    assert "hybrid:logic" in sources
    assert len(states) == 20


# ---------------------------------------------------------------------------
# 6. EntryPause (bar / cap / predict triggers + single-fire callback safety)
# ---------------------------------------------------------------------------


def test_entry_pause_bar_trigger():
    pauses: list[int] = []
    ep = EntryPause(trigger="bar", on_pause=lambda: pauses.append(1), settle_s=0.4)

    # IDLE -> ICON (unknown)
    assert ep.on_tick(make_tick(1, 0.0), make_hud(1, 0.0, running=None, pause_drawn=False)) is None
    assert ep.state == "ICON"

    # ICON -> START (2 RUNNING ticks at t=1.0, 1.02)
    ep.on_tick(make_tick(2, 1.00), make_hud(2, 1.00, running=True))
    ep.on_tick(make_tick(3, 1.02), make_hud(3, 1.02, running=True))
    assert ep.state == "START"

    # Fade-in period (< SCAN_DELAY_S=1.0s): fake wide bar 140 must not fire
    seq = 3
    for k in range(1, 10):
        seq += 1
        t = 1.0 + k * 0.1
        ep.on_tick(
            make_tick(seq, t, bar_strip=make_bar_strip(140 if k < 6 else 0)),
            make_hud(seq, t, running=True),
        )
    assert pauses == []

    # After SCAN_DELAY_S (t >= 2.0): clean fill width=5 triggers pause ONCE
    seq += 1
    ep.on_tick(
        make_tick(seq, 2.05, bar_strip=make_bar_strip(5)),
        make_hud(seq, 2.05, running=True),
    )
    assert pauses == [1]
    assert ep.state == "REPORT"

    # After settle_s (t >= 2.45): HUD shows PAUSED -> emits EntryPauseEvent
    seq += 1
    ev = ep.on_tick(
        make_tick(seq, 2.50, bar_strip=make_bar_strip(5)),
        make_hud(seq, 2.50, running=False),
    )
    assert ev is not None
    assert ev.paused is True
    assert ev.landing_frame == 2
    assert ev.landing_width == 5
    assert ep.done is True
    assert pauses == [1]


def test_entry_pause_cap_trigger():
    pauses: list[int] = []
    ep = EntryPause(trigger="cap", on_pause=lambda: pauses.append(1), settle_s=0.2)

    ep.on_tick(make_tick(1, 0.0), make_hud(1, 0.0, running=None, pause_drawn=False))
    ep.on_tick(make_tick(2, 0.5), make_hud(2, 0.5, running=True))
    assert ep.state == "CAP"

    # Feed 10 baseline frames with dark cap (cap_diff == 0)
    seq = 2
    for k in range(10):
        seq += 1
        t = 0.5 + (k + 1) * 0.02
        ep.on_tick(
            make_tick(seq, t, bar_strip=make_bar_strip(0, cap_bright=False)),
            make_hud(seq, t, running=True),
        )
    assert pauses == []

    # Bright cap (+60 >= CAP_DIFF_RISE=12) fires pause immediately
    seq += 1
    ep.on_tick(
        make_tick(seq, 0.80, bar_strip=make_bar_strip(0, cap_bright=True, cap_delta=40)),
        make_hud(seq, 0.80, running=True),
    )
    assert pauses == [1]
    assert ep.state == "REPORT"

    # Swallowed pause test: if still running at report time, paused=False & landing_frame=None
    seq += 1
    ev = ep.on_tick(
        make_tick(seq, 1.05, bar_strip=make_bar_strip(18)),
        make_hud(seq, 1.05, running=True),
    )
    assert ev is not None
    assert ev.paused is False
    assert ev.landing_frame is None


def test_entry_pause_predict_trigger_and_atomic_claim():
    pauses: list[int] = []
    ep = EntryPause(
        trigger="predict",
        delay_s=1.60,
        on_pause=lambda: pauses.append(1),
        settle_s=0.3,
    )

    ep.on_tick(make_tick(1, 0.0), make_hud(1, 0.0, running=None, pause_drawn=False))
    ep.on_tick(make_tick(2, 1.00), make_hud(2, 1.00, running=True))
    ep.on_tick(make_tick(3, 1.02), make_hud(3, 1.02, running=True))
    assert ep.state == "WAIT"
    assert ep.press_deadline() == pytest.approx(2.60)

    # Before deadline: no press
    ep.on_tick(make_tick(4, 2.55), make_hud(4, 2.55, running=True))
    assert pauses == []

    # At deadline: fires once
    ep.on_tick(make_tick(5, 2.60), make_hud(5, 2.60, running=True))
    assert pauses == [1]
    # External timer racing after press cannot claim a second press
    assert ep.note_external_press(2.601) is False

    ev = ep.on_tick(
        make_tick(6, 2.95, bar_strip=make_bar_strip(0, cap_bright=False)),
        make_hud(6, 2.95, running=False),
    )
    assert ev is not None
    assert ev.paused is True
    assert ev.landing_frame == 0
    assert pauses == [1]


def test_entry_pause_defaults_and_predict_fallback_cap():
    cfg = EntryPauseConfig()
    assert cfg.trigger == "cap"
    assert cfg.fallback_cap is True

    # Default EntryPause uses cap + fallback_cap=True
    ep_default = EntryPause()
    assert ep_default.trigger == "cap"
    assert ep_default.fallback_cap is True

    # In predict mode with fallback_cap=True, early bright cap immediately triggers pause before deadline
    pauses: list[int] = []
    ep = EntryPause(
        trigger="predict",
        delay_s=2.0,
        fallback_cap=True,
        on_pause=lambda: pauses.append(1),
        settle_s=0.2,
    )
    ep.on_tick(make_tick(1, 0.0), make_hud(1, 0.0, running=None, pause_drawn=False))
    ep.on_tick(make_tick(2, 1.00), make_hud(2, 1.00, running=True))
    ep.on_tick(make_tick(3, 1.02), make_hud(3, 1.02, running=True))
    assert ep.state == "WAIT"
    assert ep.press_deadline() == pytest.approx(3.00)

    # Feed baseline dark-cap frames well before deadline (t=1.04..1.22)
    seq = 3
    for k in range(10):
        seq += 1
        t = 1.04 + k * 0.02
        ep.on_tick(
            make_tick(seq, t, bar_strip=make_bar_strip(0, cap_bright=False)),
            make_hud(seq, t, running=True),
        )
    assert pauses == []

    # Cap brightens early at t=1.26 (< 3.00 deadline) -> fallback_cap fires immediately
    seq += 1
    ep.on_tick(
        make_tick(seq, 1.26, bar_strip=make_bar_strip(0, cap_bright=True, cap_delta=45)),
        make_hud(seq, 1.26, running=True),
    )
    assert pauses == [1]
    assert ep.state == "REPORT"
    assert ep.press_deadline() is None
    # External timer cannot claim a duplicate press after fallback_cap already fired
    assert ep.note_external_press(1.27) is False

    seq += 1
    ev = ep.on_tick(
        make_tick(seq, 1.50, bar_strip=make_bar_strip(0, cap_bright=True)),
        make_hud(seq, 1.50, running=False),
    )
    assert ev is not None
    assert ev.trigger == "predict+cap"
    assert ev.paused is True
    assert ep.done is True
    assert pauses == [1]


def test_entry_pause_predict_external_press_with_timespan_offset_prevents_double_fire():
    pauses: list[int] = []
    ep = EntryPause(
        trigger="predict",
        delay_s=1.0,
        fallback_cap=False,
        on_pause=lambda: pauses.append(1),
        settle_s=0.25,
    )
    # Simulate WGC timespan_s offset by +1000.0 relative to perf_counter mono_s
    offset = 1000.0
    ep.on_tick(
        RoiTick(1, 10.0, 10.0 + offset, GEOM_1080, None, None, None, None),
        make_hud(1, 10.0, running=None, pause_drawn=False),
    )
    ep.on_tick(
        RoiTick(2, 11.0, 11.0 + offset, GEOM_1080, None, None, None, None),
        make_hud(2, 11.0, running=True),
    )
    ep.on_tick(
        RoiTick(3, 11.02, 11.02 + offset, GEOM_1080, None, None, None, None),
        make_hud(3, 11.02, running=True),
    )
    assert ep.state == "WAIT"
    # press_deadline() must be in perf_counter (mono_s) domain: 11.0 + 1.0 + 1000.0 = 1012.0
    deadline = ep.press_deadline()
    assert deadline == pytest.approx(1012.0)

    # External precision timer claims the press at perf_counter=1012.0
    assert ep.note_external_press(1012.0, why="predict/timer") is True
    assert ep.note_external_press(1012.001, why="predict/timer") is False
    assert ep.state == "REPORT"
    assert ep.press_deadline() is None

    # Subsequent tick past deadline does NOT invoke on_pause again
    ep.on_tick(
        RoiTick(4, 12.05, 12.05 + offset, GEOM_1080, None, None, make_bar_strip(0), None),
        make_hud(4, 12.05, running=False),
    )
    assert pauses == []

    # After settle_s (12.0 + 0.25 = 12.25 in timespan domain), REPORT finishes cleanly
    ev = ep.on_tick(
        RoiTick(5, 12.30, 12.30 + offset, GEOM_1080, None, None, make_bar_strip(0), None),
        make_hud(5, 12.30, running=False),
    )
    assert ev is not None
    assert ev.trigger == "predict/timer"
    assert ev.paused is True
    assert ev.landing_frame == 0
    assert ep.done is True
    assert pauses == []
