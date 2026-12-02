"""Clock protocol contracts for WAA v2.

All frame clock implementations (CostBarClock, LogicIconClock, HybridClock)
conform to `FrameClock`; rate-event-capable clocks additionally implement
`RateAwareClock`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from waa.domain.axis import RateEvent
from waa.domain.state import ClockSnapshot, HudSnapshot, RoiTick


@runtime_checkable
class FrameClock(Protocol):
    """Unified interface for battle logical-frame clocks."""

    def on_tick(self, tick: RoiTick, hud: HudSnapshot) -> ClockSnapshot:
        """Consume one ordered Channel-A tick and its HUD snapshot."""
        ...

    def snapshot(self) -> ClockSnapshot:
        """Return the latest immutable clock snapshot (thread-safe)."""
        ...

    def arm(self, frame: int = 0) -> None:
        """Arm the clock to begin counting from ``frame``."""
        ...

    def start_battle(self) -> None:
        """看到开局帧 S：这一刻就是第 0 帧，费用条相位也从 0 起算。"""
        ...

    def resync(self) -> None:
        """Re-anchor internal phase/timing while preserving the current frame."""
        ...

    def advance_blind(self, frames: int = 1) -> int:
        """Advance the frame model by ``frames`` when visuals are static."""
        ...

    def wait_settled(self, min_seq: int, timeout_s: float = 0.5) -> ClockSnapshot:
        """Block until a tick with ``pkt_seq >= min_seq`` is processed or timeout elapses."""
        ...


@runtime_checkable
class RateAwareClock(FrameClock, Protocol):
    """FrameClock extended with scheduled DP-regeneration rate events."""

    def set_rate_events(self, events: list[RateEvent]) -> None:
        """Replace scheduled frame-triggered DP rate events and reset override to default."""
        ...

    def rate_events_done(self) -> bool:
        """Return True when all scheduled rate events have been applied."""
        ...

    def set_rate_callback(self, cb: Callable[[RateEvent], None] | None) -> None:
        """Register (or clear) a callback invoked when an action-bound RateEvent fires."""
        ...
