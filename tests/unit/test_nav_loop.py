"""步骤 5-5b / 5-5c / 5-5d / 5-6：自动重进的循环外壳（只打一把）、看血线程判结果、F8 / F5 / F6。"""

from __future__ import annotations

import dataclasses
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from waa.domain.axis import AxisDocument, AxisMeta
from waa.engine import WaaRuntime
from waa.engine.nav_loop import NavLoop, RoundWatcher, capture_problem, judge_round
from waa.perception.nav_detector import NavPage

# ---- 判结果：只有「离开战斗」且没按停止才算正常打完 ----


def test_out_of_battle_is_normal() -> None:
    ok, text = judge_round("out_of_battle", stop_requested=False)
    assert ok is True
    assert "正常打完" in text


@pytest.mark.parametrize(
    ("reason", "word"),
    [
        ("user_stop", "用户停止"),
        ("finished", "轴执行完"),
        ("rollback", "帧号回退"),
        ("bullet_exit_failed", "退出子弹时间失败"),
        ("error", "异常"),
        ("something_new", "something_new"),
    ],
)
def test_other_reasons_stop(reason: str, word: str) -> None:
    ok, text = judge_round(reason, stop_requested=False)
    assert ok is False
    assert word in text


def test_none_means_never_ran() -> None:
    ok, text = judge_round(None, stop_requested=False)
    assert ok is False
    assert "没打起来" in text


def test_leave_and_stop_at_same_time_is_stop() -> None:
    ok, text = judge_round("out_of_battle", stop_requested=True)
    assert ok is False
    assert "用户停止" in text


class _FakeWatcher:
    """假看血线程：``ready`` 直接给结果。"""

    def __init__(self, outcome: str | None = "success", error: str | None = None) -> None:
        self.calls: list[str] = []
        self.error = error
        self._outcome = outcome
        self.tracker = object()  # 5-6：交给 LeaveBattle 的那份血量记录

    def start(self) -> None:
        self.calls.append("start")

    def stop(self) -> None:
        self.calls.append("stop")

    def ready(self, _now: float) -> str | None:
        return self._outcome


def _nav(watcher: Any = None, **k: Any) -> NavLoop:
    k.setdefault("stage_code", "1-7")
    return NavLoop(watcher if watcher is not None else _FakeWatcher(), poll_s=0.0, **k)


def test_navloop_finish_round_logs(caplog: pytest.LogCaptureFixture) -> None:
    nav = _nav()
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is True
    assert "正常打完" in caplog.text
    nav = _nav()
    nav.request_stop()
    assert nav.stopped
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is False


# ---- runtime 接线 ----


class _FakeBus:
    hwnd = 1


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[WaaRuntime, list[Any]]:
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    doc = AxisDocument(meta=AxisMeta(name="t", stage_code="1-7"))
    doc.settings.end_pause = False
    rt._doc = doc
    rt._nav_dev_path = str(tmp_path / "nav_dev.json")
    rt._f8_ok = True  # 假装 F8 已登记上；F8 的测试自己再改
    monkeypatch.setattr(type(rt._clock_pump), "capture_bus", property(lambda _s: _FakeBus()))
    calls: list[Any] = []

    def fake_prepare(*_a: Any, **k: Any) -> Any:
        calls.append(k.get("leave_battle_is_normal"))
        raise RuntimeError("已建调度器")

    monkeypatch.setattr(rt, "_prepare_round", fake_prepare)
    return rt, calls


def test_runtime_on_passes_leave_battle_normal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, calls = _runtime(tmp_path, monkeypatch)
    (tmp_path / "nav_dev.json").write_text('{"auto_restart": true}', encoding="utf-8")

    class _T:
        code, name = "1-7", "暴君"

    monkeypatch.setattr("waa.engine.runtime.check_auto_restart", lambda *_a, **_k: _T())
    with pytest.raises(RuntimeError, match="已建调度器"):
        rt.start_run()
    assert calls == [True]


def test_runtime_off_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, calls = _runtime(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="已建调度器"):
        rt.start_run()
    assert calls == [False]
    assert rt._nav_loop is None


class _FakeScheduler:
    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.stop_calls = 0

    def request_stop(self) -> None:
        self.stop_calls += 1
        self.stop_event.set()


def _alive_thread() -> tuple[threading.Thread, threading.Event]:
    gate = threading.Event()
    t = threading.Thread(target=gate.wait, daemon=True)
    t.start()
    return t, gate


def _bare_runtime(tmp_path: Path) -> WaaRuntime:
    return WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )


def test_is_running_covers_whole_shell(tmp_path: Path) -> None:
    rt = _bare_runtime(tmp_path)
    t, gate = _alive_thread()
    sch = _FakeScheduler()
    sch.stop_event.set()  # 调度器因正常离开战斗已停
    rt._run_thread, rt._scheduler, rt._nav_loop = t, sch, _nav()  # type: ignore[assignment]
    assert rt.is_running is True  # 外壳还没结束
    rt._nav_loop.request_stop()  # type: ignore[union-attr]
    assert rt.is_running is False
    gate.set()
    t.join(1)


def test_is_running_off_unchanged(tmp_path: Path) -> None:
    rt = _bare_runtime(tmp_path)
    t, gate = _alive_thread()
    sch = _FakeScheduler()
    sch.stop_event.set()
    rt._run_thread, rt._scheduler = t, sch  # type: ignore[assignment]
    assert rt.is_running is False
    gate.set()
    t.join(1)


def test_stop_run_sets_loop_flag(tmp_path: Path) -> None:
    rt = _bare_runtime(tmp_path)
    nav, sch = _nav(), _FakeScheduler()
    rt._scheduler, rt._nav_loop = sch, nav  # type: ignore[assignment]
    rt.stop_run()
    assert nav.stopped
    assert sch.stop_calls == 1


# ---- worker：收尾做完之后才判结果 ----


class _FakeWorkerScheduler(_FakeScheduler):
    def __init__(self, reason: str | None, stop_during: NavLoop | None = None) -> None:
        super().__init__()
        self.exit_reason: str | None = None
        self._reason = reason
        self._stop_during = stop_during

    def run(self, **_k: Any) -> dict[str, Any]:
        if self._stop_during is not None:
            self._stop_during.request_stop()
        self.exit_reason = self._reason
        self.stop_event.set()
        return {}


def _run_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sch: _FakeWorkerScheduler,
    nav: NavLoop,
    rt: WaaRuntime | None = None,
) -> list[str]:
    rt = rt or _bare_runtime(tmp_path)
    doc = AxisDocument(meta=AxisMeta(name="t", stage_code="1-7"))
    doc.settings.entry_pause.enabled = False
    doc.settings.end_pause = False  # 开着的话启动就被拒绝，到不了这里
    order: list[str] = []
    monkeypatch.setattr(rt, "_finish_round", lambda *_a: order.append("finish"))
    monkeypatch.setattr("waa.engine.runtime.start_session_log", lambda **_k: None)
    monkeypatch.setattr("waa.engine.runtime.stop_session_log", lambda: None)
    orig = nav.finish_round

    def spy(reason: str | None) -> bool:
        order.append("judge")
        return orig(reason)

    monkeypatch.setattr(nav, "finish_round", spy)
    rt._run_worker(sch, object(), doc, 0, object(), None, nav)  # type: ignore[arg-type]
    order.append(f"error={rt._state_store.snapshot().error or '-'}")
    return order[:-1] if order[-1] == "error=-" else order


