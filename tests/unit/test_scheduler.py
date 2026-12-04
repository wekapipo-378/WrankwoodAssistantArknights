"""Offline unit tests for AxisScheduler and WaaRuntime (Phase 4b)."""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

import numpy as np
import pytest

from waa.clock import EntryPause
from waa.domain.axis import AxisAction, AxisDocument, AxisSettings, EntryPauseConfig, RateEvent
from waa.domain.geometry import ViewportGeometry
from waa.domain.state import (
    ClockSnapshot,
    DeployedUnit,
    FramePacket,
    HudSnapshot,
    OcrSnapshot,
    RoiTick,
)
from waa.engine import (
    ActionPrimitives,
    ActionVerifier,
    AxisScheduler,
    BattleStateStore,
    EventBus,
    WaaRuntime,
)
from waa.engine.clock_pump import ClockPump
from waa.engine.primitives import (
    CARD_CLICK_WAIT,
    DRAG_MIDDLE_WAIT,
    DROP_WAIT,
    RETREAT_KEY,
    SKILL_KEY,
    VK_ESCAPE,
    VK_SPACE,
)
from waa.engine.scheduler import build_rate_events, rebuild_deployed_stack, trim_rate_events
from waa.platform.capture_bus import CaptureBus


class FakeTouch:
    def __init__(self) -> None:
        self.events: list[tuple[str, int, int]] = []

    def tap(self, x: int, y: int) -> None:
        self.events.append(("tap", int(x), int(y)))

    def click(self, x: int, y: int, hold_ms: int = 30) -> None:
        self.events.append(("click", int(x), int(y)))

    def touch_down(self, x: int, y: int) -> None:
        self.events.append(("down", int(x), int(y)))

    def touch_move(self, x: int, y: int) -> None:
        self.events.append(("move", int(x), int(y)))

    def touch_up(self, x: int, y: int) -> None:
        self.events.append(("up", int(x), int(y)))


class FakeInputWin32:
    def __init__(self, on_key_down: Any = None) -> None:
        self.keys_down: list[int] = []
        self.keys_up: list[int] = []
        self.cursor_moves: list[tuple[int, int]] = []
        self.mouse_clicks: list[tuple[int, int]] = []
        self._on_key_down = on_key_down

    def key_down(self, vk: int) -> None:
        self.keys_down.append(int(vk))
        if self._on_key_down is not None:
            self._on_key_down(int(vk))

    def key_up(self, vk: int) -> None:
        self.keys_up.append(int(vk))

    def set_cursor(self, x: int, y: int) -> None:
        self.cursor_moves.append((int(x), int(y)))

    def mouse_click(self, x: int, y: int) -> None:
        self.mouse_clicks.append((int(x), int(y)))


class FakeClock:
    def __init__(self, frame: int = 0, *, in_battle: bool = True, running: bool = False) -> None:
        self._seq = 1
        self._snap = ClockSnapshot(
            pkt_seq=1,
            sample_ts=1.0,
            frame=frame,
            in_battle=in_battle,
            armed=True,
            running=running,
            speed_m=1.0,
            bullet=False,
            source="fake",
        )
        self.rate_events: list[RateEvent] = []
        self.rate_callback: Any = None

    def set_state(
        self,
        *,
        frame: int | None = None,
        in_battle: bool | None = None,
        out_of_battle_s: float | None = None,
        running: bool | None = None,
        bullet: bool | None = None,
        store: BattleStateStore | None = None,
    ) -> ClockSnapshot:
        self._seq += 1
        cur = self._snap
        self._snap = ClockSnapshot(
            pkt_seq=self._seq,
            sample_ts=cur.sample_ts + 0.05,
            frame=cur.frame if frame is None else int(frame),
            uncertainty=0,
            in_battle=cur.in_battle if in_battle is None else bool(in_battle),
            out_of_battle_s=cur.out_of_battle_s
            if out_of_battle_s is None
            else float(out_of_battle_s),
            armed=True,
            running=cur.running if running is None else running,
            speed_m=cur.speed_m,
            bullet=cur.bullet if bullet is None else bool(bullet),
            source="fake",
        )
        if store is not None:
            hud = HudSnapshot(
                pkt_seq=self._seq,
                sample_ts=self._snap.sample_ts,
                running=self._snap.running,
                pause_drawn=self._snap.in_battle,
                speed_m=self._snap.speed_m,
                bullet=self._snap.bullet,
                speed_drawn=self._snap.in_battle,
            )
            store.update_tick(hud, self._snap)
        return self._snap

    def on_tick(self, tick: Any, hud: HudSnapshot) -> ClockSnapshot:
        return self._snap

    def snapshot(self) -> ClockSnapshot:
        return self._snap

    def arm(self, frame: int = 0) -> None:
        self.set_state(frame=frame)

    def resync(self) -> None:
        pass

    def advance_blind(self, frames: int = 1) -> int:
        self.set_state(frame=self._snap.frame + int(frames))
        return self._snap.frame

    def wait_settled(self, min_seq: int, timeout_s: float = 0.5) -> ClockSnapshot:
        return self._snap

    def set_rate_events(self, events: list[RateEvent]) -> None:
        self.rate_events = list(events)

    def rate_events_done(self) -> bool:
        return True

    def set_rate_callback(self, cb: Any) -> None:
        self.rate_callback = cb


class FakeProjector:
    def __init__(self, mapping: dict[str, tuple[tuple[int, int], tuple[float, float], tuple[float, float]]]) -> None:
        self._map = mapping

    def query(self, pos: str) -> tuple[tuple[int, int], tuple[float, float], tuple[float, float]]:
        return self._map[pos]


class FakeOcrService:
    def __init__(
        self,
        *,
        left_snap: OcrSnapshot | None = None,
        right_snap: OcrSnapshot | None = None,
    ) -> None:
        self.left_snap = left_snap or OcrSnapshot(seq=1)
        self.right_snap = right_snap or OcrSnapshot(seq=1)
        self.calls: list[str] = []

    def recognize_sync(
        self,
        frame_bgr: np.ndarray,
        region: str = "both",
        geom: ViewportGeometry | None = None,
        timeout: float = 1.0,
    ) -> OcrSnapshot:
        self.calls.append(region)
        if region == "left":
            return self.left_snap
        if region == "right":
            return self.right_snap
        return self.left_snap


def _dummy_frame() -> FramePacket:
    bgr = np.zeros((720, 1280, 3), dtype=np.uint8)
    bgr.setflags(write=False)
    return FramePacket(
        seq=1,
        timespan_s=1.0,
        mono_s=1.0,
        bgr=bgr,
        geom=ViewportGeometry.from_16_9(1280, 720),
    )


def _make_wired_scheduler(
    doc: AxisDocument,
    *,
    frame: int = 100,
    ocr_service: FakeOcrService | None = None,
    projector: Any = None,
    select_succeeds_at: set[tuple[int, int]] | None = None,
    hwnd: int = 0,
    is_foreground_fn: Any = None,
    focus_window_fn: Any = None,
) -> tuple[AxisScheduler, BattleStateStore, EventBus, FakeClock, FakeTouch, FakeInputWin32, ActionPrimitives]:
    store = BattleStateStore()
    bus = EventBus()
    clock = FakeClock(frame=frame, in_battle=True, running=False)
    clock.set_state(frame=frame, in_battle=True, running=False, bullet=False, store=store)

    def _on_key_down(vk: int) -> None:
        if vk in (SKILL_KEY, RETREAT_KEY):
            clock.set_state(bullet=False, running=False, store=store)

    inp = FakeInputWin32(on_key_down=_on_key_down)
    touch = FakeTouch()
    pkt = _dummy_frame()
    verifier = ActionVerifier(card_detector=None)
    primitives = ActionPrimitives(
        touch=touch,
        input_win32=inp,
        frame_provider=lambda: pkt,
        state_store=store,
        verifier=verifier,
        geometry=pkt.geom,
        event_bus=bus,
    )

    # Wire select_while_paused to enter bullet time deterministically in offline tests
    orig_select = primitives.select_while_paused
    select_calls: list[tuple[int, int]] = []

    def _mock_select(target_screen: tuple[int, int], *, pause_mode: str | None = None) -> None:
        select_calls.append(target_screen)
        orig_select(target_screen, pause_mode=pause_mode)
        if select_succeeds_at is None or target_screen in select_succeeds_at:
            clock.set_state(bullet=True, running=False, store=store)

    primitives.select_while_paused = _mock_select  # type: ignore[method-assign]
    primitives._test_select_calls = select_calls  # type: ignore[attr-defined]

    # Fast deterministic exit_bullet_chain for offline tests
    def _mock_exit_bullet() -> bool:
        clock.set_state(bullet=False, running=False, store=store)
        return True

    primitives.exit_bullet_chain = _mock_exit_bullet  # type: ignore[method-assign]

    sched = AxisScheduler(
        doc=doc,
        state_store=store,
        event_bus=bus,
        clock=clock,
        primitives=primitives,
        verifier=verifier,
        ocr_service=ocr_service,  # type: ignore[arg-type]
        projector=projector,
        hwnd=hwnd,
        is_foreground_fn=is_foreground_fn,
        focus_window_fn=focus_window_fn,
    )
    return sched, store, bus, clock, touch, inp, primitives


# ---- 1. Unit-panel Condition Tests (hp_cur < 100) ----


def test_unit_panel_condition_false_deselects_and_skips_retreat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_1", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(
                id="ret_1",
                frame=100,
                kind="retreat",
                unit="桃金娘",
                when="hp_cur < 100",
            ),
        ],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    ocr = FakeOcrService(left_snap=OcrSnapshot(seq=2, name="桃金娘", hp_cur=150, hp_max=1000))

    sched, store, _bus, _clk, touch, inp, primitives = _make_wired_scheduler(
        doc, frame=100, ocr_service=ocr, projector=proj
    )

    deselect_called = 0
    orig_deselect = primitives.deselect_unit

    def _spy_deselect(*args: Any, **kwargs: Any) -> Any:
        nonlocal deselect_called
        deselect_called += 1
        return orig_deselect(*args, **kwargs)

    primitives.deselect_unit = _spy_deselect  # type: ignore[method-assign]

    results = sched.run(start_frame=100)

    assert len(primitives._test_select_calls) >= 1  # type: ignore[attr-defined]
    assert "left" in ocr.calls
    assert RETREAT_KEY not in inp.keys_down
    assert deselect_called >= 1
    assert results["ret_1"].status == "skipped"
    assert any(u.unit == "桃金娘" for u in store.deployed())


def test_unit_panel_condition_true_executes_retreat_q(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_1", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(
                id="ret_1",
                frame=100,
                kind="retreat",
                unit="桃金娘",
                when="hp_cur < 100",
            ),
        ],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    ocr = FakeOcrService(left_snap=OcrSnapshot(seq=2, name="桃金娘", hp_cur=80, hp_max=1000))

    sched, store, _bus, _clk, _touch, inp, primitives = _make_wired_scheduler(
        doc, frame=100, ocr_service=ocr, projector=proj
    )
    results = sched.run(start_frame=100)

    assert len(primitives._test_select_calls) >= 1  # type: ignore[attr-defined]
    assert "left" in ocr.calls
    assert RETREAT_KEY in inp.keys_down
    assert results["ret_1"].status == "ok"
    assert results["ret_1"].actual_frame == 100
    assert not any(u.unit == "桃金娘" for u in store.deployed())


