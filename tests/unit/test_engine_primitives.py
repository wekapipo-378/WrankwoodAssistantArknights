"""Unit tests for Phase 4a engine modules: event_bus, state_store, verifier, primitives."""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

import cv2
import numpy as np
import pytest

from waa.domain.axis import AxisAction
from waa.domain.geometry import ViewportGeometry
from waa.domain.state import (
    ActionRuntimeResult,
    ClockSnapshot,
    DeployedUnit,
    FramePacket,
    HudSnapshot,
    OcrSnapshot,
)
from waa.engine.event_bus import EventBus
from waa.engine.primitives import (
    CANCEL_PENDING_DEPLOY_RATIO,
    DEPLOY_CARD_RATIO,
    DEPLOY_DRAG_STEP,
    DEPLOY_DRAG_STEPS,
    DIRECTION_DX,
    DRAG_MIDDLE_WAIT,
    DROP_HOLD,
    PAUSE_LEFT_RATIO,
    PAUSE_RIGHT_RATIO,
    SKILL_KEY,
    ActionPrimitives,
    clamp_direction_swipe,
)
from waa.engine.state_store import BattleStateStore
from waa.engine.verifier import ActionVerifier
from waa.paths import app_root


class MockTouch:
    """In-memory TouchDevice test double recording every touch event."""

    def __init__(self, *, on_move: Any = None, on_tap: Any = None, on_click: Any = None) -> None:
        self.events: list[tuple[str, int, int]] = []
        self.on_move = on_move
        self.on_tap = on_tap
        self.on_click = on_click

    def touch_down(self, x: int, y: int) -> None:
        self.events.append(("down", int(x), int(y)))

    def touch_move(self, x: int, y: int) -> None:
        self.events.append(("move", int(x), int(y)))
        if self.on_move is not None:
            self.on_move(len(self.events), int(x), int(y))

    def touch_up(self, x: int, y: int) -> None:
        self.events.append(("up", int(x), int(y)))

    def click(self, x: int, y: int, hold_ms: int = 50) -> None:
        self.events.append(("click", int(x), int(y)))
        if self.on_click is not None:
            self.on_click(int(x), int(y), hold_ms)

    def tap(self, x: int, y: int) -> None:
        self.events.append(("tap", int(x), int(y)))
        if self.on_tap is not None:
            self.on_tap(int(x), int(y))


class MockInputWin32:
    """In-memory Win32 keyboard/mouse test double."""

    def __init__(self, *, on_key_up: Any = None) -> None:
        self.mouse_clicks: list[tuple[int, int, str]] = []
        self.cursor_moves: list[tuple[int, int]] = []
        self.keys: list[tuple[str, int]] = []
        self.on_key_up = on_key_up

    def mouse_click(self, x: int, y: int, button: str = "left", **_kwargs: Any) -> None:
        self.mouse_clicks.append((int(x), int(y), button))

    def set_cursor(self, x: int, y: int) -> None:
        self.cursor_moves.append((int(x), int(y)))

    def key_down(self, vk: int) -> None:
        self.keys.append(("down", int(vk)))

    def key_up(self, vk: int) -> None:
        self.keys.append(("up", int(vk)))
        if self.on_key_up is not None:
            self.on_key_up(int(vk))


class MockCardDetector:
    """Controllable CardDetector stub for offline verification tests."""

    def __init__(
        self,
        *,
        locate_fn: Any = None,
        cards_fn: Any = None,
        mapping: dict[str, str] | None = None,
    ) -> None:
        self._locate_fn = locate_fn
        self._cards_fn = cards_fn
        self._mapping = dict(mapping or {})

    def locate_operator(
        self, frame_bgr: np.ndarray, unit: str, *, scope_units: Any = None
    ) -> tuple[float, float, float]:
        if self._locate_fn is None:
            raise RuntimeError("not found")
        return self._locate_fn(frame_bgr, unit, scope_units)

    def operator_cards(self, frame_bgr: np.ndarray) -> list[dict[str, Any]]:
        if self._cards_fn is None:
            return []
        return self._cards_fn(frame_bgr)

    def rightmost_card_info(self, frame_bgr: np.ndarray) -> dict[str, Any] | None:
        cards = self.operator_cards(frame_bgr)
        return cards[-1] if cards else None

    @staticmethod
    def to_frame_ratio(x_std: float, y_std: float, _frame: np.ndarray | None) -> tuple[float, float]:
        return float(x_std) / 1280.0, float(y_std) / 720.0

    def get_unit_id(self, unit: str) -> str | None:
        return self._mapping.get(unit)

    def is_token(self, unit: str) -> bool:
        if unit.startswith("token_"):
            return True
        uid = self._mapping.get(unit)
        return bool(uid and uid.startswith("token_"))


