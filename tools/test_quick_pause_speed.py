#!/usr/bin/env python
"""quick_pause 倍速键触发（开局帧 S）的离线回归。

覆盖：
- 跳变判据：前一帧 <200、这一帧 >=245 才算开局帧
- 倍速键区域外的亮点不算
- 认出暂停键（A）之后，倍速键一跳亮就按，并记下 A->S
- 没认出 A 时倍速键跳亮不按（防止菜单里误按 Esc）
- 本来就接近白、没有跳变的不按，3 秒后报超时
- A 认晚了（倍速键已是白的）不按，报超时
- predict 仍按 A+delay 按；cap/bar 已删除

暂停键识别用脚本序列代替，只测状态机；画面是合成的纯色图。
"""

from __future__ import annotations

import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.quick_pause import (  # noqa: E402
    GIVE_UP_S, EntryPause, is_game_start, speed_peak,
)
from waa.core.buttons import SPEED_WHITE_ROI  # noqa: E402
from waa.core.pause_icon import IconState  # noqa: E402

CHECKS: list[bool] = []
FPS = 60.0


def check(ok: bool, msg: str) -> None:
    CHECKS.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {msg}")


def frame_with_speed(value: int) -> np.ndarray:
    """1920×1080 暗图，倍速键区域整块填成 value。"""
    img = np.full((1080, 1920, 3), 30, np.uint8)
    x0, y0, x1, y1 = SPEED_WHITE_ROI
    img[y0:y1, x0:x1] = value
    return img


def make_ep(trigger: str = "speed", delay: float = 1.65) -> EntryPause:
    ep = EntryPause(trigger=trigger, delay=delay, simulate=True,
                    auto_reset=True, detect="tpl")
    ep.save_roi = None          # 测试不往 out/ 写诊断图
    return ep


def play(ep: EntryPause, script: list[tuple[IconState, int]]) -> list:
    """按脚本逐帧喂：(暂停键状态, 倍速键亮度)。返回 feed 的返回值序列。"""
    states = iter([s for s, _ in script])
    ep._state = lambda frame: next(states)
    out = []
    for i, (_, sp) in enumerate(script):
        out.append(ep.feed(frame_with_speed(sp), i / FPS))
    return out


def test_jump_rule() -> None:
    print("跳变判据")
    check(is_game_start(150, 255), "150 -> 255 算开局帧")
    check(is_game_start(199, 245), "199 -> 245（两个边界）算开局帧")
    check(not is_game_start(200, 255), "200 -> 255 不算（前一帧不够暗）")
    check(not is_game_start(240, 255), "240 -> 255 不算（AFA 绝对阈值会误触发的情况）")
    check(not is_game_start(150, 244), "150 -> 244 不算（没到纯白）")
    check(not is_game_start(None, 255), "没有前一帧不算")


def test_speed_peak() -> None:
    print("倍速键亮度")
    check(speed_peak(frame_with_speed(255)) == 255, "区域内纯白读到 255")
    check(speed_peak(frame_with_speed(150)) == 150, "区域内 150 读到 150")
    img = np.full((1080, 1920, 3), 30, np.uint8)
    img[500:520, 900:960] = 255          # 区域外的亮点
    check(speed_peak(img) == 30, "区域外的亮点不算")
    small = np.full((720, 1280, 3), 30, np.uint8)
    x0, y0, x1, y1 = (round(v * 1280 / 1920) for v in SPEED_WHITE_ROI)
    small[y0:y1, x0:x1] = 255
    check(speed_peak(small) >= 245, "1280×720 也能读到（先缩放到 1920）")


def test_press_on_start() -> None:
    print("认出 A 后倍速键跳亮就按")
    ep = make_ep()
    U, R = IconState.UNKNOWN, IconState.RUNNING
    script = ([(U, 150)] * 5 + [(R, 150)] * 100 + [(R, 255)]
              + [(R, 255)] * 3)
    out = play(ep, script)
    press_idx = [i for i, a in enumerate(out) if a == "press"]
    check(press_idx == [105], f"只在跳亮那一帧按一次（实际 {press_idx}）")
    check(len(ep.events) == 1, "记了一段进关")
    if ep.events:
        e = ep.events[0]
        want = (105 - 5) / FPS
        check(e["a_to_s"] is not None and abs(e["a_to_s"] - want) < 1e-6,
              f"A->S = {want:.3f}s（实际 {e['a_to_s']}）")
        check(abs(e["t_press"] - 105 / FPS) < 1e-6, "按键时刻 = 开局帧时刻")


def test_no_gate_no_press() -> None:
    print("没认出 A 不按")
    ep = make_ep()
    U = IconState.UNKNOWN
    out = play(ep, [(U, 150)] * 10 + [(U, 255)] * 10)
    check("press" not in out, "暂停键没出现时倍速键跳亮不按")
    check(ep.events == [], "没有记任何进关")


def test_near_white_times_out() -> None:
    print("接近白、没有跳变的不按")
    ep = make_ep()
    U, R = IconState.UNKNOWN, IconState.RUNNING
    n = int((GIVE_UP_S + 0.5) * FPS)
    script = [(U, 240)] * 3 + [(R, 240)] * 30 + [(R, 255)] + [(R, 255)] * n
    out = play(ep, script)
    check("press" not in out, "240 -> 255 不按")
    check(len(ep.events) == 1 and ep.events[0]["frame"] is None,
          "超时记一段失败、没有落点")
    if ep.events:
        check("超时：没等到开局帧" in ep.events[0]["note"],
              f"备注是超时（实际 {ep.events[0]['note']}）")
        check(ep.events[0]["a_to_s"] is None, "没等到 S 时 A->S 为空")


def test_late_gate_times_out() -> None:
    print("A 认晚了（倍速键已经是白的）不按")
    ep = make_ep()
    U, R = IconState.UNKNOWN, IconState.RUNNING
    n = int((GIVE_UP_S + 0.5) * FPS)
    out = play(ep, [(U, 255)] * 3 + [(R, 255)] * n)
    check("press" not in out, "没有跳变就不按，不补按")
    check(len(ep.events) == 1 and "超时" in ep.events[0]["note"], "报超时")


def test_predict_still_works() -> None:
    print("predict 仍按 A+delay")
    ep = make_ep("predict", delay=1.0)
    U, R = IconState.UNKNOWN, IconState.RUNNING
    out = play(ep, [(U, 150)] * 2 + [(R, 150)] * 90)
    press_idx = [i for i, a in enumerate(out) if a == "press"]
    check(press_idx == [62], f"A 后 1.0s（第 62 帧）按（实际 {press_idx}）")
    if ep.events:
        check(ep.events[0]["a_to_s"] is None, "predict 不量 A->S")


def test_removed_triggers() -> None:
    print("已删除的触发方式")
    for name in ("cap", "bar"):
        try:
            EntryPause(trigger=name, simulate=True)
            ok = False
        except ValueError:
            ok = True
        check(ok, f"--trigger {name} 已不可用")
    check(EntryPause(simulate=True).trigger == "speed", "默认触发是 speed")


def main() -> int:
    test_jump_rule()
    test_speed_peak()
    test_press_on_start()
    test_no_gate_no_press()
    test_near_white_times_out()
    test_late_gate_times_out()
    test_predict_still_works()
    test_removed_triggers()
    passed = sum(CHECKS)
    print(f"\n{passed}/{len(CHECKS)} 通过")
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
