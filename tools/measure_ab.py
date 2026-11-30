"""直接量 A→B：逐帧读取录像，记录每次进关的

    A = 暂停键第一次被判为 RUNNING 的那一帧（图标出现）
    B = 费用条 phase 由 0 -> 1 的那一帧（条帽由暗变亮，第 1 帧）

两者都用同一套识别、同一条时间轴，谁也不依赖“落点”，所以能回答
“A→B 到底固不固定”这个问题。

用法：
    python tools/measure_ab.py "C:/path/a.mp4" ["C:/path/b.mp4" ...]
"""
import argparse
import os
import sys

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from waa.core.frame_counter import classify_frame, normalize_frame  # noqa: E402
from waa.core.pause_icon import (  # noqa: E402
    IconState, PauseIconDetector, crop_pause_roi,
)

TPL_DIR = os.path.join(ROOT, "waa", "templates", "pause_icon")


class Entry:
    def __init__(self, idx, t):
        self.idx = idx            # A 的帧号
        self.t = t                # A 的时间
        self.b_idx = None
        self.b_t = None
        self.score = 0.0
        self.source = ""

    @property
    def gap_frames(self):
        return None if self.b_idx is None else self.b_idx - self.idx

    @property
    def gap_ms(self):
        return None if self.gap_frames is None else self.gap_ms_raw

    def set_b(self, idx, t, fps):
        self.b_idx = idx
        self.b_t = t
        self.gap_ms_raw = (t - self.t) * 1000.0


def scan(path: str, max_seconds: float | None = None):
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise SystemExit(f"打不开 {path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 60.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

    det = PauseIconDetector()
    det.load_templates(TPL_DIR)

    entries: list[Entry] = []
    run = 0
    gap = 99
    first_idx = None
    first_t = None
    seen_run = False     # 只认 UNKNOWN -> RUNNING 的一次新进关
    cooldown = 0

    phases: list[int] = []
    widths: list[int] = []
    idx = 0
    while idx < total:
        ok, frame = cap.read()
        if not ok:
            break
        t = idx / fps
        if max_seconds and t > max_seconds:
            break

        st = det.classify_boosted(crop_pause_roi(frame))

        # ---- A：连续 2 帧 RUNNING（中间允许隔 2 帧），记第一帧 ----
        if st == IconState.RUNNING:
            if gap <= 2:
                run += 1
            else:
                run = 1
                first_idx, first_t = idx, t
            gap = 0
            if run >= 2 and cooldown == 0 and not seen_run:
                seen_run = True
                e = Entry(first_idx, first_t)
                e.score = det.last_score
                e.source = det.last_source
                entries.append(e)
            if run >= 2:
                cooldown = 30          # 防止同一段进关反复认
        else:
            gap += 1
            if gap > 2:
                run = 0
            if st == IconState.UNKNOWN:
                cooldown = max(0, cooldown - 1)
                if gap > 20:
                    seen_run = False

        # ---- 先记录 phase 序列，B 留到读完再验证 ----
        bar = classify_frame(normalize_frame(
            cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)))
        phases.append(-1 if bar.phase is None else int(bar.phase))
        widths.append(int(bar.width))
        idx += 1

    cap.release()
    _pair_b(entries, phases, widths, fps)
    return fps, entries


def _pair_b(entries, phases, widths, fps) -> None:
    """给每个 A 配一个可信的 B。

    B = 费用条第一次 The 出现可见填充（w 从 0 涨到 5，也就是 2/30），并且
    之前 10 帧都是空的、之后还会继续涨。

    为什么不用 phase 0->1：HUD 淡入期 phase 会卡在 1（w=0）长达 0.85s，
    还会在 1 和 23/24（假宽度 136~143）之间乱跳，不能当起点。
    """
    import statistics

    n = len(widths)
    for e in entries:
        for i in range(max(e.idx + 1, 10), n):
            w = widths[i]
            if not (5 <= w <= 40):
                continue
            if statistics.median(widths[i - 10:i]) > 2:
                continue
            if max(widths[i:i + 15]) < 12:
                continue
            e.set_b(i, i / fps, fps)
            break


def report(path: str, fps: float, entries: list[Entry]) -> None:
    print(f"\n===== {os.path.basename(path)}  ({fps:.1f}fps)")
    if not entries:
        print("  没有识别到进关")
        return
    print("  #  A(s)     A帧   B(s)     B帧   B-A帧  B-A(ms)  A识别")
    gaps = []
    for i, e in enumerate(entries, 1):
        if e.b_idx is None:
            print(f"  {i}  {e.t:7.3f}  {e.idx:5d}   ——      ——     ——      ——"
                  f"     {e.source}/{e.score:.2f}")
            continue
        gaps.append(e.gap_frames)
        print(f"  {i}  {e.t:7.3f}  {e.idx:5d}  {e.b_t:7.3f}  {e.b_idx:5d}"
              f"   {e.gap_frames:5d}  {e.gap_ms:8.0f}   {e.source}/{e.score:.2f}")
    if gaps:
        arr = np.array(gaps, dtype=float)
        print(f"  B-A: min={arr.min():.0f} max={arr.max():.0f} "
              f"mean={arr.mean():.1f} 跨度={arr.max() - arr.min():.0f} 帧"
              f"（{arr.max() - arr.min():.0f} 帧 = "
              f"{(arr.max() - arr.min()) * 1000.0 / fps:.0f}ms）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--max-seconds", type=float, default=None)
    args = ap.parse_args()
    for path in args.videos:
        fps, entries = scan(path, args.max_seconds)
        report(path, fps, entries)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
