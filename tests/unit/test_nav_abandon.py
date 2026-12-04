"""步骤 6-②：扣血到了设定值就放弃这一把（决定 10）。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from waa.domain.axis import AxisAction, AxisDocument, AxisSettings
from waa.engine.nav_config import NavConfigError, read_nav_config
from waa.engine.nav_loop import (
    GEAR_POINT,
    QUIT_CONFIRM_POINT,
    RoundWatcher,
    abandon_battle,
    judge_round,
)
from waa.engine.nav_policy import RoundTracker
from waa.perception.nav_detector import NavPage

# ---- 配置：leak_limit 默认 1 ----


def test_leak_limit_default_and_value(tmp_path: Path) -> None:
    p = tmp_path / "nav_dev.json"
    p.write_text('{"auto_restart": true}', encoding="utf-8")
    assert read_nav_config(p).leak_limit == 1  # type: ignore[union-attr]
    p.write_text('{"auto_restart": true, "leak_limit": 3}', encoding="utf-8")
    assert read_nav_config(p).leak_limit == 3  # type: ignore[union-attr]


@pytest.mark.parametrize("bad", ["0", "true", '"2"', "1.5", "-1"])
def test_leak_limit_bad_values(tmp_path: Path, bad: str) -> None:
    p = tmp_path / "nav_dev.json"
    p.write_text(f'{{"auto_restart": true, "leak_limit": {bad}}}', encoding="utf-8")
    with pytest.raises(NavConfigError, match="leak_limit"):
        read_nav_config(p)


# ---- 看血：扣了几点要连续两次读到同一个数才算 ----


def _leak(n: int | None) -> NavPage:
    return NavPage("unknown", hud="leak", leak=n)


def test_limit_1_uses_leak_mark_only() -> None:
    t = RoundTracker()
    t.feed(_leak(None), 0.0)
    assert not t.over_limit(1)
    t.feed(_leak(None), 0.3)
    assert t.over_limit(1) and t.leak_count is None
    assert not t.over_limit(2)


def test_limit_n_needs_two_equal_reads() -> None:
    t = RoundTracker()
    for i, n in enumerate([1, 2, 2, 3, None, 3]):
        t.feed(_leak(n), i * 0.3)
        if i == 2:
            assert t.leak_count == 2 and not t.over_limit(3)
    assert t.leak_count == 2  # 3 两次之间夹着一次读不出：不算
    t.feed(_leak(3), 2.0)
    assert t.leak_count == 3 and t.over_limit(3)
    t.feed(_leak(1), 2.3)
    t.feed(_leak(1), 2.6)
    assert t.leak_count == 3  # 只增不减


class _Bus:
    error = None
    closed = False
    running = True

    def latest(self) -> None:
        return None


def test_watcher_fires_once_with_count() -> None:
    got: list[int | None] = []
    w = RoundWatcher(None, _Bus(), leak_limit=2, on_over_limit=got.append)  # type: ignore[arg-type]
    for i, n in enumerate([1, 1, 2, 2, 3, 3]):
        w.feed(_leak(n), i * 0.3)
    assert got == [2]


def test_judge_round_accepts_abandon() -> None:
    ok, text = judge_round("abandon", stop_requested=False)
    assert ok and "放弃" in text
    assert judge_round("abandon", stop_requested=True)[0] is False


# ---- 放弃流程：V → 认出确认框两次 → 点 1 下右半边 → 确认框消失 ----


class _Game:
    def __init__(self, *, v_works: bool = True, gear_works: bool = True, closes: bool = True):
        self.v_works, self.gear_works, self.closes = v_works, gear_works, closes
        self.quit = False
        self.clicks: list[tuple[int, int]] = []
        self.keys = 0
        self.t = 0.0
        self.blocked: str | None = None

    def press_v(self) -> None:
        self.keys += 1
        self.quit = self.quit or self.v_works

    def look(self) -> NavPage:
        return NavPage("quit") if self.quit else NavPage("unknown", hud="leak")

    # NavHands
    def problem(self) -> str | None:
        return self.blocked

    def mouse(self) -> tuple[int, int]:
        return (20, 1060)

    def click(self, point: tuple[int, int]) -> tuple[int, int]:
        self.clicks.append(point)
        if point == GEAR_POINT and self.gear_works:
            self.quit = True
        if point == QUIT_CONFIRM_POINT and self.closes:
            self.quit = False
        return point

    def park(self) -> tuple[int, int]:
        return (20, 1060)

    def sleep(self, s: float) -> None:
        self.t += s

    def run(self, stopped: Any = lambda: False) -> Any:
        return abandon_battle(
            self,
            press_v=self.press_v,
            look=self.look,
            capture=lambda: None,
            stopped=stopped,
            clock=lambda: self.t,
            sleep=self.sleep,
        )


def test_abandon_with_v() -> None:
    g = _Game()
    r = g.run()
    assert r.ok and r.code == "abandoned"
    assert g.keys == 1 and g.clicks == [QUIT_CONFIRM_POINT]


def test_abandon_falls_back_to_gear_once() -> None:
    g = _Game(v_works=False)
    r = g.run()
    assert r.ok
    assert g.keys == 1 and g.clicks == [GEAR_POINT, QUIT_CONFIRM_POINT]


def test_abandon_gives_up_without_clicking_confirm() -> None:
    g = _Game(v_works=False, gear_works=False)
    r = g.run()
    assert not r.ok and r.code == "quit_not_seen"
    assert g.clicks == [GEAR_POINT]


def test_abandon_never_clicks_twice() -> None:
    g = _Game(closes=False)
    r = g.run()
    assert not r.ok and r.code == "quit_still_open"
    assert g.clicks == [QUIT_CONFIRM_POINT]


def test_abandon_not_ready_does_not_click() -> None:
    g = _Game()
    g.blocked = "游戏不在前台"
    r = g.run()
    assert not r.ok and r.code == "not_ready" and g.clicks == []


def test_abandon_stopped_before_anything() -> None:
    g = _Game()
    r = g.run(stopped=lambda: True)
    assert not r.ok and g.keys == 0 and g.clicks == []


# ---- 调度器：手上的动作做完才退出 ----


def test_scheduler_abandon_waiting_for_next_action(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_scheduler import FakeProjector, _make_wired_scheduler

    monkeypatch.setattr("waa.engine.primitives.hybrid_sleep", lambda _s: time.sleep(0.001))
    monkeypatch.setattr("waa.engine.scheduler.hybrid_sleep", lambda _s: time.sleep(0.001))
    doc = AxisDocument(
        settings=AxisSettings(end_pause=False),
        actions=[AxisAction(id="sk_late", frame=5000, kind="skill", unit="桃金娘", pos="D4")],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    sched, store, bus, _clk, _touch, inp, prim = _make_wired_scheduler(
        doc, frame=100, projector=proj
    )
    paused: list[bool] = []
    prim.pause = lambda *a, **k: paused.append(True)  # type: ignore[method-assign]
    worker = threading.Thread(target=lambda: sched.run(start_frame=100), daemon=True)
    worker.start()
    time.sleep(0.1)
    sched.request_abandon("扣了 1 点血")
    worker.join(timeout=3.0)
    assert not worker.is_alive()
    assert sched.exit_reason == "abandon"
    assert any(ev.kind == "abandon_requested" for ev in bus.recent(50))
    assert "sk_late" not in {k for k, v in store.snapshot().results.items() if v.status == "ok"}
    assert paused == []  # 不按暂停：接着要按 V


# ---- 运行时：退出原因是 abandon 就先放弃再判结果 ----


def test_worker_abandons_before_judging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_nav_loop import (
        _bare_runtime,
        _FakeWatcher,
        _FakeWorkerScheduler,
        _nav,
        _run_worker,
    )

    rt = _bare_runtime(tmp_path)
    order_box: list[str] = []
    monkeypatch.setattr(rt, "_abandon_battle", lambda _nav: order_box.append("abandon"))
    nav = _nav(_FakeWatcher("failed"))
    monkeypatch.setattr(rt, "_back_to_squad", lambda _nav: False)
    order = _run_worker(tmp_path, monkeypatch, _FakeWorkerScheduler("abandon"), nav, rt)
    assert order_box == ["abandon"]
    assert order[:2] == ["finish", "judge"]
    assert nav.outcome == "failed"


def test_over_limit_only_in_battle(tmp_path: Path) -> None:
    from tests.unit.test_nav_loop import _bare_runtime, _nav

    rt = _bare_runtime(tmp_path)
    nav = _nav()
    asked: list[str] = []

    class _S:
        def request_abandon(self, text: str) -> None:
            asked.append(text)

    rt._nav_loop, rt._scheduler = nav, _S()  # type: ignore[assignment]
    rt._on_over_limit(1, None)
    assert asked == []  # 不在战斗中不理
    nav.set_in_battle(True)
    rt._on_over_limit(3, 3)
    assert asked == ["扣了 3 点血（设定扣 3 点就重开）"]


# ---- 网页设置：读写 out/nav_dev.json ----


def test_runtime_nav_config_roundtrip(tmp_path: Path) -> None:
    from tests.unit.test_nav_loop import _bare_runtime

    rt = _bare_runtime(tmp_path)
    rt._nav_dev_path = str(tmp_path / "out" / "nav_dev.json")
    assert rt.get_nav_config() == {"auto_restart": False, "practice": True, "leak_limit": 1}
    got = rt.set_nav_config({"auto_restart": True, "practice": True, "leak_limit": 2})
    assert got["leak_limit"] == 2
    assert read_nav_config(rt._nav_dev_path).leak_limit == 2  # type: ignore[union-attr]
    with pytest.raises(NavConfigError):
        rt.set_nav_config({"auto_restart": True, "leak_limit": 0})
    assert read_nav_config(rt._nav_dev_path).leak_limit == 2  # type: ignore[union-attr]


def test_server_nav_config_endpoints(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from tests.unit.test_nav_loop import _bare_runtime
    from tests.unit.test_server import FakeRuntime
    from waa.server import create_app

    real = _bare_runtime(tmp_path)
    real._nav_dev_path = str(tmp_path / "nav_dev.json")
    rt = FakeRuntime(tmp_path)
    rt.get_nav_config = real.get_nav_config  # type: ignore[attr-defined]
    rt.set_nav_config = real.set_nav_config  # type: ignore[attr-defined]
    app = create_app(runtime=rt, static_dir=str(tmp_path / "no_dist"))
    with TestClient(app) as client:
        assert client.get("/api/nav/config").json()["auto_restart"] is False
        r = client.put("/api/nav/config", json={"auto_restart": True, "leak_limit": 3})
        assert r.status_code == 200 and r.json()["leak_limit"] == 3
        r = client.put("/api/nav/config", json={"auto_restart": True, "leak_limit": "x"})
        assert r.status_code == 400 and "leak_limit" in r.text