def _make_tick(
    seq: int,
    *,
    frame: int = 0,
    running: bool | None = False,
    bullet: bool = False,
    speed_m: float = 1.0,
    speed_drawn: bool = True,
    sample_ts: float = 1.0,
) -> tuple[HudSnapshot, ClockSnapshot]:
    hud = HudSnapshot(
        pkt_seq=seq,
        sample_ts=sample_ts,
        running=running,
        pause_drawn=running is not None,
        speed_m=speed_m,
        bullet=bullet,
        speed_drawn=speed_drawn,
    )
    clock = ClockSnapshot(
        pkt_seq=seq,
        sample_ts=sample_ts,
        frame=frame,
        in_battle=True,
        armed=True,
        running=running,
        speed_m=speed_m,
        bullet=bullet,
    )
    return hud, clock


# =====================================================================
# 1. EventBus & BattleStateStore Tests
# =====================================================================


def test_event_bus_subscribe_isolation_and_ring_buffer() -> None:
    bus = EventBus(history_maxlen=500)
    seen_good: list[str] = []

    def bad_subscriber(_ev: Any) -> None:
        raise RuntimeError("boom in subscriber")

    def good_subscriber(ev: Any) -> None:
        seen_good.append(f"{ev.kind}:{ev.data.get('n')}")

    unsub_bad = bus.subscribe(bad_subscriber)
    unsub_good = bus.subscribe(good_subscriber)

    # Bad subscriber must not block publisher or subsequent good subscriber
    ev1 = bus.publish("tick", n=1)
    assert ev1.kind == "tick"
    assert ev1.data == {"n": 1}
    assert seen_good == ["tick:1"]

    # Idempotent unsubscribe
    unsub_bad()
    unsub_bad()
    unsub_good()
    bus.publish("tick", n=2)
    assert seen_good == ["tick:1"]

    # Bounded history (maxlen=500)
    for i in range(600):
        bus.publish("bulk", i=i)
    recent_all = bus.recent(limit=1000)
    assert len(recent_all) == 500
    assert recent_all[0].data["i"] == 100
    assert recent_all[-1].data["i"] == 599
    assert bus.recent(limit=0) == []


def test_state_store_concurrent_rw_wait_seq_and_json_dict() -> None:
    store = BattleStateStore(initial_phase="准备中")
    errors: list[Exception] = []

    def writer() -> None:
        try:
            for seq in range(1, 51):
                hud, clk = _make_tick(seq, frame=seq * 2, running=True, sample_ts=seq * 0.016)
                store.update_tick(hud, clk)
                store.update_ocr(OcrSnapshot(seq=seq, ts=seq * 0.016, name="阿米娅", hp_cur=1000, hp_max=1500))
                store.set_action_result(ActionRuntimeResult(action_id=f"act_{seq}", status="ok", actual_frame=seq * 2))
                if seq % 5 == 0:
                    store.add_deployed(DeployedUnit(unit="阿米娅", view_front=(0.4, 0.5)))
        except Exception as exc:
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(50):
                snap = store.snapshot()
                payload = store.to_dict()
                encoded = json.dumps(payload, ensure_ascii=False)
                assert isinstance(encoded, str)
                assert snap.clock.pkt_seq >= 0
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert not errors

    # Stack ops & reset_results
    store.add_deployed(DeployedUnit(unit="芬", view_front=(0.3, 0.4)))
    assert [u.unit for u in store.deployed()] == ["阿米娅", "芬"]
    store.add_deployed(DeployedUnit(unit="阿米娅", view_front=(0.6, 0.6)))
    assert [u.unit for u in store.deployed()] == ["芬", "阿米娅"]
    assert store.remove_deployed("芬") is True
    assert store.remove_deployed("不存在") is False
    store.reset_results()
    assert store.snapshot().results == {}

    # Condition wakeup on wait_clock_seq
    def delayed_tick() -> None:
        time.sleep(0.03)
        hud, clk = _make_tick(100, frame=321, running=False, sample_ts=10.0)
        store.update_tick(hud, clk)

    t_wake = threading.Thread(target=delayed_tick)
    t_wake.start()
    t0 = time.perf_counter()
    got = store.wait_clock_seq(100, timeout_s=1.0)
    elapsed = time.perf_counter() - t0
    t_wake.join(timeout=2.0)

    assert got.pkt_seq == 100
    assert got.frame == 321
    assert elapsed < 0.5


# =====================================================================
# 2. Deploy Two-Stage Drag + F6 Interrupt Defense (Invariant #1)
# =====================================================================