def test_worker_judges_after_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    watcher = _FakeWatcher("success")
    nav = _nav(watcher)
    with caplog.at_level(logging.INFO):
        order = _run_worker(tmp_path, monkeypatch, _FakeWorkerScheduler("out_of_battle"), nav)
    assert order == ["finish", "judge"]
    assert "正常打完" in caplog.text
    assert "成功" in caplog.text
    assert watcher.calls == ["start", "stop"]  # 进图前就开始看，判完收掉


def test_worker_stop_during_leave_is_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nav = _nav()
    sch = _FakeWorkerScheduler("out_of_battle", stop_during=nav)
    with caplog.at_level(logging.INFO):
        _run_worker(tmp_path, monkeypatch, sch, nav)
    assert "正常打完" not in caplog.text
    assert "用户停止" in caplog.text


def test_worker_reports_watcher_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nav = _nav(_FakeWatcher(error="看血线程出错：boom"))
    with caplog.at_level(logging.INFO):
        order = _run_worker(tmp_path, monkeypatch, _FakeWorkerScheduler("out_of_battle"), nav)
    assert order == ["finish", "judge", "error=看血线程出错：boom"]  # 网页上看得到红字
    assert nav.stopped


def test_runtime_on_builds_watcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, _calls = _runtime(tmp_path, monkeypatch)
    (tmp_path / "nav_dev.json").write_text('{"auto_restart": true}', encoding="utf-8")

    class _T:
        code, name = "1-7", "暴君"

    monkeypatch.setattr("waa.engine.runtime.check_auto_restart", lambda *_a, **_k: _T())
    with pytest.raises(RuntimeError, match="已建调度器"):
        rt.start_run()
    assert rt._nav_loop is not None
    assert isinstance(rt._nav_loop.watcher, RoundWatcher)


# ---- 5-5c 看血：结算稳定 2 秒才判 ----


def _hud(read: str) -> NavPage:
    return NavPage("unknown", hud=read)  # type: ignore[arg-type]


class _NoDetector:
    def detect(self, _bgr: Any, **_k: Any) -> NavPage:
        raise AssertionError("不该用到")


def _watcher(pages: list[tuple[float, NavPage]]) -> RoundWatcher:
    w = RoundWatcher(_NoDetector(), _GoodBus())  # type: ignore[arg-type]
    for t, page in pages:
        w.feed(page, t)
    return w


def test_clean_round_is_success_after_2s() -> None:
    w = _watcher([(0.0, _hud("clean")), (0.3, _hud("clean")), (0.6, NavPage("settle"))])
    assert w.ready(2.5) is None  # 结算才 1.9 秒，不判
    assert w.ready(2.6) == "success"


def test_leak_round_is_failed() -> None:
    w = _watcher([(0.0, _hud("leak")), (0.3, _hud("leak")), (0.6, NavPage("settle"))])
    assert w.ready(2.6) == "failed"


def test_failed_page_is_failed_at_once() -> None:
    w = _watcher([(0.0, _hud("clean")), (0.3, NavPage("failed")), (0.6, NavPage("failed"))])
    assert w.ready(0.6) == "failed"


def test_no_settle_keeps_waiting() -> None:
    w = _watcher([(0.0, _hud("clean")), (0.3, _hud("clean")), (0.6, NavPage("unknown"))])
    assert w.ready(30.0) is None


def test_hud_flash_09s_restarts_count() -> None:
    pages = [(0.0, _hud("clean")), (0.3, _hud("clean")), (0.6, NavPage("settle"))]
    pages += [(1.0 + 0.3 * i, _hud("clean")) for i in range(4)]  # 闪回 0.9 秒
    pages += [(2.2, NavPage("settle"))]
    w = _watcher(pages)
    assert w.ready(2.6) is None
    assert w.ready(4.1) is None
    assert w.ready(4.2) == "success"


def test_hud_flash_015s_restarts_count() -> None:
    pages = [(0.0, _hud("clean")), (0.3, _hud("clean")), (0.6, NavPage("settle"))]
    pages += [(2.0, _hud("clean")), (2.15, NavPage("settle"))]  # 只闪了一帧
    w = _watcher(pages)
    assert w.ready(4.0) is None
    assert w.ready(4.15) == "success"


def test_flash_of_leak_makes_failed() -> None:
    pages = [(0.0, _hud("clean")), (0.3, _hud("clean")), (0.6, NavPage("settle"))]
    pages += [(1.0, _hud("leak")), (1.3, _hud("leak")), (1.6, NavPage("settle"))]
    assert _watcher(pages).ready(3.6) == "failed"


# ---- 5-5c 等结算：20 秒、按停止、线程出错 ----


def _ticks(start: float = 0.0, step: float = 1.0) -> Any:
    now = [start - step]

    def clock() -> float:
        now[0] += step
        return now[0]

    return clock


def test_finish_round_prints_success(caplog: pytest.LogCaptureFixture) -> None:
    w = _watcher([(0.0, _hud("clean")), (0.3, _hud("clean")), (0.6, NavPage("settle"))])
    nav = _nav(w, clock=_ticks(1.0, 0.5))
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is True
    assert nav.outcome == "success"
    assert "这一把结果：成功" in caplog.text


def test_finish_round_prints_failed(caplog: pytest.LogCaptureFixture) -> None:
    w = _watcher([(0.0, _hud("leak")), (0.3, _hud("leak")), (0.6, NavPage("settle"))])
    nav = _nav(w, clock=_ticks(1.0, 0.5))
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is True
    assert nav.outcome == "failed"
    assert "这一把结果：失败" in caplog.text


def test_settle_never_comes_is_unreadable(caplog: pytest.LogCaptureFixture) -> None:
    nav = _nav(_watcher([]), clock=_ticks())
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is True
    assert nav.outcome == "unreadable"
    assert "读不准" in caplog.text
    assert "20 秒" in caplog.text


def test_stop_while_waiting_settle(caplog: pytest.LogCaptureFixture) -> None:
    calls = [0]
    nav: NavLoop

    def clock() -> float:
        calls[0] += 1
        if calls[0] == 3:
            nav.request_stop()
        return float(calls[0])

    nav = _nav(_watcher([]), clock=clock)
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is False
    assert nav.outcome is None
    assert "用户停止" in caplog.text
    assert "读不准" not in caplog.text


def test_watcher_error_stops_and_reports(caplog: pytest.LogCaptureFixture) -> None:
    w = _watcher([])
    w.error = "看血线程出错：boom"
    nav = _nav(w, clock=_ticks())
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is False
    assert nav.outcome is None
    assert nav.error == "看血线程出错：boom"
    assert nav.stopped
    assert "boom" in caplog.text


def test_abnormal_exit_skips_waiting() -> None:
    watcher = _FakeWatcher()
    nav = _nav(watcher, clock=_ticks())
    assert nav.finish_round("user_stop") is False
    assert nav.outcome is None
    assert watcher.calls == ["stop"]


# ---- 5-5c 看血线程本身：只看不点、出错就停 ----


class _Pkt:
    bgr = object()


class _GoodBus:
    error: BaseException | None = None
    closed = False
    running = True

    def latest(self) -> Any:
        return _Pkt()


