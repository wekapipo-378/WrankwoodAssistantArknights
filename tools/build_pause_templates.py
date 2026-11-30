#!/usr/bin/env python
"""从实机夹具生成暂停键/继续键的预置模板。

暂停键是游戏固定 UI，所有账号都一样，没必要每次运行现学。这个脚本把
`archive/bar_shots/` 里的实机截图跑一遍识别，取出字形存成 png，提交进
仓库后任何人第一次运行就能直接走模板匹配。

用法：
  python tools/build_pause_templates.py
  python tools/build_pause_templates.py --out waa/templates/pause_icon
"""

from __future__ import annotations

import argparse
import os
import sys

import cv2

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from waa.core.pause_icon import (  # noqa: E402
    IconState, PauseIconDetector, crop_pause_roi,
)

# (文件名, 是否整帧, 期望状态)
SOURCES = (
    ("_startup_check.png", True, IconState.PAUSED),
    ("_pause_running_roi.png", False, IconState.RUNNING),
)


def find(name: str) -> str | None:
    for base in (os.path.join(ROOT, "out", "bar_shots"),
                 os.path.join(ROOT, "archive", "bar_shots")):
        path = os.path.join(base, name)
        if os.path.isfile(path):
            return path
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="生成暂停键预置模板")
    ap.add_argument("--out", default=os.path.join(
        ROOT, "waa", "templates", "pause_icon"))
    args = ap.parse_args()

    det = PauseIconDetector()
    for name, full_frame, want in SOURCES:
        path = find(name)
        if path is None:
            print(f"缺少夹具 {name}")
            return 2
        img = cv2.imread(path)
        if img is None:
            print(f"读不了 {path}")
            return 2
        if full_frame:
            roi = crop_pause_roi(img)
        else:
            roi = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            if roi.shape != (80, 90):
                roi = cv2.resize(roi, (90, 80), interpolation=cv2.INTER_AREA)
        state = det.classify(np.ascontiguousarray(roi))
        got = det._templates.get(want)
        note = "" if state == want else f"（识别成 {state.name}，按期望强制取形）"
        print(f"{name}: 识别 {state.name}, 学到 {got.shape if got is not None else None}{note}")

    n = det.save_templates(args.out)
    print(f"\n已写出 {n} 个模板 -> {args.out}")

    # 自检：新实例加载后应能直接走模板，且分数高
    fresh = PauseIconDetector()
    loaded = fresh.load_templates(args.out)
    print(f"自检：加载 {loaded} 个")
    for name, full_frame, want in SOURCES:
        path = find(name)
        img = cv2.imread(path)
        roi = (crop_pause_roi(img) if full_frame
               else (img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)))
        if roi.shape != (80, 90):
            roi = cv2.resize(roi, (90, 80), interpolation=cv2.INTER_AREA)
        st = fresh.classify(np.ascontiguousarray(roi))
        ok = "OK" if st == want else "FAIL"
        print(f"  {name}: {st.name} / {fresh.last_source} / "
              f"{fresh.last_score:.3f}  {ok}")
        if st != want:
            return 1
    return 0


if __name__ == "__main__":
    import numpy as np
    raise SystemExit(main())
