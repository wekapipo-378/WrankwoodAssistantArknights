"""Thread-safe runtime state store for battle HUD, clock, OCR, deployment stack, and results."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, is_dataclass
from typing import Any

from waa.domain.state import (
    ActionRuntimeResult,
    BattleState,
    ClockSnapshot,
    DeployedUnit,
    HudSnapshot,
    OcrSnapshot,
)


def _default_hud() -> HudSnapshot:
    return HudSnapshot(
        pkt_seq=0,
        sample_ts=0.0,
        running=None,
        pause_drawn=False,
        speed_m=1.0,
        bullet=False,
        speed_drawn=False,
        start_screen=False,
    )


def _default_clock() -> ClockSnapshot:
    return ClockSnapshot(
        pkt_seq=0,
        sample_ts=0.0,
        frame=0,
    )


def _to_json_ready(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return _to_json_ready(asdict(value))
    if isinstance(value, dict):
        return {str(k): _to_json_ready(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_ready(v) for v in value]
    return value


class BattleStateStore:
    """Thread-safe container holding the latest immutable ``BattleState`` components."""

    def __init__(self, *, initial_phase: str = "idle") -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._phase: str = str(initial_phase)
        self._hud: HudSnapshot = _default_hud()
        self._clock: ClockSnapshot = _default_clock()
        self._ocr: OcrSnapshot = OcrSnapshot()
        self._deployed: list[DeployedUnit] = []
        self._selected_unit: str | None = None
        self._current_action_id: str | None = None
        self._results: dict[str, ActionRuntimeResult] = {}
        self._error: str = ""
        self._manual_paused: bool = False
        self._phase_listener: Callable[[str], None] | None = None

    # ---- Atomic mutations ----
    def update_tick(self, hud: HudSnapshot, clock: ClockSnapshot) -> None:
        """Atomically commit a new HUD + clock tick and wake any ``wait_clock_seq`` waiters."""
        with self._cond:
            self._hud = hud
            self._clock = clock
            self._cond.notify_all()

    def update_ocr(self, ocr: OcrSnapshot) -> None:
        with self._lock:
            self._ocr = ocr

    def set_phase_listener(self, listener: Callable[[str], None] | None) -> None:
        """阶段（现在做哪一步）变了就通知一次，运行记录靠它量每一步花了多久。"""
        with self._lock:
            self._phase_listener = listener

    def set_phase(self, phase: str) -> None:
        text = str(phase)
        with self._lock:
            changed = text != self._phase
            self._phase = text
            listener = self._phase_listener
        if changed and listener is not None:
            try:
                listener(text)
            except Exception:  # 记录失败不能影响打轴
                pass

    def set_selected_unit(self, unit: str | None) -> None:
        with self._lock:
            self._selected_unit = None if unit is None else str(unit)

    def set_current_action(self, action_id: str | None) -> None:
        with self._lock:
            self._current_action_id = None if action_id is None else str(action_id)

    def set_action_result(self, result: ActionRuntimeResult) -> None:
        with self._lock:
            self._results[result.action_id] = result

    def set_error(self, msg: str) -> None:
        with self._lock:
            self._error = str(msg or "")

    def set_manual_paused(self, paused: bool) -> None:
        with self._lock:
            self._manual_paused = bool(paused)

    def set_deployed(self, units: Sequence[DeployedUnit]) -> None:
        with self._lock:
            self._deployed = list(units)

    def add_deployed(self, unit: DeployedUnit) -> None:
        """Push ``unit`` onto the deployed stack, replacing any older record for the same name."""
        with self._lock:
            self._deployed = [u for u in self._deployed if u.unit != unit.unit]
            self._deployed.append(unit)

    def remove_deployed(self, unit_name: str) -> bool:
        """Remove ``unit_name`` from the deployed stack; returns True if at least one removed."""
        with self._lock:
            before = len(self._deployed)
            self._deployed = [u for u in self._deployed if u.unit != unit_name]
            return len(self._deployed) < before

    def reset_results(self) -> None:
        with self._lock:
            self._results.clear()

    # ---- Readers & synchronization ----
    def snapshot(self) -> BattleState:
        with self._lock:
            return BattleState(
                phase=self._phase,
                clock=self._clock,
                hud=self._hud,
                ocr=self._ocr,
                deployed=tuple(self._deployed),
                selected_unit=self._selected_unit,
                current_action_id=self._current_action_id,
                results=dict(self._results),
                error=self._error,
                manual_paused=self._manual_paused,
            )

    def clock(self) -> ClockSnapshot:
        with self._lock:
            return self._clock

    def hud(self) -> HudSnapshot:
        with self._lock:
            return self._hud

    def ocr(self) -> OcrSnapshot:
        with self._lock:
            return self._ocr

    def deployed(self) -> tuple[DeployedUnit, ...]:
        with self._lock:
            return tuple(self._deployed)

    def wait_clock_seq(self, min_seq: int, timeout_s: float = 0.5) -> ClockSnapshot:
        """Block until ``clock.pkt_seq >= min_seq`` or ``timeout_s`` elapses."""
        target = int(min_seq)
        timeout = max(0.0, float(timeout_s))
        with self._cond:
            if self._clock.pkt_seq >= target or timeout <= 0.0:
                return self._clock
            deadline = time.perf_counter() + timeout
            while self._clock.pkt_seq < target:
                remaining = deadline - time.perf_counter()
                if remaining <= 0.0:
                    break
                self._cond.wait(timeout=remaining)
            return self._clock

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot dictionary for FastAPI / WebSocket."""
        return _to_json_ready(self.snapshot())
