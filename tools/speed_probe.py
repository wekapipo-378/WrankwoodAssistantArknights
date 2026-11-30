#!/usr/bin/env python
"""实机看倍速键状态：1X / 2X / 未知，以及是否在子弹时间（>>>）。

不跑轴、不按键，只读右上角那一小块（100×105）。用来确认模板在这台机器、
这个 UI 缩放下能不能认出来。

用法：
  python tools/speed_probe.py               连续打印
  python tools/speed_probe.py --seconds 10  只跑 10 秒
  python tools/speed_probe.py --save        每次状态变化存一张 ROI 放大图
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import cv2

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from waa.core.capture_stream import CaptureStream  # noqa: E402
from waa.core.speed_icon import (  # noqa: E402
    SpeedIconDetector, SpeedState, crop_speed_roi,
)

TPL_DIR = os.path.join(ROOT, "waa", "templates", "speed_icon")
ROI_DIR = os.path.join(ROOT, "out", "speed_roi")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--window-title", default="明日方舟")
    ap.add_argument("--seconds", type=float, default=0.0,
                    help="跑多少秒后退出；0 = 一直跑")
    ap.add_argument("--interval", type=float, default=0.2,
                    help="打印间隔（秒）")
    ap.add_argument("--save", action="store_true",
                    help="状态变化时存一张 ROI 放大图到 out/speed_roi/")
    args = ap.parse_args()

    import win32gui
    hwnd = win32gui.FindWindow("UnityWndClass", args.window_title)
    if not hwnd:
        print(f"找不到游戏窗口：{args.window_title}")
        return 2

    det = SpeedIconDetector()
    n = det.load_templates(TPL_DIR)
    print(f"窗口 hwnd={hwnd}；已加载 {n} 个预置模板（1X/2X）")
    if n < 2:
        print("模板不全，先跑 tools/build_speed_templates.py")
        return 2

    stream = CaptureStream(hwnd)
    stream.start()
    print("按 Ctrl+C 结束。切到游戏里点右上角的 1X/2X 看它有没有跟着变。\n")

    t0 = time.perf_counter()
    last_print = 0.0
    prev_state = None
    try:
        while True:
            now = time.perf_counter()
            if args.seconds and now - t0 > args.seconds:
                break
            if now - last_print < args.interval:
                time.sleep(0.01)
                continue
            last_print = now

            frame = stream.latest()
            if frame is None:
                continue
            roi = crop_speed_roi(frame)
            st = det.classify_boosted(roi)
            text = ("子弹时间 >>>" if det.last_bullet
                    else (st.name.replace("SPEED_", "") if st
                          != SpeedState.UNKNOWN else "未知"))
            hi = float(roi.max())
            print(f"[{now - t0:6.2f}s] {text:9s} 来源={det.last_source:5s} "
                  f"分数={det.last_score:.2f} 最亮={hi:3.0f}")

            if args.save and st != prev_state:
                os.makedirs(ROI_DIR, exist_ok=True)
                name = time.strftime("%H%M%S") + f"_{text.replace(' ', '')}.png"
                cv2.imwrite(os.path.join(ROI_DIR, name),
                            cv2.resize(roi, None, fx=4, fy=4,
                                       interpolation=cv2.INTER_NEAREST))
                print(f"          已存 {name}")
            prev_state = st
    except KeyboardInterrupt:
        print("\n[probe] 手动结束")
    finally:
        stream.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