def test_drag_card_to_tile_f6_lifts_in_place() -> None:
    manual_pause = threading.Event()
    geom = ViewportGeometry.from_16_9(1920, 1080)
    store = BattleStateStore()
    hud, clk = _make_tick(1, frame=30, running=False, bullet=True)
    store.update_tick(hud, clk)

    active_during_moves: list[bool] = []
    prim_ref: list[ActionPrimitives] = []

    def on_move(count: int, _x: int, _y: int) -> None:
        active_during_moves.append(prim_ref[0].deploy_active)
        # Trigger F6 mid-drag (after middle + 3 interpolation steps)
        if count == 5:
            manual_pause.set()

    touch = MockTouch(on_move=on_move)
    prim = ActionPrimitives(
        touch=touch,
        input_win32=MockInputWin32(),
        state_store=store,
        manual_pause_event=manual_pause,
        geometry=geom,
    )
    prim_ref.append(prim)

    card = (1800, 972)
    tile = (960, 540)
    drop = (tile[0], tile[1] + int(0.02 * geom.content_h))

    res = prim.drag_card_to_tile(card, tile)
    assert res == "f6"
    assert prim.deploy_active is False
    assert active_during_moves and all(active_during_moves)

    ups = [ev for ev in touch.events if ev[0] == "up"]
    moves = [ev for ev in touch.events if ev[0] == "move"]
    assert len(ups) == 1
    # Must lift IN-PLACE at the last move point, NOT at the final drop point
    assert (ups[0][1], ups[0][2]) == (moves[-1][1], moves[-1][2])
    assert (ups[0][1], ups[0][2]) != drop


def test_drag_direction_f6_reverses_to_origin_before_touch_up() -> None:
    manual_pause = threading.Event()
    geom = ViewportGeometry.from_16_9(1920, 1080)
    active_during_moves: list[bool] = []
    prim_ref: list[ActionPrimitives] = []
    move_count = 0

    def on_move(_ev_idx: int, _x: int, _y: int) -> None:
        nonlocal move_count
        move_count += 1
        active_during_moves.append(prim_ref[0].deploy_active)
        # Trigger F6 on the 4th forward move
        if move_count == 4:
            manual_pause.set()

    touch = MockTouch(on_move=on_move)
    prim = ActionPrimitives(
        touch=touch,
        input_win32=MockInputWin32(),
        manual_pause_event=manual_pause,
        geometry=geom,
    )
    prim_ref.append(prim)

    tile = (900, 500)
    res = prim.drag_direction(tile, "right")
    assert res == "f6"
    assert prim.deploy_active is False
    assert active_during_moves and all(active_during_moves)

    # First event must be touch_down at origin
    assert touch.events[0] == ("down", tile[0], tile[1])

    # Must have EXACTLY ONE touch_up, and it MUST be at tile origin (never midway!)
    ups = [ev for ev in touch.events if ev[0] == "up"]
    assert len(ups) == 1
    assert (ups[0][1], ups[0][2]) == tile

    # Check forward moves followed by exact reversed return path back to origin
    moves = [(x, y) for kind, x, y in touch.events if kind == "move"]
    dx = int(DIRECTION_DX * geom.content_w)
    expected_forward = [
        (int(tile[0] + dx * i / DEPLOY_DRAG_STEPS), tile[1]) for i in range(1, 5)
    ]
    expected_reverse = list(reversed([tile, *expected_forward[:-1]]))
    assert moves == expected_forward + expected_reverse
    assert moves[-1] == tile


def test_drag_direction_normal_chinese_dir_completes_ok() -> None:
    geom = ViewportGeometry.from_16_9(1920, 1080)
    touch = MockTouch()
    prim = ActionPrimitives(touch=touch, input_win32=MockInputWin32(), geometry=geom)

    tile = (800, 500)
    res = prim.drag_direction(tile, "左", hold_end_s=0.01)
    assert res == "ok"
    assert prim.deploy_active is False
    expected_end = (tile[0] - int(DIRECTION_DX * geom.content_w), tile[1])
    assert touch.events[-1] == ("up", expected_end[0], expected_end[1])


# =====================================================================
# 3. Verifier Dual-Confirmation & Read-Only Debug Image Tests
# =====================================================================


