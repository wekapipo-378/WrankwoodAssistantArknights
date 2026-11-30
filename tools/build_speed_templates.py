#!/usr/bin/env python
"""从实机夹具生成倍速键（1X / 2X）的预置模板。

倍速键是固定 UI：同一 UI 缩放下永远长一样，不需要每次运行现学。脚本从
`archive/bar_shots/_speed_{1,2}x_roi.png` 里取出"数字+叉"那一整块（含间距，
这样 1 和 2 的字宽差异也进了模板），存成 png 提交进仓库。

用法：
  python tools/build_speed_templates.py
  python tools/build_speed_templates.py --out waa/templates/speed_icon
"""

from __future__ import annotations

import argparse
import os
import sys

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from waa.core.speed_icon import (  # noqa: E402
    ROI_H, ROI_W, SpeedIconDetector, SpeedState, crop_speed_roi,
)

# (夹具文件, 期望状态, 裁剪框 y0:y1, x0:x1)
SOURCES = (
    ("_speed_1x_roi.png", SpeedState.SPEED_1X, (22, 66), (10, 80)),
    ("_speed_2x_roi.png", SpeedState.SPEED_2X, (20, 66), (6, 86)),
)


def find(name: str) -> str | None:
    for base in (os.path.join(ROOT, "out", "bar_shots"),
                 os.path.join(ROOT, "archive", "bar_shots")):
        path = os.path.join(base, name)
        if os.path.isfile(path):
            return path
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "waa", "templates",
                                                 "speed_icon"))
    args = ap.parse_args()

    det = SpeedIconDetector()
    for name, state, ys, xs in SOURCES:
        path = find(name)
        if path is None:
            print(f"找不到 {name}")
            return 1
        img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if img is None:
            print(f"读不出 {name}")
            return 1
        roi = crop_speed_roi(img)
        tpl = np.ascontiguousarray(roi[ys[0]:ys[1], xs[0]:xs[1]])
        det._templates[int(state)] = tpl
        # 锚点 = 字形在 ROI 里的中心，运行时只搜这个位置 ±2px
        det._anchors[int(state)] = (xs[0] + tpl.shape[1] // 2,
                                    ys[0] + tpl.shape[0] // 2)
        print(f"{name}: ROI {roi.shape[1]}x{roi.shape[0]} -> 模板 "
              f"{tpl.shape[1]}x{tpl.shape[0]}  ({state.name})")

    saved = det.save_templates(args.out)
    print(f"已保存 {saved} 个模板到 {args.out}")

    # 自检：两个素材互相比一次
    print("\n自检：")
    ok = True
    for name, state, _, _ in SOURCES:
        img = cv2.imread(find(name), cv2.IMREAD_GRAYSCALE)
        roi = crop_speed_roi(img)
        got = det.classify_boosted(roi)
        mark = "OK" if got == state else "FAIL"
        if got != state:
            ok = False
        print(f"  {name:22s} -> {got.name:9s} "
              f"({det.last_source}, {det.last_score:.3f}) {mark}")
    print("\nRESULT:", "ALL PASS" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
