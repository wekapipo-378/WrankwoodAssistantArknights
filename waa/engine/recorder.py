"""Automatic gameplay axis recorder (`AxisRecorder`).

Translates passive low-level mouse & keyboard input (`RawInputEvent`) together with
the current `ViewportGeometry`, `CardDetector`, `MapProjector`, `BattleStateStore`,
and `OcrService` into structured `AxisAction` entries:
- Two-stage deployment gesture: card-bar press -> drag to map tile (`side=True`)
  -> orientation swipe (`atan2`) -> `deploy` action; right-click / ESC / top-cancel
  aborts cleanly back to `IDLE`.
- Unit skill (`E`) and retreat (`Q`): map click (`side=False`) selects context
  (resolved via internal `deployed_map`, `state_store.deployed`, or `ocr.name`),
  then `E` emits `skill` and `Q` emits `retreat` while updating `deployed_map`.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from typing import Literal

import numpy as np

from waa.domain.axis import AxisAction, Direction
from waa.domain.geometry import ViewportGeometry
from waa.perception.card_detector import CardDetector
from waa.perception.map_projector import MapProjector
from waa.perception.ocr_service import OcrService
from waa.platform.input_listener import (
    VK_E,
    VK_ESC,
    VK_Q,
    LowLevelInputListener,
    RawInputEvent,
)

from .state_store import BattleStateStore

logger = logging.getLogger("waa.engine.recorder")

RecorderState = Literal["IDLE", "DRAGGING_CARD", "AWAITING_ORIENT"]

DRAG_MIN_PX: float = 24.0
CARD_BAR_HEIGHT_RATIO: float = 0.22
TOP_CANCEL_X0: float = 0.56
TOP_CANCEL_X1: float = 0.72
TOP_CANCEL_Y1: float = 0.10


def _is_card_bar(ry: float, geom: ViewportGeometry) -> bool:
    return ry >= 1.0 - CARD_BAR_HEIGHT_RATIO * geom.vscale


def _is_top_cancel(rx: float, ry: float) -> bool:
    return TOP_CANCEL_X0 <= rx <= TOP_CANCEL_X1 and ry <= TOP_CANCEL_Y1


def _swipe_direction(dx: float, dy: float) -> Direction:
    angle = math.atan2(dy, dx)
    if -math.pi / 4.0 <= angle < math.pi / 4.0:
        return "right"
    if math.pi / 4.0 <= angle < 3.0 * math.pi / 4.0:
        return "down"
    if -3.0 * math.pi / 4.0 <= angle < -math.pi / 4.0:
        return "up"
    return "left"


class AxisRecorder:
    """State-machine recorder that turns raw player mouse/key input into `AxisAction`s."""

    def __init__(
        self,
        state_store: BattleStateStore,
        get_frame_fn: Callable[[], np.ndarray | None],
        get_geom_fn: Callable[[], ViewportGeometry | None],
        card_detector: CardDetector,
        projector_fn: Callable[[], MapProjector | None],
        ocr_service: OcrService | None,
        on_action: Callable[[AxisAction], None],
        listener: LowLevelInputListener | None = None,
        scope_units_fn: Callable[[], list[str] | None] | None = None,
    ) -> None:
        self._state_store = state_store
        self._get_frame_fn = get_frame_fn
        self._get_geom_fn = get_geom_fn
        self._card_detector = card_detector
        self._projector_fn = projector_fn
        self._ocr_service = ocr_service
        self._on_action = on_action
        self._listener = listener
        self._owns_listener = listener is None
        self._scope_units_fn = scope_units_fn

        self._lock = threading.RLock()
        self._recording: bool = False
        self._recorded_count: int = 0
        self._state: RecorderState = "IDLE"

        # Pending deploy gesture state
        self._drag_start_px: tuple[int, int] | None = None
        self._pending_unit: str | None = None
        self._pending_pos: str | None = None
        self._orient_down_px: tuple[int, int] | None = None

        # IDLE click & unit selection context
        self._idle_down_px: tuple[int, int] | None = None
        self._selected_pos: str | None = None
        self._selected_unit: str | None = None

        # Internal map of deployed tile -> unit name
        self._deployed_map: dict[str, str] = {}

    @property
    def recording(self) -> bool:
        with self._lock:
            return self._recording

    @property
    def recorded_count(self) -> int:
        with self._lock:
            return self._recorded_count

    @property
    def state(self) -> RecorderState:
        with self._lock:
            return self._state

    @property
    def deployed_map(self) -> dict[str, str]:
        with self._lock:
            return dict(self._deployed_map)

    def start(self) -> None:
        """Start recording session and attach/start the low-level input listener."""
        with self._lock:
            if self._recording:
                return
            self._recording = True
            self._recorded_count = 0
            self._reset_gesture_locked()
            self._selected_pos = None
            self._selected_unit = None
            self._idle_down_px = None
            self._deployed_map = {}
            for dep in self._state_store.deployed():
                if dep.pos and dep.unit:
                    self._deployed_map[dep.pos] = dep.unit

            listener = self._listener
            if listener is None:
                listener = LowLevelInputListener(on_event=self._on_listener_event)
                self._listener = listener
                self._owns_listener = True
            else:
                listener.set_callback(self._on_listener_event)

        try:
            listener.start()
        except Exception:
            with self._lock:
                self._recording = False
            raise

    def stop(self) -> None:
        """Stop recording session and release/stop the low-level input listener."""
        with self._lock:
            was_recording = self._recording
            self._recording = False
            self._reset_gesture_locked()
            self._selected_pos = None
            self._selected_unit = None
            self._idle_down_px = None
            listener = self._listener
            owns = self._owns_listener

        if listener is not None:
            if not owns:
                listener.set_callback(None)
            if was_recording or listener.running:
                try:
                    listener.stop()
                except Exception:
                    logger.debug("LowLevelInputListener stop failed", exc_info=True)
            if owns:
                with self._lock:
                    if self._listener is listener:
                        self._listener = None

    def _on_listener_event(self, evt: RawInputEvent) -> None:
        with self._lock:
            if not self._recording:
                return
        self.process_event(evt)

    def _reset_gesture_locked(self) -> None:
        self._state = "IDLE"
        self._drag_start_px = None
        self._pending_unit = None
        self._pending_pos = None
        self._orient_down_px = None

    def _screen_to_ratio(self, x: int, y: int) -> tuple[float, float, ViewportGeometry] | None:
        geom = self._get_geom_fn()
        if geom is None or geom.content_w <= 0 or geom.content_h <= 0:
            return None
        cx = int(x) - (geom.client_left + geom.content_x)
        cy = int(y) - (geom.client_top + geom.content_y)
        if cx < 0 or cy < 0 or cx >= geom.content_w or cy >= geom.content_h:
            return None
        return (cx / float(geom.content_w), cy / float(geom.content_h), geom)

    def _current_ocr_name(self) -> str | None:
        snap_name = self._state_store.ocr().name
        if snap_name and str(snap_name).strip():
            return str(snap_name).strip()
        if self._ocr_service is not None:
            try:
                latest_name = self._ocr_service.latest().name
                if latest_name and str(latest_name).strip():
                    return str(latest_name).strip()
            except Exception:
                logger.debug("OcrService.latest() failed", exc_info=True)
        return None

    def _lookup_unit_at_pos(self, pos: str | None) -> str | None:
        if pos:
            unit = self._deployed_map.get(pos)
            if unit:
                return unit
            deployed = self._state_store.snapshot().deployed
            for dep in reversed(deployed):
                if dep.pos == pos and dep.unit:
                    return dep.unit
        return self._current_ocr_name()

    def _identify_card(self, rx: float, ry: float) -> str | None:
        frame = self._get_frame_fn()
        if frame is None or getattr(frame, "size", 0) == 0:
            return None
        scope = self._scope_units_fn() if self._scope_units_fn is not None else None
        try:
            return self._card_detector.identify_card_at(frame, rx, ry, scope_units=scope)
        except Exception:
            logger.debug("CardDetector.identify_card_at failed", exc_info=True)
            return None

    def _nearest_tile(self, rx: float, ry: float, *, side: bool) -> str | None:
        proj = self._projector_fn()
        if proj is None:
            return None
        hit = proj.nearest_pos(rx, ry, side=side)
        return hit[0] if hit is not None else None

    def _emit(self, action: AxisAction) -> AxisAction:
        try:
            self._on_action(action)
        except Exception:
            logger.exception("on_action callback failed for recorded action %s", action.id)
        return action

    def process_event(self, evt: RawInputEvent) -> AxisAction | None:
        """Process a single `RawInputEvent` synchronously (returns emitted `AxisAction` or None)."""
        emitted: AxisAction | None = None

        if evt.kind == "key_down":
            with self._lock:
                emitted = self._handle_key_down_locked(evt.vk)
            return self._emit(emitted) if emitted is not None else None

        mapped = self._screen_to_ratio(evt.x, evt.y)
        if mapped is None:
            # Clicks outside the game content viewport are strictly ignored
            return None
        rx, ry, geom = mapped

        if evt.kind == "rbutton_down":
            with self._lock:
                if self._state in ("DRAGGING_CARD", "AWAITING_ORIENT"):
                    self._reset_gesture_locked()
                else:
                    self._idle_down_px = None
                    self._selected_pos = None
                    self._selected_unit = None
            return None

        if evt.kind == "lbutton_down":
            if self._state == "IDLE" and _is_card_bar(ry, geom):
                # Identify card outside the state lock so OpenCV matching never stalls readers
                unit = self._identify_card(rx, ry)
                with self._lock:
                    if self._state == "IDLE":
                        self._state = "DRAGGING_CARD"
                        self._drag_start_px = (int(evt.x), int(evt.y))
                        self._pending_unit = unit
                        self._pending_pos = None
                        self._orient_down_px = None
                        self._idle_down_px = None
                        self._selected_pos = None
                        self._selected_unit = None
                return None

            with self._lock:
                self._handle_lbutton_down_locked(evt.x, evt.y, rx, ry, geom)
            return None

        if evt.kind == "lbutton_up":
            with self._lock:
                emitted = self._handle_lbutton_up_locked(evt.x, evt.y, rx, ry, geom)
            return self._emit(emitted) if emitted is not None else None

        return None

    def _handle_key_down_locked(self, vk: int) -> AxisAction | None:
        code = int(vk)
        if code == VK_ESC:
            if self._state in ("DRAGGING_CARD", "AWAITING_ORIENT"):
                self._reset_gesture_locked()
            else:
                self._idle_down_px = None
                self._selected_pos = None
                self._selected_unit = None
            return None

        if self._state != "IDLE":
            return None

        if code == VK_E:
            unit = self._selected_unit or self._current_ocr_name()
            pos = self._selected_pos
            if not unit and not pos:
                return None
            frame = max(0, int(self._state_store.clock().frame))
            action = AxisAction(frame=frame, kind="skill", unit=unit, pos=pos)
            self._selected_pos = None
            self._selected_unit = None
            self._recorded_count += 1
            return action

        if code == VK_Q:
            unit = self._selected_unit or self._current_ocr_name()
            pos = self._selected_pos
            if not unit and not pos:
                return None
            frame = max(0, int(self._state_store.clock().frame))
            action = AxisAction(frame=frame, kind="retreat", unit=unit, pos=pos)
            if pos and pos in self._deployed_map:
                self._deployed_map.pop(pos, None)
            elif unit:
                stale_keys = [k for k, v in self._deployed_map.items() if v == unit]
                for k in stale_keys:
                    self._deployed_map.pop(k, None)
            self._selected_pos = None
            self._selected_unit = None
            self._recorded_count += 1
            return action

        return None

    def _handle_lbutton_down_locked(
        self,
        x: int,
        y: int,
        rx: float,
        ry: float,
        geom: ViewportGeometry,
    ) -> None:
        if self._state == "IDLE":
            if not _is_card_bar(ry, geom):
                self._idle_down_px = (int(x), int(y))
            return

        if self._state == "DRAGGING_CARD":
            if _is_top_cancel(rx, ry):
                self._reset_gesture_locked()
            return

        if self._state == "AWAITING_ORIENT":
            if _is_top_cancel(rx, ry):
                self._reset_gesture_locked()
            else:
                self._orient_down_px = (int(x), int(y))
            return

    def _handle_lbutton_up_locked(
        self,
        x: int,
        y: int,
        rx: float,
        ry: float,
        geom: ViewportGeometry,
    ) -> AxisAction | None:
        if self._state == "DRAGGING_CARD":
            start_px = self._drag_start_px
            if _is_top_cancel(rx, ry) or start_px is None:
                self._reset_gesture_locked()
                return None
            dist_px = math.hypot(int(x) - start_px[0], int(y) - start_px[1])
            if dist_px < DRAG_MIN_PX or _is_card_bar(ry, geom):
                self._reset_gesture_locked()
                return None
            self._pending_pos = self._nearest_tile(rx, ry, side=True)
            self._state = "AWAITING_ORIENT"
            self._orient_down_px = None
            return None

        if self._state == "AWAITING_ORIENT":
            if _is_top_cancel(rx, ry):
                self._reset_gesture_locked()
                return None
            orient_start = self._orient_down_px
            self._orient_down_px = None
            if orient_start is None:
                return None
            dx = float(int(x) - orient_start[0])
            dy = float(int(y) - orient_start[1])
            if math.hypot(dx, dy) < DRAG_MIN_PX:
                return None

            direction = _swipe_direction(dx, dy)
            frame = max(0, int(self._state_store.clock().frame))
            unit = self._pending_unit
            pos = self._pending_pos
            action = AxisAction(
                frame=frame,
                kind="deploy",
                unit=unit,
                pos=pos,
                dir=direction,
            )
            if pos and unit:
                self._deployed_map[pos] = unit
            self._recorded_count += 1
            self._reset_gesture_locked()
            return action

        # IDLE state: map click selects deployed operator context for E / Q
        down_px = self._idle_down_px
        self._idle_down_px = None
        if down_px is None or _is_card_bar(ry, geom):
            return None
        if _is_top_cancel(rx, ry):
            self._selected_pos = None
            self._selected_unit = None
            return None
        if math.hypot(int(x) - down_px[0], int(y) - down_px[1]) >= DRAG_MIN_PX:
            return None

        pos = self._nearest_tile(rx, ry, side=False)
        unit = self._lookup_unit_at_pos(pos)
        self._selected_pos = pos
        self._selected_unit = unit
        return None
