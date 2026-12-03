"""素材截图工具 tools/nav_snap.py 的离线测试（假窗口、假抓屏）。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import pytest

import tools.nav_snap as nav_snap
from tools.nav_snap import SnapError
from waa.platform import CaptureBus

WHEN = datetime(2026, 12, 2, 15, 30, 0, 123456)


def _image(w: int = 1920, h: int = 1080) -> np.ndarray:
    rng = np.random.default_rng(7)
    return rng.integers(0, 256, size=(h, w, 3), dtype=np.uint8)


def _read(path: Path) -> np.ndarray:
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)


class _FakeBus(CaptureBus):
    """真的 CaptureBus，只把 WGC 换成喂一张假画面。"""

    def __init__(self, hwnd: int, img: np.ndarray | None, error: Exception | None = None) -> None:
        super().__init__(hwnd)
        self._img = img
        self._start_error = error
        self.stopped = 0

    def start(self, timeout: float = 3.0) -> None:
        if self._start_error is not None:
            raise self._start_error
        if self._img is not None:
            self.feed_frame(self._img)

    def stop(self, timeout: float = 1.0) -> None:
        self.stopped += 1


def _grab(bus: _FakeBus, *, hwnd: int | None = 42, client=(0, 0, 1920, 1080)) -> np.ndarray:
    return nav_snap.grab_frame(
        find_window=lambda: hwnd,
        get_client_rect=lambda _hwnd: client,
        bus_factory=lambda _hwnd: bus,
    )


def test_saved_png_is_pixel_identical_in_chinese_path(tmp_path):
    img = _image()
    bus = _FakeBus(42, img)
    path, notes = nav_snap.snap_once(
        "A1", out_dir=tmp_path / "素材 截图", grab=lambda: _grab(bus), now=lambda: WHEN
    )
    assert path == tmp_path / "素材 截图" / "A1_20261202_153000_123_1920x1080.png"
    assert np.array_equal(_read(path), img)
    assert notes == []
    assert bus.stopped == 1


def test_existing_file_is_never_overwritten(tmp_path):
    first = _image()
    path, _ = nav_snap.snap_once("A1", out_dir=tmp_path, grab=lambda: first, now=lambda: WHEN)
    with pytest.raises(SnapError, match="没有覆盖"):
        nav_snap.snap_once(
            "A1", out_dir=tmp_path, grab=lambda: np.zeros_like(first), now=lambda: WHEN
        )
    assert np.array_equal(_read(path), first)
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ((1920, 1080), []),
        ((1280, 720), []),
        ((1920, 1200), ["16:9"]),
        ((960, 540), ["小于"]),
        ((1024, 768), ["16:9", "小于"]),
    ],
)
def test_odd_sizes_are_saved_with_notes(tmp_path, size, expected):
    path, notes = nav_snap.snap_once("A1", out_dir=tmp_path, grab=lambda: _image(*size))
    assert path.is_file()
    assert len(notes) == len(expected)
    assert all(word in note for word, note in zip(expected, notes, strict=True))


@pytest.mark.parametrize("tag", ["", "   ", "a/b", "..\\x", "A:1", "A?", "x" * 41])
def test_bad_tag_saves_nothing_and_does_not_grab(tmp_path, tag):
    def _no_grab() -> np.ndarray:
        raise AssertionError("编号不对时不应该抓屏")

    with pytest.raises(SnapError):
        nav_snap.snap_once(tag, out_dir=tmp_path, grab=_no_grab)
    assert list(tmp_path.iterdir()) == []


def test_chinese_tag_is_allowed():
    assert nav_snap.check_tag(" 结算页-1 ") == "结算页-1"


def test_no_window_and_minimized_do_not_start_capture():
    bus = _FakeBus(42, _image(), error=AssertionError("不应该开抓屏"))
    with pytest.raises(SnapError, match="没找到"):
        _grab(bus, hwnd=None)
    with pytest.raises(SnapError, match="最小化"):
        _grab(bus, client=(0, 0, 0, 0))
    assert bus.stopped == 0


def test_capture_failure_is_reported_and_bus_is_stopped():
    bus = _FakeBus(42, None, error=TimeoutError("no frame"))
    with pytest.raises(SnapError, match="抓屏失败"):
        _grab(bus)
    assert bus.stopped == 1

    empty = _FakeBus(42, None)
    with pytest.raises(SnapError, match="没有收到画面"):
        _grab(empty)
    assert empty.stopped == 1


class _FakeHotkeys:
    ok = True
    last: _FakeHotkeys | None = None

    def __init__(self) -> None:
        self.stopped = False
        _FakeHotkeys.last = self

    def register(self, spec, callback):
        self.spec, self.callback = spec, callback
        return 1

    def start(self):
        return {1: self.ok}

    def stop(self):
        self.stopped = True


def test_main_uses_current_tag_and_quits(monkeypatch, capsys):
    monkeypatch.setattr(nav_snap, "GlobalHotkeyManager", _FakeHotkeys)
    monkeypatch.setattr(nav_snap, "ensure_dpi_awareness", lambda: True)
    tags: list[str] = []

    def fake_snap(tag):
        tags.append(nav_snap.check_tag(tag))
        return Path("x.png"), ["提醒一下"]

    monkeypatch.setattr(nav_snap, "snap_once", fake_snap)
    answers = iter(["A1", "A/2", "A3", "q"])

    def fake_input(_prompt):
        _FakeHotkeys.last.callback()  # 每次等输入时按一次 F9
        return next(answers)

    monkeypatch.setattr("builtins.input", fake_input)
    assert nav_snap.main() == 0
    assert _FakeHotkeys.last.spec == "F9"
    assert _FakeHotkeys.last.stopped
    # 第一次还没填编号 → 没存；填错编号 A/2 → 沿用 A1
    assert tags == ["A1", "A1", "A3"]
    out = capsys.readouterr().out
    assert "[没存]" in out and "[编号没改，当前是 A1]" in out and "提醒一下" in out


def test_main_exits_when_hotkey_is_taken(monkeypatch, capsys):
    class _Taken(_FakeHotkeys):
        ok = False

    monkeypatch.setattr(nav_snap, "GlobalHotkeyManager", _Taken)
    monkeypatch.setattr(nav_snap, "ensure_dpi_awareness", lambda: True)
    assert nav_snap.main() == 1
    assert "占用" in capsys.readouterr().out
    assert _FakeHotkeys.last.stopped


def test_tool_never_touches_input_or_local_service():
    src = Path(nav_snap.__file__).read_text(encoding="utf-8")
    for word in ("mouse_", "press_key", "key_down", "focus_window", "TouchDevice", "8765", "urllib"):
        assert word not in src
    assert nav_snap.OUT_DIR == Path(__file__).resolve().parents[2] / "out" / "nav_shots"