# ---- 2. Pre-select Condition Tests (cost >= 15) ----


def test_pre_select_condition_false_skips_without_selecting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_1", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="sk_1", frame=100, kind="skill", unit="桃金娘", when="cost >= 15"),
        ],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    ocr = FakeOcrService(right_snap=OcrSnapshot(seq=3, cost=10, deploy_left=5))

    sched, _store, _bus, _clk, _touch, inp, primitives = _make_wired_scheduler(
        doc, frame=100, ocr_service=ocr, projector=proj
    )
    results = sched.run(start_frame=100)

    assert ocr.calls == ["right"]
    assert primitives._test_select_calls == []  # type: ignore[attr-defined]
    assert SKILL_KEY not in inp.keys_down
    assert results["sk_1"].status == "skipped"


def test_pre_select_condition_true_proceeds_to_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_1", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="sk_1", frame=100, kind="skill", unit="桃金娘", when="cost >= 15"),
        ],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    ocr = FakeOcrService(right_snap=OcrSnapshot(seq=3, cost=22, deploy_left=5))

    sched, _store, _bus, _clk, _touch, inp, primitives = _make_wired_scheduler(
        doc, frame=100, ocr_service=ocr, projector=proj
    )
    results = sched.run(start_frame=100)

    assert ocr.calls == ["right"]
    assert len(primitives._test_select_calls) >= 1  # type: ignore[attr-defined]
    assert SKILL_KEY in inp.keys_down
    assert results["sk_1"].status == "ok"


# ---- 3. Mid-run State Reconstruction & Rate Event Trimming ----


def test_rebuild_deployed_stack_and_trim_rate_events() -> None:
    proj = FakeProjector(
        {
            "A1": ((0, 6), (0.1, 0.8), (0.12, 0.8)),
            "B2": ((1, 5), (0.2, 0.7), (0.22, 0.7)),
            "C3": ((2, 4), (0.3, 0.6), (0.32, 0.6)),
            "D4": ((3, 3), (0.4, 0.5), (0.42, 0.5)),
        }
    )
    actions = [
        AxisAction(id="a1", frame=30, kind="deploy", unit="桃金娘", pos="A1", dir="right"),
        AxisAction(id="a2", frame=60, kind="deploy", unit="伊内丝", pos="B2", dir="left"),
        AxisAction(id="a3", frame=120, kind="retreat", unit="桃金娘"),
        AxisAction(id="a4", frame=150, kind="deploy", unit="Disabled", pos="C3", dir="up", enabled=False),
        AxisAction(id="a5", frame=250, kind="deploy", unit="玛恩纳", pos="D4", dir="down"),
        AxisAction(id="r1", frame=50, frame_end=100, kind="rate", rate_mode="manual", rate_percent=50.0),
        AxisAction(id="r2", frame=110, frame_end=300, kind="rate", rate_mode="manual", rate_percent=80.0),
    ]

    stack = rebuild_deployed_stack(actions, start_frame=200, projector=proj)  # type: ignore[arg-type]
    assert len(stack) == 1
    assert stack[0] == DeployedUnit(
        unit="伊内丝",
        alias=None,
        pos="B2",
        tile_pos=(1, 5),
        view_front=(0.2, 0.7),
        view_side=(0.22, 0.7),
        direction="left",
    )

    events, last = build_rate_events(actions)
    assert last == 301
    trimmed, trimmed_last = trim_rate_events(events, start_frame=200)
    assert trimmed_last == 301
    assert trimmed[0] == RateEvent(frame=200, rate_percent=80.0, action_id=None)
    assert trimmed[1] == RateEvent(frame=301, rate_percent=None, action_id=None)

    # Verify synthetic carry-over event (action_id=None) is never falsely recorded as ok
    doc = AxisDocument(actions=actions)
    sched, store, _bus, clk, _touch, _inp, _prim = _make_wired_scheduler(doc, frame=200, projector=proj)
    sched._on_rate_event_applied(trimmed[0])
    assert store.snapshot().results == {}
    sched._on_rate_event_applied(RateEvent(frame=210, rate_percent=60.0, action_id="r2"))
    assert store.snapshot().results["r2"].status == "ok"


# ---- 4. Unnamed Device Fallback (view_front -> view_side) ----


def test_unnamed_device_falls_back_to_view_side(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    proj = FakeProjector({"D2": ((1, 3), (0.30, 0.40), (0.35, 0.45))})
    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="dev_1", frame=100, kind="skill", unit=None, pos="D2")],
    )
    geom = ViewportGeometry.from_16_9(1280, 720)
    side_screen = geom.map_ratio_to_screen(0.35, 0.45)

    sched, _store, _bus, _clk, _touch, inp, _prim = _make_wired_scheduler(
        doc, frame=100, projector=proj, select_succeeds_at={side_screen}
    )
    results = sched.run(start_frame=100)
    assert results["dev_1"].status == "ok"
    assert SKILL_KEY in inp.keys_down


# ---- 5. Frame Rollback (>120 frames) & Non-foreground Stop ----


def test_frame_rollback_auto_stops_without_stealing_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="sk_late", frame=500, kind="skill", unit="桃金娘", pos="D4")],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})

    focus_calls: list[int] = []
    sched, store, bus, clk, touch, inp, _prim = _make_wired_scheduler(
        doc,
        frame=300,
        projector=proj,
        hwnd=9999,
        is_foreground_fn=lambda _h: False,
        focus_window_fn=lambda h: focus_calls.append(h) or True,
    )

    # Roll back frame by >120 right after run starts waiting
    def _trigger_rollback() -> None:
        time.sleep(0.03)
        clk.set_state(frame=100, in_battle=True, running=True, store=store)

    t = threading.Thread(target=_trigger_rollback, daemon=True)
    t.start()
    sched.run(start_frame=300)
    t.join(timeout=2.0)

    assert store.snapshot().phase == "已停止"
    assert any(ev.kind == "rollback_stop" for ev in bus.recent(50))
    assert focus_calls == []
    assert SKILL_KEY not in inp.keys_down


def test_out_of_battle_auto_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="sk_late", frame=500, kind="skill", unit="桃金娘", pos="D4")],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    sched, store, bus, clk, _touch, _inp, _prim = _make_wired_scheduler(
        doc, frame=100, projector=proj
    )

    def _leave_battle() -> None:
        time.sleep(0.03)
        clk.set_state(frame=100, in_battle=False, out_of_battle_s=3.2, running=False, store=store)

    t = threading.Thread(target=_leave_battle, daemon=True)
    t.start()
    sched.run(start_frame=100)
    t.join(timeout=2.0)

    assert store.snapshot().phase == "已停止"
    assert any(ev.kind == "auto_stop" for ev in bus.recent(50))


# ---- 6. F6 Manual Pause + Hot Update Axis ----


def test_f6_manual_pause_and_hot_update_axis(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    initial_doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_0", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="sk_1", frame=100, kind="skill", unit="桃金娘"),
            AxisAction(id="sk_2", frame=120, kind="skill", unit="桃金娘"),
        ],
    )
    sched, store, bus, clk, _touch, inp, _prim = _make_wired_scheduler(
        initial_doc, frame=100, projector=proj
    )

    paused_entered = threading.Event()
    done_first = threading.Event()

    def _on_event(ev: Any) -> None:
        if ev.kind == "action_done" and ev.data.get("action_id") == "sk_1":
            sched.pause_manual()
            done_first.set()
        elif ev.kind == "manual_pause":
            paused_entered.set()

    bus.subscribe(_on_event)

    out_results: dict[str, Any] = {}

    def _run_bg() -> None:
        out_results.update(sched.run(start_frame=100))

    worker = threading.Thread(target=_run_bg, daemon=True)
    worker.start()

    assert done_first.wait(timeout=3.0)
    assert paused_entered.wait(timeout=3.0)

    # While paused on F6: hot-update axis to replace sk_2 with sk_hot at frame 100
    updated_doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_0", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="sk_1", frame=100, kind="skill", unit="桃金娘"),
            AxisAction(id="sk_hot", frame=100, kind="skill", unit="桃金娘"),
        ],
    )
    pending_count = sched.hot_update_axis(updated_doc)
    assert pending_count == 1

    sched.resume_manual()
    worker.join(timeout=3.0)
    assert not worker.is_alive()

    assert out_results["sk_1"].status == "ok"
    assert out_results["sk_hot"].status == "ok"
    assert "sk_2" not in out_results
    assert inp.keys_down.count(SKILL_KEY) == 2


# ---- 7. WaaRuntime Offline Workflow (No Game Window) ----


