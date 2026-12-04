"""Axis execution scheduler preserving all 10 WAA battle-tested invariants.

Responsibilities:
- Mid-run state reconstruction (`rebuild_deployed_stack`, `build_rate_events`, `trim_rate_events`).
- Frame rollback protection (`cur < max_frame_seen - 120` auto-stops).
- Out-of-battle auto-stop (`out_of_battle_s >= 3.0` after `in_battle` confirmed).
- Two-stage `when` condition evaluation (`pre_select` right-OCR vs `unit_panel` select -> left-OCR -> deselect on False).
- Dynamic tile lookup from `deployed_stack`, unnamed device `view_front -> view_side` fallback, and `target_tile_check`.
- Deploy range retry, two-stage F6 drag interruption, settle + card-consumption dual verification, cancel_pending_deploy.
- Hot axis updates during F6 pause and end-of-axis session continuation without premature resume or focus theft on stop.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from waa.clock.protocol import FrameClock, RateAwareClock
from waa.domain.axis import AxisAction, AxisDocument, RateEvent
from waa.domain.condition import analyze_condition, evaluate_condition
from waa.domain.state import ActionRuntimeResult, ClockSnapshot, DeployedUnit, OcrSnapshot
from waa.io.run_recorder import RunRecorder
from waa.perception.map_projector import MapProjector
from waa.perception.ocr_service import OcrService
from waa.platform.timing import hybrid_sleep
from waa.platform.window import focus_window as _default_focus_window
from waa.platform.window import is_foreground as _default_is_foreground
from waa.resources.manager import clean_name

from .event_bus import EventBus
from .primitives import (
    CARD_CLICK_WAIT,
    DROP_WAIT,
    RETREAT_KEY,
    SKILL_KEY,
    ActionPrimitives,
    StopRequested,
)
from .state_store import BattleStateStore
from .verifier import ActionVerifier

logger = logging.getLogger("waa.engine.scheduler")

FRAME_ROLLBACK_LIMIT: int = 120
OUT_OF_BATTLE_STOP_S: float = 3.0
SELECT_RETRIES: int = 3
ACTION_SETTLE_S: float = 0.08
DIRECTION_EXIT_WAIT_S: float = 0.3  # 调完方向等退出子弹时间的上限
RETREAT_OCR_TIMEOUT_S: float = 0.4

EXIT_REASON_TEXT: dict[str, str] = {
    "finished": "轴执行完",
    "user_stop": "用户停止",
    "out_of_battle": "离开战斗",
    "rollback": "帧号回退",
    "bullet_exit_failed": "退出子弹时间失败",
    "end_pause": "轴打完后暂停",
    "abandon": "扣血到了设定值，放弃这一把",
    "error": "异常",
}


def _is_token_unit(unit: str | None, card_detector: Any) -> bool:
    """Return True if ``unit`` is a summon/device token (``token_`` prefix or non-``char_`` id)."""
    unit_s = str(unit or "").strip()
    if not unit_s:
        return False
    if unit_s.startswith("token_"):
        return True
    if card_detector is not None:
        try:
            if hasattr(card_detector, "is_token") and card_detector.is_token(unit_s):
                return True
            if hasattr(card_detector, "get_unit_id"):
                uid = card_detector.get_unit_id(unit_s)
                if uid and not str(uid).startswith("char_"):
                    return True
        except Exception:
            pass
    return False


def _is_ocr_truncation_match(
    target_unit: str,
    ocr_name: str,
    card_detector: Any,
    *,
    alias: str | None = None,
) -> bool:
    """Return True if ``ocr_name`` is empty or a plausible partial OCR truncation of ``target_unit``.

    Rejects whenever ``card_detector`` resolves ``ocr_name`` as a token or a distinct known
    operator ID, or when ``ocr_name`` does not match/substring-match ``target_unit`` (or alias).
    """
    ocr_s = str(ocr_name or "").strip()
    unit_s = str(target_unit or "").strip()
    if not ocr_s or not unit_s:
        return True

    if card_detector is not None:
        try:
            if hasattr(card_detector, "is_token") and card_detector.is_token(ocr_s):
                return False
            if hasattr(card_detector, "get_unit_id"):
                unit_id = card_detector.get_unit_id(unit_s)
                ocr_id = card_detector.get_unit_id(ocr_s)
                if unit_id and ocr_id and unit_id != ocr_id:
                    return False
        except Exception:
            pass

    u = "".join(clean_name(unit_s).split()).lower()
    o = "".join(clean_name(ocr_s).split()).lower()
    if not o or not u:
        return True
    if o == u:
        return True
    if alias:
        a = "".join(clean_name(str(alias)).split()).lower()
        if a and (o == a or (len(o) >= 2 and o in a)):
            return True
    return len(o) >= 2 and o in u


def _extract_detail_ratio(detail: dict[str, Any] | None) -> tuple[float, float] | None:
    """Extract normalized frame ratio ``(rx, ry)`` from a ``locate_operator_detail`` dict if present."""
    if not isinstance(detail, dict):
        return None
    if "rx" in detail and "ry" in detail and detail["rx"] is not None and detail["ry"] is not None:
        return float(detail["rx"]), float(detail["ry"])
    return None


def _resolve_pos_views(
    pos: str | None,
    projector: MapProjector | None,
) -> tuple[tuple[int, int] | None, tuple[float, float] | None, tuple[float, float] | None]:
    if not pos or projector is None:
        return None, None, None
    try:
        tile_pos, vf, vs = projector.query(pos)
        return tile_pos, vf, vs
    except Exception as exc:
        logger.debug("Failed to project tile %r: %r", pos, exc)
        return None, None, None


def rebuild_deployed_stack(
    actions: Sequence[AxisAction],
    start_frame: int,
    *,
    projector: MapProjector | None = None,
    existing: Sequence[DeployedUnit] | None = None,
) -> list[DeployedUnit]:
    """Reconstruct `deployed_stack` from axis history strictly before `start_frame`."""
    stack: list[DeployedUnit] = list(existing) if existing else []
    cutoff = int(start_frame)
    for action in actions:
        if not action.enabled or action.end_frame >= cutoff:
            continue
        unit = (action.unit or "").strip()
        if not unit:
            continue
        if action.kind == "deploy":
            tile_pos, vf, vs = _resolve_pos_views(action.pos, projector)
            stack = [u for u in stack if u.unit != unit]
            stack.append(
                DeployedUnit(
                    unit=unit,
                    alias=action.alias,
                    pos=action.pos,
                    tile_pos=tile_pos,
                    view_front=vf,
                    view_side=vs,
                    direction=action.dir,
                )
            )
        elif action.kind == "retreat":
            stack = [u for u in stack if u.unit != unit]
    return stack


def build_rate_events(
    actions: Sequence[AxisAction],
) -> tuple[list[RateEvent], int | None]:
    """Expand enabled `rate` actions into ordered `RateEvent` items and final frame."""
    raw: list[tuple[int, int, int, RateEvent]] = []
    last_frame: int | None = None
    for idx, action in enumerate(actions):
        if action.kind != "rate" or not action.enabled:
            continue
        if action.rate_mode == "auto":
            value: float | None = None
        else:
            value = action.rate_percent
            if value is not None and not (0.0 <= float(value) <= 1000.0):
                continue
        start = int(action.frame)
        raw.append((start, 0, idx, RateEvent(frame=start, rate_percent=value, action_id=action.id)))
        last_frame = start if last_frame is None else max(last_frame, start)
        if action.frame_end is not None:
            end = int(action.frame_end) + 1
            raw.append((end, -1, idx, RateEvent(frame=end, rate_percent=None, action_id=None)))
            last_frame = max(last_frame, end)
    # End-of-segment (-1) precedes new segment start (0) on the same frame
    raw.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in raw], last_frame


def trim_rate_events(
    events: Sequence[RateEvent],
    start_frame: int,
) -> tuple[list[RateEvent], int | None]:
    """Drop past rate events while preserving active manual rate (`action_id=None`)."""
    items = list(events)
    if start_frame <= 0 or not items:
        last = max((e.frame for e in items), default=None)
        return items, last

    active: float | None = None
    kept: list[RateEvent] = []
    cutoff = int(start_frame)
    for ev in items:
        if ev.frame < cutoff:
            active = ev.rate_percent
        else:
            kept.append(ev)

    if active is not None:
        # Synthetic carry-over event: action_id=None ensures it is never reported as a completed row
        kept.insert(0, RateEvent(frame=cutoff, rate_percent=active, action_id=None))
        kept.sort(key=lambda e: e.frame)

    last = max((e.frame for e in kept), default=None)
    return kept, last


class AxisScheduler:
    """Frame-accurate axis execution scheduler with hot-update & F6/safety invariants."""

    def __init__(
        self,
        doc: AxisDocument,
        state_store: BattleStateStore,
        event_bus: EventBus,
        clock: FrameClock,
        primitives: ActionPrimitives,
        verifier: ActionVerifier,
        ocr_service: OcrService | None = None,
        projector: MapProjector | None = None,
        recorder: RunRecorder | None = None,
        *,
        hwnd: int = 0,
        is_foreground_fn: Callable[[int], bool] | None = None,
        focus_window_fn: Callable[[int], bool] | None = None,
        step_enabled: bool = True,
        advance_blind_fn: Callable[[int], int] | None = None,
        frame_offset_fn: Callable[[], int] | None = None,
        leave_battle_is_normal: bool = False,
        end_pause_ends_run: bool = False,
    ) -> None:
        self.doc = doc
        self.state_store = state_store
        self.event_bus = event_bus
        self.clock = clock
        self.primitives = primitives
        self.verifier = verifier
        self.ocr_service = ocr_service
        self.projector = projector
        self.recorder = recorder

        self.hwnd = int(hwnd)
        self._is_foreground = (
            is_foreground_fn if is_foreground_fn is not None else _default_is_foreground
        )
        self._focus_window = (
            focus_window_fn if focus_window_fn is not None else _default_focus_window
        )
        self.step_enabled = bool(step_enabled)
        self._advance_blind_fn = advance_blind_fn
        self._frame_offset_fn = frame_offset_fn
        # 开着时：离开战斗算正常结束，不报红字，收尾不点暂停（菜单里会误点）
        self.leave_battle_is_normal = bool(leave_battle_is_normal)
        # 自动重进：「结束后暂停」轴打完暂停游戏后直接退出，交给人手动打，不再等离开战斗
        self.end_pause_ends_run = bool(end_pause_ends_run)
        self.exit_reason: str | None = None
        # 自动重进「扣多少血就重开」：手上的动作做完就退出，不再开始新动作
        self._abandon = threading.Event()
        self.abandon_text = ""

        self._doc_lock = threading.RLock()
        self._pending: list[AxisAction] = []
        self._done_ids: set[str] = set()
        self._skipped_ids: set[str] = set()
        self._attempted: dict[str, set[int]] = {}
        self._rate_last: int | None = None

        self._max_frame_seen: int = 0
        self._battle_seen: bool = False
        self._prev_ok: bool = True
        self._running: bool = False
        self._manual_resume_wait: bool = False
        self._pause_action_resume_event = threading.Event()
        self._scope_units: tuple[str, ...] = tuple(doc.referenced_units())
        self._last_pause_trigger: int | None = None
        self._last_pause_landing: int | None = None
        self._entry_cards_before: int | None = None

        if self.primitives.on_manual_pause is None:
            self.primitives.on_manual_pause = self._manual_hold

    # ---- Public Control Surface ----
    @property
    def running(self) -> bool:
        return self._running

    @property
    def stop_event(self) -> threading.Event:
        return self.primitives.stop_event

    @property
    def manual_pause_event(self) -> threading.Event:
        return self.primitives.manual_pause_event

    def request_stop(self) -> None:
        self.stop_event.set()
        self.event_bus.publish("stop_requested")

    def request_abandon(self, text: str) -> None:
        """扣血到了设定值：手上这个动作做完就退出（``exit_reason="abandon"``）；等下一个动作时立刻退出。"""
        self.abandon_text = text
        self._abandon.set()

    def _check_abandon(self) -> None:
        if not self._abandon.is_set():
            return
        msg = f"放弃这一把：{self.abandon_text}"
        logger.info("%s（手上没有在做的动作，不再开始新动作）", msg)
        self.event_bus.publish("abandon_requested", message=self.abandon_text)
        self._stop_with_reason("abandon")
        raise StopRequested(msg)

    def _stop_with_reason(self, reason: str) -> None:
        """调度器自己要停：先记原因再置停止标志；已经被停过就不改原因。"""
        if not self.stop_event.is_set():
            self.exit_reason = reason
        self.stop_event.set()

    def pause_manual(self) -> None:
        self.manual_pause_event.set()
        self.state_store.set_manual_paused(True)
        self.event_bus.publish("manual_pause_requested")

    def resume_manual(self) -> None:
        if self._manual_resume_wait:
            self._pause_action_resume_event.set()
        self.manual_pause_event.clear()
        self.state_store.set_manual_paused(False)
        self.event_bus.publish("manual_resume_requested")

    def toggle_manual_pause(self) -> bool:
        if self._manual_resume_wait and not self.manual_pause_event.is_set():
            self._pause_action_resume_event.set()
            self.state_store.set_manual_paused(False)
            self.event_bus.publish("manual_resume_requested")
            return False
        if self.manual_pause_event.is_set():
            self.resume_manual()
            return False
        self.pause_manual()
        return True

    def hot_update_axis(self, new_doc: AxisDocument) -> int:
        """Safely hot-reload pending actions while preserving already executed results."""
        new_doc.ensure_unique_ids()
        with self._doc_lock:
            self.doc = new_doc
            self._scope_units = tuple(new_doc.referenced_units())
            if self.primitives.card_detector is not None and hasattr(
                self.primitives.card_detector, "set_scope"
            ):
                self.primitives.card_detector.set_scope(self._scope_units)

            cur = self.current_frame()
            new_pending: list[AxisAction] = []
            valid_ids: set[str] = set()
            for action in new_doc.actions:
                valid_ids.add(action.id)
                if action.id in self._done_ids:
                    continue
                if action.kind in ("noop", "rate"):
                    continue
                if action.end_frame < cur:
                    continue
                new_pending.append(action)

            self._pending = new_pending
            self._attempted = {
                aid: frames for aid, frames in self._attempted.items() if aid in valid_ids
            }
            self._configure_rate_events_locked(cur)

        self.event_bus.publish("axis_hot_updated", pending_count=len(new_pending))
        return len(new_pending)

    # ---- Clock & Safety Checks ----
    def _current_frame_offset(self) -> int:
        if self._frame_offset_fn is None:
            return 0
        try:
            return int(self._frame_offset_fn())
        except Exception:
            return 0

    def _advance_blind(self, frames: int = 1) -> int:
        """Advance clock blindly and immediately sync `state_store` so subsequent reads never lag."""
        if self._advance_blind_fn is not None:
            return int(self._advance_blind_fn(frames))
        self.clock.advance_blind(frames)
        raw_snap = self.clock.snapshot()
        offset = self._current_frame_offset()
        adjusted = (
            raw_snap
            if offset == 0
            else replace(raw_snap, frame=max(0, int(raw_snap.frame) + offset))
        )
        self.state_store.update_tick(self.state_store.hud(), adjusted)
        return int(adjusted.frame)

    def _clock_snap(self) -> ClockSnapshot:
        store_clk = self.state_store.clock()
        raw_clk = self.clock.snapshot()
        if store_clk.pkt_seq > 0 and store_clk.pkt_seq >= raw_clk.pkt_seq:
            return store_clk
        return raw_clk

    def current_frame(self) -> int:
        return int(self._clock_snap().frame)

    def current_frame_hi(self) -> int:
        snap = self._clock_snap()
        return int(snap.frame) + max(0, int(snap.uncertainty))

    def _speed(self) -> float:
        if self.primitives.speed_override in (1, 2):
            return float(self.primitives.speed_override)
        hud = self.state_store.hud()
        m = float(hud.speed_m) if hud.speed_drawn else float(self._clock_snap().speed_m)
        return 2.0 if m >= 1.5 else 1.0

    def _lead_frames(self) -> int:
        speed = self._speed()
        lead_ms = (
            self.doc.settings.lead_ms.x2 if speed >= 1.5 else self.doc.settings.lead_ms.x1
        )
        lead_s = max(0.0, float(lead_ms) / 1000.0)
        return max(0, int(round(lead_s * 30.0 * speed)))

    def _check_safety(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("Stop requested")

        snap = self._clock_snap()
        if snap.in_battle:
            self._battle_seen = True
        elif self._battle_seen and snap.out_of_battle_s >= OUT_OF_BATTLE_STOP_S:
            msg = f"离开战斗超过 {OUT_OF_BATTLE_STOP_S:.1f}s，已自动停止"
            if self.leave_battle_is_normal:
                logger.info(msg)
            else:
                logger.warning(msg)
                self.state_store.set_error(msg)
            self.event_bus.publish(
                "auto_stop",
                reason="out_of_battle",
                out_of_battle_s=snap.out_of_battle_s,
                message=msg,
            )
            self._stop_with_reason("out_of_battle")
            raise StopRequested(msg)

        cur = int(snap.frame)
        if cur < self._max_frame_seen - FRAME_ROLLBACK_LIMIT:
            msg = (
                f"帧号从 {self._max_frame_seen} 回退到 {cur}（超过 {FRAME_ROLLBACK_LIMIT} 帧），"
                "可能已离开战斗或重开，已自动停轴"
            )
            logger.warning(msg)
            self.state_store.set_error(msg)
            self.event_bus.publish(
                "rollback_stop",
                max_frame_seen=self._max_frame_seen,
                current_frame=cur,
                message=msg,
            )
            self._stop_with_reason("rollback")
            raise StopRequested(msg)
        if cur > self._max_frame_seen:
            self._max_frame_seen = cur

    def _settled_frame(self, timeout_s: float = 0.2) -> int:
        seq = self._clock_snap().pkt_seq
        self.state_store.wait_clock_seq(seq + 1, timeout_s=min(0.06, timeout_s))
        return self.current_frame()

    # ---- Manual Pause Hold (F6) ----
    def _manual_hold(
        self,
        *,
        phase: str = "手动暂停中",
        resume_phase: str = "运行中",
    ) -> float:
        if not self.manual_pause_event.is_set():
            return 0.0
        self._check_safety()

        if self.primitives.is_running():
            if self.hwnd > 0 and not self._is_foreground(self.hwnd):
                self._focus_window(self.hwnd)
            self.primitives.pause(assume_running=True)

        self.state_store.set_manual_paused(True)
        self.state_store.set_phase(phase)
        self.event_bus.publish("manual_pause", frame=self.current_frame())
        t0 = time.perf_counter()

        while self.manual_pause_event.is_set():
            self._check_safety()
            hybrid_sleep(0.02)

        self._check_safety()
        if self.hwnd > 0 and not self._is_foreground(self.hwnd):
            self._focus_window(self.hwnd)
        self.primitives.park_cursor()
        held = time.perf_counter() - t0
        self.state_store.set_manual_paused(False)
        self.state_store.set_phase(resume_phase)
        self.event_bus.publish("manual_resume", held_s=round(held, 3), frame=self.current_frame())
        return held

    # ---- Rate Events ----
    def _configure_rate_events_locked(self, start_frame: int) -> None:
        events, last = build_rate_events(self.doc.actions)
        trimmed, trimmed_last = trim_rate_events(events, start_frame)
        self._rate_last = trimmed_last
        offset = self._current_frame_offset()
        clock_events = (
            [
                RateEvent(
                    frame=max(0, int(ev.frame) - offset),
                    rate_percent=ev.rate_percent,
                    action_id=ev.action_id,
                )
                for ev in trimmed
            ]
            if offset != 0
            else trimmed
        )
        if isinstance(self.clock, RateAwareClock) or hasattr(self.clock, "set_rate_events"):
            if hasattr(self.clock, "set_rate_callback"):
                self.clock.set_rate_callback(self._on_rate_event_applied)
            self.clock.set_rate_events(clock_events)  # type: ignore[union-attr]

    def refresh_rate_events(self) -> None:
        """Re-project scheduled `RateEvent` frames to raw clock space after frame calibration."""
        with self._doc_lock:
            self._configure_rate_events_locked(self.current_frame())

    def _rate_events_done(self) -> bool:
        if self._rate_last is None:
            return True
        if hasattr(self.clock, "rate_events_done"):
            return bool(self.clock.rate_events_done())  # type: ignore[union-attr]
        return self.current_frame() >= self._rate_last

    def _on_rate_event_applied(self, event: RateEvent) -> None:
        if not event.action_id:
            return
        axis_frame = max(0, int(event.frame) + self._current_frame_offset())
        res = ActionRuntimeResult(
            action_id=event.action_id,
            status="ok",
            actual_frame=axis_frame,
            note="回费速度生效",
        )
        with self._doc_lock:
            self._done_ids.add(event.action_id)
        self.state_store.set_action_result(res)
        self.event_bus.publish(
            "action_done",
            action_id=event.action_id,
            status="ok",
            actual_frame=axis_frame,
            note=res.note,
        )

    # ---- Condition Env & Two-Stage OCR ----
    @staticmethod
    def _merge_ocr(base: OcrSnapshot, patch: OcrSnapshot, region: str) -> OcrSnapshot:
        if region == "both":
            return patch
        if region == "right":
            return OcrSnapshot(
                seq=max(base.seq, patch.seq),
                ts=patch.ts or base.ts,
                name=base.name,
                hp_cur=base.hp_cur,
                hp_max=base.hp_max,
                attack=base.attack,
                defense=base.defense,
                resist=base.resist,
                block=base.block,
                cost=patch.cost,
                deploy_left=patch.deploy_left,
            )
        return OcrSnapshot(
            seq=max(base.seq, patch.seq),
            ts=patch.ts or base.ts,
            name=patch.name,
            hp_cur=patch.hp_cur,
            hp_max=patch.hp_max,
            attack=patch.attack,
            defense=patch.defense,
            resist=patch.resist,
            block=patch.block,
            cost=base.cost,
            deploy_left=base.deploy_left,
        )

    def _sync_ocr_region(self, region: str, *, timeout: float | None = None) -> OcrSnapshot:
        cur_ocr = self.state_store.ocr()
        if self.ocr_service is None:
            return cur_ocr
        frame_bgr = self.primitives.latest_bgr()
        if frame_bgr is None:
            return cur_ocr
        geom = self.primitives.geometry(refresh=False)
        if timeout is None:
            fresh = self.ocr_service.recognize_sync(frame_bgr, region=region, geom=geom)
        else:
            fresh = self.ocr_service.recognize_sync(
                frame_bgr, region=region, geom=geom, timeout=timeout
            )
        merged = self._merge_ocr(cur_ocr, fresh, region)
        self.state_store.update_ocr(merged)
        return merged

    def _build_condition_env(self, ocr_override: OcrSnapshot | None = None) -> dict[str, Any]:
        snap = self.state_store.snapshot()
        clk = self._clock_snap()
        hud = snap.hud
        ocr = ocr_override if ocr_override is not None else snap.ocr
        results_map: dict[str, bool | None] = {}
        for aid, r in snap.results.items():
            if r.status == "ok":
                results_map[aid] = True
            elif r.status == "failed":
                results_map[aid] = False
            else:
                results_map[aid] = None
        return {
            "frame": self.current_frame(),
            "cost": ocr.cost,
            "deploy_left": ocr.deploy_left,
            "speed": float(hud.speed_m if hud.speed_drawn else clk.speed_m),
            "bullet": bool(hud.bullet if hud.pkt_seq >= clk.pkt_seq else clk.bullet),
            "neg_cost": bool(clk.neg_cost),
            "prev_ok": self._prev_ok,
            "results": results_map,
            "hp_cur": ocr.hp_cur,
            "hp_max": ocr.hp_max,
            "attack": ocr.attack,
            "defense": ocr.defense,
            "resist": ocr.resist,
            "block": ocr.block,
            "selected_name": ocr.name,
        }

    # ---- Frame Wait & Bullet Step ----
    def _pause_at(self, target: int, lead: int) -> int:
        self._check_safety()
        cur = self.current_frame()
        if self.primitives.is_paused() and cur + lead >= target:
            self._last_pause_trigger = cur
            self._last_pause_landing = cur
            return cur

        if self.manual_pause_event.is_set():
            self._manual_hold()
            self._check_safety()

        self.primitives.resume()
        timeout_s = max(10.0, max(0, target - self.current_frame()) / 30.0 * 2.0 + 5.0)
        deadline = time.perf_counter() + timeout_s
        while time.perf_counter() < deadline:
            self._check_safety()
            self._check_abandon()  # 还在等目标帧，没开始动手
            if self.manual_pause_event.is_set():
                held = self._manual_hold()
                self._check_safety()
                deadline += held
                self.primitives.resume()
                continue
            cur = self.current_frame()
            if cur + lead >= target:
                break
            hybrid_sleep(0.008)

        self._check_safety()
        trigger = self.current_frame()
        self.primitives.pause(assume_running=True)
        landing = self._settled_frame()
        self._last_pause_trigger = trigger
        self._last_pause_landing = landing
        return landing

    def _prepare_to_frame(self, action: AxisAction, target: int) -> bool:
        self._check_safety()
        self.state_store.set_phase(f"等待目标帧 {target}")
        self.primitives.bullet_entry_card_screen = None
        self.primitives.entry_card_is_target = False
        self.primitives.entry_cards_before = None
        self._entry_cards_before = None

        cur = self.current_frame()
        if cur > target:
            logger.warning("Target frame already passed: target=%d current=%d", target, cur)
            return False

        lead = self._lead_frames()
        trigger = landing = cur
        if target - cur > lead:
            landing = self._pause_at(target, lead)
            trigger = self._last_pause_trigger if self._last_pause_trigger is not None else cur
        elif self.primitives.is_running():
            trigger = cur
            self.primitives.pause(assume_running=True)
            landing = self._settled_frame()

        if self.recorder is not None:
            speed = self._speed()
            self.recorder.record_pause_sample(
                kind=action.kind,
                target=target,
                trigger=trigger,
                landing=landing,
                lead=lead,
                lead_s=round(lead / (30.0 * speed), 3),
                action_id=action.id,
                speed_m=speed,
            )

        if landing > target:
            logger.warning("Pause overshot target=%d landing=%d", target, landing)
            return False

        if not self.primitives.is_paused():
            self.primitives.pause(assume_running=True)

        if self.current_frame() < target:
            if self.primitives.bullet_state() is not True:
                if action.kind == "deploy" and self._entry_cards_before is None:
                    self._entry_cards_before = self._sample_card_count()
                if not self.primitives.enter_bullet_chain(
                    action,
                    deployed=self.state_store.deployed(),
                    scope_units=self._scope_units,
                ):
                    return False

            blind_enabled = bool(self.doc.settings.blind_step)
            while self.step_enabled and self.current_frame() < target:
                self._check_safety()
                if self.primitives.bullet_state() is not True:
                    if action.kind == "deploy" and self._entry_cards_before is None:
                        self._entry_cards_before = self._sample_card_count()
                    if not self.primitives.enter_bullet_chain(
                        action,
                        deployed=self.state_store.deployed(),
                        scope_units=self._scope_units,
                    ):
                        return False
                cur = self.current_frame()
                hi = self.current_frame_hi()
                allow_blind = bool(blind_enabled and cur < target <= hi)
                self.state_store.set_phase(f"步进中 {cur}→{target}")
                self.primitives.step_one_frame(
                    require_bullet=True,
                    allow_blind=allow_blind,
                    allow_overshoot=True,
                    advance_blind_fn=self._advance_blind,
                )
                if self.current_frame() > target:
                    logger.warning(
                        "Step overshot target=%d current=%d", target, self.current_frame()
                    )
                    return False

        return self.current_frame() == target

    # ---- Tile Resolution ----
    def _resolve_action_views(
        self, action: AxisAction
    ) -> tuple[tuple[int, int] | None, tuple[float, float] | None, tuple[float, float] | None]:
        if action.pos:
            tile_pos, vf, vs = _resolve_pos_views(action.pos, self.projector)
            if vf is not None or vs is not None:
                return tile_pos, vf, vs

        if action.kind in ("skill", "retreat") and action.unit:
            target_name = action.unit.strip()
            for rec in reversed(self.state_store.deployed()):
                if rec.unit == target_name or (rec.alias and rec.alias == target_name):
                    return rec.tile_pos, rec.view_front, rec.view_side
        return None, None, None

    # ---- Deploy Execution ----
    def _sample_card_count(self, frame_bgr: Any = None) -> int | None:
        if (
            self.primitives.card_detector is None
            and getattr(self.verifier, "_card_detector", None) is None
        ):
            return None
        img = frame_bgr if frame_bgr is not None else self.primitives.latest_bgr()
        if img is None:
            return None
        cnt = self.verifier.card_count(img)
        return cnt if (cnt is not None and cnt > 0) else None

    def _locate_card_detail(
        self,
        img: Any,
        unit: str,
        action: AxisAction,
        frame: int,
        *,
        save_miss: bool = True,
    ) -> tuple[str, dict[str, Any] | None]:
        """Inspect optional ``card_detector.locate_operator_detail`` for cooling / low-cost cards."""
        det = self.primitives.card_detector
        detail_fn = getattr(det, "locate_operator_detail", None)
        if not callable(detail_fn):
            return "unsupported", None
        try:
            try:
                raw = detail_fn(img, unit, scope_units=self._scope_units)
            except TypeError:
                raw = detail_fn(img, unit)
        except Exception as exc:
            if save_miss:
                self.verifier.save_card_miss(img, frame, unit)
                logger.warning("Card not found for %s: %r", unit, exc)
            return "miss", None

        if not isinstance(raw, dict):
            return "unsupported", None

        if raw.get("cooling") is True:
            msg = "目标干员再部署冷却中"
            logger.warning("Deploy deferred for %s at frame %d: %s", unit, frame, msg)
            self.state_store.set_phase(f"部署：{msg}，等待重试")
            self.event_bus.publish(
                "action_retry",
                action_id=action.id,
                action_kind=action.kind,
                unit=unit,
                frame=frame,
                reason="cooling",
                message=msg,
            )
            return "blocked", raw

        if raw.get("available") is False:
            msg = "当前费用不足（灰卡）"
            logger.warning("Deploy deferred for %s at frame %d: %s", unit, frame, msg)
            self.state_store.set_phase(f"部署：{msg}，等待重试")
            self.event_bus.publish(
                "action_retry",
                action_id=action.id,
                action_kind=action.kind,
                unit=unit,
                frame=frame,
                reason="insufficient_cost",
                message=msg,
            )
            return "blocked", raw

        return "ok", raw

    def _deploy_at_frame(self, action: AxisAction, frame: int) -> tuple[bool, int | None]:
        unit = (action.unit or "").strip()
        tile_pos, view_front, view_side = self._resolve_action_views(action)
        if not unit or view_side is None:
            logger.warning("Deploy action %s missing unit or tile projection", action.id)
            return False, None

        self.state_store.set_phase("部署：选择待部署卡")
        while True:
            if self.manual_pause_event.is_set():
                self._manual_hold()
            self._check_safety()

            cards_before: int | None = self._entry_cards_before
            self._entry_cards_before = None
            if cards_before is None or cards_before <= 0:
                prim_before = getattr(self.primitives, "entry_cards_before", None)
                if prim_before is not None and prim_before > 0:
                    cards_before = prim_before
            self.primitives.entry_cards_before = None

            if self.primitives.bullet_state() is not True:
                pre_img = self.primitives.latest_bgr()
                if pre_img is not None and self.primitives.card_detector is not None:
                    pre_status, _pre_detail = self._locate_card_detail(
                        pre_img, unit, action, frame, save_miss=False
                    )
                    if pre_status == "blocked":
                        return False, None
                if cards_before is None or cards_before <= 0:
                    cards_before = self._sample_card_count(pre_img)
                if not self.primitives.enter_bullet_chain(
                    action,
                    deployed=self.state_store.deployed(),
                    scope_units=self._scope_units,
                ):
                    return False, None
                if cards_before is None or cards_before <= 0:
                    prim_before = getattr(self.primitives, "entry_cards_before", None)
                    if prim_before is not None and prim_before > 0:
                        cards_before = prim_before
                self.primitives.entry_cards_before = None

            self.state_store.set_phase("部署：找卡")
            picked_in_hand = False
            entry = self.primitives.bullet_entry_card_screen

            if self.primitives.entry_card_is_target and entry is not None:
                card = entry
                picked_in_hand = True
                self.primitives.entry_card_is_target = False
                if cards_before is None or cards_before <= 0:
                    cards_before = self._sample_card_count()
                cur_img = self.primitives.latest_bgr()
                if cur_img is not None and self.primitives.card_detector is not None:
                    pick_status, _pick_detail = self._locate_card_detail(
                        cur_img, unit, action, frame, save_miss=False
                    )
                    if pick_status == "blocked":
                        return False, None
            else:
                img = self.primitives.latest_bgr()
                if img is None or self.primitives.card_detector is None:
                    return False, None
                if cards_before is None or cards_before <= 0:
                    cards_before = self._sample_card_count(img)
                detail_status, detail = self._locate_card_detail(
                    img, unit, action, frame, save_miss=True
                )
                if detail_status in ("blocked", "miss"):
                    return False, None
                coords = _extract_detail_ratio(detail)
                if coords is not None:
                    ax, ay = coords
                else:
                    try:
                        ax, ay, _score = self.primitives.card_detector.locate_operator(
                            img, unit, scope_units=self._scope_units
                        )
                    except Exception as exc:
                        self.verifier.save_card_miss(img, frame, unit)
                        logger.warning("Card not found for %s: %r", unit, exc)
                        return False, None
                card = self.primitives.map_to_screen(ax, ay)
                geom = self.primitives.geometry(refresh=False)
                already_selected = bool(
                    entry is not None
                    and abs(card[0] - entry[0]) <= int(0.05 * geom.content_w)
                    and abs(card[1] - entry[1]) <= int(0.06 * geom.content_h)
                )
                if already_selected:
                    hybrid_sleep(0.05)
                else:
                    self.primitives.touch.click(*card)
                    hybrid_sleep(CARD_CLICK_WAIT)

            self.primitives.bullet_entry_card_screen = None
            self.state_store.set_selected_unit(unit)

            if self.primitives.bullet_state() is not True:
                if not self.primitives.enter_bullet_chain(
                    action,
                    deployed=self.state_store.deployed(),
                    scope_units=self._scope_units,
                ):
                    return False, None
                if self.verifier.target_card_present(
                    self.primitives.latest_bgr(), unit, scope_units=self._scope_units
                ) is True:
                    logger.warning("Re-entered bullet but target card %s still in bar; abort", unit)
                    self.primitives.exit_bullet_chain()
                    return False, None

            if not picked_in_hand and self.primitives.card_detector is not None:
                img2 = self.primitives.latest_bgr()
                if img2 is not None:
                    try:
                        ax, ay, _ = self.primitives.card_detector.locate_operator(
                            img2, unit, scope_units=self._scope_units
                        )
                        card = self.primitives.map_to_screen(ax, ay)
                    except Exception:
                        pass

            cur_before_drag = self.current_frame()
            if cur_before_drag > frame:
                logger.warning(
                    "Deploy target frame passed before drag: unit=%s target=%d current=%d",
                    unit,
                    frame,
                    cur_before_drag,
                )
                self.state_store.set_phase(
                    f"部署：已过目标帧（{cur_before_drag}>{frame}），取消拖拽"
                )
                self.primitives.exit_bullet_chain()
                return False, None

            tile = self.primitives.map_to_screen(*view_side)
            geom = self.primitives.geometry(refresh=False)
            drop = (tile[0], tile[1] + int(0.02 * geom.content_h))

            self.state_store.set_phase("部署：拖动中")
            drag_res = self.primitives.drag_card_to_tile(card, tile, drop_screen=drop)
            if drag_res == "f6":
                self._manual_hold()
                if self.current_frame() == frame:
                    continue
                return False, None
            if drag_res == "invalid":
                self.primitives.exit_bullet_chain()
                return False, None

            self.state_store.set_phase("部署：落点判定")
            hybrid_sleep(DROP_WAIT)

            if self.manual_pause_event.is_set():
                self.primitives.cancel_bullet_time()
                self._manual_hold()
                if self.current_frame() == frame:
                    continue
                return False, None

            self.state_store.set_phase("部署：调整方向")
            if action.dir:
                dir_res = self.primitives.drag_direction(tile, action.dir)
                if dir_res == "f6":
                    self.primitives.cancel_bullet_time()
                    self._manual_hold()
                    if self.current_frame() == frame:
                        continue
                    return False, None
                # 松手后干员落地、子弹时间结束；看到结束就往下走（以前固定睡 0.15 秒）。
                # 0.3 秒还没结束也照旧往下，由 settle_paused 处理，不加别的动作。
                self.primitives._wait_bullet(False, DIRECTION_EXIT_WAIT_S)
            else:
                hybrid_sleep(0.2)

            actual = self.current_frame()
            self.state_store.set_phase("部署：退出子弹时间")
            if not self.primitives.settle_paused():
                self.state_store.set_error("部署后退出子弹时间失败；已停止后续动作")
                self._stop_with_reason("bullet_exit_failed")
                return False, None

            seq = self._clock_snap().pkt_seq
            self.state_store.wait_clock_seq(seq + 1, timeout_s=0.15)

            self.state_store.set_phase("部署：确认卡已用掉")
            consumed = self.verifier.wait_target_card_consumed(
                self.primitives.latest_bgr,
                unit,
                cards_before=cards_before,
                scope_units=self._scope_units,
            )
            if not consumed:
                self.verifier.save_deploy_fail(
                    self.primitives.latest_bgr(),
                    frame,
                    unit,
                    drop,
                    self.primitives.geometry(refresh=False),
                )
                self.primitives.cancel_pending_deploy()
                return False, None

            self.state_store.add_deployed(
                DeployedUnit(
                    unit=unit,
                    alias=action.alias,
                    pos=action.pos,
                    tile_pos=tile_pos,
                    view_front=view_front,
                    view_side=view_side,
                    direction=action.dir,
                )
            )
            return True, actual

    # ---- Skill / Retreat Execution ----
    def _select_battlefield_view(
        self,
        view: tuple[float, float],
        target_frame: int,
    ) -> bool:
        if not self.primitives.is_paused():
            self.primitives.pause()

        modes: list[str] = ["direct"]
        for m in (self.primitives.select_pause_mode, "hold", "tap"):
            if m not in modes:
                modes.append(m)

        pt = self.primitives.map_to_screen(*view)
        for attempt in range(SELECT_RETRIES):
            for mode in modes:
                self._check_safety()
                self.primitives.select_while_paused(pt, pause_mode=mode)
                ok = self.primitives._wait_bullet(True, 0.3)
                if not ok and not self.primitives.is_paused():
                    self.primitives.pause()
                cur = self._settled_frame()
                if ok:
                    if cur > target_frame:
                        return False
                    return True
                if cur > target_frame:
                    return False
            if attempt == 0:
                self.primitives.enter_bullet_chain(
                    deployed=self.state_store.deployed(),
                    scope_units=self._scope_units,
                )
        return False

    def _skill_at_frame(
        self,
        action: AxisAction,
        frame: int,
        *,
        unit_panel_expr: str | None = None,
    ) -> tuple[bool, int | None, bool]:
        """Execute skill/retreat at `frame`. Returns `(ok, actual_frame, skipped)`."""
        _tile_pos, view_front, view_side = self._resolve_action_views(action)
        primary_view = view_front if view_front is not None else view_side
        if primary_view is None:
            what = "撤退" if action.kind == "retreat" else "技能"
            if action.unit and not action.pos:
                logger.warning(
                    "%s %s：%s 不在场上（之前没部署成功，或已经撤退），不执行",
                    what,
                    action.id,
                    action.unit,
                )
            else:
                logger.warning("%s %s：位置 %s 在地图上找不到，不执行", what, action.id, action.pos)
            return False, None, False

        deployed_snapshot = self.state_store.deployed()
        if not self.verifier.target_tile_check(
            action.unit,
            None,
            deployed=deployed_snapshot,
            target_view=primary_view,
        ):
            if self.primitives.bullet_state() is True:
                self.primitives.exit_bullet_chain()
            return False, None, False

        if self.primitives.bullet_state() is True:
            if not self.primitives.exit_bullet_chain():
                return False, None, False
        if self.primitives.is_running():
            self.primitives.pause(assume_running=True)

        self.state_store.set_phase(f"{action.kind}：选中干员")
        selected = self._select_battlefield_view(primary_view, frame)
        if (
            not selected
            and action.unit is None
            and view_side is not None
            and view_side != primary_view
        ):
            logger.info("Unnamed device front select failed; retrying with view_side")
            selected = self._select_battlefield_view(view_side, frame)

        if not selected:
            self.primitives.settle_paused()
            return False, None, False

        if self.current_frame() > frame:
            self.primitives.settle_paused()
            return False, None, False

        self.state_store.set_selected_unit(action.unit)

        # Stage 2 Unit-panel condition evaluation (e.g. hp_cur < 100):
        # MUST run synchronously AFTER selecting the unit, BEFORE pressing E/Q!
        fresh_ocr_name: str | None = None
        if unit_panel_expr:
            merged_ocr = self._sync_ocr_region("left")
            fresh_ocr_name = merged_ocr.name
            if not self.verifier.target_tile_check(
                action.unit,
                fresh_ocr_name,
                deployed=deployed_snapshot,
                target_view=primary_view,
            ):
                self.primitives.settle_paused()
                self.primitives.deselect_unit(deployed=deployed_snapshot)
                return False, None, False
            if not evaluate_condition(unit_panel_expr, self._build_condition_env(merged_ocr)):
                self.state_store.set_phase(f"{action.kind}：面板条件未满足，跳过")
                self.primitives.settle_paused()
                self.primitives.deselect_unit(deployed=deployed_snapshot)
                return False, None, True
        elif (
            action.kind == "retreat"
            and action.unit
            and not _is_token_unit(action.unit, self.primitives.card_detector)
            and self.ocr_service is not None
            and self.primitives.latest_bgr() is not None
        ):
            # Guard high-risk retreat against wrong-tile selection via lightweight left-panel OCR
            self.state_store.set_phase("撤退：核对面板名字")
            try:
                merged_ocr = self._sync_ocr_region("left", timeout=RETREAT_OCR_TIMEOUT_S)
            except Exception as exc:
                logger.debug("Retreat left-panel OCR guard skipped on error: %r", exc)
                merged_ocr = None

            ocr_name = (merged_ocr.name or "").strip() if merged_ocr is not None else ""
            if ocr_name:
                tile_ok = self.verifier.target_tile_check(
                    action.unit,
                    ocr_name,
                    self.primitives.card_detector,
                )
                if not tile_ok and not _is_ocr_truncation_match(
                    action.unit,
                    ocr_name,
                    self.primitives.card_detector,
                    alias=action.alias,
                ):
                    msg = (
                        f"撤退防误撤拦截：目标 {action.unit}，面板识别为 {ocr_name}，"
                        "已阻止按 Q 并收起面板"
                    )
                    logger.warning(msg)
                    self.state_store.set_phase("撤退：防误撤拦截，已取消")
                    self.event_bus.publish(
                        "retreat_guard_blocked",
                        action_id=action.id,
                        unit=action.unit,
                        ocr_name=ocr_name,
                        frame=frame,
                        message=msg,
                    )
                    self.primitives.settle_paused()
                    self.primitives.deselect_unit(deployed=deployed_snapshot)
                    return False, None, False

        vk = RETREAT_KEY if action.kind == "retreat" else SKILL_KEY
        label = "撤退 Q" if action.kind == "retreat" else "技能 E"
        self.state_store.set_phase(f"{action.kind}：按键 {'Q' if action.kind == 'retreat' else 'E'}")
        ok = self.primitives.send_action_key(vk, label=label)
        actual = self.current_frame()

        self.state_store.set_phase(f"{action.kind}：收尾")
        if self.primitives.bullet_state() is True:
            self.primitives.settle_paused()
        elif self.primitives.is_running():
            self.primitives.pause(assume_running=True)

        hybrid_sleep(ACTION_SETTLE_S)
        self.primitives.deselect_unit(deployed=self.state_store.deployed())

        if ok and action.kind == "retreat" and action.unit:
            self.state_store.remove_deployed(action.unit.strip())
        return ok, (actual if ok else None), False

    # ---- Pause Action Execution ----
    def _pause_at_frame(self, action: AxisAction, frame: int) -> tuple[bool, int | None]:
        if self.primitives.bullet_state() is True:
            if not self.primitives.exit_bullet_chain():
                return False, None
        if self.primitives.is_running():
            self.primitives.pause(assume_running=True)
        cur = self.current_frame()
        if cur != frame or self.primitives.bullet_state() is True:
            return False, None

        self.state_store.set_phase("暂停操作：等待手动恢复")
        self.event_bus.publish("pause_action_waiting", action_id=action.id, frame=cur)
        self._pause_action_resume_event.clear()
        self._manual_resume_wait = True
        try:
            while True:
                self._check_safety()
                if self.primitives.is_running():
                    break
                if self._pause_action_resume_event.is_set():
                    self._pause_action_resume_event.clear()
                    if self.hwnd > 0 and not self._is_foreground(self.hwnd):
                        self._focus_window(self.hwnd)
                    self.primitives.resume()
                    break
                if self.manual_pause_event.is_set():
                    self._manual_hold()
                    self._check_safety()
                    self.primitives.resume()
                    break
                hybrid_sleep(0.02)
        finally:
            self._manual_resume_wait = False
            self._pause_action_resume_event.clear()
        self.primitives.paused = False
        self.primitives.park_cursor()
        return True, frame

    # ---- Single Attempt Dispatch ----
    def _attempt_action(
        self, action: AxisAction, target_frame: int
    ) -> tuple[bool, int | None, bool]:
        self.state_store.set_current_action(action.id)
        self.state_store.set_selected_unit(None)
        self.state_store.set_action_result(
            ActionRuntimeResult(action_id=action.id, status="running", actual_frame=None)
        )
        self.event_bus.publish(
            "action_start",
            action_id=action.id,
            action_kind=action.kind,
            target_frame=target_frame,
        )

        try:
            if not self._prepare_to_frame(action, target_frame):
                self.primitives.settle_paused()
                return False, None, False

            analysis = analyze_condition(action.when)
            if analysis.needs_right_ocr:
                self._sync_ocr_region("right")

            if analysis.stage == "pre_select":
                if not evaluate_condition(action.when, self._build_condition_env()):
                    self.state_store.set_phase(f"{action.kind}：条件未满足，跳过")
                    self.primitives.settle_paused()
                    return False, None, True

            if analysis.stage == "unit_panel" and action.kind not in ("skill", "retreat"):
                self._sync_ocr_region("left")
                if not evaluate_condition(action.when, self._build_condition_env()):
                    self.primitives.settle_paused()
                    return False, None, True

            if action.kind == "deploy":
                ok, actual = self._deploy_at_frame(action, target_frame)
                skipped = False
            elif action.kind in ("skill", "retreat"):
                unit_expr = action.when if analysis.stage == "unit_panel" else None
                ok, actual, skipped = self._skill_at_frame(
                    action, target_frame, unit_panel_expr=unit_expr
                )
            elif action.kind == "pause":
                ok, actual = self._pause_at_frame(action, target_frame)
                skipped = False
            else:
                ok, actual, skipped = False, None, False

            if not ok and not skipped:
                if not self.primitives.settle_paused() and not self.stop_event.is_set():
                    self.state_store.set_error("动作失败后退出子弹时间失败；已停止后续动作")
                    self._stop_with_reason("bullet_exit_failed")
            return ok, actual, skipped
        except StopRequested:
            raise
        except Exception as exc:
            msg = f"动作 {action.id} ({action.kind}) 执行异常：{exc}"
            logger.exception(msg)
            self.state_store.set_error(msg)
            self.primitives.settle_paused()
            return False, None, False
        finally:
            self.state_store.set_current_action(None)
            self.state_store.set_selected_unit(None)

    def _record_result(
        self,
        action: AxisAction,
        status: str,
        actual_frame: int | None,
        note: str = "",
    ) -> None:
        res = ActionRuntimeResult(
            action_id=action.id,
            status=status,
            actual_frame=actual_frame,
            note=note,
        )
        with self._doc_lock:
            self._done_ids.add(action.id)
            self._pending = [a for a in self._pending if a.id != action.id]
        if status == "ok":
            self._prev_ok = True
        elif status == "failed":
            self._prev_ok = False
        self.state_store.set_action_result(res)
        self.event_bus.publish(
            "action_done",
            action_id=action.id,
            status=status,
            actual_frame=actual_frame,
            note=note,
        )

    # ---- Main Execution Loop ----
    def _has_active_work_locked(self) -> bool:
        return any(a.enabled for a in self._pending) or (
            self._rate_last is not None and not self._rate_events_done()
        )

    def run(
        self,
        *,
        start_frame: int | None = None,
        stay_alive_on_complete: bool = False,
    ) -> dict[str, ActionRuntimeResult]:
        """Execute axis actions sequentially by frame, respecting all safety invariants."""
        self.exit_reason = None
        self.doc.ensure_unique_ids()
        initial_cur = int(start_frame) if start_frame is not None else self.current_frame()
        self._max_frame_seen = initial_cur
        self._battle_seen = bool(self._clock_snap().in_battle)
        self._prev_ok = True

        rebuilt = rebuild_deployed_stack(
            self.doc.actions,
            initial_cur,
            projector=self.projector,
            existing=self.state_store.deployed(),
        )
        self.state_store.set_deployed(rebuilt)
        self.state_store.reset_results()
        self.state_store.set_error("")

        with self._doc_lock:
            self._done_ids.clear()
            self._skipped_ids.clear()
            self._attempted.clear()
            self._pending = []
            for action in self.doc.actions:
                if action.kind in ("noop", "rate"):
                    continue
                if action.end_frame < initial_cur:
                    self._done_ids.add(action.id)
                    continue
                self._pending.append(action)
            self._configure_rate_events_locked(initial_cur)

        self._running = True
        self.state_store.set_phase("运行中")
        self.event_bus.publish("run_started", start_frame=initial_cur)
        stopped = False

        try:
            while True:
                while True:
                    self._check_safety()
                    self._check_abandon()  # 两个动作之间
                    if self.manual_pause_event.is_set():
                        self._manual_hold()
                        self._check_safety()

                    cur = self.current_frame()
                    self.primitives.geometry(refresh=True)

                    with self._doc_lock:
                        expired = [a for a in self._pending if cur > a.end_frame]
                    for action in expired:
                        if action.id in self._skipped_ids:
                            self._record_result(action, "skipped", None, "条件未满足")
                        elif action.enabled:
                            self._record_result(
                                action, "failed", None, f"已过帧：目标 {action.frame}，当前 {cur}"
                            )
                        else:
                            with self._doc_lock:
                                self._done_ids.add(action.id)
                                self._pending = [a for a in self._pending if a.id != action.id]

                    with self._doc_lock:
                        enabled_pending = [a for a in self._pending if a.enabled]
                        if not enabled_pending:
                            if self._rate_last is None or self._rate_events_done() or cur > self._rate_last:
                                break
                            wait_rate = True
                        else:
                            wait_rate = False

                    if wait_rate:
                        hybrid_sleep(0.01)
                        continue

                    due = [
                        (order, a)
                        for order, a in enumerate(enabled_pending)
                        if a.frame <= cur <= a.end_frame
                        and cur not in self._attempted.get(a.id, set())
                    ]
                    due.sort(key=lambda item: (item[1].frame, item[0]))

                    if due:
                        _, action = due[0]
                        target = cur
                    else:
                        cands: list[tuple[int, int, int, AxisAction]] = []
                        for order, a in enumerate(enabled_pending):
                            t = max(cur + 1, a.frame)
                            tried = self._attempted.get(a.id, set())
                            while t in tried and t <= a.end_frame:
                                t += 1
                            if t <= a.end_frame:
                                cands.append((t, a.frame, order, a))
                        if not cands:
                            break
                        cands.sort(key=lambda item: (item[0], item[1], item[2]))
                        target, _, _, action = cands[0]

                    self._attempted.setdefault(action.id, set()).add(target)
                    ok, actual, skipped = self._attempt_action(action, target)

                    if skipped:
                        self._skipped_ids.add(action.id)
                        if target >= action.end_frame:
                            self._record_result(action, "skipped", None, "条件未满足")
                        continue

                    if ok:
                        self._record_result(action, "ok", actual, "成功")
                    elif target >= action.end_frame:
                        self._record_result(action, "failed", None, "执行失败")

                # Axis batch completed
                if self.manual_pause_event.is_set():
                    self.state_store.set_manual_paused(True)
                    self.state_store.set_phase("轴完成")
                    self.event_bus.publish("run_finished", frame=self.current_frame())
                    if not stay_alive_on_complete:
                        break
                elif self.doc.settings.end_pause:
                    if self.primitives.is_running():
                        self.primitives.pause()
                    if self.end_pause_ends_run:
                        self._stop_with_reason("end_pause")
                        self.state_store.set_phase("轴完成")
                        self.event_bus.publish("run_finished", frame=self.current_frame())
                        break
                    if stay_alive_on_complete:
                        # Lock end-of-axis stay-alive wait behind manual_pause so WebUI
                        # auto-save hot_update_axis() never fires half-edited actions early.
                        self.manual_pause_event.set()
                        self.state_store.set_manual_paused(True)
                    self.state_store.set_phase("轴完成")
                    self.event_bus.publish("run_finished", frame=self.current_frame())
                else:
                    self.state_store.set_phase("轴完成")
                    self.event_bus.publish("run_finished", frame=self.current_frame())
                    self.primitives.resume()
                    if not stay_alive_on_complete:
                        break

                if not stay_alive_on_complete:
                    break

                # Invariant #2: keep session alive for F5 append + F6 hot-edit continuation
                resumed_work = False
                while not self.stop_event.is_set():
                    self._check_safety()
                    self._check_abandon()
                    if self.manual_pause_event.is_set():
                        self._manual_hold(phase="轴完成", resume_phase="轴完成")
                        self._check_safety()
                    with self._doc_lock:
                        if self._has_active_work_locked():
                            resumed_work = True
                            break
                    hybrid_sleep(0.05)

                if not resumed_work:
                    break
                self.state_store.set_phase("运行中")

            # 轴做完后的等待循环遇到停止标志会直接跳出来，不抛 StopRequested
            if self.exit_reason is None:
                self.exit_reason = "user_stop" if self.stop_event.is_set() else "finished"
        except StopRequested:
            stopped = True
            if self.exit_reason is None:
                self.exit_reason = "user_stop"
        except Exception:
            self.exit_reason = "error"
            raise
        finally:
            self._running = False
            logger.info("退出原因：%s", EXIT_REASON_TEXT.get(self.exit_reason or "", "异常"))
            if stopped:
                self.manual_pause_event.clear()
                self.state_store.set_manual_paused(False)
                self.state_store.set_phase("已停止")
                # Invariant #9: never steal foreground focus when stopped from background
                # 放弃这一把：接着要按 V 调出放弃确认框，不去按暂停
                skip_pause = self.exit_reason == "abandon" or (
                    self.leave_battle_is_normal and self.exit_reason == "out_of_battle"
                )
                if (
                    not skip_pause
                    and self.primitives.is_running()
                    and (self.hwnd <= 0 or self._is_foreground(self.hwnd))
                ):
                    self.primitives.pause(assume_running=True)
                self.event_bus.publish("run_stopped", frame=self.current_frame())

        return dict(self.state_store.snapshot().results)