def test_wait_target_card_consumed_dual_verification() -> None:
    dummy_frame = np.zeros((720, 1280, 3), dtype=np.uint8)

    # Case 1: Target absent 5 times, but card count did NOT decrease (6 >= 6) -> False!
    det_same_count = MockCardDetector(
        locate_fn=lambda *_args: (_ for _ in ()).throw(RuntimeError("not found")),
        cards_fn=lambda _f: [{} for _ in range(6)],
    )
    verifier1 = ActionVerifier(card_detector=det_same_count)
    ok1 = verifier1.wait_target_card_consumed(
        lambda: dummy_frame,
        unit="芬",
        cards_before=6,
        misses=3,
        timeout_s=0.12,
        poll_interval_s=0.01,
    )
    assert ok1 is False

    # Case 2: Card bar occluded (operator_cards == []) -> target_card_present is None -> False!
    det_occluded = MockCardDetector(
        locate_fn=lambda *_args: (_ for _ in ()).throw(RuntimeError("not found")),
        cards_fn=lambda _f: [],
    )
    verifier2 = ActionVerifier(card_detector=det_occluded)
    assert verifier2.target_card_present(dummy_frame, "芬") is None
    assert (
        verifier2.wait_target_card_consumed(
            lambda: dummy_frame,
            unit="芬",
            cards_before=6,
            misses=3,
            timeout_s=0.08,
            poll_interval_s=0.01,
        )
        is False
    )

    # Case 3: 2 misses -> 1 present (resets streak) -> 3 consecutive misses with count 5 < 6 -> True!
    states = [
        (False, 5),
        (False, 5),
        (True, 6),
        (False, 5),
        (False, 5),
        (False, 5),
    ]
    idx = {"i": 0}

    def seq_locate(_frame: np.ndarray, _unit: str, _scope: Any) -> tuple[float, float, float]:
        present, _cnt = states[min(idx["i"], len(states) - 1)]
        if present:
            return (0.5, 0.9, 0.95)
        raise RuntimeError("absent")

    def seq_cards(_frame: np.ndarray) -> list[dict[str, Any]]:
        _present, cnt = states[min(idx["i"], len(states) - 1)]
        return [{} for _ in range(cnt)]

    def next_frame() -> np.ndarray:
        frame = dummy_frame
        return frame

    class SteppingDetector(MockCardDetector):
        def locate_operator(self, frame_bgr: np.ndarray, unit: str, *, scope_units: Any = None) -> tuple[float, float, float]:
            cur = idx["i"]
            idx["i"] += 1
            present, _cnt = states[min(cur, len(states) - 1)]
            if present:
                return (0.5, 0.9, 0.95)
            raise RuntimeError("absent")

        def operator_cards(self, frame_bgr: np.ndarray) -> list[dict[str, Any]]:
            cur = max(0, idx["i"] - 1)
            _present, cnt = states[min(cur, len(states) - 1)]
            return [{} for _ in range(cnt)]

    verifier3 = ActionVerifier(card_detector=SteppingDetector())
    ok3 = verifier3.wait_target_card_consumed(
        next_frame,
        unit="芬",
        cards_before=6,
        misses=3,
        timeout_s=1.0,
        poll_interval_s=0.005,
    )
    assert ok3 is True
    assert idx["i"] == 6


def test_save_deploy_fail_readonly_frame_and_unicode_path(tmp_path: Any) -> None:
    # Default debug_dir must resolve via app_root()
    default_verifier = ActionVerifier()
    assert default_verifier.debug_dir == os.path.join(app_root(), "out", "debug")

    # Prepare a read-only shared frame (exact CaptureBus Channel B contract)
    bgr = np.full((180, 320, 3), 40, dtype=np.uint8)
    bgr.setflags(write=False)
    before_bytes = bgr.tobytes()

    geom = ViewportGeometry(
        client_left=100,
        client_top=50,
        client_w=320,
        client_h=180,
        content_x=0,
        content_y=0,
        content_w=320,
        content_h=180,
    )
    unicode_dir = str(tmp_path / "中文调试目录" / "debug")
    verifier = ActionVerifier(debug_dir=unicode_dir)

    drop_screen = (260, 140)  # content-local (160, 90)
    saved = verifier.save_deploy_fail(bgr, frame=120, unit="阿米娅", drop_screen=drop_screen, geom=geom)

    assert saved is not None
    assert os.path.isfile(saved)
    # Original read-only buffer must remain 100% untouched
    assert bgr.flags.writeable is False
    assert bgr.tobytes() == before_bytes

    # Verify red cross marker was drawn on the saved PNG at (160, 90)
    raw = np.fromfile(saved, dtype=np.uint8)
    decoded = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    assert decoded is not None
    assert tuple(int(c) for c in decoded[90, 160]) == (0, 0, 255)


def test_target_tile_check_char_vs_token_safety() -> None:
    det = MockCardDetector(
        mapping={
            "阿米娅": "char_002_amiya",
            "芬": "char_123_fang",
            "风雪之眼": "token_10018_gnosis_eye",
        }
    )
    verifier = ActionVerifier(card_detector=det)

    # Unnamed device bypasses strict check
    assert verifier.target_tile_check(None, "阿米娅", det) is True
    # Summon/token target bypasses char ownership check (can share tile with operator)
    assert verifier.target_tile_check("风雪之眼", "阿米娅", det) is True
    # Matching regular operator -> True
    assert verifier.target_tile_check("阿米娅", "阿米娅", det) is True
    # Wrong regular operator selected -> False
    assert verifier.target_tile_check("阿米娅", "芬", det) is False
    # Token selected when targeting regular operator -> False
    assert verifier.target_tile_check("阿米娅", "风雪之眼", det) is False

    # Deployed stack ownership check
    deployed = [DeployedUnit(unit="芬", view_front=(0.40, 0.50))]
    assert (
        verifier.target_tile_check(
            "阿米娅", None, det, deployed=deployed, target_view=(0.40, 0.50)
        )
        is False
    )


