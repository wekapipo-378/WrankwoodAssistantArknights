"""Shared battle entry/exit lifecycle tracker for all frame clocks.

Preserves Regression Invariant #3:
- Confirm real `in_battle` before tracking leave-battle duration.
- Transient HUD loss (< 3.0s) triggers `should_resync=True` (frame preserved).
- Extended HUD loss (>= 3.0s) followed by re-entry triggers `should_arm_zero=True`.
- Sustained `bar_width == 0` for >= 2.0s while actively running in battle raises
  `zero_width_warn=True`.
"""

from __future__ import annotations

from dataclasses import dataclass

from waa.domain.state import HudSnapshot

OUT_OF_BATTLE_FRAMES = 30
RESET_AFTER_OUT_OF_BATTLE_S = 3.0
ZERO_WIDTH_WARN_S = 2.0

# Minimum elapsed duration (seconds) of continuous missing HUD/bar before a
# frame-rate-independent leave-battle transition is declared (matches 30 frames @ 60fps).
_OUT_OF_BATTLE_MIN_S = 0.5


@dataclass(frozen=True)
class LifecycleUpdate:
    """Result of evaluating one tick against the battle lifecycle state machine."""

    in_battle: bool
    out_of_battle_s: float
    should_arm_zero: bool
    should_resync: bool
    zero_width_warn: bool


class BattleLifecycleTracker:
    """Tracks whether the game is in battle, leave duration, and zero-width anomalies."""

    def __init__(
        self,
        *,
        require_hud: bool = True,
        out_of_battle_frames: int = OUT_OF_BATTLE_FRAMES,
        reset_after_out_of_battle_s: float = RESET_AFTER_OUT_OF_BATTLE_S,
        zero_width_warn_s: float = ZERO_WIDTH_WARN_S,
    ) -> None:
        self.require_hud = bool(require_hud)
        self.out_of_battle_frames = max(1, int(out_of_battle_frames))
        self.reset_after_out_of_battle_s = max(0.0, float(reset_after_out_of_battle_s))
        self.zero_width_warn_s = max(0.0, float(zero_width_warn_s))

        self._ever_in_battle: bool = False
        self._in_battle: bool = False
        self._out_of_battle: bool = False
        self._out_of_battle_frames: int = 0
        self._lost_since: float | None = None
        self._out_of_battle_since: float = 0.0
        self._zero_width_since: float | None = None

    @property
    def in_battle(self) -> bool:
        return self._in_battle

    @property
    def ever_in_battle(self) -> bool:
        return self._ever_in_battle

    @property
    def out_of_battle(self) -> bool:
        return self._out_of_battle

    def reset(self) -> None:
        """Reset lifecycle state for a fresh stage or explicit arm."""
        self._ever_in_battle = False
        self._in_battle = False
        self._out_of_battle = False
        self._out_of_battle_frames = 0
        self._lost_since = None
        self._out_of_battle_since = 0.0
        self._zero_width_since = None

    def update(
        self,
        hud: HudSnapshot,
        bar_visible: bool,
        bar_has_detail: bool,
        bar_width: int | None,
        now_s: float,
        *,
        armed: bool = True,
    ) -> LifecycleUpdate:
        """Advance lifecycle state for a single tick at timestamp ``now_s``."""
        now = float(now_s)
        start_screen = bool(hud.start_screen)
        hud_visible = bool(
            not start_screen
            and (hud.pause_drawn or hud.bullet or hud.running is not None)
        )
        eff_bar_visible = bool(bar_visible and not start_screen)
        stage_bar_visible = bool(eff_bar_visible and bar_has_detail)

        should_arm_zero = False
        should_resync = False
        out_of_battle_s = 0.0

        if self.require_hud:
            if hud_visible:
                if self._ever_in_battle:
                    gap: float | None = None
                    if self._out_of_battle:
                        gap = max(0.0, now - self._out_of_battle_since)
                    elif self._lost_since is not None:
                        elapsed_lost = max(0.0, now - self._lost_since)
                        if elapsed_lost >= _OUT_OF_BATTLE_MIN_S:
                            gap = elapsed_lost
                    if gap is not None:
                        if gap >= self.reset_after_out_of_battle_s:
                            should_arm_zero = True
                        else:
                            should_resync = True
                self._out_of_battle_frames = 0
                self._out_of_battle = False
                self._lost_since = None
                self._out_of_battle_since = 0.0
                self._ever_in_battle = True
                in_battle = True
            else:
                self._out_of_battle_frames += 1
                if self._ever_in_battle:
                    if self._lost_since is None:
                        self._lost_since = now
                    lost_elapsed = max(0.0, now - self._lost_since)
                    in_battle = bool(
                        armed
                        and stage_bar_visible
                        and self._out_of_battle_frames < self.out_of_battle_frames
                        and lost_elapsed < _OUT_OF_BATTLE_MIN_S
                    )
                    if (
                        self._out_of_battle_frames >= self.out_of_battle_frames
                        or lost_elapsed >= _OUT_OF_BATTLE_MIN_S
                    ):
                        if not self._out_of_battle:
                            self._out_of_battle_since = self._lost_since
                            self._out_of_battle = True
                        out_of_battle_s = max(0.0, now - self._out_of_battle_since)
                else:
                    in_battle = False
        else:
            in_battle_like = stage_bar_visible or hud_visible
            if in_battle_like:
                if self._ever_in_battle and stage_bar_visible:
                    gap = None
                    if self._out_of_battle:
                        gap = max(0.0, now - self._out_of_battle_since)
                    elif self._lost_since is not None:
                        elapsed_lost = max(0.0, now - self._lost_since)
                        if elapsed_lost >= _OUT_OF_BATTLE_MIN_S:
                            gap = elapsed_lost
                    if gap is not None:
                        if gap >= self.reset_after_out_of_battle_s:
                            should_arm_zero = True
                        else:
                            should_resync = True
                self._out_of_battle_frames = 0
                self._out_of_battle = False
                self._lost_since = None
                self._out_of_battle_since = 0.0
                self._ever_in_battle = True
                in_battle = True
            else:
                self._out_of_battle_frames += 1
                in_battle = False
                if self._ever_in_battle:
                    if self._lost_since is None:
                        self._lost_since = now
                    lost_elapsed = max(0.0, now - self._lost_since)
                    if (
                        self._out_of_battle_frames >= self.out_of_battle_frames
                        or lost_elapsed >= _OUT_OF_BATTLE_MIN_S
                    ):
                        if not self._out_of_battle:
                            self._out_of_battle_since = self._lost_since
                            self._out_of_battle = True
                        out_of_battle_s = max(0.0, now - self._out_of_battle_since)

        self._in_battle = in_battle

        # Sustained zero-width warning during active (non-paused) battle.
        zero_width_warn = False
        if in_battle and hud.running is not False and bar_width == 0:
            if self._zero_width_since is None:
                self._zero_width_since = now
            if now - self._zero_width_since >= self.zero_width_warn_s:
                zero_width_warn = True
        else:
            self._zero_width_since = None

        return LifecycleUpdate(
            in_battle=in_battle,
            out_of_battle_s=out_of_battle_s,
            should_arm_zero=should_arm_zero,
            should_resync=should_resync,
            zero_width_warn=zero_width_warn,
        )