class _Pages:
    def __init__(self, page: NavPage | None = None, exc: Exception | None = None) -> None:
        self.page, self.exc, self.calls = page, exc, 0

    def detect(self, _bgr: Any, *, ocr: Any = None) -> NavPage:
        assert ocr is None  # 不 OCR
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        assert self.page is not None
        return self.page


def _wait_until(cond: Any) -> None:
    for _ in range(200):
        if cond():
            return
        threading.Event().wait(0.01)
    raise AssertionError("等不到")


def test_watcher_thread_looks_and_stops() -> None:
    det = _Pages(NavPage("settle"))
    w = RoundWatcher(det, _GoodBus(), period_s=0.01)  # type: ignore[arg-type]
    w.start()
    _wait_until(lambda: det.calls >= 3)
    w.stop()
    n = det.calls
    threading.Event().wait(0.05)
    assert det.calls == n  # 收掉后不再看
    assert w.error is None


def test_watcher_thread_error() -> None:
    w = RoundWatcher(_Pages(exc=ValueError("boom")), _GoodBus(), period_s=0.01)  # type: ignore[arg-type]
    w.start()
    _wait_until(lambda: w.error is not None)
    w.stop()
    assert "看血线程出错" in str(w.error)
    assert "boom" in str(w.error)


def test_watcher_capture_broken() -> None:
    bus = _GoodBus()
    bus.running = False
    det = _Pages(NavPage("settle"))
    w = RoundWatcher(det, bus, period_s=0.01)  # type: ignore[arg-type]
    w.start()
    _wait_until(lambda: w.error is not None)
    w.stop()
    assert "抓屏断了" in str(w.error)
    assert det.calls == 0  # 不拿旧图判断


def test_capture_problem_moved() -> None:
    assert capture_problem(_GoodBus()) is None  # type: ignore[arg-type]
    bus = _GoodBus()
    bus.error = OSError("x")
    assert "抓屏出错" in str(capture_problem(bus))  # type: ignore[arg-type]


# ---- 5-5d：F8 立即退出整个 WAA，导航期 F5 / F6 不生效 ----


class _FakeHotkeys:
    """假热键管理器：记登记了什么；``busy`` 里的键登记失败。"""

    def __init__(self, busy: tuple[str, ...] = ()) -> None:
        self.busy = busy
        self.callbacks: dict[str, Any] = {}
        self._ids: dict[int, str] = {}

    def register(self, spec: str, cb: Any, **_k: Any) -> int:
        self.callbacks[spec] = cb
        self._ids[len(self._ids) + 1] = spec
        return len(self._ids)

    def start(self, **_k: Any) -> dict[int, bool]:
        return {i: spec not in self.busy for i, spec in self._ids.items()}

    def stop(self, **_k: Any) -> None:
        pass


def _with_hotkeys(rt: WaaRuntime, hk: _FakeHotkeys) -> None:
    rt._hotkey_manager = hk  # type: ignore[assignment]
    rt._start_hotkeys()


def test_f8_registered_with_f5_f6(tmp_path: Path) -> None:
    rt = _bare_runtime(tmp_path)
    hk = _FakeHotkeys()
    _with_hotkeys(rt, hk)
    assert set(hk.callbacks) == {"F5", "F6", "F8"}
    assert rt._f8_ok is True


def _nav_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hk: _FakeHotkeys
) -> tuple[WaaRuntime, list[Any]]:
    rt, calls = _runtime(tmp_path, monkeypatch)
    (tmp_path / "nav_dev.json").write_text('{"auto_restart": true}', encoding="utf-8")

    class _T:
        code, name = "1-7", "暴君"

    monkeypatch.setattr("waa.engine.runtime.check_auto_restart", lambda *_a, **_k: _T())
    _with_hotkeys(rt, hk)
    return rt, calls


def test_f8_busy_refuses_nav_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, calls = _nav_on(tmp_path, monkeypatch, _FakeHotkeys(busy=("F8",)))
    assert rt._f8_ok is False
    with pytest.raises(RuntimeError, match="F8"):
        rt.start_run()
    assert calls == []  # 还没建调度器就拒绝


def test_f8_ok_nav_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, calls = _nav_on(tmp_path, monkeypatch, _FakeHotkeys())
    with pytest.raises(RuntimeError, match="已建调度器"):
        rt.start_run()
    assert calls == [True]


def test_f8_busy_plain_run_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, calls = _runtime(tmp_path, monkeypatch)
    _with_hotkeys(rt, _FakeHotkeys(busy=("F8",)))
    with pytest.raises(RuntimeError, match="已建调度器"):
        rt.start_run()
    assert calls == [False]


class _RawTouch:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def tap(self, x: int, y: int) -> None:
        self.calls.append(f"tap {x},{y}")

    def touch_down(self, x: int, y: int) -> None:
        self.calls.append(f"down {x},{y}")

    def touch_up(self, x: int, y: int) -> None:
        self.calls.append(f"up {x},{y}")