# =====================================================================
# 4. Deselect Unit, Start Operation (Real Mouse), Pause Trust & Bullet
# =====================================================================


def test_deselect_unit_picks_farthest_neutral_spot_and_respects_bullet() -> None:
    geom = ViewportGeometry.from_16_9(1920, 1080)
    store = BattleStateStore()
    hud, clk = _make_tick(1, frame=50, running=False, bullet=False)
    store.update_tick(hud, clk)

    # Place deployed units near all candidates EXCEPT (0.82, 0.45)
    store.set_deployed(
        [
            DeployedUnit(unit="U1", view_front=(0.50, 0.22)),
            DeployedUnit(unit="U2", view_front=(0.18, 0.45)),
            DeployedUnit(unit="U3", view_front=(0.50, 0.72)),
            DeployedUnit(unit="U4", view_front=(0.25, 0.30)),
            DeployedUnit(unit="U5", view_front=(0.75, 0.30)),
        ]
    )
    store.set_selected_unit("U1")

    touch = MockTouch()
    prim = ActionPrimitives(touch=touch, input_win32=MockInputWin32(), state_store=store, geometry=geom)
    pt = prim.deselect_unit()

    expected = geom.map_ratio_to_screen(0.82, 0.45)
    assert pt == expected
    assert touch.events == [("click", expected[0], expected[1])]
    assert store.snapshot().selected_unit is None

    # Guard: when in bullet time (holding a card), deselect_unit MUST NOT click map
    hud_b, clk_b = _make_tick(2, frame=50, running=False, bullet=True)
    store.update_tick(hud_b, clk_b)
    assert prim.deselect_unit() is None
    assert len(touch.events) == 1


def test_click_start_operation_uses_real_mouse_not_touch_and_park_cursor() -> None:
    geom = ViewportGeometry.from_16_9(1920, 1080, left=100, top=40)
    touch = MockTouch()
    win32_mock = MockInputWin32()
    prim = ActionPrimitives(touch=touch, input_win32=win32_mock, geometry=geom)

    pt = prim.click_start_operation((0.86, 0.72))
    expected = geom.map_ratio_to_screen(0.86, 0.72)
    assert pt == expected
    assert win32_mock.mouse_clicks == [(expected[0], expected[1], "left")]
    assert touch.events == []

    parked = prim.park_cursor()
    assert parked == (120, 1100)
    assert win32_mock.cursor_moves == [(120, 1100)]


def test_pause_trust_window_and_cancel_pending_deploy() -> None:
    geom = ViewportGeometry.from_16_9(1920, 1080)
    store = BattleStateStore()
    # Visual HUD still lagging as running=True right after a trusted pause
    hud, clk = _make_tick(1, frame=10, running=True, bullet=False)
    store.update_tick(hud, clk)

    touch = MockTouch()
    prim = ActionPrimitives(touch=touch, input_win32=MockInputWin32(), state_store=store, geometry=geom)
    prim.mark_paused_trusted()

    # Within PAUSE_TRUST_S=1.5s, pause() must NOT click pause again
    assert prim.pause() is True
    assert touch.events == []

    # cancel_pending_deploy taps (0.636, 0.045) top-anchored
    pt = prim.cancel_pending_deploy()
    cx, cy = geom.ui_top_ref_to_content_px(
        CANCEL_PENDING_DEPLOY_RATIO[0] * 1920.0,
        CANCEL_PENDING_DEPLOY_RATIO[1] * 1080.0,
    )
    assert pt == geom.content_px_to_screen(cx, cy)
    assert touch.events == [("tap", pt[0], pt[1])]


