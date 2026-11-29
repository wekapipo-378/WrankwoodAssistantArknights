"""双电平自适应阈值回归：真实截图 + 亮背景/低对比度变体。"""

from __future__ import annotations

import os
import sys

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from waa.core.frame_counter import FILL_WIDTHS, measure_bar  # noqa: E402

# 夹具可能在 out/ 或 archive/（仓库整理后落在这里）
for base in (os.path.join(ROOT, "out", "bar_shots"),
             os.path.join(ROOT, "archive", "bar_shots")):
    if os.path.isdir(base):
        SHOTS = base
        break
else:
    raise SystemExit("找不到 bar_shots 夹具")

EXPECT_PRE = [0, 0] + FILL_WIDTHS      # phase 0/1 宽度 0，phase 2..29
EXPECT_POST = [180, 0] + FILL_WIDTHS   # phase 30 满条，然后 0, 5..174


def load(phase_dir: str, i: int):
    img = cv2.imread(os.path.join(SHOTS, phase_dir, f"{i:02d}.png"))
    if img is None:
        raise FileNotFoundError(os.path.join(SHOTS, phase_dir,
                                             f"{i:02d}.png"))
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def widths(phase_dir: str):
    return [measure_bar(load(phase_dir, i))[0] for i in range(1, 31)]


def check(cond: bool, label: str) -> bool:
    print(("PASS " if cond else "FAIL ") + label)
    return bool(cond)


def main() -> int:
    checks = []
    pre = widths("pre")
    post = widths("post")
    checks.append(check(pre == EXPECT_PRE, f"pre 宽度 = {pre}"))
    checks.append(check(post == EXPECT_POST, f"post 宽度 = {post}"))
    checks.append(check(post[0] == 180 and pre[-1] == 174,
                        "满条 180 与 174 能区分"))

    # 整体提亮（模拟亮背景/半透明条整体变亮）：宽度不应变化
    bright = []
    for i in range(1, 31):
        g = np.clip(load("pre", i).astype(np.int16) + 120,
                    0, 255).astype(np.uint8)
        bright.append(measure_bar(g)[0])
    checks.append(check(bright == EXPECT_PRE,
                        f"亮背景 +120 宽度 = {bright}"))

    # 低对比度（模拟半透明填充在亮背景上对比度降低）
    low = []
    for i in range(1, 31):
        g = load("pre", i).astype(np.float32)
        g = np.clip(180.0 + 0.3 * (g - 67.0), 0, 255).astype(np.uint8)
        low.append(measure_bar(g)[0])
    checks.append(check(low == EXPECT_PRE,
                        f"低对比度宽度 = {low}"))

    print("RESULT:", "ALL PASS" if all(checks) else "HAS FAILURES")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
