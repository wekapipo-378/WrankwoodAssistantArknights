"""步骤 5-5d：F8 急停的闸门。关上后按下 / 点击 / 拖动一律不发，松开照常放行。"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from waa.platform.input_gate import InputGate, InputGateClosed


class _Raw:
    """假的触控 / 键鼠：记下每次调用。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        def call(*a: Any, **_k: Any) -> None:
            self.calls.append(f"{name}{a}")

        return call


def test_open_gate_passes_everything() -> None:
    raw = _Raw()
    gate = InputGate()
    t = gate.touch(raw)
    t.tap(1, 2)
    t.touch_down(3, 4)
    t.touch_up(3, 4)
    assert raw.calls == ["tap(1, 2)", "touch_down(3, 4)", "touch_up(3, 4)"]


@pytest.mark.parametrize("name", ["tap", "click", "touch_down", "touch_move", "drag", "inject"])
def test_closed_gate_blocks_touch_press(name: str) -> None:
    raw = _Raw()
    gate = InputGate()
    gate.close()
    with pytest.raises(InputGateClosed):
        getattr(gate.touch(raw), name)(1, 2)
    assert raw.calls == []


@pytest.mark.parametrize(
    "name", ["key_down", "press_key", "mouse_down", "mouse_click", "set_cursor", "mouse_move_abs"]
)
def test_closed_gate_blocks_input_press(name: str) -> None:
    raw = _Raw()
    gate = InputGate()
    gate.close()
    with pytest.raises(InputGateClosed):
        getattr(gate.input(raw), name)(1)
    assert raw.calls == []


def test_close_releases_what_is_held() -> None:
    touch_raw, key_raw = _Raw(), _Raw()
    gate = InputGate()
    t, k = gate.touch(touch_raw), gate.input(key_raw)
    t.touch_down(10, 20)
    t.touch_move(30, 40)
    k.key_down(0x45)
    k.key_down(0x1B)
    k.key_up(0x1B)
    k.mouse_down("left")
    gate.close()
    assert touch_raw.calls[-1] == "touch_up(30, 40)"  # 在最后的位置松开
    assert "key_up(69,)" in key_raw.calls  # 0x45 还按着，补松开
    assert key_raw.calls.count("key_up(27,)") == 1  # 已松开的不重复
    assert key_raw.calls[-1] in ("mouse_up('left',)", "key_up(69,)")
    assert "mouse_up('left',)" in key_raw.calls


def test_release_still_allowed_after_close() -> None:
    raw = _Raw()
    gate = InputGate()
    gate.close()
    gate.input(raw).key_up(0x45)
    gate.touch(raw).touch_up(1, 2)
    assert raw.calls == ["key_up(69,)", "touch_up(1, 2)"]


def test_close_waits_for_click_in_progress() -> None:
    """正在点的一下（按下 + 松开）做完才关闸，不会留下半截。"""
    inside, go = threading.Event(), threading.Event()
    log: list[str] = []

    class _Slow:
        def click(self, *_a: Any) -> None:
            log.append("down")
            inside.set()
            go.wait(2)
            log.append("up")

    gate = InputGate()
    th = threading.Thread(target=gate.touch(_Slow()).click, args=(1, 2))
    th.start()
    inside.wait(2)
    closer = threading.Thread(target=lambda: (gate.close(), log.append("closed")))
    closer.start()
    closer.join(0.1)
    assert log == ["down"]  # 还没关上
    go.set()
    th.join(2)
    closer.join(2)
    assert log == ["down", "up", "closed"]


def test_other_attributes_pass_through() -> None:
    class _Dev:
        name = "dev"

        def close(self) -> str:
            return "closed"

    gate = InputGate()
    gate.close()
    t = gate.touch(_Dev())
    assert t.name == "dev"
    assert t.close() == "closed"