def test_enter_bullet_chain_records_entry_card_is_target_and_select_send_key() -> None:
    geom = ViewportGeometry.from_16_9(1920, 1080)
    frame_bgr = np.zeros((1080, 1920, 3), dtype=np.uint8)
    frame_bgr.setflags(write=False)
    pkt = FramePacket(seq=1, timespan_s=1.0, mono_s=1.0, bgr=frame_bgr, geom=geom)

    store = BattleStateStore()
    hud, clk = _make_tick(1, frame=30, running=False, bullet=False, sample_ts=1.0)
    store.update_tick(hud, clk)

    # Locate "芬" right at DEPLOY_CARD_RATIO
    det = MockCardDetector(
        locate_fn=lambda _f, unit, _s: (DEPLOY_CARD_RATIO[0], DEPLOY_CARD_RATIO[1], 0.96)
        if unit == "芬"
        else (_ for _ in ()).throw(RuntimeError("miss"))
    )

    def on_click(_x: int, _y: int, _hold: int) -> None:
        h2, c2 = _make_tick(2, frame=30, running=False, bullet=True, sample_ts=1.05)
        store.update_tick(h2, c2)

    touch = MockTouch(on_click=on_click)
    win32_mock = MockInputWin32(
        on_key_up=lambda _vk: store.update_tick(
            *_make_tick(3, frame=30, running=False, bullet=False, sample_ts=1.10)
        )
    )
    prim = ActionPrimitives(
        touch=touch,
        input_win32=win32_mock,
        frame_provider=lambda: pkt,
        state_store=store,
        card_detector=det,
        geometry=geom,
    )

    act = AxisAction(frame=30, kind="deploy", unit="芬", pos="A1", dir="right")
    assert prim.enter_bullet_chain(act) is True
    assert prim.entry_card_is_target is True
    assert prim.bullet_entry_card_screen == geom.ui_bottom_ratio_to_screen(*DEPLOY_CARD_RATIO)

    # Already in bullet time -> skips clicking
    prev_clicks = len(touch.events)
    assert prim.enter_bullet_chain(act) is True
    assert len(touch.events) == prev_clicks

    # AFA 3-tap selection
    touch.events.clear()
    prim.select_while_paused((500, 400), pause_mode="hold")
    left_pt = prim.ui_top_to_screen(*PAUSE_LEFT_RATIO)
    right_pt = prim.ui_top_to_screen(*PAUSE_RIGHT_RATIO)
    assert touch.events == [
        ("tap", left_pt[0], left_pt[1]),
        ("tap", 500, 400),
        ("tap", right_pt[0], right_pt[1]),
    ]

    # send_action_key verifies bullet exit
    assert prim.send_action_key(SKILL_KEY, label="技能 E") is True
    assert win32_mock.keys == [("down", SKILL_KEY), ("up", SKILL_KEY)]


def test_step_one_frame_advances_and_supports_blind_step() -> None:
    geom = ViewportGeometry.from_16_9(1920, 1080)
    store = BattleStateStore()
    store.update_tick(*_make_tick(1, frame=10, running=False, bullet=True, sample_ts=1.0))

    tap_n = {"n": 0}

    def on_tap(_x: int, _y: int) -> None:
        tap_n["n"] += 1
        # Second tap is the right-half pause tap -> advance frame 10 -> 11
        if tap_n["n"] == 2:
            store.update_tick(*_make_tick(2, frame=11, running=False, bullet=True, sample_ts=1.17))

    prim = ActionPrimitives(
        touch=MockTouch(on_tap=on_tap),
        input_win32=MockInputWin32(),
        state_store=store,
        geometry=geom,
    )
    delta = prim.step_one_frame(require_bullet=True, period=0.04)
    assert delta == 1

    # Blind step when frame does not move visually
    blind_calls: list[int] = []
    prim2 = ActionPrimitives(
        touch=MockTouch(),
        input_win32=MockInputWin32(),
        state_store=store,
        geometry=geom,
    )
    delta_blind = prim2.step_one_frame(
        require_bullet=True,
        allow_blind=True,
        advance_blind_fn=lambda n: blind_calls.append(n),
        period=0.04,
    )
    assert delta_blind == 1
    assert blind_calls == [1]

    # Overshoot raises when allow_overshoot=False and returns delta when True
    store_os = BattleStateStore()
    store_os.update_tick(*_make_tick(1, frame=20, running=False, bullet=True, sample_ts=1.0))
    os_taps = {"n": 0}

    def on_os_tap(_x: int, _y: int) -> None:
        os_taps["n"] += 1
        if os_taps["n"] == 2:
            store_os.update_tick(*_make_tick(2, frame=22, running=False, bullet=True, sample_ts=1.2))

    prim_os = ActionPrimitives(
        touch=MockTouch(on_tap=on_os_tap),
        input_win32=MockInputWin32(),
        state_store=store_os,
        geometry=geom,
    )
    with pytest.raises(RuntimeError, match="过帧过冲"):
        prim_os.step_one_frame(require_bullet=True, allow_overshoot=False, period=0.04)


