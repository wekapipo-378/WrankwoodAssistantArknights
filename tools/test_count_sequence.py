"""把真实截图按顺序喂给 WAAFrameCounter，检查帧号是否严格 +1。

这是“记帧”真正的验收口径：量宽度对，不等于帧号对。
"""
from __future__ import annotations
import os, sys

import cv2
import numpy as np

ROOT = r"C:\Tools\WrankwoodAssistantArknights"
sys.path.insert(0, ROOT)
from waa.core.frame_counter import WAAFrameCounter  # noqa: E402

for base in (os.path.join(ROOT, "out", "bar_shots"),
             os.path.join(ROOT, "archive", "bar_shots")):
    if os.path.isdir(base):
        SHOTS = base
        break
else:
    raise SystemExit("no fixtures")


def load(phase_dir, i):
    img = cv2.imread(os.path.join(SHOTS, phase_dir, f"{i:02d}.png"))
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def run(label, frames, rate=100.0, verbose=False):
    c = WAAFrameCounter(rate_percent=rate, auto_detect=True,
                        rate_candidates=[rate])
    deltas = []
    prev = None
    for name, g in frames:
        c.update(g)
        if prev is None:
            prev = c.current_frame()
            continue
        deltas.append((name, c.current_frame() - prev, c.warn))
        prev = c.current_frame()
    bad = [(n, d, w) for n, d, w in deltas if d != 1]
    print(f"\n[{label}] 期望每帧 +1，实际异常 {len(bad)}/{len(deltas)}")
    if bad:
        for n, d, w in bad[:25]:
            print(f"   {n}: delta={d} {w[:40]}")
    print(f"   最终帧号={c.current_frame()} 期望={len(frames)}")
    return bad


def seq(phase, rounds=3, transform=None):
    out = []
    for r in range(rounds):
        for i in range(1, 31):
            g = load(phase, i)
            if transform:
                g = transform(g)
            out.append((f"{phase}#{r}:{i:02d}", g))
    return out


def bright(g):
    return np.clip(g.astype(np.int16) + 120, 0, 255).astype(np.uint8)


def lowcon(g):
    return np.clip(180.0 + 0.3 * (g.astype(np.float32) - 67.0), 0, 255).astype(np.uint8)


if __name__ == "__main__":
    run("pre 原始", seq("pre"))
    run("pre 亮背景+120", seq("pre", transform=bright))
    run("pre 低对比度", seq("pre", transform=lowcon))
    run("post 原始", seq("post"))
    run("post 亮背景+120", seq("post", transform=bright))
