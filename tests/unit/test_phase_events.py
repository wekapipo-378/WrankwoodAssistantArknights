"""每一步（阶段）变化写进运行记录，用来量部署 / 技能 / 撤退每一步花了多久。"""

from __future__ import annotations

from waa.engine.event_bus import EventBus
from waa.engine.state_store import BattleStateStore


def test_phase_listener_only_fires_on_change() -> None:
    store = BattleStateStore()
    seen: list[str] = []
    store.set_phase_listener(seen.append)
    store.set_phase("部署：拖动中")
    store.set_phase("部署：拖动中")
    store.set_phase("部署：落点判定")
    assert seen == ["部署：拖动中", "部署：落点判定"]


def test_phase_listener_error_does_not_break_set_phase() -> None:
    store = BattleStateStore()

    def boom(_phase: str) -> None:
        raise RuntimeError("x")

    store.set_phase_listener(boom)
    store.set_phase("技能：选中干员")
    assert store.snapshot().phase == "技能：选中干员"


def test_runtime_publishes_phase_events() -> None:
    from waa.engine.runtime import WaaRuntime

    rt = WaaRuntime.__new__(WaaRuntime)
    rt._event_bus = EventBus()
    rt._state_store = BattleStateStore()
    got: list[str] = []
    rt._event_bus.subscribe(lambda e: got.append(e.data.get("phase")) if e.kind == "phase" else None)
    rt._wire_phase_events()
    rt._state_store.set_phase("撤退：按键 Q")
    assert got == ["撤退：按键 Q"]