def test_exit_bullet_chain_and_16_10_multi_anchor_mapping() -> None:
    # Stretched 16:10 (2560x1600): bottom-anchored card uses vscale=0.9, top-anchored uses sx
    geom_16_10 = ViewportGeometry(0, 0, 2560, 1600, 0, 0, 2560, 1600)
    store = BattleStateStore()
    store.update_tick(*_make_tick(1, frame=40, running=False, bullet=True, sample_ts=2.0))

    click_n = {"n": 0}

    def on_click(_x: int, _y: int, _hold: int) -> None:
        click_n["n"] += 1
        # Simulate bullet clearing after 20ms (well within EXIT_CONFIRM_GRACE)
        def _clear() -> None:
            time.sleep(0.025)
            store.update_tick(*_make_tick(2, frame=40, running=False, bullet=False, sample_ts=2.05))

        threading.Thread(target=_clear, daemon=True).start()

    touch = MockTouch(on_click=on_click)
    prim = ActionPrimitives(
        touch=touch,
        input_win32=MockInputWin32(),
        state_store=store,
        geometry=geom_16_10,
    )
    card_pt = prim.deploy_card_point(refresh=False)
    assert card_pt == geom_16_10.ui_bottom_ratio_to_screen(*DEPLOY_CARD_RATIO)
    # 16:10 bottom-anchored y must be lower than naive 0.9 * 1600 = 1440
    assert card_pt[1] > 1440

    prim.last_deploy_card_screen = card_pt
    prim.bullet_entry_card_screen = card_pt
    assert prim.exit_bullet_chain() is True
    # Only ONE click needed (fresh-sample guard did not prematurely double-click)
    assert click_n["n"] == 1
    assert prim.bullet_entry_card_screen is None


# =====================================================================
# 5. Control Kinematics: Edge Direction Clamping & Cubic Spline Drag
# =====================================================================


def test_clamp_direction_swipe_shifts_inward_at_right_edge_and_bounds_trajectory() -> None:
    bounds = (100, 50, 2020, 1130)  # 1920x1080 window offset at (100, 50)
    margin = 12
    safe_left, safe_top, safe_right, safe_bottom = (
        bounds[0] + margin,
        bounds[1] + margin,
        bounds[2] - margin,
        bounds[3] - margin,
    )

    # Right-edge tile swiping right (+384px): would end at x=2284 > safe_right(2008)
    origin = (1900, 590)
    dx = int(DIRECTION_DX * 1920)
    clamped_start, clamped_end = clamp_direction_swipe(origin, dx, 0, bounds, margin_px=margin)

    expected_shift = int(round(0.08 * 1920))
    assert clamped_start == (origin[0] - expected_shift, origin[1])
    assert clamped_end == (safe_right, origin[1])
    # Preserves rightward direction and significantly more travel distance than naive clamp
    assert clamped_end[0] > clamped_start[0]
    assert (clamped_end[0] - clamped_start[0]) > (safe_right - origin[0])
    for x, y in (clamped_start, clamped_end):
        assert safe_left <= x <= safe_right
        assert safe_top <= y <= safe_bottom

    # Interior tile remains untouched
    mid_origin = (1000, 590)
    assert clamp_direction_swipe(mid_origin, dx, 0, bounds, margin_px=margin) == (
        mid_origin,
        (mid_origin[0] + dx, mid_origin[1]),
    )

    # End-to-end drag_direction on right edge: all emitted touch points stay inside safe bounds
    geom = ViewportGeometry.from_16_9(1920, 1080, left=100, top=50)
    touch = MockTouch()
    prim = ActionPrimitives(touch=touch, input_win32=MockInputWin32(), geometry=geom)
    res = prim.drag_direction(origin, "right", hold_end_s=0.0)
    assert res == "ok"
    assert touch.events[0] == ("down", clamped_start[0], clamped_start[1])
    assert touch.events[-1] == ("up", clamped_end[0], clamped_end[1])
    for _kind, x, y in touch.events:
        assert safe_left <= x <= safe_right
        assert safe_top <= y <= safe_bottom

    # F6 interrupt during edge direction drag still reverse-drags to clamped start before touch_up
    manual_pause = threading.Event()
    move_n = {"n": 0}

    def on_edge_move(_ev_idx: int, _x: int, _y: int) -> None:
        move_n["n"] += 1
        if move_n["n"] == 3:
            manual_pause.set()

    edge_touch = MockTouch(on_move=on_edge_move)
    edge_prim = ActionPrimitives(
        touch=edge_touch,
        input_win32=MockInputWin32(),
        manual_pause_event=manual_pause,
        geometry=geom,
    )
    assert edge_prim.drag_direction(origin, "right", hold_end_s=0.0) == "f6"
    ups = [ev for ev in edge_touch.events if ev[0] == "up"]
    assert ups == [("up", clamped_start[0], clamped_start[1])]
    for _kind, x, y in edge_touch.events:
        assert safe_left <= x <= safe_right
        assert safe_top <= y <= safe_bottom


