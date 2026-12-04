"""自动重进用的真鼠标：只在 1920x1080 的游戏画面里点，点完把鼠标停到左下角。

从 ``tools/nav_click.py`` 原样搬来，正式代码不能反过来 import tools。
停下时的原因由调用方传入：验收工具是「按了 F8」，WAA 里是网页停止。
"""

from __future__ import annotations

import ctypes
import threading
import time
from collections.abc import Callable
from ctypes import wintypes

from waa.platform import client_rect, is_foreground, mouse_click, set_cursor

from .nav_policy import REF_H, REF_W, Point

SETTLE_S = 0.15  # 松开后等游戏收到，再移开鼠标


def cursor_pos() -> Point:
    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        raise OSError("读不到鼠标位置")
    return pt.x, pt.y


class WinHands:
    """真鼠标。只在 1920x1080 的游戏画面里点。"""

    def __init__(
        self,
        hwnd: int,
        stop: threading.Event,
        *,
        stop_text: str,
        rect: Callable[[int], tuple[int, int, int, int]] = client_rect,
        foreground: Callable[[int], bool] = is_foreground,
        click: Callable[[int, int], None] = mouse_click,
        move: Callable[[int, int], None] = set_cursor,
        cursor: Callable[[], Point] = cursor_pos,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._hwnd, self._stop, self._stop_text = hwnd, stop, stop_text
        self._rect, self._foreground = rect, foreground
        self._click, self._move, self._cursor, self._sleep = click, move, cursor, sleep

    def problem(self) -> str | None:
        if self._stop.is_set():
            return self._stop_text
        if not self._foreground(self._hwnd):
            return "游戏不在前台"
        _x, _y, w, h = self._rect(self._hwnd)
        if (w, h) != (REF_W, REF_H):
            return f"游戏画面是 {w}x{h}，不是 {REF_W}x{REF_H}"
        return None

    def mouse(self) -> Point:
        return self._cursor()

    def click(self, point: Point) -> Point:
        x, y, _w, _h = self._rect(self._hwnd)
        at = (x + point[0], y + point[1])
        self._click(*at)
        self._sleep(SETTLE_S)
        return at

    def park(self) -> Point:
        x, y, _w, h = self._rect(self._hwnd)
        at = (x + 20, y + h - 20)  # 左下角，和打轴时停鼠标的位置一样
        self._move(*at)
        return at