def test_waa_runtime_offline_workflow_and_selftest(tmp_path: Any) -> None:
    axes_dir = tmp_path / "axes"
    rt = WaaRuntime(
        axes_dir=str(axes_dir),
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    rt.start_background()
    try:
        state0 = rt.get_state_dict()
        expected_state_keys = {
            "phase",
            "running",
            "manual_paused",
            "axis_path",
            "axis",
            "clock",
            "hud",
            "ocr",
            "deployed",
            "selected_unit",
            "current_action_id",
            "results",
            "error",
            "custom_bindings",
            "game_window_found",
            "resources",
            "recording",
            "recorded_count",
        }
        assert set(state0.keys()) == expected_state_keys
        assert state0["game_window_found"] is False
        assert state0["axis"] is None
        assert rt.get_preview_jpeg() is None

        # Create new axis offline
        doc, _map_payload = rt.new_axis("测试轴", "1-7")
        assert doc.meta.name == "测试轴"
        assert doc.meta.stage_code == "1-7"

        # Calibrate clock and mark current frame (F5)
        rt.calibrate_clock(frame=123)
        fdict = rt.get_frame_dict()
        assert set(fdict.keys()) == {
            "frame",
            "uncertainty",
            "time_text",
            "cost_phase",
            "in_battle",
            "running",
            "speed_m",
            "bullet",
            "source",
        }
        assert fdict["frame"] == 123
        assert fdict["uncertainty"] == 0
        assert fdict["time_text"] == "00:04:03"

        marked_action, marked_frame = rt.mark_current_frame()
        assert marked_frame == 123
        assert marked_action.frame == 123
        assert marked_action.kind == "noop"

        # Update axis & save to JSON
        doc.actions.append(
            AxisAction(frame=240, kind="deploy", unit="桃金娘", pos="D4", dir="right")
        )
        updated_doc, _ = rt.update_current_axis(doc)
        assert len(updated_doc.actions) == 2

        saved_path = rt.save_current_axis("offline_test.json")
        assert os.path.isfile(saved_path)

        listed = rt.list_axes()
        assert any(item["name"] == "offline_test.json" for item in listed)

        # Reload saved file
        reloaded, warnings, _ = rt.load_axis_file(saved_path)
        assert warnings == []
        assert len(reloaded.actions) == 2

        # Import JSON text
        raw_json = json.dumps(
            {
                "schema_version": 1,
                "meta": {"name": "导入轴", "stage_code": "1-7"},
                "settings": {"clock_mode": "hybrid", "lead_ms": {"1x": 120, "2x": 80}},
                "actions": [
                    {"id": "a_imp", "frame": 60, "kind": "skill", "unit": "桃金娘", "when": "cost >= 10"}
                ],
            }
        )
        imp_doc, _ = rt.import_json_text(raw_json)
        assert imp_doc.meta.name == "导入轴"
        assert imp_doc.settings.clock_mode == "hybrid"

        # Export report xlsx
        report_path = rt.export_report(str(tmp_path / "report.xlsx"))
        assert os.path.isfile(report_path)

        # Check state dict reflects updated axis
        state1 = rt.get_state_dict()
        assert state1["axis"]["meta"]["name"] == "导入轴"
        assert state1["axis"]["settings"]["lead_ms"] == {"1x": 120, "2x": 80}

        # Run selftest
        st = rt.run_selftest()
        assert isinstance(st["ok"], bool)
        assert st["ok"] is True
        check_names = {c["name"] for c in st["checks"]}
        assert {
            "python",
            "opencv",
            "numpy",
            "fastapi",
            "uvicorn",
            "windows_capture",
            "openpyxl",
            "admin_privileges",
            "winrt_ocr",
            "out_writable",
            "builtin_templates",
            "game_resources",
            "frame_window",
        }.issubset(check_names)
    finally:
        rt.shutdown()


def test_waa_runtime_preview_and_custom_card_binding(tmp_path: Any) -> None:
    bus = CaptureBus(hwnd=0)
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        capture_bus=bus,
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    try:
        assert rt.get_preview_jpeg() is None
        frame = np.full((720, 1280, 3), 120, dtype=np.uint8)
        bus.feed_frame(frame, timespan_s=1.0)

        jpeg = rt.get_preview_jpeg()
        assert jpeg is not None
        assert jpeg[:2] == b"\xff\xd8"  # Valid JPEG SOI header

        bindings = rt.bind_card_crop("自定义干员", 100, 100, 80, 80)
        assert bindings == ["自定义干员"]
        assert rt.get_state_dict()["custom_bindings"] == ["自定义干员"]

        bindings_after = rt.unbind_card("自定义干员")
        assert bindings_after == []
    finally:
        rt.shutdown()


def test_deploy_fail_cancels_pending_and_saves_debug_png(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.verifier.hybrid_sleep", lambda _s: None)

    class _StubCardDetector:
        def locate_operator(self, frame: np.ndarray, unit: str, scope_units: Any = None) -> tuple[float, float, float]:
            return (0.80, 0.90, 0.95)

        def operator_cards(self, frame: np.ndarray) -> list[dict[str, Any]]:
            return [{"click": (1024.0, 648.0), "avatar": (980.0, 620.0, 60.0, 60.0), "scale": 1.0}]

        def rightmost_card_info(self, frame: np.ndarray) -> dict[str, Any]:
            return {"avatar_center": (1180.0, 648.0)}

        @staticmethod
        def to_frame_ratio(x: float, y: float, frame: np.ndarray) -> tuple[float, float]:
            return (x / 1280.0, y / 720.0)

    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="dep_fail", frame=100, kind="deploy", unit="桃金娘", pos="D4", dir="right")],
    )
    sched, store, _bus, clk, _touch, _inp, primitives = _make_wired_scheduler(
        doc, frame=100, projector=proj
    )
    stub_det = _StubCardDetector()
    primitives.card_detector = stub_det
    verifier = ActionVerifier(card_detector=stub_det, debug_dir=str(tmp_path / "debug"))
    sched.verifier = verifier
    primitives.verifier = verifier

    # Force enter_bullet_chain to succeed and verify cancel_pending_deploy gets invoked
    def _mock_enter(*_args: Any, **_kwargs: Any) -> bool:
        clk.set_state(bullet=True, running=False, store=store)
        return True

    primitives.enter_bullet_chain = _mock_enter  # type: ignore[method-assign]
    cancel_calls = 0
    orig_cancel = primitives.cancel_pending_deploy

    def _spy_cancel() -> tuple[int, int]:
        nonlocal cancel_calls
        cancel_calls += 1
        return orig_cancel()

    primitives.cancel_pending_deploy = _spy_cancel  # type: ignore[method-assign]
    # Shorten verification timeout for fast test
    orig_wait = verifier.wait_target_card_consumed
    verifier.wait_target_card_consumed = (  # type: ignore[method-assign]
        lambda get_fn, unit, cards_before, **kw: orig_wait(
            get_fn, unit, cards_before, misses=2, timeout_s=0.05, poll_interval_s=0.01, **kw
        )
    )

    results = sched.run(start_frame=100)
    assert results["dep_fail"].status == "failed"
    assert cancel_calls == 1
    debug_files = os.listdir(tmp_path / "debug")
    assert any(f.startswith("deploy_fail_100_") and f.endswith(".png") for f in debug_files)


def test_stay_alive_session_continues_after_axis_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_0", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="sk_first", frame=100, kind="skill", unit="桃金娘"),
        ],
    )
    sched, store, bus, _clk, _touch, inp, prim = _make_wired_scheduler(
        doc, frame=100, projector=proj
    )

    resume_calls = 0
    orig_resume = prim.resume

    def _spy_resume(*args: Any, **kwargs: Any) -> bool:
        nonlocal resume_calls
        resume_calls += 1
        return orig_resume(*args, **kwargs)

    prim.resume = _spy_resume  # type: ignore[method-assign]

    finished_first = threading.Event()
    done_second = threading.Event()

    def _on_event(ev: Any) -> None:
        if ev.kind == "run_finished":
            finished_first.set()
        elif ev.kind == "action_done" and ev.data.get("action_id") == "sk_cont":
            done_second.set()

    bus.subscribe(_on_event)

    worker = threading.Thread(
        target=lambda: sched.run(start_frame=100, stay_alive_on_complete=True),
        daemon=True,
    )
    worker.start()

    assert finished_first.wait(timeout=3.0)
    assert store.snapshot().phase == "轴完成"
    # end_pause=True locks stay-alive tail behind manual_pause so WebUI auto-save never jumps the gun
    assert sched.manual_pause_event.is_set()
    assert store.snapshot().manual_paused is True

    # Append a new action via hot_update_axis while paused at axis end
    new_doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_0", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="sk_first", frame=100, kind="skill", unit="桃金娘"),
            AxisAction(id="sk_cont", frame=100, kind="skill", unit="桃金娘"),
        ],
    )
    sched.hot_update_axis(new_doc)
    # Must NOT execute half-edited action before user explicitly releases F6 / resumes
    assert done_second.wait(timeout=0.15) is False
    assert "sk_cont" not in store.snapshot().results

    # Single F6 toggle releases manual pause and continues at current frame WITHOUT premature resume
    assert sched.toggle_manual_pause() is False
    assert done_second.wait(timeout=3.0)
    assert resume_calls == 0

    sched.request_stop()
    worker.join(timeout=3.0)
    assert not worker.is_alive()

    res = store.snapshot().results
    assert res["sk_first"].status == "ok"
    assert res["sk_cont"].status == "ok"
    assert inp.keys_down.count(SKILL_KEY) == 2


# ---- 8. Deploy cards_before Preservation, Cooling/Cost Pre-check & Retreat OCR Guard ----


def test_deploy_picked_in_hand_and_already_selected_preserve_cards_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.verifier.hybrid_sleep", lambda _s: None)

    class _FiveCardDetector:
        def locate_operator(
            self, frame: np.ndarray, unit: str, scope_units: Any = None
        ) -> tuple[float, float, float]:
            return (15 / 16, 9 / 10, 0.96)

        def operator_cards(self, frame: np.ndarray) -> list[dict[str, Any]]:
            return [{"click": (100.0 + i * 100.0, 648.0)} for i in range(5)]

        def rightmost_card_info(self, frame: np.ndarray) -> dict[str, Any]:
            return {"avatar_center": (1200.0, 648.0)}

        @staticmethod
        def to_frame_ratio(x: float, y: float, frame: np.ndarray) -> tuple[float, float]:
            return (x / 1280.0, y / 720.0)

    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})

    # Case A: picked_in_hand=True (entry_card_is_target set when entering bullet time)
    doc_a = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="dep_hand", frame=100, kind="deploy", unit="芬", pos="D4", dir="right")],
    )
    sched_a, store_a, _bus_a, clk_a, _touch_a, _inp_a, prim_a = _make_wired_scheduler(
        doc_a, frame=100, projector=proj
    )
    det = _FiveCardDetector()
    prim_a.card_detector = det
    verifier_a = ActionVerifier(card_detector=det)
    sched_a.verifier = verifier_a
    prim_a.verifier = verifier_a

    def _enter_as_picked(*_args: Any, **_kwargs: Any) -> bool:
        clk_a.set_state(bullet=True, running=False, store=store_a)
        prim_a.entry_card_is_target = True
        prim_a.bullet_entry_card_screen = prim_a.deploy_card_point(refresh=False)
        return True

    prim_a.enter_bullet_chain = _enter_as_picked  # type: ignore[method-assign]

    seen_cards_before_a: list[int | None] = []

    def _spy_wait_a(
        _get_fn: Any, _unit: str, cards_before: int | None, **_kw: Any
    ) -> bool:
        seen_cards_before_a.append(cards_before)
        return True

    verifier_a.wait_target_card_consumed = _spy_wait_a  # type: ignore[method-assign]

    res_a = sched_a.run(start_frame=100)
    assert res_a["dep_hand"].status == "ok"
    assert seen_cards_before_a == [5]

    # Case B: already_selected=True (not picked_in_hand, card located right at entry screen pos)
    doc_b = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="dep_sel", frame=100, kind="deploy", unit="芬", pos="D4", dir="right")],
    )
    sched_b, store_b, _bus_b, clk_b, _touch_b, _inp_b, prim_b = _make_wired_scheduler(
        doc_b, frame=100, projector=proj
    )
    prim_b.card_detector = det
    verifier_b = ActionVerifier(card_detector=det)
    sched_b.verifier = verifier_b
    prim_b.verifier = verifier_b

    def _enter_already_selected(*_args: Any, **_kwargs: Any) -> bool:
        clk_b.set_state(bullet=True, running=False, store=store_b)
        prim_b.entry_card_is_target = False
        prim_b.bullet_entry_card_screen = prim_b.deploy_card_point(refresh=False)
        return True

    prim_b.enter_bullet_chain = _enter_already_selected  # type: ignore[method-assign]

    seen_cards_before_b: list[int | None] = []

    def _spy_wait_b(
        _get_fn: Any, _unit: str, cards_before: int | None, **_kw: Any
    ) -> bool:
        seen_cards_before_b.append(cards_before)
        return True

    verifier_b.wait_target_card_consumed = _spy_wait_b  # type: ignore[method-assign]

    res_b = sched_b.run(start_frame=100)
    assert res_b["dep_sel"].status == "ok"
    assert seen_cards_before_b == [5]