def test_drag_card_to_tile_uniform_steps_like_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """与 main 一致：中间点 -> 落点匀速 10 步，每步 20ms；落点停 0.08s 再抬手。"""
    waits: list[float] = []
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)

    assert DEPLOY_DRAG_STEPS == 10
    assert DEPLOY_DRAG_STEP == pytest.approx(0.02)
    assert DRAG_MIDDLE_WAIT == pytest.approx(0.1)  # 用户 2026-12-04 同意从 0.2 缩到 0.1
    assert DROP_HOLD == pytest.approx(0.08)

    geom = ViewportGeometry.from_16_9(1920, 1080)
    store = BattleStateStore()
    store.update_tick(*_make_tick(1, frame=30, running=False, bullet=True))
    touch = MockTouch()
    prim = ActionPrimitives(
        touch=touch,
        input_win32=MockInputWin32(),
        state_store=store,
        geometry=geom,
    )
    card = (1800, 972)
    tile = (400, 300)
    drop = (tile[0], tile[1] + int(0.02 * geom.content_h))
    middle = (card[0], card[1] - int(0.03 * geom.content_h))

    orig_wait = prim._wait_drag_or_f6

    def _spy_wait(seconds: float, pos: tuple[int, int]) -> bool:
        waits.append(float(seconds))
        return orig_wait(seconds, pos)

    prim._wait_drag_or_f6 = _spy_wait  # type: ignore[method-assign]

    res = prim.drag_card_to_tile(card, tile)
    assert res == "ok"
    assert prim.deploy_active is False
    assert touch.events[0] == ("down", card[0], card[1])
    assert touch.events[1] == ("move", middle[0], middle[1])
    assert touch.events[-1] == ("up", drop[0], drop[1])

    moves = [(x, y) for k, x, y in touch.events[2:] if k == "move"]
    expected = [
        (
            int(middle[0] + (drop[0] - middle[0]) * i / 10),
            int(middle[1] + (drop[1] - middle[1]) * i / 10),
        )
        for i in range(1, 11)
    ]
    assert moves == expected
    assert moves[-1] == drop
    # 匀速：每一步的 x 位移相差不超过取整误差 1px
    step_dx = [moves[0][0] - middle[0]] + [moves[i][0] - moves[i - 1][0] for i in range(1, 10)]
    assert max(step_dx) - min(step_dx) <= 1

    # 等待顺序：抓卡 0.05 -> 中间点 0.1 -> 10 × 0.02 -> 落点 0.08
    assert waits == pytest.approx([0.05, 0.1] + [0.02] * 10 + [0.08])




def test_ensure_speed_returns_as_soon_as_2x_shows() -> None:
    """开局切 2 倍速：看到 2X 就返回。以前固定睡 0.4 秒，开局 2 倍速下要过掉约 24 帧，
    第一个动作（第 30 帧）赶不上提前量，暂停落到 32 帧（run_20261204_133737）。"""
    geom = ViewportGeometry.from_16_9(1920, 1080)
    store = BattleStateStore()
    store.update_tick(*_make_tick(1, speed_m=1.0, running=True))

    def flip(*_a: Any) -> None:
        def later() -> None:
            time.sleep(0.08)
            store.update_tick(*_make_tick(2, speed_m=2.0, running=True))

        threading.Thread(target=later, daemon=True).start()

    touch = MockTouch(on_click=flip)
    prim = ActionPrimitives(
        touch=touch, input_win32=MockInputWin32(), state_store=store, geometry=geom
    )
    t0 = time.perf_counter()
    assert prim.ensure_speed(2) is True
    elapsed = time.perf_counter() - t0
    assert len(touch.events) == 1
    assert elapsed < 0.25
    assert prim.speed_override == 2


def test_drag_direction_default_hold_is_short() -> None:
    """⑤ 提速：方向只看往哪边划，终点停 0.05 秒就够（原来 0.15）。"""
    import inspect

    default = inspect.signature(ActionPrimitives.drag_direction).parameters["hold_end_s"].default
    assert default == pytest.approx(0.05)


def test_check_target_at_rightmost_looks_once_by_default() -> None:
    """⑤ 提速：暂停中画面不变，看一次就够；看漏了只是多点一下卡，不会失败。"""

    class _Verifier:
        calls = 0

        def target_at_rightmost(self, *_a: Any, **_kw: Any) -> bool:
            _Verifier.calls += 1
            return False

    prim = ActionPrimitives(
        touch=MockTouch(),
        input_win32=MockInputWin32(),
        verifier=_Verifier(),  # type: ignore[arg-type]
        geometry=ViewportGeometry.from_16_9(1920, 1080),
    )
    prim.latest_bgr = lambda: np.zeros((1080, 1920, 3), np.uint8)  # type: ignore[method-assign]
    assert prim._check_target_at_rightmost("芬") is False
    assert _Verifier.calls == 1
