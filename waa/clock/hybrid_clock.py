"""Master/Fallback hybrid frame clock (`CostBarClock` master + `LogicIconClock` fallback).

Strict master/fallback discipline (Red Line #4 — zero dual-voting):
- Whenever `CostBarClock` is healthy (`in_battle and armed and not warn and rate > 0
  and uncertainty == 0`), output `CostBarClock`'s exact frame (`source="hybrid:cost_bar"`)
  and continuously zero-drift calibrate `LogicIconClock` via `sync_to(cost_snap.frame)`.
- Whenever `CostBarClock` is blind (occluded / match failed / 0% DP rate / zero-width
  anomaly) or inside a multi-frame identical-width plateau (`uncertainty > 0`),
  seamlessly output `LogicIconClock`'s integrated frame (`source="hybrid:logic"`).
- When `CostBarClock` recovers after a blind outage, realign its integer frame base to
  `LogicIconClock`'s elapsed count while preserving its freshly locked fp24 phase, then
  immediately return master control to `CostBarClock`.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from waa.domain.axis import RateEvent
from waa.domain.state import ClockSnapshot, HudSnapshot, RoiTick

from .cost_bar_clock import CostBarClock
from .logic_icon_clock import LogicIconClock


class HybridClock:
    """Master/Fallback `RateAwareClock` combining `CostBarClock` and `LogicIconClock`."""

    def __init__(
        self,
        cost_clock: CostBarClock | None = None,
        logic_clock: LogicIconClock | None = None,
        *,
        rate_percent: float = 100.0,
        neg_override: bool | None = None,
        neg_speed: int | None = None,
        neg_declared: bool = True,
        rate_candidates: list[float] | None = None,
        auto_detect: bool = True,
        require_hud: bool = True,
        split: bool = True,
    ) -> None:
        self.cost_clock = (
            cost_clock
            if cost_clock is not None
            else CostBarClock(
                rate_percent=rate_percent,
                neg_override=neg_override,
                neg_speed=neg_speed,
                neg_declared=neg_declared,
                rate_candidates=rate_candidates,
                auto_detect=auto_detect,
                require_hud=require_hud,
            )
        )
        self.logic_clock = (
            logic_clock
            if logic_clock is not None
            else LogicIconClock(
                split=split,
                auto_arm_from_bar=False,
                require_hud=require_hud,
            )
        )

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._blind_outage = False
        self._zero_rate_outage = False
        self._snapshot = ClockSnapshot(
            pkt_seq=0,
            sample_ts=0.0,
            frame=0,
            uncertainty=0,
            in_battle=False,
            out_of_battle_s=0.0,
            armed=False,
            running=None,
            speed_m=1.0,
            bullet=False,
            neg_cost=False,
            phase=None,
            cycle_len=None,
            rate_percent=self.cost_clock.snapshot().rate_percent,
            bar_width=None,
            warn="",
            source="hybrid:cost_bar",
        )

    @staticmethod
    def _is_cost_healthy(cost_snap: ClockSnapshot) -> bool:
        return bool(
            cost_snap.in_battle
            and cost_snap.armed
            and not cost_snap.warn
            and cost_snap.rate_percent is not None
            and cost_snap.rate_percent > 0.0
            and cost_snap.uncertainty == 0
        )

    # ---- FrameClock protocol ----
    def snapshot(self) -> ClockSnapshot:
        with self._lock:
            return self._snapshot

    def wait_settled(self, min_seq: int, timeout_s: float = 0.5) -> ClockSnapshot:
        target = int(min_seq)
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            while self._snapshot.pkt_seq < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                self._cond.wait(timeout=remaining)
            return self._snapshot

    def arm(self, frame: int = 0) -> None:
        target = max(0, int(frame))
        self.cost_clock.arm(target)
        rate = self.cost_clock.snapshot().rate_percent
        if rate is not None and rate <= 0.0:
            self.logic_clock.arm(target)
        else:
            self.logic_clock.disarm(target)
        with self._cond:
            self._blind_outage = False
            self._zero_rate_outage = False
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=target,
                uncertainty=0,
                in_battle=False,
                out_of_battle_s=0.0,
                armed=False,
                running=None,
                speed_m=self._snapshot.speed_m,
                bullet=self._snapshot.bullet,
                neg_cost=False,
                phase=None,
                cycle_len=None,
                rate_percent=rate,
                bar_width=None,
                warn="",
                source="hybrid:cost_bar",
            )
            self._cond.notify_all()

    def start_battle(self) -> None:
        """看到开局帧 S：从第 0 帧、相位 0 起数。"""
        self.arm(0)
        self.cost_clock.start_battle()

    def resync(self) -> None:
        self.cost_clock.resync()
        self.logic_clock.resync()

    def advance_blind(self, frames: int = 1) -> int:
        n = max(0, int(frames))
        c_frame = self.cost_clock.advance_blind(n)
        l_snap = self.logic_clock.snapshot()
        if l_snap.armed:
            l_frame = self.logic_clock.advance_blind(n)
        else:
            l_frame = c_frame
        with self._cond:
            use_logic = self._snapshot.source == "hybrid:logic" and l_snap.armed
            out_frame = l_frame if use_logic else c_frame
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=out_frame,
                uncertainty=0 if use_logic else self.cost_clock.snapshot().uncertainty,
                in_battle=self._snapshot.in_battle,
                out_of_battle_s=self._snapshot.out_of_battle_s,
                armed=self._snapshot.armed,
                running=self._snapshot.running,
                speed_m=self._snapshot.speed_m,
                bullet=self._snapshot.bullet,
                neg_cost=self._snapshot.neg_cost,
                phase=self._snapshot.phase,
                cycle_len=self._snapshot.cycle_len,
                rate_percent=self._snapshot.rate_percent,
                bar_width=self._snapshot.bar_width,
                warn=self._snapshot.warn,
                source=self._snapshot.source,
            )
            self._cond.notify_all()
            return out_frame

    # ---- RateAwareClock protocol ----
    def set_rate_events(self, events: list[RateEvent]) -> None:
        self.cost_clock.set_rate_events(events)

    def rate_events_done(self) -> bool:
        return self.cost_clock.rate_events_done()

    def set_rate_callback(self, cb: Callable[[RateEvent], None] | None) -> None:
        self.cost_clock.set_rate_callback(cb)

    # ---- Tick ingestion ----
    def on_tick(self, tick: RoiTick, hud: HudSnapshot) -> ClockSnapshot:
        cost_snap = self.cost_clock.on_tick(tick, hud)
        logic_snap = self.logic_clock.on_tick(tick, hud)

        with self._cond:
            if not cost_snap.in_battle:
                if not cost_snap.armed:
                    self._blind_outage = False
                    self._zero_rate_outage = False
                snap = ClockSnapshot(
                    pkt_seq=cost_snap.pkt_seq,
                    sample_ts=cost_snap.sample_ts,
                    frame=cost_snap.frame,
                    uncertainty=cost_snap.uncertainty,
                    in_battle=False,
                    out_of_battle_s=cost_snap.out_of_battle_s,
                    armed=cost_snap.armed,
                    running=cost_snap.running,
                    speed_m=cost_snap.speed_m,
                    bullet=cost_snap.bullet,
                    neg_cost=cost_snap.neg_cost,
                    phase=cost_snap.phase,
                    cycle_len=cost_snap.cycle_len,
                    rate_percent=cost_snap.rate_percent,
                    bar_width=cost_snap.bar_width,
                    warn=cost_snap.warn,
                    source="hybrid:cost_bar",
                )
            elif self._is_cost_healthy(cost_snap):
                # Recovering from a blind/0-rate outage where CostBarClock lost integer count:
                # rebase its integer frame to LogicIconClock while preserving its locked phase.
                if (
                    self._blind_outage
                    and (self.cost_clock.reanchored_on_last_tick or self._zero_rate_outage)
                    and logic_snap.armed
                    and logic_snap.frame > cost_snap.frame
                ):
                    cost_snap = self.cost_clock.rebase_frame(logic_snap.frame)
                self._blind_outage = False
                self._zero_rate_outage = False
                self.logic_clock.sync_to(cost_snap.frame)
                snap = ClockSnapshot(
                    pkt_seq=cost_snap.pkt_seq,
                    sample_ts=cost_snap.sample_ts,
                    frame=cost_snap.frame,
                    uncertainty=cost_snap.uncertainty,
                    in_battle=True,
                    out_of_battle_s=0.0,
                    armed=True,
                    running=cost_snap.running,
                    speed_m=cost_snap.speed_m,
                    bullet=cost_snap.bullet,
                    neg_cost=cost_snap.neg_cost,
                    phase=cost_snap.phase,
                    cycle_len=cost_snap.cycle_len,
                    rate_percent=cost_snap.rate_percent,
                    bar_width=cost_snap.bar_width,
                    warn="",
                    source="hybrid:cost_bar",
                )
            else:
                # Master is unhealthy or inside an identical-width uncertain plateau.
                is_zero_rate = (
                    cost_snap.rate_percent is not None and cost_snap.rate_percent <= 0.0
                )
                is_real_outage = bool(
                    not cost_snap.armed or cost_snap.warn or is_zero_rate
                )
                if is_real_outage:
                    self._blind_outage = True
                if is_zero_rate:
                    self._zero_rate_outage = True
                    if logic_snap.armed:
                        # Advance CostBarClock's frame index so scheduled RateEvents
                        # (e.g. restoring rate > 0% at a target frame) fire on time.
                        cost_snap = self.cost_clock.rebase_frame(logic_snap.frame)

                if logic_snap.armed:
                    if not is_real_outage and cost_snap.uncertainty > 0:
                        out_frame = max(
                            cost_snap.frame,
                            min(cost_snap.frame + cost_snap.uncertainty, logic_snap.frame),
                        )
                    else:
                        out_frame = logic_snap.frame
                    snap = ClockSnapshot(
                        pkt_seq=cost_snap.pkt_seq,
                        sample_ts=logic_snap.sample_ts,
                        frame=out_frame,
                        uncertainty=0,
                        in_battle=True,
                        out_of_battle_s=0.0,
                        armed=True,
                        running=logic_snap.running,
                        speed_m=logic_snap.speed_m,
                        bullet=logic_snap.bullet,
                        neg_cost=cost_snap.neg_cost,
                        phase=cost_snap.phase,
                        cycle_len=cost_snap.cycle_len,
                        rate_percent=cost_snap.rate_percent,
                        bar_width=cost_snap.bar_width,
                        warn=cost_snap.warn,
                        source="hybrid:logic",
                    )
                else:
                    snap = ClockSnapshot(
                        pkt_seq=cost_snap.pkt_seq,
                        sample_ts=cost_snap.sample_ts,
                        frame=cost_snap.frame,
                        uncertainty=cost_snap.uncertainty,
                        in_battle=True,
                        out_of_battle_s=0.0,
                        armed=False,
                        running=cost_snap.running,
                        speed_m=cost_snap.speed_m,
                        bullet=cost_snap.bullet,
                        neg_cost=cost_snap.neg_cost,
                        phase=cost_snap.phase,
                        cycle_len=cost_snap.cycle_len,
                        rate_percent=cost_snap.rate_percent,
                        bar_width=cost_snap.bar_width,
                        warn=cost_snap.warn,
                        source="hybrid:cost_bar",
                    )

            self._snapshot = snap
            self._cond.notify_all()
        return snap
