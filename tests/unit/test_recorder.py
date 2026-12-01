"""Unit & integration tests for automatic axis recording:
- MapProjector.nearest_pos (inverse projection)
- CardDetector.identify_card_at
- LowLevelInputListener event filtering & offline feed_event
- AxisRecorder state machine (deploy/cancel/skill/retreat/out-of-bounds)
- WaaRuntime start_recording / record_op / stop_recording integration
"""

from __future__ import annotations

import json
import queue
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from waa.domain.axis import AxisAction
from waa.domain.geometry import ViewportGeometry
from waa.domain.state import ClockSnapshot, FramePacket, HudSnapshot, OcrSnapshot, RoiTick
from waa.engine import AxisRecorder, BattleStateStore, WaaRuntime
from waa.perception.card_detector import (
    FLAG_TEMPLATE_PATH,
    OPER_AVATAR_MOVE,
    OPER_CLICK_MOVE,
    CardDetector,
)
from waa.perception.map_projector import MapProjector
from waa.platform.input_listener import (
    LLKHF_INJECTED,
    LLMHF_INJECTED,
    VK_E,
    VK_ESC,
    VK_Q,
    WM_KEYDOWN,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_RBUTTONDOWN,
    LowLevelInputListener,
    RawInputEvent,
    filter_keyboard_event,
    filter_mouse_event,
)


def _make_sample_level(code: str = "1-7") -> dict[str, Any]:
    width, height = 10, 7
    tiles = []
    for i in range(height):
        row = []
        for j in range(width):
            if i == 0 or i == height - 1:
                tile = {"tileKey": "tile_wall", "heightType": 1, "buildableType": 2}
            elif i == 3 and j == 1:
                tile = {"tileKey": "tile_road", "heightType": 0, "buildableType": 1}
            else:
                tile = {"tileKey": "tile_floor", "heightType": 0, "buildableType": 0}
            row.append(tile)
        tiles.append(row)
    return {
        "code": code,
        "name": "暴君",
        "width": width,
        "height": height,
        "view": [
            [0.0, -5.0, -10.5],
            [1.0, -5.0, -10.5],
        ],
        "tiles": tiles,
    }