@pytest.mark.parametrize(
    ("detail_payload", "expected_reason", "expected_msg"),
    [
        (
            {"rx": 0.80, "ry": 0.90, "score": 0.95, "available": False, "cooling": True},
            "cooling",
            "目标干员再部署冷却中",
        ),
        (
            {"rx": 0.80, "ry": 0.90, "score": 0.95, "available": False, "cooling": False},
            "insufficient_cost",
            "当前费用不足（灰卡）",
        ),
    ],
)
def test_deploy_skips_blind_drag_when_card_cooling_or_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    detail_payload: dict[str, Any],
    expected_reason: str,
    expected_msg: str,
) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    class _DetailDetector:
        def locate_operator_detail(
            self, frame: np.ndarray, unit: str, *, scope_units: Any = None
        ) -> dict[str, Any]:
            return dict(detail_payload)

        def locate_operator(
            self, frame: np.ndarray, unit: str, *, scope_units: Any = None
        ) -> tuple[float, float, float]:
            return (0.80, 0.90, 0.95)

        def operator_cards(self, frame: np.ndarray) -> list[dict[str, Any]]:
            return [{"click": (1024.0, 648.0)}]

    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="dep_wait", frame=100, kind="deploy", unit="桃金娘", pos="D4", dir="right")],
    )
    sched, _store, bus, _clk, _touch, _inp, prim = _make_wired_scheduler(
        doc, frame=100, projector=proj
    )
    det = _DetailDetector()
    prim.card_detector = det
    verifier = ActionVerifier(card_detector=det)
    sched.verifier = verifier
    prim.verifier = verifier

    drag_calls: list[Any] = []
    prim.drag_card_to_tile = lambda *a, **kw: drag_calls.append((a, kw)) or "ok"  # type: ignore[method-assign]

    results = sched.run(start_frame=100)
    assert results["dep_wait"].status == "failed"
    # Crucial: no blind drag attempted when card is cooling or gray (insufficient cost)
    assert drag_calls == []
    retry_events = [ev for ev in bus.recent(50) if ev.kind == "action_retry"]
    assert retry_events
    assert retry_events[-1].data["reason"] == expected_reason
    assert expected_msg in retry_events[-1].data["message"]


def test_retreat_without_when_blocked_by_left_ocr_wrong_operator_and_tolerates_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})

    # 1. Wrong neighbor operator selected on no-when retreat -> blocked, no Q pressed, panel deselected
    doc_wrong = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_1", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="ret_wrong", frame=100, kind="retreat", unit="桃金娘"),
        ],
    )
    ocr_wrong = FakeOcrService(left_snap=OcrSnapshot(seq=2, name="伊内丝"))
    sched_w, store_w, bus_w, _clk_w, _touch_w, inp_w, prim_w = _make_wired_scheduler(
        doc_wrong, frame=100, ocr_service=ocr_wrong, projector=proj
    )
    deselect_count = 0
    orig_deselect = prim_w.deselect_unit

    def _spy_deselect(*args: Any, **kwargs: Any) -> Any:
        nonlocal deselect_count
        deselect_count += 1
        return orig_deselect(*args, **kwargs)

    prim_w.deselect_unit = _spy_deselect  # type: ignore[method-assign]

    res_w = sched_w.run(start_frame=100)
    assert "left" in ocr_wrong.calls
    assert RETREAT_KEY not in inp_w.keys_down
    assert deselect_count >= 1
    assert res_w["ret_wrong"].status == "failed"
    assert any(u.unit == "桃金娘" for u in store_w.deployed())
    assert any(ev.kind == "retreat_guard_blocked" for ev in bus_w.recent(50))

    # 2. Partial OCR truncation ("耀骑士" for "耀骑士临光") -> tolerated, Q IS pressed
    doc_trunc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_2", frame=10, kind="deploy", unit="耀骑士临光", pos="D4", dir="right"),
            AxisAction(id="ret_trunc", frame=100, kind="retreat", unit="耀骑士临光"),
        ],
    )
    ocr_trunc = FakeOcrService(left_snap=OcrSnapshot(seq=3, name="耀骑士"))
    sched_t, store_t, _bus_t, _clk_t, _touch_t, inp_t, _prim_t = _make_wired_scheduler(
        doc_trunc, frame=100, ocr_service=ocr_trunc, projector=proj
    )
    res_t = sched_t.run(start_frame=100)
    assert "left" in ocr_trunc.calls
    assert RETREAT_KEY in inp_t.keys_down
    assert res_t["ret_trunc"].status == "ok"
    assert not any(u.unit == "耀骑士临光" for u in store_t.deployed())

    # 3. Empty OCR name -> tolerated (never false-blocks retreat)
    doc_empty = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_3", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="ret_empty", frame=100, kind="retreat", unit="桃金娘"),
        ],
    )
    ocr_empty = FakeOcrService(left_snap=OcrSnapshot(seq=4, name=None))
    sched_e, _store_e, _bus_e, _clk_e, _touch_e, inp_e, _prim_e = _make_wired_scheduler(
        doc_empty, frame=100, ocr_service=ocr_empty, projector=proj
    )
    res_e = sched_e.run(start_frame=100)
    assert "left" in ocr_empty.calls
    assert RETREAT_KEY in inp_e.keys_down
    assert res_e["ret_empty"].status == "ok"

    # 4. Token unit ("token_...") -> skips OCR guard and presses Q directly
    doc_tok = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_4", frame=10, kind="deploy", unit="token_10018_gnosis_eye", pos="D4", dir="right"),
            AxisAction(id="ret_tok", frame=100, kind="retreat", unit="token_10018_gnosis_eye"),
        ],
    )
    ocr_tok = FakeOcrService(left_snap=OcrSnapshot(seq=5, name="伊内丝"))
    sched_k, _store_k, _bus_k, _clk_k, _touch_k, inp_k, _prim_k = _make_wired_scheduler(
        doc_tok, frame=100, ocr_service=ocr_tok, projector=proj
    )
    res_k = sched_k.run(start_frame=100)
    assert ocr_tok.calls == []
    assert RETREAT_KEY in inp_k.keys_down
    assert res_k["ret_tok"].status == "ok"


# ---- 9. Handoff Alignment: Pause F6 Single-Press, Strict Deploy, Squad Entry, EntryPause & Logs ----


def test_pause_action_single_f6_toggle_resumes_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[
            AxisAction(id="dep_0", frame=10, kind="deploy", unit="桃金娘", pos="D4", dir="right"),
            AxisAction(id="p_1", frame=100, kind="pause"),
            AxisAction(id="sk_after", frame=100, kind="skill", unit="桃金娘"),
        ],
    )
    sched, store, bus, clk, _touch, inp, prim = _make_wired_scheduler(
        doc, frame=100, projector=proj
    )

    resume_calls = 0

    def _mock_resume(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal resume_calls
        resume_calls += 1
        clk.set_state(running=True, store=store)
        return True

    def _mock_pause(*_args: Any, **_kwargs: Any) -> bool:
        clk.set_state(running=False, store=store)
        return True

    prim.resume = _mock_resume  # type: ignore[method-assign]
    prim.pause = _mock_pause  # type: ignore[method-assign]

    waiting_ev = threading.Event()
    bus.subscribe(lambda ev: waiting_ev.set() if ev.kind == "pause_action_waiting" else None)

    out: dict[str, Any] = {}
    worker = threading.Thread(target=lambda: out.update(sched.run(start_frame=100)), daemon=True)
    worker.start()

    assert waiting_ev.wait(timeout=3.0)
    assert sched._manual_resume_wait is True

    # ONE F6 toggle must resume directly without trapping user in manual_hold
    toggled_state = sched.toggle_manual_pause()
    assert toggled_state is False
    assert not sched.manual_pause_event.is_set()

    worker.join(timeout=3.0)
    assert not worker.is_alive()
    assert resume_calls == 1
    assert out["p_1"].status == "ok"
    assert out["sk_after"].status == "ok"
    assert SKILL_KEY in inp.keys_down


def test_select_battlefield_view_always_tries_direct_first_and_primitives_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    assert CARD_CLICK_WAIT == pytest.approx(0.1)
    assert DRAG_MIDDLE_WAIT == pytest.approx(0.1)
    assert DROP_WAIT == pytest.approx(0.1)

    doc = AxisDocument(settings=AxisSettings(end_pause=True), actions=[])
    sched, store, _bus, clk, _touch, _inp, prim = _make_wired_scheduler(doc, frame=50)

    seen_modes: list[str | None] = []

    def _spy_select(target_screen: tuple[int, int], *, pause_mode: str | None = None) -> None:
        seen_modes.append(pause_mode)
        if pause_mode == "hold":
            clk.set_state(bullet=True, running=False, store=store)

    prim.select_while_paused = _spy_select  # type: ignore[method-assign]
    # cur=50 is far below target_frame-1 (99): "direct" MUST still be attempted first
    ok = sched._select_battlefield_view((0.5, 0.5), target_frame=100)
    assert ok is True
    assert seen_modes[0] == "direct"
    assert "hold" in seen_modes

    # Verify tap_space default hold_s=0.008 and send_action_key default retries=4
    sleep_args: list[float] = []
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda s: sleep_args.append(float(s)))
    prim.tap_space()
    assert sleep_args and sleep_args[0] == pytest.approx(0.008)
    assert VK_SPACE in _inp.keys_down

    # 开局暂停：Esc 只按一次、按住 50ms，并记下已暂停
    sleep_args.clear()
    _inp.keys_down.clear()
    prim.paused = False
    prim.tap_entry_pause()
    assert _inp.keys_down == [VK_ESCAPE]
    assert sleep_args == [pytest.approx(0.05)]
    assert prim.paused is True

    # send_action_key default retries=4 when bullet stays True
    clk.set_state(bullet=True, running=False, store=store)
    inp_retry = FakeInputWin32()  # Does not clear bullet
    prim.input_win32 = inp_retry
    assert prim.send_action_key(SKILL_KEY, label="E") is False
    assert inp_retry.keys_down.count(SKILL_KEY) == 4


