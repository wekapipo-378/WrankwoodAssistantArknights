#!/usr/bin/env python
"""测最短能可靠暂停游戏的按键按住时长。

在游戏运行态反复"按一下 → 看有没有停住 → 恢复"，统计每种按住时长的
成功率与翻面延迟。只发 Space，不动鼠标，不跑轴。

用法：
  python tools/test_hold_time.py
  python tools/test_hold_time.py --holds 8,15,30 --tries 4
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from waa.core.capture_stream import CaptureStream  # noqa: E402
from waa.core.pause_icon import (  # noqa: E402
    IconState, PauseIconDetector, crop_pause_roi,
)
from waa.core.send_input import key_down, key_up  # noqa: E402
from tools.quick_pause import (  # noqa: E402
    TPL_DIR, VK_SPACE, focus_game, is_admin, relaunch_as_admin,
)


def tap(vk: int, hold_ms: float) -> None:
    key_down(vk)
    time.sleep(max(1.0, hold_ms) / 1000.0)
    key_up(vk)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--holds", default="8,12,16,20,25,30,40,50")
    ap.add_argument("--tries", type=int, default=3)
    ap.add_argument("--settle", type=float, default=0.6,
                    help="按下后等多久算失败（秒）")
    ap.add_argument("--no-elevate", action="store_true")
    args = ap.parse_args()
    if not is_admin() and not args.no_elevate:
        print("需要管理员权限（否则按键会被 UIPI 拦掉），正在提权…")
        if relaunch_as_admin():
            return 0
        print("提权被取消，测不准")

    import win32gui
    hwnd = win32gui.FindWindow("UnityWndClass", "明日方舟")
    if not hwnd:
        print("找不到游戏窗口")
        return 2

    stream = CaptureStream(hwnd, min_interval_ms=1)
    stream.start()
    det = PauseIconDetector()
    loaded = det.load_templates(TPL_DIR)
    print(f"窗口 {hwnd}，模板 {loaded} 个")

    def state():
        f = stream.latest()
        if f is None:
            return None
        return det.classify_boosted(crop_pause_roi(f))

    def wait_for(want, timeout):
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < timeout:
            if state() == want:
                return time.perf_counter() - t0
            time.sleep(0.004)
        return None

    def resume() -> bool:
        focus_game(hwnd)
        tap(VK_SPACE, 30)
        return wait_for(IconState.RUNNING, 0.9) is not None

    st = state()
    print(f"当前状态：{st.name if st else '?'}")
    if st != IconState.RUNNING:
        if not resume():
            print("游戏没在运行，先回到战斗再测")
            stream.stop()
            return 3

    holds = [float(x) for x in args.holds.split(",") if x.strip()]
    rows = []
    try:
        for hold in holds:
            ok = 0
            lat = []
            for _ in range(args.tries):
                if state() != IconState.RUNNING:
                    if not resume():
                        continue
                focus_game(hwnd)
                t0 = time.perf_counter()
                tap(VK_SPACE, hold)
                d = wait_for(IconState.PAUSED, args.settle)
                if d is not None:
                    ok += 1
                    lat.append(d * 1000.0)
                    time.sleep(0.12)
                    resume()
                time.sleep(0.12)
            avg = sum(lat) / len(lat) if lat else 0.0
            rows.append((hold, ok, args.tries, avg))
            print(f"  按住 {hold:4.0f}ms -> 成功 {ok}/{args.tries}"
                  f"  翻面 {avg:.0f}ms" if ok else
                  f"  按住 {hold:4.0f}ms -> 成功 0/{args.tries}（被吞）")
    except KeyboardInterrupt:
        print("\n中断")
    finally:
        stream.stop()

    lines = ["== 汇总 ==", "按住(ms)  成功   平均翻面(ms)"]
    for hold, ok, n, avg in rows:
        lines.append(f"{hold:8.0f}  {ok}/{n}   {avg:8.0f}")
    good = [h for h, ok, n, _ in rows if ok == n]
    if good:
        lines.append(f"全部成功的最短按住时长：{min(good):.0f}ms")
    text = "\n".join(lines)
    print("\n" + text)
    try:
        out = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "out", "hold_test.txt")
        with open(out, "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n" + text + "\n")
        print(f"（已写入 {out}）")
    except Exception as exc:
        print(f"写文件失败：{exc!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
