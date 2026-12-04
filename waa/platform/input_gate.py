"""F8 急停的闸门：关上后，触控和键鼠的「按下 / 点击 / 拖动」一律不发，「松开」照常放行。

WAA 的每一下点击、按键都从这里过。关闸时会等正在做的那一下（按下 + 松开）做完，
再把还按着的键、鼠标键、触控松开，之后 WAA 就直接退出。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

_TOUCH_PRESS = frozenset({"tap", "click", "touch_down", "touch_move", "drag", "inject"})
_TOUCH_RELEASE = frozenset({"touch_up"})
_INPUT_PRESS = frozenset(
    {"key_down", "press_key", "mouse_down", "mouse_click", "set_cursor", "mouse_move_abs"}
)
_INPUT_RELEASE = frozenset({"key_up", "mouse_up"})


class InputGateClosed(RuntimeError):
    """F8 急停后还想点击 / 按键。"""


class InputGate:
    """全程只有一个；``close()`` 之后不能再打开。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._closed = False
        self._touch_held: tuple[Any, int, int] | None = None
        self._keys_held: dict[int, Any] = {}
        self._mouse_held: dict[str, Any] = {}

    @property
    def closed(self) -> bool:
        return self._closed

    def touch(self, device: Any) -> _Gated:
        return _Gated(self, device, _TOUCH_PRESS, _TOUCH_RELEASE)

    def input(self, module: Any) -> _Gated:
        return _Gated(self, module, _INPUT_PRESS, _INPUT_RELEASE)

    def close(self, *, timeout: float = 1.0) -> None:
        """关闸，并松开还按着的东西。最多等 ``timeout`` 秒让正在做的那一下做完。"""
        got = self._lock.acquire(timeout=timeout)
        if not got:
            logger.warning("急停：%.1f 秒内没等到正在做的那一下做完，直接关闸", timeout)
        try:
            self._closed = True
            releases: list[tuple[str, Callable[[], Any]]] = []
            if self._touch_held is not None:
                dev, x, y = self._touch_held
                releases.append((f"触控 ({x}, {y})", lambda: dev.touch_up(x, y)))
            for vk, mod in self._keys_held.items():
                releases.append((f"按键 0x{vk:x}", lambda m=mod, v=vk: m.key_up(v)))
            for button, mod in self._mouse_held.items():
                releases.append((f"鼠标 {button}", lambda m=mod, b=button: m.mouse_up(b)))
            self._touch_held = None
            self._keys_held.clear()
            self._mouse_held.clear()
            for what, fn in releases:
                try:
                    fn()
                    logger.info("急停：松开还按着的%s", what)
                except Exception:
                    logger.exception("急停：松开%s失败", what)
        finally:
            if got:
                self._lock.release()

    def _note(self, target: Any, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        if name in ("touch_down", "touch_move"):
            self._touch_held = (target, int(args[0]), int(args[1]))
        elif name == "touch_up":
            self._touch_held = None
        elif name == "key_down":
            self._keys_held[int(args[0])] = target
        elif name == "key_up":
            self._keys_held.pop(int(args[0]), None)
        elif name == "mouse_down":
            self._mouse_held[str(kwargs.get("button", args[0] if args else "left"))] = target
        elif name == "mouse_up":
            self._mouse_held.pop(str(kwargs.get("button", args[0] if args else "left")), None)


class _Gated:
    """包一层触控设备或键鼠模块：按下类先看闸门，松开类照常放行，其它原样转发。"""

    def __init__(
        self, gate: InputGate, target: Any, press: frozenset[str], release: frozenset[str]
    ) -> None:
        self._gate = gate
        self._target = target
        self._press = press
        self._release = release

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if name not in self._press and name not in self._release:
            return attr
        gate, target, is_press = self._gate, self._target, name in self._press

        def call(*args: Any, **kwargs: Any) -> Any:
            with gate._lock:
                if is_press and gate._closed:
                    raise InputGateClosed(f"F8 急停后不再发送 {name}")
                result = attr(*args, **kwargs)
                gate._note(target, name, args, kwargs)
                return result

        return call