def test_deploy_strict_frame_guard_aborts_before_drag_if_frame_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="dep_late", frame=100, kind="deploy", unit="桃金娘", pos="D4", dir="right")],
    )
    sched, store, _bus, clk, _touch, _inp, prim = _make_wired_scheduler(
        doc, frame=100, projector=proj
    )

    class _AdvancingDetector:
        def locate_operator(
            self, frame: np.ndarray, unit: str, *, scope_units: Any = None
        ) -> tuple[float, float, float]:
            # Simulate frame drifting past target while card lookup/click took time
            clk.set_state(frame=101, bullet=True, running=False, store=store)
            return (0.80, 0.90, 0.95)

        def operator_cards(self, frame: np.ndarray) -> list[dict[str, Any]]:
            return [{"click": (1024.0, 648.0)}]

    det = _AdvancingDetector()
    prim.card_detector = det
    prim.verifier = ActionVerifier(card_detector=det)
    sched.verifier = prim.verifier

    def _mock_enter(*_args: Any, **_kwargs: Any) -> bool:
        clk.set_state(bullet=True, running=False, store=store)
        return True

    prim.enter_bullet_chain = _mock_enter  # type: ignore[method-assign]

    drag_calls: list[Any] = []
    prim.drag_card_to_tile = lambda *a, **kw: drag_calls.append(a) or "ok"  # type: ignore[method-assign]

    exit_calls = 0
    orig_exit = prim.exit_bullet_chain

    def _spy_exit() -> bool:
        nonlocal exit_calls
        exit_calls += 1
        return orig_exit()

    prim.exit_bullet_chain = _spy_exit  # type: ignore[method-assign]

    results = sched.run(start_frame=100)
    assert results["dep_late"].status == "failed"
    assert drag_calls == []
    assert exit_calls >= 1