def test_f8_blocks_input_and_exits(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    raw = _RawTouch()
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        touch=raw,
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    exits: list[int] = []
    rt._exit = exits.append  # type: ignore[assignment]
    touch = rt._ensure_touch()
    touch.touch_down(5, 6)  # 拖到一半
    with caplog.at_level(logging.INFO):
        rt._on_hotkey_f8()
    assert exits == [0]
    assert raw.calls == ["down 5,6", "up 5,6"]  # 按着的先松开
    assert "F8" in caplog.text
    with pytest.raises(RuntimeError):
        touch.tap(1, 2)
    assert raw.calls == ["down 5,6", "up 5,6"]  # 之后一下都不点


def test_worker_marks_battle_only_during_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nav = _nav()
    seen: list[bool] = []

    class _Sch(_FakeWorkerScheduler):
        def run(self, **k: Any) -> dict[str, Any]:
            seen.append(nav.in_battle)
            return super().run(**k)

    assert nav.in_battle is False
    _run_worker(tmp_path, monkeypatch, _Sch("out_of_battle"), nav)
    assert seen == [True]
    assert nav.in_battle is False  # 打完等结算算导航期


def _hotkey_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[WaaRuntime, list[str]]:
    rt = _bare_runtime(tmp_path)
    hits: list[str] = []
    monkeypatch.setattr(rt, "mark_current_frame", lambda: hits.append("F5"))
    monkeypatch.setattr(rt, "toggle_manual_pause", lambda: hits.append("F6"))
    return rt, hits


def test_f5_f6_blocked_while_navigating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rt, hits = _hotkey_runtime(tmp_path, monkeypatch)
    t, gate = _alive_thread()
    rt._run_thread, rt._nav_loop = t, _nav()  # type: ignore[assignment]
    with caplog.at_level(logging.INFO):
        rt._on_hotkey_f5()
        rt._on_hotkey_f6()
    assert hits == []
    lines = [r.getMessage() for r in caplog.records if "导航中" in r.getMessage()]
    assert len(lines) == 2
    assert "F5" in lines[0] and "F6" in lines[1]
    gate.set()
    t.join(1)


def _screen_in_battle(rt: WaaRuntime, monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    monkeypatch.setattr(rt._state_store, "clock", lambda: SimpleNamespace(in_battle=on))


def test_f5_f6_work_in_battle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, hits = _hotkey_runtime(tmp_path, monkeypatch)
    t, gate = _alive_thread()
    nav = _nav()
    nav.set_in_battle(True)
    _screen_in_battle(rt, monkeypatch, True)
    rt._run_thread, rt._nav_loop = t, nav  # type: ignore[assignment]
    rt._on_hotkey_f5()
    rt._on_hotkey_f6()
    assert hits == ["F5", "F6"]
    gate.set()
    t.join(1)


def test_f5_f6_unchanged_without_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, hits = _hotkey_runtime(tmp_path, monkeypatch)
    rt._on_hotkey_f5()
    rt._on_hotkey_f6()
    rt._nav_loop = _nav()  # 循环已结束：工作线程不在了
    rt._on_hotkey_f5()
    assert hits == ["F5", "F6", "F5"]


def test_f5_f6_blocked_once_screen_leaves_battle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """结算后调度器要 3 秒才认定离开战斗；这 3 秒里画面已不是战斗，F5 / F6 也要拦。"""
    rt, hits = _hotkey_runtime(tmp_path, monkeypatch)
    t, gate = _alive_thread()
    nav = _nav()
    nav.set_in_battle(True)  # 调度器还没退出
    _screen_in_battle(rt, monkeypatch, False)
    rt._run_thread, rt._nav_loop = t, nav  # type: ignore[assignment]
    with caplog.at_level(logging.INFO):
        rt._on_hotkey_f5()
        rt._on_hotkey_f6()
    assert hits == []
    assert caplog.text.count("导航中") == 2
    gate.set()
    t.join(1)


# ---- 5-5e 中途改设置就停 ----


def test_end_pause_exit_hands_over() -> None:
    ok, text = judge_round("end_pause", stop_requested=False)
    assert ok is False
    assert "结束后暂停" in text and "手动" in text


def test_stop_reason_is_written_not_user_stop(caplog: pytest.LogCaptureFixture) -> None:
    nav = _nav()
    nav.request_stop("关卡从 1-7 换成了 1-8")
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is False
    assert "关卡从 1-7 换成了 1-8" in caplog.text
    assert "用户停止" not in caplog.text


def test_first_stop_reason_wins() -> None:
    nav = _nav()
    nav.request_stop("关卡从 1-7 换成了 1-8")
    nav.request_stop()
    assert nav.stop_reason == "关卡从 1-7 换成了 1-8"
    assert _nav().stop_reason is None


def test_stop_reason_while_waiting_settle(caplog: pytest.LogCaptureFixture) -> None:
    nav = _nav(_FakeWatcher(None))
    nav.request_stop("关卡从 1-7 换成了 1-8")
    with caplog.at_level(logging.INFO):
        assert nav._wait_outcome() is False
    assert "关卡从 1-7 换成了 1-8" in caplog.text
    assert "用户停止" not in caplog.text


def _doc(stage: str = "1-7", end_pause: bool = False) -> AxisDocument:
    doc = AxisDocument(meta=AxisMeta(name="t", stage_code=stage))
    doc.settings.end_pause = end_pause
    return doc


def test_round_problem() -> None:
    nav = _nav(stage_code="1-7")
    assert nav.round_problem(_doc()) is None
    assert nav.round_problem(_doc(" 1-7 ")) is None
    assert "结束后暂停" in (nav.round_problem(_doc(end_pause=True)) or "")
    assert "1-8" in (nav.round_problem(_doc("1-8")) or "")


class _HotScheduler(_FakeScheduler):
    def __init__(self) -> None:
        super().__init__()
        self.hot: list[AxisDocument] = []
        self.projector: Any = None

    def hot_update_axis(self, doc: AxisDocument) -> int:
        self.hot.append(doc)
        return 0


def _running_nav(
    tmp_path: Path, *, with_scheduler: bool = True
) -> tuple[WaaRuntime, NavLoop, _HotScheduler, threading.Event, threading.Thread]:
    """自动重进在跑：with_scheduler=False 表示调度器已退出、正在等结算。"""
    rt = _bare_runtime(tmp_path)
    rt._doc = _doc()
    t, gate = _alive_thread()
    nav, sch = _nav(stage_code="1-7"), _HotScheduler()
    rt._run_thread, rt._nav_loop = t, nav  # type: ignore[assignment]
    if with_scheduler:
        rt._scheduler = sch  # type: ignore[assignment]
    return rt, nav, sch, gate, t


def test_stage_change_while_fighting_stops_now(tmp_path: Path) -> None:
    rt, nav, sch, gate, t = _running_nav(tmp_path)
    rt.update_current_axis(_doc("1-8"))
    assert nav.stopped
    assert "1-8" in (nav.stop_reason or "")
    assert sch.stop_calls == 1
    assert sch.hot == []  # 新关卡的地图不套到正在打的这一把
    assert "1-8" in rt._state_store.snapshot().error
    assert rt.is_running is False
    gate.set()
    t.join(1)


def test_stage_change_while_waiting_settle_stops(tmp_path: Path) -> None:
    rt, nav, _sch, gate, t = _running_nav(tmp_path, with_scheduler=False)
    rt.update_current_axis(_doc("1-8"))
    assert nav.stopped
    assert "1-8" in (nav.stop_reason or "")
    gate.set()
    t.join(1)


def test_end_pause_while_fighting_hot_updates_no_stop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rt, nav, sch, gate, t = _running_nav(tmp_path)
    new = _doc(end_pause=True)
    with caplog.at_level(logging.INFO):
        rt.update_current_axis(new)
    assert sch.hot == [new]  # 调度器拿到 end_pause，轴打完自己暂停并退出
    assert not nav.stopped
    assert sch.stop_calls == 0
    assert "结束后暂停" in caplog.text
    gate.set()
    t.join(1)


def test_end_pause_while_waiting_settle_no_stop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rt, nav, _sch, gate, t = _running_nav(tmp_path, with_scheduler=False)
    with caplog.at_level(logging.INFO):
        rt.update_current_axis(_doc(end_pause=True))
    assert not nav.stopped  # 这一把照常判完结果，下一把开打前再停
    assert "结束后暂停" in caplog.text
    gate.set()
    t.join(1)


def test_plain_edit_hot_updates(tmp_path: Path) -> None:
    rt, nav, sch, gate, t = _running_nav(tmp_path)
    new = _doc()
    rt.update_current_axis(new)
    assert sch.hot == [new]
    assert not nav.stopped
    assert sch.stop_calls == 0
    assert not rt._state_store.snapshot().error
    gate.set()
    t.join(1)


@pytest.mark.parametrize(
    ("doc", "word"), [(_doc(end_pause=True), "结束后暂停"), (_doc("1-8"), "1-8")]
)
def test_worker_checks_settings_before_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    doc: AxisDocument,
    word: str,
) -> None:
    rt = _bare_runtime(tmp_path)
    rt._doc = doc
    entered: list[int] = []
    monkeypatch.setattr(rt, "_enter_battle_from_squad", lambda *_a: entered.append(1) or True)
    nav = _nav(stage_code="1-7")
    sch = _FakeWorkerScheduler("out_of_battle")
    with caplog.at_level(logging.INFO):
        order = _run_worker(tmp_path, monkeypatch, sch, nav, rt)
    assert entered == []
    assert "正常打完" not in caplog.text
    assert word in caplog.text
    assert nav.stopped
    assert order[:2] == ["finish", "judge"]
    assert any(word in o for o in order[2:])  # 网页上也看得到原因


def test_worker_settings_ok_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rt = _bare_runtime(tmp_path)
    rt._doc = _doc()
    nav = _nav(_FakeWatcher("success"), stage_code="1-7")
    with caplog.at_level(logging.INFO):
        _run_worker(tmp_path, monkeypatch, _FakeWorkerScheduler("out_of_battle"), nav, rt)
    assert "正常打完" in caplog.text


def test_worker_end_pause_exit_hands_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rt = _bare_runtime(tmp_path)
    rt._doc = _doc()
    watcher = _FakeWatcher("success")
    nav = _nav(watcher, stage_code="1-7")
    with caplog.at_level(logging.INFO):
        _run_worker(tmp_path, monkeypatch, _FakeWorkerScheduler("end_pause"), nav, rt)
    assert "手动" in caplog.text
    assert "成功" not in caplog.text  # 不等结算
    assert watcher.calls == ["start", "stop"]


def test_runtime_nav_remembers_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, calls = _runtime(tmp_path, monkeypatch)
    (tmp_path / "nav_dev.json").write_text('{"auto_restart": true}', encoding="utf-8")

    class _T:
        code, name = "1-7", "暴君"

    monkeypatch.setattr("waa.engine.runtime.check_auto_restart", lambda *_a, **_k: _T())
    with pytest.raises(RuntimeError, match="已建调度器"):
        rt.start_run()
    assert rt._nav_loop is not None
    assert rt._nav_loop.stage_code == "1-7"


# ---- 5-5g：自动重进从编队进图走新流程 ----

from waa.engine.nav_loop import start_from_squad  # noqa: E402
from waa.engine.nav_policy import Target  # noqa: E402

SQUAD = NavPage("squad", squad_mode="practice")
ORANGE = NavPage("squad", squad_mode="normal")


class _Squad:
    """假的编队页、开局暂停、开局帧：时间由 sleep 推进。"""

    def __init__(self, page: NavPage = SQUAD) -> None:
        self.t = 0.0
        self.page = page
        self.log: list[str] = []
        self.pos = (700, 500)
        self.clicks: list[tuple[int, int]] = []
        self.blocked: str | None = None
        self.ep: str | None = "IDLE"
        self.icon_at: float | None = 0.1  # 什么时候变成 ICON
        self.hud_battle = False
        self.start_at: float | None = None  # 点完多久看到开局帧
        self.missed_at: float | None = None
        self.state = "none"
        self.stop = False
        self.after_click: Any = None
        self.capture: str | None = None
        self.focus_ok = True

    def focus(self) -> str | None:
        self.log.append("focus")
        return None if self.focus_ok else "切不到游戏窗口"

    # 鼠标
    def problem(self) -> str | None:
        return self.blocked

    def mouse(self) -> tuple[int, int]:
        return self.pos

    def click(self, point: tuple[int, int]) -> tuple[int, int]:
        self.clicks.append(point)
        self.log.append("click")
        self.pos = point
        self.click_t = self.t
        if self.after_click is not None:
            self.after_click(self)
        return point

    def park(self) -> tuple[int, int]:
        self.pos = (20, 1060)
        return self.pos

    # 其它
    def sleep(self, s: float) -> None:
        self.t += s
        if self.ep == "IDLE" and self.icon_at is not None and self.t >= self.icon_at:
            self.ep = "ICON"
        if self.clicks and self.state == "waiting":
            dt = self.t - self.click_t
            if self.start_at is not None and dt >= self.start_at:
                self.state = "started"
            elif self.missed_at is not None and dt >= self.missed_at:
                self.state = "missed"

    def arm(self) -> None:
        self.log.append("arm")
        self.state = "waiting"

    def disarm(self) -> None:
        self.log.append("disarm")
        self.ep = None

    def run(self, *, wanted: bool = True) -> Any:
        return start_from_squad(
            Target("1-7", "暴君"),
            self,
            focus=self.focus,
            look=lambda: self.page,
            capture=lambda: self.capture,
            stopped=lambda: self.stop,
            entry_pause_wanted=wanted,
            entry_pause_state=lambda: self.ep,
            in_battle=lambda: self.hud_battle,
            arm=self.arm,
            start_state=lambda: self.state,
            disarm=self.disarm,
            clock=lambda: self.t,
            sleep=self.sleep,
        )


def test_squad_start_clicks_once_after_arm() -> None:
    s = _Squad()
    s.start_at = 6.0
    r = s.run()
    assert r.ok and r.code == "battle_start"
    assert s.log == ["focus", "arm", "click"]  # 先切前台；点前才归零、清部署；点完不撤
    assert len(s.clicks) == 1


def test_squad_start_without_entry_pause_skips_icon_wait() -> None:
    s = _Squad()
    s.ep, s.icon_at, s.start_at = None, None, 6.0
    assert s.run(wanted=False).ok
    assert len(s.clicks) == 1


def test_entry_pause_not_armed_no_click() -> None:
    s = _Squad()
    s.ep = None
    r = s.run()
    assert r.code == "entry_pause_not_armed"
    assert s.clicks == [] and "arm" not in s.log


def test_entry_pause_no_icon_in_05s_no_click() -> None:
    s = _Squad()
    s.icon_at = 0.6
    r = s.run()
    assert r.code == "entry_pause_no_icon"
    assert s.clicks == [] and s.t < 1.0


def test_orange_squad_no_click() -> None:
    s = _Squad(ORANGE)
    r = s.run()
    assert not r.ok
    assert s.clicks == [] and "arm" not in s.log


def test_hud_thinks_in_battle_no_click() -> None:
    s = _Squad()
    s.hud_battle = True
    r = s.run()
    assert not r.ok and "战斗" in r.message
    assert s.clicks == [] and "arm" not in s.log


def test_not_on_squad_no_click() -> None:
    s = _Squad(NavPage("map"))
    r = s.run()
    assert not r.ok
    assert s.clicks == []


def test_stop_before_click_no_click() -> None:
    s = _Squad()
    s.stop = True
    r = s.run()
    assert r.code == "stopped"
    assert s.clicks == []


def test_capture_broken_no_click() -> None:
    s = _Squad()
    s.capture = "抓屏断了"
    r = s.run()
    assert r.code == "capture"
    assert s.clicks == []


def test_lost_foreground_after_click_disarms() -> None:
    s = _Squad()

    def lose(sq: _Squad) -> None:
        sq.blocked = "游戏不在前台"

    s.after_click = lose
    r = s.run()
    assert not r.ok and "前台" in r.message
    assert s.log == ["focus", "arm", "click", "disarm"]


def test_mouse_moved_after_click_disarms() -> None:
    s = _Squad()
    s.start_at = 6.0
    orig = s.sleep

    def jerk(dt: float) -> None:
        orig(dt)
        if s.clicks and s.t - s.click_t > 1.0:
            s.pos = (900, 900)

    s.sleep = jerk  # type: ignore[method-assign]
    r = s.run()
    assert r.code == "user_mouse"
    assert s.log == ["focus", "arm", "click", "disarm"]


def test_start_frame_missed_disarms() -> None:
    s = _Squad()
    s.missed_at = 5.0
    r = s.run()
    assert r.code == "battle_start_missed"
    assert s.log == ["focus", "arm", "click", "disarm"]


def test_no_start_frame_in_15s_times_out() -> None:
    s = _Squad()
    r = s.run()
    assert r.code == "start_timeout"
    assert s.log == ["focus", "arm", "click", "disarm"]
    assert 15.0 <= s.t - s.click_t < 15.5


def test_stop_after_click_disarms() -> None:
    s = _Squad()

    def stop(sq: _Squad) -> None:
        sq.stop = True

    s.after_click = stop
    r = s.run()
    assert r.code == "stopped"
    assert s.log == ["focus", "arm", "click", "disarm"]


# ---- runtime 接线：自动重进开着时从编队进图只走新流程 ----


def _nav_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: Any, *, in_battle: bool = False
) -> tuple[NavLoop, _FakeWorkerScheduler, list[str]]:
    from waa.engine.stage_nav import NavResult

    rt = _bare_runtime(tmp_path)
    nav = _nav(_FakeWatcher("success"), target=Target("1-7", "暴君"))
    sch = _FakeWorkerScheduler("out_of_battle")
    ran: list[str] = []
    orig_run = sch.run

    def run(**k: Any) -> dict[str, Any]:
        ran.append("run")
        return orig_run(**k)

    sch.run = run  # type: ignore[method-assign]
    monkeypatch.setattr(
        rt, "_enter_battle_from_squad", lambda *_a, **_k: ran.append("old") or True
    )
    monkeypatch.setattr(
        "waa.engine.runtime.start_from_squad",
        lambda *_a, **_k: ran.append("new") or NavResult(*result),
    )
    monkeypatch.setattr(rt, "_wait_battle_start", lambda *_a, **_k: True)
    monkeypatch.setattr(rt, "_finish_round", lambda *_a: None)
    monkeypatch.setattr("waa.engine.runtime.start_session_log", lambda **_k: None)
    monkeypatch.setattr("waa.engine.runtime.stop_session_log", lambda: None)
    clk = dataclasses.replace(rt._state_store.clock(), in_battle=in_battle)
    monkeypatch.setattr(rt._state_store, "clock", lambda: clk)
    doc = AxisDocument(meta=AxisMeta(name="t", stage_code="1-7"))
    doc.settings.entry_pause.enabled = False
    doc.settings.end_pause = False
    rt._run_worker(sch, object(), doc, None, object(), None, nav)  # type: ignore[arg-type]
    ran.append(f"error={rt._state_store.snapshot().error or '-'}")
    return nav, sch, ran


