"""步骤 5-5b：自动重进的循环外壳（只打一把）。"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import pytest

from waa.domain.axis import AxisDocument, AxisMeta
from waa.engine import WaaRuntime
from waa.engine.nav_loop import NavLoop, judge_round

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


def test_navloop_finish_round_logs(caplog: pytest.LogCaptureFixture) -> None:
    nav = NavLoop()
    with caplog.at_level(logging.INFO):
        assert nav.finish_round("out_of_battle") is True
    assert "正常打完" in caplog.text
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
    rt._run_thread, rt._scheduler, rt._nav_loop = t, sch, NavLoop()  # type: ignore[assignment]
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
    nav, sch = NavLoop(), _FakeScheduler()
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sch: _FakeWorkerScheduler, nav: NavLoop
) -> list[str]:
    rt = _bare_runtime(tmp_path)
    doc = AxisDocument(meta=AxisMeta(name="t", stage_code="1-7"))
    doc.settings.entry_pause.enabled = False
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
    return order


def test_worker_judges_after_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nav = NavLoop()
    with caplog.at_level(logging.INFO):
        order = _run_worker(tmp_path, monkeypatch, _FakeWorkerScheduler("out_of_battle"), nav)
    assert order == ["finish", "judge"]
    assert "正常打完" in caplog.text


def test_worker_stop_during_leave_is_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nav = NavLoop()
    sch = _FakeWorkerScheduler("out_of_battle", stop_during=nav)
    with caplog.at_level(logging.INFO):
        _run_worker(tmp_path, monkeypatch, sch, nav)
    assert "正常打完" not in caplog.text
    assert "用户停止" in caplog.text