def test_enter_battle_from_squad_aborts_on_main_menu_focus_fail_and_timeout(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("waa.engine.runtime.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.runtime.app_root", lambda: str(tmp_path))

    class _StubStageDetector:
        def __init__(self, btn_sequence: list[tuple[float, float] | None]) -> None:
            self._seq = list(btn_sequence)
            self.is_start_called = 0
            self.find_calls: list[bool] = []

        def is_start_screen(self, frame_bgr: np.ndarray) -> bool:
            self.is_start_called += 1
            return False  # Always False: OCR fallback in find_start_button must STILL run!

        def find_start_button(
            self,
            frame_bgr: np.ndarray,
            ocr_service: Any = None,
            *,
            use_ocr_fallback: bool = True,
        ) -> tuple[float, float] | None:
            self.find_calls.append(bool(use_ocr_fallback))
            if not self._seq:
                return None
            return self._seq.pop(0) if len(self._seq) > 1 else self._seq[0]

    def _build_rt(stage_det: Any) -> tuple[WaaRuntime, AxisScheduler, ActionPrimitives, FakeInputWin32]:
        bus = CaptureBus(hwnd=0)
        frame = np.full((720, 1280, 3), 64, dtype=np.uint8)
        bus.feed_frame(frame, timespan_s=1.0)
        touch = FakeTouch()
        rt = WaaRuntime(
            axes_dir=str(tmp_path / "axes"),
            capture_bus=bus,
            touch=touch,
            stage_detector=stage_det,
            enable_hotkeys=False,
            auto_discover_window=False,
            auto_update_resources=False,
        )
        doc = AxisDocument(actions=[])
        inp = FakeInputWin32()
        prim = ActionPrimitives(
            touch=touch,
            input_win32=inp,
            frame_provider=bus,
            state_store=rt.state_store,
            geometry=ViewportGeometry.from_16_9(1280, 720),
        )
        sched = AxisScheduler(
            doc=doc,
            state_store=rt.state_store,
            event_bus=rt.event_bus,
            clock=rt.clock_pump.clock,
            primitives=prim,
            verifier=ActionVerifier(),
        )
        return rt, sched, prim, inp

    # Case 1: Main menu (not in battle, find_start_button returns None) -> abort with 0 clicks
    det_menu = _StubStageDetector([None])
    rt1, sched1, prim1, inp1 = _build_rt(det_menu)
    try:
        assert rt1._enter_battle_from_squad(sched1, prim1) is False
        assert inp1.mouse_clicks == []
        assert det_menu.find_calls == [True]
        assert det_menu.is_start_called == 0
        assert rt1.state_store.snapshot().phase == "进图失败"
        assert "开始行动" in rt1.state_store.snapshot().error
    finally:
        rt1.shutdown()

    # Case 2: Window cannot be focused -> abort before clicking
    det_focus = _StubStageDetector([(0.85, 0.80)])
    rt2, sched2, prim2, inp2 = _build_rt(det_focus)
    try:
        rt2.clock_pump._hwnd = 12345
        monkeypatch.setattr("waa.engine.runtime.is_foreground", lambda _h: False)
        monkeypatch.setattr("waa.engine.runtime.focus_window", lambda _h: False)
        assert rt2._enter_battle_from_squad(sched2, prim2) is False
        assert inp2.mouse_clicks == []
        assert "前台" in rt2.state_store.snapshot().error
    finally:
        rt2.shutdown()

    # Case 3: OCR finds button even though is_start_screen=False; retries max 3 times then saves axis_no_hud.png
    det_timeout = _StubStageDetector([(0.86, 0.78)])
    rt3, sched3, prim3, inp3 = _build_rt(det_timeout)
    try:
        assert (
            rt3._enter_battle_from_squad(
                sched3, prim3, max_clicks=3, timeout_s=0.12, click_wait_s=0.01
            )
            is False
        )
        assert len(inp3.mouse_clicks) == 3
        shot = tmp_path / "out" / "debug" / "axis_no_hud.png"
        assert shot.is_file()
        assert "超时" in rt3.state_store.snapshot().error
        # Shared CaptureBus frame remains read-only
        pkt = rt3.clock_pump.latest_packet()
        assert pkt is not None and pkt.bgr.flags.writeable is False
    finally:
        rt3.shutdown()

    # Case 4: 从编队界面进新的一局，点击之前帧号、校准偏移归零，部署列表清空（不继承上一把）
    logs: list[str] = []
    monkeypatch.setattr(
        "waa.engine.runtime.logger.info", lambda msg, *args: logs.append(msg % args)
    )
    stale = [DeployedUnit(unit="桃金娘", pos="B2"), DeployedUnit(unit="克洛丝", pos="C3")]
    for mode in ("cost_bar", "logic_icon", "hybrid"):
        rt4, sched4, prim4, inp4 = _build_rt(_StubStageDetector([(0.86, 0.78)]))
        try:
            pump = rt4.clock_pump
            pump.switch_clock(mode, preserve_frame=False, arm_frame=3000)
            pump.calibrate(offset=7)
            clock_obj = pump.clock
            assert rt4.state_store.clock().frame == 3007
            rt4.state_store.set_deployed(stale)
            logs.clear()
            frames_at_click: list[int] = []
            deployed_at_click: list[tuple[DeployedUnit, ...]] = []
            orig_click = prim4.click_start_operation

            def _spy_click(
                ratio: tuple[float, float],
                _rt: WaaRuntime = rt4,
                _frames: list[int] = frames_at_click,
                _deployed: list[tuple[DeployedUnit, ...]] = deployed_at_click,
                _orig: Any = orig_click,
            ) -> tuple[int, int]:
                _frames.append(_rt.state_store.clock().frame)
                _deployed.append(_rt.state_store.deployed())
                return _orig(ratio)

            prim4.click_start_operation = _spy_click  # type: ignore[method-assign]
            rt4._enter_battle_from_squad(
                sched4, prim4, max_clicks=1, timeout_s=0.06, click_wait_s=0.01
            )
            assert frames_at_click == [0], mode
            assert deployed_at_click == [()], mode
            assert logs.count("清空上一把的部署列表（2 个）") == 1, logs
            assert pump.frame_offset == 0
            assert pump.clock is clock_obj  # 调度器拿着这个对象，不能换新的
            assert pump.clock.snapshot().frame == 0
        finally:
            rt4.shutdown()

    # Case 5: 不在编队界面（没找到按钮）时不动帧号、不清部署列表
    rt5, sched5, prim5, _inp5 = _build_rt(_StubStageDetector([None]))
    try:
        rt5.clock_pump.switch_clock("cost_bar", preserve_frame=False, arm_frame=3000)
        rt5.state_store.set_deployed(stale)
        assert rt5._enter_battle_from_squad(sched5, prim5) is False
        assert rt5.state_store.clock().frame == 3000
        assert list(rt5.state_store.deployed()) == stale
    finally:
        rt5.shutdown()

    # Case 6: 已经在战斗中启动时不清（场上的人还在）
    rt6, sched6, prim6, inp6 = _build_rt(_StubStageDetector([(0.86, 0.78)]))
    try:
        rt6.state_store.update_tick(
            HudSnapshot(1, 1.0, True, True, 1.0, False, True),
            ClockSnapshot(1, 1.0, frame=500, in_battle=True, armed=True, running=True),
        )
        rt6.state_store.set_deployed(stale)
        assert rt6._enter_battle_from_squad(sched6, prim6) is True
        assert inp6.mouse_clicks == []
        assert list(rt6.state_store.deployed()) == stale
    finally:
        rt6.shutdown()


def test_observe_mode_f5_pause_on_mark_taps_pause(tmp_path: Any) -> None:
    bus = CaptureBus(hwnd=0)
    bus.feed_frame(np.zeros((720, 1280, 3), dtype=np.uint8), timespan_s=1.0)
    touch = FakeTouch()
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        capture_bus=bus,
        touch=touch,
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    try:
        doc, _ = rt.new_axis("观测打轴", "1-7")
        assert doc.settings.pause_on_mark is True

        hud = HudSnapshot(
            pkt_seq=2, sample_ts=1.0, running=True, pause_drawn=True, speed_m=1.0, bullet=False, speed_drawn=True
        )
        clk = ClockSnapshot(
            pkt_seq=2, sample_ts=1.0, frame=88, in_battle=True, armed=True, running=True
        )
        rt.state_store.update_tick(hud, clk)

        _act, frame = rt.mark_current_frame()
        assert frame == 88
        assert len(touch.events) == 1
        assert touch.events[0][0] == "tap"

        # When pause_on_mark=False, F5 does not tap pause
        doc.settings.pause_on_mark = False
        rt.update_current_axis(doc)
        touch.events.clear()
        rt.mark_current_frame()
        assert touch.events == []
    finally:
        rt.shutdown()


def test_clock_pump_entry_pause_async_and_precision_timer_and_uncertainty() -> None:
    store = BattleStateStore()
    ebus = EventBus()

    class _StubHud:
        def __init__(self) -> None:
            self.running_val: bool | None = None

        def detect_tick(self, tick: RoiTick, *, start_screen: bool = False) -> HudSnapshot:
            return HudSnapshot(
                pkt_seq=tick.seq,
                sample_ts=tick.timespan_s,
                running=self.running_val,
                pause_drawn=self.running_val is not None,
                speed_m=1.0,
                bullet=False,
                speed_drawn=self.running_val is not None,
                start_screen=start_screen,
            )

    class _StubStage:
        def is_start_screen(self, _bgr: Any) -> bool:
            return False

    class _StubOcr:
        def submit(self, *_a: Any, **_kw: Any) -> None:
            pass

        def latest(self) -> OcrSnapshot:
            return OcrSnapshot(seq=0)

    hud_stub = _StubHud()
    pump = ClockPump(
        state_store=store,
        event_bus=ebus,
        hud_detector=hud_stub,  # type: ignore[arg-type]
        stage_detector=_StubStage(),  # type: ignore[arg-type]
        ocr_service=_StubOcr(),  # type: ignore[arg-type]
        auto_discover_window=False,
    )
    geom = ViewportGeometry.from_16_9(1920, 1080)

    # Verify uncertainty appears in get_frame_dict
    store.update_tick(
        HudSnapshot(1, 1.0, True, True, 1.0, False, True),
        ClockSnapshot(1, 1.0, frame=240, uncertainty=3, in_battle=True, running=True),
    )
    fd = pump.get_frame_dict()
    assert fd["frame"] == 240
    assert fd["uncertainty"] == 3
    assert fd["time_text"] == "00:08:00"

    # Reset store out-of-battle and configure speed EntryPause (倍速键跳亮 = 开局帧 S)
    store.update_tick(
        HudSnapshot(2, 1.1, None, False, 1.0, False, False),
        ClockSnapshot(2, 1.1, frame=0, in_battle=False, running=None),
    )
    pause_threads: list[int] = []
    fired_ev = threading.Event()

    def _on_pause() -> None:
        pause_threads.append(threading.get_ident())
        fired_ev.set()

    pump_thread_id = threading.get_ident()
    pump.set_entry_pause(EntryPauseConfig(enabled=True), on_pause=_on_pause)
    assert pump.entry_pause is not None and pump.entry_pause.trigger == "speed"
    t0 = time.perf_counter()

    def _tick(seq: int, dt: float, peak: int, white: bool) -> RoiTick:
        return RoiTick(
            seq, t0 + dt, t0 + dt, geom, None, None, None, None,
            speed_white=white, speed_peak=peak,
        )

    hud_stub.running_val = None
    pump._process_tick(_tick(3, 0.000, 150, False))
    hud_stub.running_val = True
    # A 闸门：连续 2 帧 RUNNING，倍速键仍偏暗
    pump._process_tick(_tick(4, 0.005, 150, False))
    pump._process_tick(_tick(5, 0.010, 160, False))
    assert pump.last_speed_white is False
    assert pause_threads == []

    # 倍速键单帧跳成纯白 -> 按键回调在泵线程之外异步执行
    pump._process_tick(_tick(6, 0.015, 255, True))
    assert pump.last_speed_white is True
    assert fired_ev.wait(timeout=1.0)
    assert len(pause_threads) == 1
    assert pause_threads[0] != pump_thread_id
    assert pump.entry_pause is not None and pump.entry_pause.pressed is True

    # 倍速键保持纯白也不会再按第二次
    pump._process_tick(_tick(7, 0.020, 255, True))
    time.sleep(0.05)
    assert len(pause_threads) == 1
    pump.stop()


def test_battle_start_resets_junk_frames_and_missed_start_aborts(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """淡入期费用条干扰不算帧；看到开局帧才从 0 数；没看到就停下、不执行轴。"""
    monkeypatch.setattr("waa.logging_setup.app_root", lambda: str(tmp_path))
    from test_clocks import make_bar_strip, make_sign_roi, simulate_fp24_frames

    from waa.io import RunRecorder

    geom = ViewportGeometry.from_16_9(1920, 1080)
    sign = make_sign_roi(negative=False)
    # 2026-12-02 实机 clock.csv 的淡入宽度：接近满条 -> 6 -> 0
    junk = [0] * 4 + [141, 143, 141, 142, 139, 141, 140, 141, 142, 143, 143, 6, 5, 0, 0, 0]
    real = simulate_fp24_frames([(40, 100.0, False)])

    class _StubHud:
        running_val: bool | None = None

        def detect_tick(self, tick: RoiTick, *, start_screen: bool = False) -> HudSnapshot:
            r = self.running_val
            return HudSnapshot(tick.seq, tick.timespan_s, r, r is not None, 1.0, False, r is not None)

    def _make() -> tuple[WaaRuntime, AxisScheduler, _StubHud]:
        rt = WaaRuntime(
            axes_dir=str(tmp_path / "axes"),
            capture_bus=CaptureBus(hwnd=0),
            touch=FakeTouch(),
            enable_hotkeys=False,
            auto_discover_window=False,
            auto_update_resources=False,
        )
        hud = _StubHud()
        rt.clock_pump._hud_detector = hud  # type: ignore[assignment]
        doc = AxisDocument(actions=[])
        prim = ActionPrimitives(
            touch=FakeTouch(),
            input_win32=FakeInputWin32(),
            state_store=rt.state_store,
            geometry=geom,
        )
        sched = AxisScheduler(
            doc=doc,
            state_store=rt.state_store,
            event_bus=rt.event_bus,
            clock=rt.clock_pump.clock,
            primitives=prim,
            verifier=ActionVerifier(),
        )
        return rt, sched, hud

    def _feed(rt: WaaRuntime, seq: int, t: float, w: int, cap: bool, peak: int) -> None:
        rt.clock_pump._process_tick(
            RoiTick(
                seq, t, t, geom, None, None, make_bar_strip(w, cap_bright=cap), sign,
                speed_white=peak >= 245, speed_peak=peak,
            )
        )

    for mode in ("cost_bar", "logic_icon", "hybrid"):
        rt, sched, hud = _make()
        try:
            pump = rt.clock_pump
            pump.switch_clock(mode, preserve_frame=False, arm_frame=0)
            pump.arm_new_battle()
            assert pump.battle_start_state == "waiting"
            seq, t = 1, 1.0
            _feed(rt, seq, t, 0, False, 120)  # 编队 / 加载：认不出暂停键
            hud.running_val = True
            for w in junk:
                seq, t = seq + 1, t + 1 / 30
                _feed(rt, seq, t, w, False, 150)
                assert rt.state_store.clock().frame == 0, mode
            assert rt.state_store.clock().in_battle is True
            for w, cap, _neg in real:
                seq, t = seq + 1, t + 1 / 30
                _feed(rt, seq, t, w, cap, 255)
            assert pump.battle_start_state == "started"
            assert rt.state_store.clock().frame == len(real) - 1, mode
            assert pump.clock.snapshot().frame == len(real) - 1, mode
            assert rt._wait_battle_start(sched) is True
        finally:
            rt.shutdown()

    # A 之后 3 秒没看到开局帧 -> 停下报错，scheduler.run 一次都不调用
    rt, sched, hud = _make()
    try:
        rt.clock_pump.arm_new_battle()
        _feed(rt, 1, 1.0, 0, False, 255)
        hud.running_val = True
        for i in range(120):
            _feed(rt, i + 2, 1.0 + (i + 1) / 30, 0, False, 255)
        assert rt.clock_pump.battle_start_state == "missed"
        ran: list[int] = []
        sched.run = lambda **_kw: ran.append(1) or {}  # type: ignore[method-assign,return-value]
        rec = RunRecorder(run_dir=str(tmp_path / "rec_missed"))
        rt._run_worker(sched, sched.primitives, sched.doc, None, rec, lambda: None)
        assert ran == []
        assert "开局帧" in rt.state_store.snapshot().error
        # 这次运行结束后不再影响后续观测
        assert rt.clock_pump.battle_start_state == "none"
    finally:
        rt.shutdown()

    # 战斗中启动（没经过编队）不等开局帧
    rt, sched, _hud = _make()
    try:
        assert rt.clock_pump.battle_start_state == "none"
        assert rt._wait_battle_start(sched) is True
    finally:
        rt.shutdown()


def test_run_worker_waits_for_entry_pause_and_writes_session_log(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("waa.logging_setup.app_root", lambda: str(tmp_path))
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    bus = CaptureBus(hwnd=0)
    bus.feed_frame(np.zeros((720, 1280, 3), dtype=np.uint8), timespan_s=1.0)
    touch = FakeTouch()
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        capture_bus=bus,
        touch=touch,
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    try:
        doc = AxisDocument(
            settings=AxisSettings(
                default_2x=True,
                start_pause=True,
                entry_pause=EntryPauseConfig(enabled=True, trigger="speed"),
            ),
            actions=[],
        )
        rt.update_current_axis(doc)
        rt.state_store.update_tick(
            HudSnapshot(1, 1.0, False, True, 2.0, False, True),
            ClockSnapshot(1, 1.0, frame=0, in_battle=True, armed=True, running=False, speed_m=2.0),
        )

        # Install an EntryPause that becomes DONE asynchronously after 60ms
        ep = EntryPause(trigger="speed", on_pause=lambda: None, settle_s=0.05)
        rt.clock_pump.set_entry_pause(ep)
        order: list[str] = []

        def _finish_ep() -> None:
            time.sleep(0.06)
            order.append("ep_done")
            ep.state = "DONE"

        ep_thread = threading.Thread(target=_finish_ep, daemon=True)
        ep_thread.start()

        inp = FakeInputWin32()
        prim = ActionPrimitives(
            touch=touch,
            input_win32=inp,
            frame_provider=bus,
            state_store=rt.state_store,
            geometry=ViewportGeometry.from_16_9(1280, 720),
        )
        orig_ensure = prim.ensure_speed

        def _spy_ensure(target: int = 2, **kw: Any) -> bool:
            order.append("ensure_speed")
            return orig_ensure(target, **kw)

        prim.ensure_speed = _spy_ensure  # type: ignore[method-assign]

        sched = AxisScheduler(
            doc=doc,
            state_store=rt.state_store,
            event_bus=rt.event_bus,
            clock=rt.clock_pump.clock,
            primitives=prim,
            verifier=ActionVerifier(),
        )

        def _spy_run(**kw: Any) -> dict[str, Any]:
            order.append(f"sched_run:paused={sched.manual_pause_event.is_set()}")
            return {}

        sched.run = _spy_run  # type: ignore[method-assign]

        from waa.io import RunRecorder

        rec = RunRecorder(run_dir=str(tmp_path / "rec"))
        rt._run_worker(sched, prim, doc, None, rec, lambda: None)
        ep_thread.join(timeout=2.0)

        # EntryPause MUST complete before ensure_speed(2) and scheduler.run()
        assert order == ["ep_done", "ensure_speed", "sched_run:paused=True"]

        # Dedicated per-run log file created with version, axis, and phase header/footer
        log_dir = tmp_path / "out" / "logs"
        logs = list(log_dir.glob("run_*.log"))
        assert len(logs) == 1
        text = logs[0].read_text(encoding="utf-8")
        assert "WAA run start" in text
        assert "version=" in text
        assert "WAA run end" in text
        assert "phase=" in text
    finally:
        rt.shutdown()


@pytest.mark.parametrize("start_pause", [False, True])
def test_stop_while_switching_speed_is_not_lost(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, start_pause: bool
) -> None:
    """切 2 倍速期间按停止：一个动作都不做，也不额外按暂停。"""
    from waa.io import RunRecorder

    monkeypatch.setattr("waa.logging_setup.app_root", lambda: str(tmp_path))
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        capture_bus=CaptureBus(hwnd=0),
        touch=FakeTouch(),
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    try:
        rt.state_store.update_tick(
            HudSnapshot(1, 1.0, True, False, 1.0, False, True),
            ClockSnapshot(1, 1.0, frame=0, in_battle=True, armed=True, running=True, speed_m=1.0),
        )
        rt.clock_pump._last_speed_white = True
        assert rt.clock_pump.last_speed_white is True
        doc = AxisDocument(
            settings=AxisSettings(
                default_2x=True,
                start_pause=start_pause,
                entry_pause=EntryPauseConfig(enabled=False),
            ),
            actions=[AxisAction(id="a", frame=0, kind="pause")],
        )
        prim = ActionPrimitives(
            touch=FakeTouch(),
            input_win32=FakeInputWin32(),
            state_store=rt.state_store,
            geometry=ViewportGeometry.from_16_9(1280, 720),
        )
        sched = AxisScheduler(
            doc=doc,
            state_store=rt.state_store,
            event_bus=rt.event_bus,
            clock=rt.clock_pump.clock,
            primitives=prim,
            verifier=ActionVerifier(),
        )
        calls: list[str] = []
        prim.ensure_speed = lambda *_a, **_k: sched.request_stop() or True  # type: ignore[method-assign]
        prim.tap_space = lambda *_a, **_k: calls.append("space")  # type: ignore[method-assign]
        prim.pause = lambda *_a, **_k: calls.append("pause") or True  # type: ignore[method-assign]
        rec = RunRecorder(run_dir=str(tmp_path / "rec"))
        worker = threading.Thread(
            target=rt._run_worker, args=(sched, prim, doc, None, rec, lambda: None), daemon=True
        )
        worker.start()
        worker.join(timeout=3.0)
        alive = worker.is_alive()
        sched.request_stop()
        worker.join(timeout=3.0)

        assert not alive, "停止被吞掉，轴还在跑"
        assert rt.state_store.snapshot().results == {}
        assert calls == ["pause"]  # 只有「停止」自己那一次
        assert rt.state_store.snapshot().phase == "已停止"
    finally:
        rt.shutdown()


def test_prepare_round_builds_everything_new_in_order(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连准备两局：全部新建，上一局的回费回调不再被叫到；顺序是换时钟 → 预加载 → 挂开局暂停 → 记录。"""
    import waa.engine.runtime as rt_mod
    from waa.io import RunRecorder

    made = iter(range(10))
    monkeypatch.setattr(
        rt_mod, "RunRecorder", lambda: RunRecorder(run_dir=str(tmp_path / f"rec{next(made)}"))
    )
    bus = CaptureBus(hwnd=0)
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        capture_bus=bus,
        touch=FakeTouch(),
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    try:
        pump = rt.clock_pump
        order: list[str] = []

        def _spy(obj: Any, name: str) -> None:
            orig = getattr(obj, name)

            def _call(*a: Any, **k: Any) -> Any:
                order.append(name)
                return orig(*a, **k)

            monkeypatch.setattr(obj, name, _call)

        _spy(pump, "switch_clock")
        _spy(rt._card_detector, "preload")
        _spy(pump, "set_entry_pause")
        _spy(pump, "set_clock_tick_callback")
        doc = AxisDocument(
            settings=AxisSettings(entry_pause=EntryPauseConfig(enabled=True, trigger="speed")),
            actions=[],
        )

        def _prepare() -> Any:
            return rt._prepare_round(doc, None, 0, bus, "cost_bar", None)

        sched1, prim1, rec1, unsub1 = _prepare()
        assert order == [
            "switch_clock",
            "preload",
            "set_entry_pause",
            "set_clock_tick_callback",
        ]
        clock1, ep1 = pump.clock, pump.entry_pause
        assert sched1.clock is clock1 and ep1 is not None
        fired: list[int] = []
        clock1.set_rate_callback(lambda ev: fired.append(ev.frame))
        clock1.set_rate_events([RateEvent(5, 200.0, action_id="r")])

        with rt._lock:
            rt._scheduler, rt._recorder, rt._recorder_unsub = sched1, rec1, unsub1
        rt._finish_round(sched1, rec1, unsub1)
        assert rec1.closed and pump.entry_pause is None
        assert rt._scheduler is None and rt._recorder is None

        sched2, prim2, rec2, unsub2 = _prepare()
        assert sched2 is not sched1 and prim2 is not prim1 and rec2 is not rec1
        assert pump.clock is not clock1 and sched2.clock is pump.clock
        assert pump.entry_pause is not None and pump.entry_pause is not ep1
        assert sched2.stop_event is not sched1.stop_event
        pump.clock.rebase_frame(10)
        assert fired == []
        clock1.rebase_frame(10)
        assert fired == [5]  # 回调本身是会响的
        rt._finish_round(sched2, rec2, unsub2)
    finally:
        rt.shutdown()


def test_blind_step_syncs_state_store_without_double_step(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """advance_blind keeps pkt_seq unchanged on real clocks; state_store must sync immediately."""
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)

    from waa.clock.cost_bar_clock import CostBarClock

    clk = CostBarClock(rate_percent=100.0, require_hud=False)
    clk.arm(100)
    # Simulate an armed plateau snapshot at pkt_seq=10, frame=100, uncertainty=2
    clk._armed = True
    clk._frame = 100
    clk._uncertainty = 2
    clk._snapshot = ClockSnapshot(
        pkt_seq=10,
        sample_ts=1.0,
        frame=100,
        uncertainty=2,
        in_battle=True,
        out_of_battle_s=0.0,
        armed=True,
        running=False,
        speed_m=1.0,
        bullet=True,
        neg_cost=False,
        phase=0,
        cycle_len=30,
        rate_percent=100.0,
        bar_width=10,
        warn="",
        source="cost_bar",
    )

    store = BattleStateStore(initial_phase="运行中")
    bus = EventBus()
    hud = HudSnapshot(
        pkt_seq=10,
        sample_ts=1.0,
        running=False,
        pause_drawn=True,
        speed_m=1.0,
        bullet=True,
        speed_drawn=True,
        start_screen=False,
    )
    store.update_tick(hud, clk.snapshot())

    touch = FakeTouch()
    inp = FakeInputWin32()
    prim = ActionPrimitives(
        touch=touch,
        input_win32=inp,
        state_store=store,
        geometry=ViewportGeometry.from_16_9(1280, 720),
    )
    doc = AxisDocument(
        settings=AxisSettings(blind_step=True, end_pause=False),
        actions=[AxisAction(id="a1", frame=101, kind="noop")],
    )
    sched = AxisScheduler(
        doc=doc,
        state_store=store,
        event_bus=bus,
        clock=clk,
        primitives=prim,
        verifier=ActionVerifier(),
    )

    # Reaching target 101 via blind_step must invoke step_one_frame exactly once (2 taps: left+right)
    step_calls = 0
    orig_step = prim.step_one_frame

    def _counting_step(*args: Any, **kwargs: Any) -> int:
        nonlocal step_calls
        step_calls += 1
        return orig_step(*args, **kwargs)

    prim.step_one_frame = _counting_step  # type: ignore[method-assign]
    reached = sched._prepare_to_frame(doc.actions[0], 101)
    assert reached is True
    assert step_calls == 1
    assert clk.snapshot().frame == 101
    assert store.clock().frame == 101
    assert sched.current_frame() == 101

    # Also verify ClockPump.advance_blind preserves frame_offset and syncs store
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    try:
        rt.calibrate_clock(offset=20)
        new_axis_frame = rt.clock_pump.advance_blind(2)
        assert new_axis_frame == 22
        assert rt.state_store.clock().frame == 22
    finally:
        rt.shutdown()


def test_rate_events_respect_frame_offset_and_live_recalibration() -> None:
    """RateEvents must be projected to raw clock space (-offset) and reported back in axis space."""
    doc = AxisDocument(
        actions=[
            AxisAction(
                id="r1",
                frame=200,
                frame_end=250,
                kind="rate",
                rate_mode="manual",
                rate_percent=50.0,
            ),
        ]
    )
    offset_box = [50]
    sched, store, bus, clk, _touch, _inp, _prim = _make_wired_scheduler(doc, frame=150)
    sched._frame_offset_fn = lambda: offset_box[0]

    with sched._doc_lock:
        sched._configure_rate_events_locked(start_frame=150)

    # Axis frames 200 and 251 with offset=+50 map to raw clock frames 150 and 201
    assert clk.rate_events == [
        RateEvent(frame=150, rate_percent=50.0, action_id="r1"),
        RateEvent(frame=201, rate_percent=None, action_id=None),
    ]

    # When underlying clock fires raw frame 150, scheduler reports axis frame 200
    events_seen: list[dict[str, Any]] = []
    bus.subscribe(lambda ev: events_seen.append({"kind": ev.kind, "data": ev.data}))
    sched._on_rate_event_applied(clk.rate_events[0])
    assert store.snapshot().results["r1"].actual_frame == 200
    assert any(
        e["kind"] == "action_done" and e["data"].get("actual_frame") == 200
        for e in events_seen
    )

    # Live recalibration (offset=-30, current axis frame=150) re-projects events to raw frames 230 & 281
    offset_box[0] = -30
    sched.refresh_rate_events()
    assert clk.rate_events == [
        RateEvent(frame=230, rate_percent=50.0, action_id="r1"),
        RateEvent(frame=281, rate_percent=None, action_id=None),
    ]


# ---- 退出原因（exit_reason）----


def _exit_reason_sched(
    monkeypatch: pytest.MonkeyPatch, *, normal_leave: bool | None = None
) -> tuple[AxisScheduler, BattleStateStore, EventBus, FakeClock, FakeTouch, FakeInputWin32, ActionPrimitives]:
    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: None)
    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="sk", frame=300, kind="skill", unit="桃金娘", pos="D4")],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    wired = _make_wired_scheduler(doc, frame=300, projector=proj)
    if normal_leave is not None:
        wired[0].leave_battle_is_normal = normal_leave
    return wired


def _during_action(sched: AxisScheduler, trigger: Any) -> None:
    """轴执行到动作时触发一件事，然后照常做安全检查。"""

    def _attempt(_action: Any, _target: int) -> tuple[bool, int | None, bool]:
        trigger()
        sched._check_safety()
        return True, 300, False

    sched._attempt_action = _attempt  # type: ignore[method-assign]


def _leave_battle_misread_running(clk: FakeClock, store: BattleStateStore) -> Any:
    """离开战斗满 3 秒，同时暂停键被误认成「运行中」。"""
    return lambda: clk.set_state(
        in_battle=False, out_of_battle_s=3.2, running=True, store=store
    )


def test_exit_reason_is_none_before_run(monkeypatch: pytest.MonkeyPatch) -> None:
    sched, *_ = _exit_reason_sched(monkeypatch)
    assert sched.exit_reason is None
    assert sched.leave_battle_is_normal is False


def test_leave_battle_switch_is_a_constructor_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    base, store, bus, clk, _t, _i, prim = _exit_reason_sched(monkeypatch)
    sched = AxisScheduler(
        base.doc, store, bus, clk, prim, base.verifier, leave_battle_is_normal=True
    )
    assert sched.leave_battle_is_normal is True


def test_exit_reason_finished(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sched, *_ = _exit_reason_sched(monkeypatch)
    _during_action(sched, lambda: None)
    with caplog.at_level("INFO", logger="waa.engine.scheduler"):
        sched.run(start_frame=300)
    assert sched.exit_reason == "finished"
    assert "退出原因：轴执行完" in caplog.text


@pytest.mark.parametrize("normal_leave", [False, True])
def test_exit_reason_user_stop_still_pauses(
    monkeypatch: pytest.MonkeyPatch, normal_leave: bool
) -> None:
    sched, store, _bus, clk, touch, _inp, _prim = _exit_reason_sched(
        monkeypatch, normal_leave=normal_leave
    )

    def _stop() -> None:
        clk.set_state(running=True, store=store)
        sched.request_stop()

    _during_action(sched, _stop)
    sched.run(start_frame=300)
    assert sched.exit_reason == "user_stop"
    assert len(touch.events) == 4


def _pause_taps(
    monkeypatch: pytest.MonkeyPatch, *, ends_run: bool, stay: bool = True
) -> tuple[AxisScheduler, BattleStateStore, int]:
    sched, store, _bus, clk, touch, _inp, _prim = _exit_reason_sched(monkeypatch)
    sched.end_pause_ends_run = ends_run
    clk.set_state(running=True, store=store)
    _during_action(sched, lambda: None)
    before = len(touch.events)
    sleeps = [0]

    def _sleep(_s: float) -> None:  # 卡在轴完成的等待里就停，免得测试卡死
        sleeps[0] += 1
        if sleeps[0] > 50:
            sched.request_stop()

    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", _sleep)
    sched.run(start_frame=300, stay_alive_on_complete=stay)
    return sched, store, len(touch.events) - before


def test_end_pause_ends_run_exits_after_pause(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger="waa.engine.scheduler"):
        sched, store, taps = _pause_taps(monkeypatch, ends_run=True)
    assert sched.exit_reason == "end_pause"
    assert "退出原因：轴打完后暂停" in caplog.text
    assert store.snapshot().phase == "轴完成"
    assert not store.snapshot().error
    assert taps > 0  # 暂停了游戏
    # 和不留守时轴打完的那一次暂停一样多：退出时不再补按
    _sched2, _store2, taps_once = _pause_taps(monkeypatch, ends_run=False, stay=False)
    assert taps == taps_once


def test_end_pause_ends_run_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    sched, *_ = _exit_reason_sched(monkeypatch)
    assert sched.end_pause_ends_run is False


def test_exit_reason_user_stop_from_primitive(monkeypatch: pytest.MonkeyPatch) -> None:
    sched, *_rest, prim = _exit_reason_sched(monkeypatch)

    def _stop() -> None:
        sched.request_stop()
        prim._raise_if_stop()

    _during_action(sched, _stop)
    sched.run(start_frame=300)
    assert sched.exit_reason == "user_stop"


def test_exit_reason_user_stop_while_waiting_after_axis(monkeypatch: pytest.MonkeyPatch) -> None:
    sched, store, *_ = _exit_reason_sched(monkeypatch)
    sched.doc.settings.end_pause = False
    _during_action(sched, lambda: None)
    # 等待循环睡觉时按停止：不抛异常，直接跳出循环
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: sched.request_stop())
    sched.run(start_frame=300, stay_alive_on_complete=True)
    assert sched.exit_reason == "user_stop"
    assert store.snapshot().phase == "轴完成"


def test_exit_reason_out_of_battle_while_waiting_after_axis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sched, store, _bus, clk, _touch, _inp, _prim = _exit_reason_sched(monkeypatch)
    sched.doc.settings.end_pause = False
    _during_action(sched, lambda: None)
    leave = _leave_battle_misread_running(clk, store)
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: leave())
    sched.run(start_frame=300, stay_alive_on_complete=True)
    assert sched.exit_reason == "out_of_battle"


def test_out_of_battle_switch_off_keeps_old_behavior(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sched, store, bus, clk, touch, inp, _prim = _exit_reason_sched(monkeypatch)
    _during_action(sched, _leave_battle_misread_running(clk, store))
    with caplog.at_level("INFO", logger="waa.engine.scheduler"):
        sched.run(start_frame=300)

    msg = "离开战斗超过 3.0s，已自动停止"
    assert store.snapshot().error == msg
    assert store.snapshot().phase == "已停止"
    assert [r.levelname for r in caplog.records if r.getMessage() == msg] == ["WARNING"]
    kinds = [ev.kind for ev in bus.recent(50)]
    assert kinds[-2:] == ["auto_stop", "run_stopped"]
    assert [e[0] for e in touch.events] == ["tap"] * 4
    assert inp.keys_down == []


def test_out_of_battle_switch_on_no_error_no_touch(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sched, store, bus, clk, touch, inp, _prim = _exit_reason_sched(monkeypatch, normal_leave=True)
    _during_action(sched, _leave_battle_misread_running(clk, store))
    with caplog.at_level("INFO", logger="waa.engine.scheduler"):
        sched.run(start_frame=300)

    assert sched.exit_reason == "out_of_battle"
    assert "退出原因：离开战斗" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= 30]
    assert not store.snapshot().error
    assert store.snapshot().phase == "已停止"
    assert [ev.kind for ev in bus.recent(50)][-2:] == ["auto_stop", "run_stopped"]
    assert touch.events == []
    assert inp.keys_down == []
    assert inp.mouse_clicks == []


@pytest.mark.parametrize("normal_leave", [False, True])
def test_exit_reason_rollback_still_reports_and_pauses(
    monkeypatch: pytest.MonkeyPatch, normal_leave: bool
) -> None:
    sched, store, _bus, clk, touch, _inp, _prim = _exit_reason_sched(
        monkeypatch, normal_leave=normal_leave
    )
    _during_action(sched, lambda: clk.set_state(frame=100, running=True, store=store))
    sched.run(start_frame=300)
    assert sched.exit_reason == "rollback"
    assert "回退" in (store.snapshot().error or "")
    assert len(touch.events) == 4


@pytest.mark.parametrize("stopped_by_user", [False, True])
def test_exit_reason_bullet_exit_failed_after_action(
    monkeypatch: pytest.MonkeyPatch, stopped_by_user: bool
) -> None:
    sched, store, *_rest, prim = _exit_reason_sched(monkeypatch)
    sched._skill_at_frame = lambda *a, **kw: (False, None, False)  # type: ignore[method-assign]

    def _settle() -> bool:
        if stopped_by_user:
            sched.request_stop()
        return False

    prim.settle_paused = _settle  # type: ignore[method-assign]
    sched.run(start_frame=300)
    if stopped_by_user:
        assert sched.exit_reason == "user_stop"
        assert not store.snapshot().error
    else:
        assert sched.exit_reason == "bullet_exit_failed"
        assert store.snapshot().error == "动作失败后退出子弹时间失败；已停止后续动作"


@pytest.mark.parametrize("stopped_by_user", [False, True])
def test_exit_reason_bullet_exit_failed_after_deploy(
    monkeypatch: pytest.MonkeyPatch, stopped_by_user: bool
) -> None:
    sched, store, _bus, clk, _touch, _inp, prim = _exit_reason_sched(monkeypatch)
    sched.doc.actions[:] = [
        AxisAction(id="dep", frame=300, kind="deploy", unit="芬", pos="D4", dir="right")
    ]
    clk.set_state(bullet=True, store=store)
    prim.drag_card_to_tile = lambda *a, **kw: "ok"  # type: ignore[method-assign]
    prim.drag_direction = lambda *a, **kw: "ok"  # type: ignore[method-assign]

    def _settle() -> bool:
        if stopped_by_user:
            sched.request_stop()
        return False

    prim.settle_paused = _settle  # type: ignore[method-assign]

    def _prepare(_action: Any, _target: int) -> bool:
        prim.entry_card_is_target = True
        prim.bullet_entry_card_screen = (1200, 648)
        return True

    sched._prepare_to_frame = _prepare  # type: ignore[method-assign]
    sched.run(start_frame=300)
    assert store.snapshot().error == "部署后退出子弹时间失败；已停止后续动作"
    assert sched.exit_reason == ("user_stop" if stopped_by_user else "bullet_exit_failed")


def test_exit_reason_error_is_still_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sched, *_ = _exit_reason_sched(monkeypatch)

    def _boom() -> None:
        raise ValueError("boom")

    _during_action(sched, _boom)
    with caplog.at_level("INFO", logger="waa.engine.scheduler"):
        with pytest.raises(ValueError, match="boom"):
            sched.run(start_frame=300)
    assert sched.exit_reason == "error"
    assert "退出原因：异常" in caplog.text


def test_exit_reason_reset_on_next_run(monkeypatch: pytest.MonkeyPatch) -> None:
    sched, store, _bus, clk, _touch, _inp, prim = _exit_reason_sched(monkeypatch)
    _during_action(sched, _leave_battle_misread_running(clk, store))
    sched.run(start_frame=300)
    assert sched.exit_reason == "out_of_battle"

    prim.stop_event.clear()
    clk.set_state(in_battle=True, out_of_battle_s=0.0, running=False, store=store)
    _during_action(sched, lambda: None)
    sched.run(start_frame=300)
    assert sched.exit_reason == "finished"


def test_deploy_after_direction_waits_for_bullet_exit_not_fixed_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⑤ 提速：调完方向不再固定睡 0.15 秒，看到退出子弹时间就往下走（最多等 0.3 秒）。"""
    sched, store, _bus, clk, _touch, _inp, prim = _exit_reason_sched(monkeypatch)
    sched.doc.actions[:] = [
        AxisAction(id="dep", frame=300, kind="deploy", unit="芬", pos="D4", dir="right")
    ]
    clk.set_state(bullet=True, store=store)
    order: list[Any] = []
    prim.drag_card_to_tile = lambda *a, **kw: "ok"  # type: ignore[method-assign]

    def _dir(*_a: Any, **_kw: Any) -> str:
        order.append("dir")
        return "ok"

    def _wait_bullet(want: bool, timeout_s: float = 0.6) -> bool:
        order.append(("wait_bullet", want, timeout_s))
        return True

    def _settle() -> bool:
        order.append("settle")
        return False

    prim.drag_direction = _dir  # type: ignore[method-assign]
    prim._wait_bullet = _wait_bullet  # type: ignore[method-assign]
    prim.settle_paused = _settle  # type: ignore[method-assign]

    def _prepare(_action: Any, _target: int) -> bool:
        prim.entry_card_is_target = True
        prim.bullet_entry_card_screen = (1200, 648)
        return True

    sched._prepare_to_frame = _prepare  # type: ignore[method-assign]
    sched.run(start_frame=300)
    i = order.index("dir")
    assert order[i + 1] == ("wait_bullet", False, 0.3)
    assert order[i + 2] == "settle"