def test_nav_worker_uses_new_squad_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _nav_, _sch, ran = _nav_worker(tmp_path, monkeypatch, (True, "battle_start", "进图成功"))
    assert ran == ["new", "run", "error=-"]  # 不走老进图


def test_nav_worker_squad_fail_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nav, _sch, ran = _nav_worker(
        tmp_path, monkeypatch, (False, "start_timeout", "15 秒没看到开局帧")
    )
    assert ran[:1] == ["new"] and "run" not in ran
    assert "15 秒没看到开局帧" in ran[-1]
    assert nav.stopped and "15 秒没看到开局帧" in (nav.stop_reason or "")


def test_nav_worker_in_battle_still_goes_squad_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自动重进只能从编队页开始：战斗识别说在战斗中也不直接打轴。"""
    _nav_, _sch, ran = _nav_worker(
        tmp_path, monkeypatch, (False, "unexpected_battle", "正在战斗中，已停止"), in_battle=True
    )
    assert ran[:1] == ["new"] and "run" not in ran


def test_runtime_on_keeps_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, _calls = _runtime(tmp_path, monkeypatch)
    (tmp_path / "nav_dev.json").write_text('{"auto_restart": true}', encoding="utf-8")
    monkeypatch.setattr(
        "waa.engine.runtime.check_auto_restart", lambda *_a, **_k: Target("1-7", "暴君")
    )
    with pytest.raises(RuntimeError, match="已建调度器"):
        rt.start_run()
    assert rt._nav_loop is not None and rt._nav_loop.target == Target("1-7", "暴君")


def test_focus_fails_no_click() -> None:
    s = _Squad()
    s.focus_ok = False
    r = s.run()
    assert r.code == "focus_failed" and "切不到游戏窗口" in r.message
    assert s.log == ["focus"] and s.clicks == []


def test_after_click_polls_start_frame_fast() -> None:
    """点完查开局帧要和老进图一样快（5 毫秒），晚一点轴的第一个动作就会晚帧。"""
    s = _Squad()
    s.start_at = 6.0
    waits: list[float] = []
    orig = s.sleep

    def spy(dt: float) -> None:
        if s.clicks:
            waits.append(dt)
        orig(dt)

    s.sleep = spy  # type: ignore[method-assign]
    assert s.run().ok
    assert waits and max(waits) <= 0.005


# ---- 5-6：判出失败后离开结算、进关，停在蓝色编队 ----

from waa.engine.nav_loop import back_to_squad  # noqa: E402
from waa.engine.nav_policy import RoundTracker  # noqa: E402
from waa.perception.nav_detector import DetailInfo, MapNode  # noqa: E402

FAILED_P = NavPage("failed")
SETTLE_P = NavPage("settle")
MAP_P = NavPage("map", nodes=(MapNode("1-7", 959, 338, 0.9, 0.9),))
DETAIL_P = NavPage("detail", detail=DetailInfo("1-7", 0.9, "暴君", "normal", True, False))
TRIP = [FAILED_P, SETTLE_P, MAP_P, DETAIL_P, SQUAD]  # 每点一下走到下一个画面


class _Trip:
    """假游戏：每点一下换到下一个画面；时间由 sleep 推进。"""

    def __init__(self) -> None:
        self.t = 0.0
        self.pos = (700, 500)
        self.clicks: list[tuple[int, int]] = []
        self.blocked: str | None = None
        self.stop = False
        self.capture: str | None = None
        self.pages = list(TRIP)
        self.after_click: Any = None
        self.events: list[str] = []

    def problem(self) -> str | None:
        return self.blocked

    def mouse(self) -> tuple[int, int]:
        return self.pos

    def click(self, point: tuple[int, int]) -> tuple[int, int]:
        self.clicks.append(point)
        self.pos = point
        self.pages.pop(0)
        if self.after_click is not None:
            self.after_click(self)
        return point

    def park(self) -> tuple[int, int]:
        self.pos = (20, 1060)
        return self.pos

    def sleep(self, s: float) -> None:
        self.t += s

    def run(self, tracker: RoundTracker | None = None) -> Any:
        if tracker is None:
            tracker = RoundTracker()
            for i in range(2):
                tracker.feed(FAILED_P, i * 0.3)
        return back_to_squad(
            Target("1-7", "暴君"),
            self,
            tracker=tracker,
            look=lambda: self.pages[0],
            capture=lambda: self.capture,
            stopped=lambda: self.stop,
            on_event=lambda name, _d: self.events.append(name),
            clock=lambda: self.t,
            sleep=self.sleep,
        )


def test_trip_clicks_four_and_stops_on_squad() -> None:
    s = _Trip()
    r = s.run()
    assert r.ok and r.code == "on_squad"
    assert len(s.clicks) == 4  # 失败页、结算页、目标关、演习；不点开始行动


def test_trip_stopped_before_start_no_click() -> None:
    s = _Trip()
    s.stop = True
    r = s.run()
    assert r.code == "stopped" and s.clicks == []


def test_trip_capture_broken_no_click() -> None:
    s = _Trip()
    s.capture = "抓屏断了"
    r = s.run()
    assert r.code == "capture" and s.clicks == []


def test_trip_not_failed_no_click() -> None:
    s = _Trip()
    s.pages = [SETTLE_P] * 5
    tracker = RoundTracker()
    for i in range(3):
        tracker.feed(_hud("clean"), i * 0.3)
    r = s.run(tracker)
    assert s.clicks == [] and r.code == "success"


def test_trip_stop_midway() -> None:
    s = _Trip()

    def stop_after_two(trip: _Trip) -> None:
        if len(trip.clicks) == 2:
            trip.stop = True

    s.after_click = stop_after_two
    r = s.run()
    assert r.code == "stopped" and len(s.clicks) == 2


def test_trip_mouse_moved_between_leave_and_enter() -> None:
    s = _Trip()
    real_sleep = s.sleep

    def sleep(dt: float) -> None:
        real_sleep(dt)
        if len(s.clicks) == 2 and s.pages[0] is MAP_P:
            s.pos = (300, 300)  # 到了地图、还没点目标关时用户动了鼠标

    s.sleep = sleep  # type: ignore[method-assign]
    r = s.run()
    assert r.code == "user_mouse" and len(s.clicks) == 2


def test_trip_lost_foreground_stops() -> None:
    s = _Trip()

    def lose(trip: _Trip) -> None:
        if len(trip.clicks) == 3:
            trip.blocked = "游戏不在前台"

    s.after_click = lose
    r = s.run()
    assert not r.ok and len(s.clicks) == 3 and "游戏不在前台" in r.message


def test_trip_orange_squad_refused() -> None:
    s = _Trip()
    s.pages[-1] = ORANGE
    r = s.run()
    assert not r.ok and len(s.clicks) == 4


# ---- 5-6：worker 判出失败才回编队 ----


def _trip_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    result: tuple[bool, str, str] = (True, "on_squad", "已到蓝色演习编队"),
    reason: str = "out_of_battle",
) -> tuple[NavLoop, list[str], list[Any]]:
    from waa.engine.stage_nav import NavResult

    nav = _nav(_FakeWatcher(outcome), target=Target("1-7", "暴君"))
    trips: list[Any] = []

    def fake(*_a: Any, **k: Any) -> Any:
        trips.append(k.get("tracker"))
        return NavResult(*result)

    monkeypatch.setattr("waa.engine.runtime.back_to_squad", fake)
    rt = _bare_runtime(tmp_path)
    nexts: list[str] = []
    monkeypatch.setattr(rt, "_next_round", lambda *_a, **_k: nexts.append("next") and None)
    order = _run_worker(tmp_path, monkeypatch, _FakeWorkerScheduler(reason), nav, rt)
    return nav, order + nexts, trips


def test_worker_failed_goes_back_to_squad(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        nav, order, trips = _trip_worker(tmp_path, monkeypatch, "failed")
    assert order == ["finish", "judge", "next"]  # 没有红字，回到编队就准备下一把
    assert trips == [nav.watcher.tracker]  # 接着用看血线程那份记录
    assert "已到蓝色演习编队" in caplog.text


@pytest.mark.parametrize(("outcome", "word"), [("success", "成功"), ("unreadable", "读不准")])
def test_worker_not_failed_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, word: str
) -> None:
    nav, order, trips = _trip_worker(tmp_path, monkeypatch, outcome)
    assert trips == [] and order == ["finish", "judge"]  # 不回编队、不开下一把
    assert nav.stopped and word in (nav.stop_reason or "")


@pytest.mark.parametrize("reason", ["user_stop", "rollback", "bullet_exit_failed", None])
def test_worker_abnormal_exit_no_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str | None
) -> None:
    _nav_, _order, trips = _trip_worker(tmp_path, monkeypatch, "failed", reason=reason)
    assert trips == []


def test_worker_trip_fail_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nav, order, trips = _trip_worker(
        tmp_path, monkeypatch, "failed", result=(False, "user_mouse", "鼠标动了，已停止")
    )
    assert len(trips) == 1
    assert "鼠标动了" in order[-1]  # 网页红字
    assert nav.stopped and "鼠标动了" in (nav.stop_reason or "")


# ---- 5-7：回到编队后接着打下一把 ----


class _RoundSch(_FakeWorkerScheduler):
    """假调度器：打轴时记一笔，还能在打轴途中做点事（改轴、把帧号走远）。"""

    def __init__(self, name: str, log: list[str], during: Any = None) -> None:
        super().__init__("out_of_battle")
        self.name, self._log, self._during = name, log, during

    def run(self, **k: Any) -> dict[str, Any]:
        self._log.append(f"run{self.name}:start_frame={k.get('start_frame')}")
        if self._during is not None:
            self._during()
        return super().run(**k)


def _loop_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    outcomes: list[str],
    squads: list[tuple[bool, str, str]] | None = None,
    during: dict[int, Any] | None = None,
    trip: Any = None,
    rt: WaaRuntime | None = None,
) -> tuple[WaaRuntime, NavLoop, list[str], list[Any], list[_FakeWatcher]]:
    """一直跑到停：每把的结果按 ``outcomes``，编队点开始的结果按 ``squads``（缺省都成功）。"""
    from waa.engine.stage_nav import NavResult

    rt = rt or _bare_runtime(tmp_path)
    doc = _doc()
    doc.settings.entry_pause.enabled = False
    rt._doc = doc
    log: list[str] = []
    watchers = [_FakeWatcher(o) for o in outcomes]
    made = iter(watchers[1:])
    nav = _nav(watchers[0], target=Target("1-7", "暴君"))
    squad_results = list(squads or [])
    during = during or {}
    prepared: list[Any] = []

    def fake_squad(*_a: Any, **k: Any) -> Any:
        log.append("squad")
        k["arm"]()  # 真的 start_from_squad 在点下去之前归零
        clk = rt._state_store.clock()
        log.append(f"frame={clk.frame} deployed={len(rt._state_store.deployed())}")
        got = squad_results.pop(0) if squad_results else (True, "battle_start", "看到开局帧")
        return NavResult(*got)

    def fake_trip(*_a: Any, **_k: Any) -> Any:
        log.append("trip")
        if trip is not None:
            trip(nav)
        return NavResult(True, "on_squad", "已到蓝色演习编队")

    def fake_prepare(
        doc_: Any, _proj: Any, _hwnd: Any, _bus: Any, _mode: Any, start_frame: Any, **k: Any
    ) -> Any:
        n = len(prepared) + 2
        prepared.append((doc_, start_frame, k.get("leave_battle_is_normal")))
        log.append("prepare")
        return _RoundSch(str(n), log, during.get(n)), object(), object(), None

    monkeypatch.setattr("waa.engine.runtime.start_from_squad", fake_squad)
    monkeypatch.setattr("waa.engine.runtime.back_to_squad", fake_trip)
    monkeypatch.setattr("waa.engine.runtime.RoundWatcher", lambda *_a, **_k: next(made))
    monkeypatch.setattr(rt, "_prepare_round", fake_prepare)
    monkeypatch.setattr(rt, "_wait_battle_start", lambda *_a, **_k: True)
    monkeypatch.setattr(rt, "_finish_round", lambda *_a: log.append("finish"))
    monkeypatch.setattr(type(rt._clock_pump), "capture_bus", property(lambda _s: _FakeBus()))
    monkeypatch.setattr(
        "waa.engine.runtime.start_session_log", lambda **_k: log.append("log_start")
    )
    monkeypatch.setattr("waa.engine.runtime.stop_session_log", lambda: log.append("log_stop"))
    rt._run_worker(  # type: ignore[arg-type]
        _RoundSch("1", log, during.get(1)), object(), doc, None, object(), None, nav
    )
    log.append(f"error={rt._state_store.snapshot().error or '-'}")
    return rt, nav, log, prepared, watchers


def test_loop_failed_then_success_plays_two_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waa.domain.state import DeployedUnit

    rt = _bare_runtime(tmp_path)
    edited = _doc()
    edited.settings.entry_pause.enabled = False

    def dirty() -> None:  # 第一把打到一半：帧号走远、部署了干员、网页上改了轴
        rt._clock_pump.switch_clock(rt._clock_pump.clock_mode, arm_frame=1234)
        rt._state_store.set_deployed([DeployedUnit("能天使")])
        rt._doc = edited

    rt, nav, log, prepared, watchers = _loop_worker(
        tmp_path, monkeypatch, outcomes=["failed", "success"], during={1: dirty}, rt=rt
    )
    assert log == [
        "log_start",
        "squad", "frame=0 deployed=0", "run1:start_frame=None", "finish",
        "trip",
        "prepare",
        "squad", "frame=0 deployed=0", "run2:start_frame=None", "finish",
        "log_stop",
        "error=-",
    ]  # fmt: skip
    assert prepared == [(edited, None, True)]  # 第二把用网页上当前的轴，从编队开始
    assert nav.watcher is watchers[1] and watchers[1].calls == ["start", "stop"]  # 看血新建
    assert watchers[0].calls == ["start", "stop"]
    assert nav.stopped and "成功" in (nav.stop_reason or "")


def test_loop_keeps_going_until_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rt, nav, log, prepared, _w = _loop_worker(
        tmp_path, monkeypatch, outcomes=["failed", "failed", "success"]
    )
    assert [x for x in log if x.startswith("run")] == [
        "run1:start_frame=None", "run2:start_frame=None", "run3:start_frame=None"
    ]  # fmt: skip
    assert len(prepared) == 2 and nav.stopped


def test_loop_unreadable_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rt, nav, log, prepared, _w = _loop_worker(
        tmp_path, monkeypatch, outcomes=["failed", "unreadable"]
    )
    assert prepared and "trip" in log and log.count("squad") == 2
    assert log[-3:] == ["finish", "log_stop", "error=-"]
    assert nav.stopped and "读不准" in (nav.stop_reason or "")


def test_loop_registers_new_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """第二把的调度器要登记上，网页「停止」才停得到它。"""
    rt = _bare_runtime(tmp_path)
    seen: list[str] = []
    _rt, _nav_, _log, _p, _w = _loop_worker(
        tmp_path,
        monkeypatch,
        outcomes=["failed", "success"],
        during={2: lambda: seen.append(getattr(rt._scheduler, "name", "-"))},
        rt=rt,
    )
    assert seen == ["2"]


@pytest.mark.parametrize(
    ("code", "msg"),
    [
        ("entry_pause_not_armed", "勾了开局暂停却没挂上，没有点开始行动"),
        ("not_ready", "点了开始行动之后停止：游戏不在前台"),
        ("battle_start_missed", "没看到开局帧（倍速键跳亮），帧号不可信，已停止"),
    ],
)
def test_loop_round2_squad_fail_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, msg: str
) -> None:
    _rt, nav, log, _p, _w = _loop_worker(
        tmp_path,
        monkeypatch,
        outcomes=["failed", "success"],
        squads=[(True, "battle_start", "看到开局帧"), (False, code, msg)],
    )
    assert "run2:start_frame=None" not in log  # 不打轴
    assert log[-4:-1] == ["frame=0 deployed=0", "finish", "log_stop"]  # 收尾（撤开局暂停）
    assert msg in log[-1]  # 网页红字
    assert nav.stopped and msg in (nav.stop_reason or "")


@pytest.mark.parametrize(
    ("new", "word"), [(_doc(end_pause=True), "结束后暂停"), (_doc("1-8"), "1-8")]
)
def test_loop_round2_checks_current_axis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new: AxisDocument, word: str
) -> None:
    rt = _bare_runtime(tmp_path)

    def edit() -> None:
        rt._doc = new

    _rt, nav, log, _p, _w = _loop_worker(
        tmp_path, monkeypatch, outcomes=["failed", "success"], during={1: edit}, rt=rt
    )
    assert log.count("squad") == 1  # 第二把 0 下
    assert log[-4:-1] == ["prepare", "finish", "log_stop"]
    assert word in log[-1]
    assert nav.stopped and word in (nav.stop_reason or "")


def test_loop_stop_during_trip_no_next(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回编队刚到时按了停止：不准备下一把。"""
    _rt, nav, log, prepared, _w = _loop_worker(
        tmp_path,
        monkeypatch,
        outcomes=["failed", "success"],
        trip=lambda nav_: nav_.request_stop(),
    )
    assert prepared == [] and log.count("squad") == 1
    assert nav.stopped and nav.stop_reason == "用户停止"


