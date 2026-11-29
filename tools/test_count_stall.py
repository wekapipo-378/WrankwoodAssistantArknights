"""模拟真实采样：跳着喂帧（2 倍速 / 抓屏卡顿），看帧号是否会永久锁不上。

真机上一秒最多走 60 帧（2 倍速），所以这里用虚拟时钟把每次采样
按 steps/60 秒推进，计数器拿到的 dt 就是真实的采样间隔。
"""
import os, sys
import types

import cv2

ROOT = r"C:\Tools\WrankwoodAssistantArknights"
sys.path.insert(0, ROOT)
from waa.core import frame_counter as fc  # noqa: E402

SHOTS = os.path.join(ROOT, "archive", "bar_shots")


def img(n):
    n = n % 30
    i = 1 if n == 0 else n + 1
    p = os.path.join(SHOTS, "pre", f"{i:02d}.png")
    return cv2.cvtColor(cv2.imread(p), cv2.COLOR_BGR2GRAY)


def with_clock():
    clock = {"t": 1000.0}
    fc.time = types.SimpleNamespace(perf_counter=lambda: clock["t"])
    return clock


def run(label, steps, dt_per_step=1 / 60):
    """steps 每项是帧步进数，或 (帧步进数, 这一拍的 dt 秒)。"""
    clock = with_clock()
    c = fc.WAAFrameCounter(rate_percent=100.0, auto_detect=True,
                           rate_candidates=[100])
    phase = 0
    c.update(img(phase))
    base = c.current_frame()
    truth = 0
    bad = []
    warns = []
    for s in steps:
        if isinstance(s, tuple):
            s, dt = s
        else:
            dt = s * dt_per_step
        clock["t"] += dt
        phase = (phase + s) % 30
        truth += s
        before = c.current_frame()
        c.update(img(phase))
        got = c.current_frame() - before
        if got != s:
            bad.append((truth, s, got, c.warn[:40]))
        if c.warn:
            warns.append(c.warn[:40])
    print(f"\n[{label}] 步进异常 {len(bad)}/{len(steps)}  "
          f"真实帧={truth} 计数帧={c.current_frame() - base}")
    for b in bad[:12]:
        print(f"   真实+{b[1]} 计数+{b[2]}  {b[3]}")
    for w in warns[:3]:
        print(f"   warn: {w}")
    return bad


if __name__ == "__main__":
    run("每 1 帧采样（理想）", [1] * 40)
    run("2 倍速：每 60ms 采样（前进 4 帧）", [4] * 20)
    run("抓屏卡顿一次（跳过 20 帧）", [3] * 5 + [20] + [3] * 10)
    run("切后台 1.2 秒（跳过 72 帧）", [3] * 5 + [72] + [3] * 10)
    run("游戏暂停 1.2 秒（条不动）", [3] * 5 + [(0, 1.2)] * 2 + [3] * 10)
    run("暂停 8 采样不动再继续", [3] * 5 + [0] * 8 + [3] * 10)