def _make_distinct_pattern(seed: int, size: int = 60) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(30, 220, size=(size, size, 3), dtype=np.uint8)
    cv2.circle(base, (size // 3, size // 3), size // 5, (240, 240, 240), -1)
    cv2.rectangle(base, (size // 2, size // 2), (size - 4, size - 4), (20, 20, 20), -1)
    return base


def _build_synthetic_card_frame(
    patterns: list[np.ndarray],
    *,
    width: int = 1280,
    height: int = 720,
) -> tuple[np.ndarray, list[tuple[float, float]]]:
    """Build a read-only frame with MAA-flagged cards in the bottom row."""
    flag_tpl = cv2.imread(FLAG_TEMPLATE_PATH, cv2.IMREAD_GRAYSCALE)
    assert flag_tpl is not None
    fh, fw = flag_tpl.shape[:2]

    # Build in 1280x720 bottom-aligned space first, then pad top if 16:10
    scaled_h = int(round(height * 1280.0 / float(width)))
    off_y = max(0, scaled_h - 720)
    canvas = np.full((max(720, scaled_h), 1280, 3), 20, dtype=np.uint8)

    click_ratios: list[tuple[float, float]] = []
    start_x = 800
    pitch = 119
    fy_std = 592
    for idx, pat in enumerate(patterns):
        fx = start_x + idx * pitch
        fy = fy_std + off_y
        canvas[fy : fy + fh, fx : fx + fw] = cv2.cvtColor(flag_tpl, cv2.COLOR_GRAY2BGR)
        cx0 = fx + OPER_CLICK_MOVE[0]
        cy0 = fy + OPER_CLICK_MOVE[1]
        cw = OPER_CLICK_MOVE[2]
        ch = OPER_CLICK_MOVE[3]
        ax = int(round(cx0 + OPER_AVATAR_MOVE[0]))
        ay = int(round(cy0 + OPER_AVATAR_MOVE[1]))
        canvas[ay : ay + 60, ax : ax + 60] = pat
        click_ratios.append(((cx0 + cw / 2.0) / 1280.0, (cy0 + ch / 2.0) / float(canvas.shape[0])))

    if (canvas.shape[1], canvas.shape[0]) != (width, height):
        frame = cv2.resize(canvas, (width, height), interpolation=cv2.INTER_CUBIC)
    else:
        frame = canvas
    frame.setflags(write=False)
    return frame, click_ratios


def _default_hud(seq: int = 1) -> HudSnapshot:
    return HudSnapshot(
        pkt_seq=seq,
        sample_ts=1.0,
        running=True,
        pause_drawn=True,
        speed_m=1.0,
        bullet=False,
        speed_drawn=True,
    )


def _set_frame(store: BattleStateStore, frame: int, *, seq: int = 1) -> None:
    store.update_tick(
        _default_hud(seq),
        ClockSnapshot(pkt_seq=seq, sample_ts=1.0, frame=frame, in_battle=True, running=True),
    )


class _FakeCaptureBus:
    def __init__(self, frame: np.ndarray, geom: ViewportGeometry) -> None:
        self.hwnd = 12345
        self.closed = False
        self._pkt = FramePacket(seq=1, timespan_s=1.0, mono_s=1.0, bgr=frame, geom=geom)
        self._queues: list[queue.Queue[RoiTick]] = []

    def latest(self) -> FramePacket:
        return self._pkt

    def subscribe_ticks(self, maxsize: int = 256) -> queue.Queue[RoiTick]:
        q: queue.Queue[RoiTick] = queue.Queue(maxsize=maxsize)
        self._queues.append(q)
        return q

    def unsubscribe_ticks(self, q: queue.Queue[RoiTick]) -> None:
        if q in self._queues:
            self._queues.remove(q)

    def set_in_battle(self, _flag: bool) -> None:
        pass


# ---------------------------------------------------------------------------
# 1. MapProjector.nearest_pos tests
# ---------------------------------------------------------------------------
class TestMapProjectorNearestPos:
    def test_roundtrip_front_and_side_multiple_tiles(self) -> None:
        proj = MapProjector(_make_sample_level())
        for label in ("A1", "D2", "C5", "E8", "G10", "B3"):
            tile_pos, vf, vs = proj.query(label)

            hit_front = proj.nearest_pos(vf[0], vf[1], side=False)
            assert hit_front is not None
            assert hit_front[0] == label
            assert hit_front[1] == tile_pos
            assert hit_front[2] < 1e-6

            hit_side = proj.nearest_pos(vs[0], vs[1], side=True)
            assert hit_side is not None
            assert hit_side[0] == label
            assert hit_side[1] == tile_pos
            assert hit_side[2] < 1e-6

            # Small jitter still snaps to the same tile
            jitter_hit = proj.nearest_pos(vs[0] + 0.005, vs[1] - 0.004, side=True)
            assert jitter_hit is not None
            assert jitter_hit[0] == label

    def test_out_of_max_dist_returns_none(self) -> None:
        proj = MapProjector(_make_sample_level())
        assert proj.nearest_pos(0.0, 0.0, side=False, max_dist=0.05) is None
        assert proj.nearest_pos(2.5, 2.5, side=True) is None


# ---------------------------------------------------------------------------
# 2. CardDetector.identify_card_at tests
# ---------------------------------------------------------------------------
class TestCardDetectorIdentifyAt:
    def test_identifies_clicked_card_with_custom_bindings(self) -> None:
        pat_a = _make_distinct_pattern(11, 60)
        pat_b = _make_distinct_pattern(22, 60)
        frame, clicks = _build_synthetic_card_frame([pat_a, pat_b], width=1280, height=720)

        det = CardDetector(mapping={})
        det.bind_custom_template("桃金娘", pat_a)
        det.bind_custom_template("银灰", pat_b)

        assert det.identify_card_at(frame, clicks[0][0], clicks[0][1]) == "桃金娘"
        assert det.identify_card_at(frame, clicks[1][0], clicks[1][1]) == "银灰"
        # Slight offset within card bounds still matches
        assert det.identify_card_at(frame, clicks[0][0] + 0.01, clicks[0][1] - 0.02) == "桃金娘"
        # Clicking far away from cards returns None
        assert det.identify_card_at(frame, 0.10, 0.90) is None
        assert det.identify_card_at(frame, clicks[0][0], 0.30) is None

    def test_16_10_frame_and_empty_templates_safe(self) -> None:
        pat_a = _make_distinct_pattern(33, 60)
        frame_16_10, clicks = _build_synthetic_card_frame([pat_a], width=1920, height=1200)

        # Empty detector with no custom bindings and non-existent cache must not crash
        empty_det = CardDetector(mapping={}, cache_path="")
        assert empty_det.identify_card_at(frame_16_10, clicks[0][0], clicks[0][1]) is None

        empty_det.bind_custom_template("玛恩纳", pat_a)
        assert empty_det.identify_card_at(frame_16_10, clicks[0][0], clicks[0][1]) == "玛恩纳"


# ---------------------------------------------------------------------------
# 3. LowLevelInputListener filtering & offline feed tests
# ---------------------------------------------------------------------------
class TestInputListenerFilter:
    def test_skips_injected_events_and_filters_vks(self) -> None:
        # Non-injected mouse events pass
        ev = filter_mouse_event(WM_LBUTTONDOWN, 100, 200, 0, 1.5)
        assert ev == RawInputEvent(kind="lbutton_down", x=100, y=200, vk=0, ts=1.5)
        assert filter_mouse_event(WM_LBUTTONUP, 120, 210, 0, 1.6) == RawInputEvent(
            kind="lbutton_up", x=120, y=210, vk=0, ts=1.6
        )
        assert filter_mouse_event(WM_RBUTTONDOWN, 130, 220, 0, 1.7) == RawInputEvent(
            kind="rbutton_down", x=130, y=220, vk=0, ts=1.7
        )
        # Injected mouse event must be ignored
        assert filter_mouse_event(WM_LBUTTONDOWN, 100, 200, LLMHF_INJECTED, 1.5) is None
        # Unrelated mouse message (WM_MOUSEMOVE=0x0200) ignored
        assert filter_mouse_event(0x0200, 100, 200, 0, 1.5) is None

        # Observed keys pass
        assert filter_keyboard_event(WM_KEYDOWN, VK_E, 0, 2.0) == RawInputEvent(
            kind="key_down", vk=VK_E, ts=2.0
        )
        assert filter_keyboard_event(WM_KEYDOWN, VK_Q, 0, 2.0) == RawInputEvent(
            kind="key_down", vk=VK_Q, ts=2.0
        )
        assert filter_keyboard_event(WM_KEYDOWN, VK_ESC, 0, 2.0) == RawInputEvent(
            kind="key_down", vk=VK_ESC, ts=2.0
        )
        # Injected key must be ignored
        assert filter_keyboard_event(WM_KEYDOWN, VK_E, LLKHF_INJECTED, 2.0) is None
        # Unobserved key ignored
        assert filter_keyboard_event(WM_KEYDOWN, ord("A"), 0, 2.0) is None
        # Key-up ignored
        assert filter_keyboard_event(0x0101, VK_E, 0, 2.0) is None

    def test_offline_listener_feed_event(self) -> None:
        seen: list[RawInputEvent] = []
        listener = LowLevelInputListener(on_event=seen.append, install_hooks=False)
        assert listener.start() is True
        assert listener.running is True
        sample = RawInputEvent(kind="lbutton_up", x=50, y=60, ts=3.0)
        listener.feed_event(sample)
        assert seen == [sample]
        listener.stop()
        assert listener.running is False


# ---------------------------------------------------------------------------
# 4. AxisRecorder state machine tests
# ---------------------------------------------------------------------------
class TestAxisRecorderStateMachine:
    def _make_harness(self, *, left: int = 100, top: int = 50) -> dict[str, Any]:
        pat_myrtle = _make_distinct_pattern(101, 60)
        pat_silver = _make_distinct_pattern(202, 60)
        frame, clicks = _build_synthetic_card_frame([pat_myrtle, pat_silver], width=1280, height=720)
        geom = ViewportGeometry.from_16_9(1280, 720, left=left, top=top)
        proj = MapProjector(_make_sample_level())

        det = CardDetector(mapping={}, cache_path="")
        det.bind_custom_template("桃金娘", pat_myrtle)
        det.bind_custom_template("银灰", pat_silver)

        store = BattleStateStore()
        _set_frame(store, 120)

        emitted: list[AxisAction] = []
        recorder = AxisRecorder(
            state_store=store,
            get_frame_fn=lambda: frame,
            get_geom_fn=lambda: geom,
            card_detector=det,
            projector_fn=lambda: proj,
            ocr_service=None,
            on_action=emitted.append,
        )
        return {
            "recorder": recorder,
            "store": store,
            "geom": geom,
            "proj": proj,
            "clicks": clicks,
            "emitted": emitted,
        }

    @pytest.mark.parametrize(
        ("dx", "dy", "expected_dir"),
        [
            (90, 5, "right"),
            (-5, -90, "up"),
            (-90, 10, "left"),
            (5, 90, "down"),
        ],
    )
    def test_deploy_four_directions(self, dx: int, dy: int, expected_dir: str) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        geom: ViewportGeometry = h["geom"]
        proj: MapProjector = h["proj"]
        card_rx, card_ry = h["clicks"][0]

        _, _, vs = proj.query("D2")
        cx, cy = geom.map_ratio_to_screen(card_rx, card_ry)
        tx, ty = geom.map_ratio_to_screen(vs[0], vs[1])

        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        assert rec.state == "DRAGGING_CARD"

        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"

        rec.process_event(RawInputEvent("lbutton_down", x=tx, y=ty))
        action = rec.process_event(RawInputEvent("lbutton_up", x=tx + dx, y=ty + dy))

        assert rec.state == "IDLE"
        assert action is not None
        assert action.kind == "deploy"
        assert action.frame == 120
        assert action.unit == "桃金娘"
        assert action.pos == "D2"
        assert action.dir == expected_dir
        assert rec.recorded_count == 1
        assert rec.deployed_map["D2"] == "桃金娘"
        assert len(h["emitted"]) == 1

    def test_cancel_during_orient_by_rclick_esc_and_top_cancel(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        geom: ViewportGeometry = h["geom"]
        proj: MapProjector = h["proj"]
        card_rx, card_ry = h["clicks"][1]
        _, _, vs = proj.query("C5")
        cx, cy = geom.map_ratio_to_screen(card_rx, card_ry)
        tx, ty = geom.map_ratio_to_screen(vs[0], vs[1])
        cancel_x, cancel_y = geom.map_ratio_to_screen(0.636, 0.045)

        # 1. Cancel via right-click
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        rec.process_event(RawInputEvent("rbutton_down", x=tx, y=ty))
        assert rec.state == "IDLE"

        # 2. Cancel via ESC
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        rec.process_event(RawInputEvent("key_down", vk=VK_ESC))
        assert rec.state == "IDLE"

        # 3. Cancel via top cancel zone click
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        rec.process_event(RawInputEvent("lbutton_down", x=cancel_x, y=cancel_y))
        rec.process_event(RawInputEvent("lbutton_up", x=cancel_x, y=cancel_y))
        assert rec.state == "IDLE"

        assert h["emitted"] == []
        assert rec.recorded_count == 0

    def test_skill_and_retreat_from_deployed_tile(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]
        geom: ViewportGeometry = h["geom"]
        proj: MapProjector = h["proj"]

        # Deploy 桃金娘 on D2 at frame 120
        card_rx, card_ry = h["clicks"][0]
        _, vf, vs = proj.query("D2")
        cx, cy = geom.map_ratio_to_screen(card_rx, card_ry)
        tx_side, ty_side = geom.map_ratio_to_screen(vs[0], vs[1])
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx_side, y=ty_side))
        rec.process_event(RawInputEvent("lbutton_down", x=tx_side, y=ty_side))
        rec.process_event(RawInputEvent("lbutton_up", x=tx_side + 80, y=ty_side))

        # Advance clock to frame 300, click D2 (view_front) and press E -> skill
        _set_frame(store, 300, seq=2)
        tx_front, ty_front = geom.map_ratio_to_screen(vf[0], vf[1])
        rec.process_event(RawInputEvent("lbutton_down", x=tx_front, y=ty_front))
        rec.process_event(RawInputEvent("lbutton_up", x=tx_front + 3, y=ty_front - 2))
        skill_act = rec.process_event(RawInputEvent("key_down", vk=VK_E))

        assert skill_act is not None
        assert skill_act.kind == "skill"
        assert skill_act.frame == 300
        assert skill_act.unit == "桃金娘"
        assert skill_act.pos == "D2"

        # Pressing E again without re-selecting emits nothing
        assert rec.process_event(RawInputEvent("key_down", vk=VK_E)) is None

        # Advance clock to frame 450, click D2 and press Q -> retreat
        _set_frame(store, 450, seq=3)
        rec.process_event(RawInputEvent("lbutton_down", x=tx_front, y=ty_front))
        rec.process_event(RawInputEvent("lbutton_up", x=tx_front, y=ty_front))
        retreat_act = rec.process_event(RawInputEvent("key_down", vk=VK_Q))

        assert retreat_act is not None
        assert retreat_act.kind == "retreat"
        assert retreat_act.frame == 450
        assert retreat_act.unit == "桃金娘"
        assert retreat_act.pos == "D2"
        assert "D2" not in rec.deployed_map
        assert rec.recorded_count == 3

    def test_ocr_fallback_and_outside_window_clicks_ignored(self) -> None:
        h = self._make_harness(left=200, top=100)
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]

        # Clicks outside [200..1480) x [100..820) must be completely ignored
        rec.process_event(RawInputEvent("lbutton_down", x=50, y=50))
        rec.process_event(RawInputEvent("lbutton_up", x=50, y=50))
        rec.process_event(RawInputEvent("lbutton_down", x=1600, y=900))
        rec.process_event(RawInputEvent("lbutton_up", x=1600, y=900))
        assert rec.state == "IDLE"
        assert rec.process_event(RawInputEvent("key_down", vk=VK_E)) is None

        # OCR name fallback allows E even without prior deploy in deployed_map
        store.update_ocr(OcrSnapshot(seq=1, name="能天使"))
        act = rec.process_event(RawInputEvent("key_down", vk=VK_E))
        assert act is not None
        assert act.kind == "skill"
        assert act.unit == "能天使"


# ---------------------------------------------------------------------------
# 5. WaaRuntime recording integration tests
# ---------------------------------------------------------------------------
class TestWaaRuntimeRecordingIntegration:
    def test_full_recording_lifecycle_and_events(self, tmp_path: Path) -> None:
        levels_file = tmp_path / "levels.json"
        levels_file.write_text(json.dumps([_make_sample_level("1-7")]), encoding="utf-8")

        pat_myrtle = _make_distinct_pattern(501, 60)
        frame, clicks = _build_synthetic_card_frame([pat_myrtle], width=1280, height=720)
        geom = ViewportGeometry.from_16_9(1280, 720, left=0, top=0)
        bus = _FakeCaptureBus(frame, geom)
        det = CardDetector(mapping={}, cache_path="")
        det.bind_custom_template("桃金娘", pat_myrtle)
        listener = LowLevelInputListener(install_hooks=False)

        rt = WaaRuntime(
            axes_dir=str(tmp_path / "axes"),
            levels_path=str(levels_file),
            capture_bus=bus,  # type: ignore[arg-type]
            card_detector=det,
            input_listener=listener,
            enable_hotkeys=False,
            auto_discover_window=False,
        )

        events: list[tuple[str, dict[str, Any]]] = []
        rt.event_bus.subscribe(lambda ev: events.append((ev.kind, dict(ev.data))))

        # Create axis for stage 1-7 so projector is resolved
        rt.new_axis("录轴测试", "1-7")
        _set_frame(rt.state_store, 90, seq=1)

        # Start recording
        start_res = rt.start_recording()
        assert start_res == {"recording": True, "recorded_count": 0}
        assert rt.get_state_dict()["recording"] is True
        assert rt.get_state_dict()["recorded_count"] == 0
        assert any(kind == "record_start" for kind, _ in events)

        # Feed a full deploy gesture for 桃金娘 -> D2 facing right
        proj = MapProjector(_make_sample_level("1-7"))
        _, vf, vs = proj.query("D2")
        cx, cy = geom.map_ratio_to_screen(clicks[0][0], clicks[0][1])
        tx_side, ty_side = geom.map_ratio_to_screen(vs[0], vs[1])
        listener.feed_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        listener.feed_event(RawInputEvent("lbutton_up", x=tx_side, y=ty_side))
        listener.feed_event(RawInputEvent("lbutton_down", x=tx_side, y=ty_side))
        listener.feed_event(RawInputEvent("lbutton_up", x=tx_side + 85, y=ty_side))

        # Feed click D2 + E (skill) at frame 210
        _set_frame(rt.state_store, 210, seq=2)
        tx_front, ty_front = geom.map_ratio_to_screen(vf[0], vf[1])
        listener.feed_event(RawInputEvent("lbutton_down", x=tx_front, y=ty_front))
        listener.feed_event(RawInputEvent("lbutton_up", x=tx_front, y=ty_front))
        listener.feed_event(RawInputEvent("key_down", vk=VK_E))

        # Feed click D2 + Q (retreat) at frame 350
        _set_frame(rt.state_store, 350, seq=3)
        listener.feed_event(RawInputEvent("lbutton_down", x=tx_front, y=ty_front))
        listener.feed_event(RawInputEvent("lbutton_up", x=tx_front, y=ty_front))
        listener.feed_event(RawInputEvent("key_down", vk=VK_Q))

        state = rt.get_state_dict()
        assert state["recording"] is True
        assert state["recorded_count"] == 3
        actions = state["axis"]["actions"]
        assert [(a["frame"], a["kind"], a["unit"], a["pos"], a["dir"]) for a in actions] == [
            (90, "deploy", "桃金娘", "D2", "right"),
            (210, "skill", "桃金娘", "D2", None),
            (350, "retreat", "桃金娘", "D2", None),
        ]
        # After retreat, deployed list in BattleStateStore is empty again
        assert state["deployed"] == []

        record_ops = [data for kind, data in events if kind == "record_op"]
        assert len(record_ops) == 3
        assert [op["recorded_count"] for op in record_ops] == [1, 2, 3]
        assert record_ops[0]["action"]["kind"] == "deploy"

        # Stop recording
        stop_res = rt.stop_recording()
        assert stop_res == {"recording": False, "recorded_count": 3}
        assert rt.get_state_dict()["recording"] is False
        assert any(kind == "record_stop" for kind, _ in events)

        # Events arriving after stop must be ignored
        listener.feed_event(RawInputEvent("key_down", vk=VK_E))
        assert rt.get_state_dict()["recorded_count"] == 3

        rt.shutdown()

    def test_start_recording_auto_creates_axis_and_blocks_while_running(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        listener = LowLevelInputListener(install_hooks=False)
        rt = WaaRuntime(
            axes_dir=str(tmp_path / "axes"),
            input_listener=listener,
            enable_hotkeys=False,
            auto_discover_window=False,
        )
        # Auto-create axis if none loaded
        res = rt.start_recording()
        assert res["recording"] is True
        assert rt.get_state_dict()["axis"] is not None
        rt.shutdown()
        assert rt.is_recording is False

        # Reject start_recording while axis is running
        monkeypatch.setattr(WaaRuntime, "is_running", property(lambda _self: True))
        with pytest.raises(RuntimeError, match="轴正在运行中"):
            rt.start_recording()