def test_prepare_round_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """准备新一局：换时钟 → 预加载 → 新建执行器 → 挂开局暂停（回调是这一把新建的）。"""
    rt = _bare_runtime(tmp_path)
    pump = rt._clock_pump
    order: list[str] = []
    got: dict[str, Any] = {}

    class _Prim:
        def __init__(self, **_k: Any) -> None:
            order.append("primitives")

        def tap_entry_pause(self) -> None:
            pass

    def make_scheduler(**k: Any) -> Any:
        order.append("scheduler")
        return SimpleNamespace(clock=k["clock"])

    monkeypatch.setattr(pump, "switch_clock", lambda *_a, **_k: order.append("switch_clock"))
    monkeypatch.setattr(rt._card_detector, "preload", lambda **_k: order.append("preload"))
    monkeypatch.setattr(rt, "_ensure_touch", lambda: object())
    monkeypatch.setattr("waa.engine.runtime.ActionPrimitives", _Prim)
    monkeypatch.setattr(
        "waa.engine.runtime.RunRecorder",
        lambda: order.append("recorder") or SimpleNamespace(record_event=lambda *_a, **_k: None),
    )
    monkeypatch.setattr("waa.engine.runtime.AxisScheduler", make_scheduler)
    monkeypatch.setattr(
        pump,
        "set_entry_pause",
        lambda _cfg, on_pause=None: order.append("entry_pause") or got.update(cb=on_pause),
    )
    sch, prim, _rec, unsub = rt._prepare_round(
        _doc(), None, 1, _FakeBus(), "hybrid", None, leave_battle_is_normal=True  # type: ignore[arg-type]
    )
    unsub()
    assert order == ["switch_clock", "preload", "primitives", "recorder", "scheduler", "entry_pause"]
    assert got["cb"] == prim.tap_entry_pause
    assert sch.clock is pump.clock
