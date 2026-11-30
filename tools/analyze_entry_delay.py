"""测量“战斗 HUD 出现 → 费用条开始动”的间隔（视频离线分析）。

用法：
    .venv\\Scripts\\python.exe tools\\analyze_entry_delay.py "视频.mp4"
    ... --template-time 35.0 --out out/entry_delay

事件定义：
  A = 右上暂停键图标首次可见（对比度归一化模板匹配 > 0.5，连续 2 帧）。
      HUD 淡入时绝对亮度很低，所以不用亮度阈值。
  B = 费用条宽度首次出现连续 3 帧单调增加（5→12→18…），排除淡入期
      半透明 HUD 压在动态地图上的假跳变。
间隔 = B - A，按 60fps 换 ms。找不到 B 的段落标 invalid，不参与统计。
"""

from __future__ import annotations

import argparse
import csv
import os
import sys

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from waa.core.frame_counter import measure_bar  # noqa: E402

PAUSE_ROI = (1740, 30, 1870, 110)   # x0,y0,x1,y1（1920×1080）
DARK_MEAN = 12.0
MIN_DARK_FRAMES = 48                # 0.8s，短黑屏不算进关
A_SCORE = 0.8
A_CONFIRM = 2
B_WINDOW = 360                      # A 之后最多找 6 秒
B_STEP = 6                          # 3 帧内至少涨 6px


def _norm(gray: np.ndarray) -> np.ndarray:
    g = gray.astype(np.float32)
    lo, hi = np.percentile(g, 5), np.percentile(g, 95)
    return np.clip((g - lo) * 255.0 / max(1.0, hi - lo), 0, 255).astype(np.uint8)


def _pause_gray(frame: np.ndarray) -> np.ndarray:
    x0, y0, x1, y1 = PAUSE_ROI
    return cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)


def build_template(path: str, t: float) -> np.ndarray:
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS)
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(round(t * fps)))
    ok, frame = cap.read()
    cap.release()
    if not ok:
        raise SystemExit(f"读不到模板帧 t={t}")
    g = _norm(_pause_gray(frame))
    return g[10:75, 20:100].copy()


def scan(path: str, tpl: np.ndarray):
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS)
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    means = np.zeros(n, np.float32)
    scores = np.zeros(n, np.float32)
    widths = np.zeros(n, np.int16)
    i = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        means[i] = float(gray.mean())
        roi = _norm(_pause_gray(frame))
        scores[i] = float(cv2.matchTemplate(
            roi, tpl, cv2.TM_CCOEFF_NORMED).max())
        widths[i] = int(measure_bar(gray)[0])
        i += 1
        if i % 1000 == 0:
            print(f"  scanned {i}/{n}", flush=True)
    cap.release()
    return fps, i, means[:i], scores[:i], widths[:i]


def find_entries(scores, means, widths, fps):
    dark = means < DARK_MEAN
    runs = []
    i = 0
    n = len(dark)
    while i < n:
        if dark[i]:
            j = i
            while j < n and dark[j]:
                j += 1
            if j - i >= MIN_DARK_FRAMES:
                runs.append((i, j))
            i = j
        else:
            i += 1

    entries = []
    for k, (d0, d1) in enumerate(runs):
        limit = runs[k + 1][0] if k + 1 < len(runs) else n
        # A：连续 A_CONFIRM 帧过线
        a = None
        end = min(limit, d1 + 900)
        for i in range(d1, max(d1, end - A_CONFIRM + 1)):
            if all(scores[i + q] > A_SCORE for q in range(A_CONFIRM)):
                a = i
                break
        if a is None:
            continue
        # A 之后 1 秒再看：淡入期 measure_bar 会读到 136~149 的假宽度
        probe = min(limit, a + int(round(1.0 * fps)))
        if probe >= len(widths) or int(widths[probe]) >= 50:
            entries.append((d0, d1, a, None))
            continue
        # B：3 帧内单调涨 >= B_STEP
        b = None
        start = probe
        stop = min(limit, a + B_WINDOW)
        for i in range(start, max(start, stop - 3)):
            w0, w1, w2, w3 = (int(widths[i + q]) for q in range(4))
            if not (4 <= w0 <= 174):
                continue
            if i > 0 and w0 - int(widths[i - 1]) > 18:
                continue
            seq = (w0, w1, w2, w3)
            steps = [seq[q + 1] - seq[q] for q in range(3)]
            if (all(x >= 0 for x in steps) and w3 - w0 >= B_STEP
                    and max(steps) <= 14):
                before = widths[max(0, i - 3):i]
                if len(before) == 0 or int(before.max()) <= 2:
                    b = i
                    break
        entries.append((d0, d1, a, b))
    return entries


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--template-time", type=float, default=35.0)
    ap.add_argument("--out", default=os.path.join(ROOT, "out", "entry_delay"))
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    tpl = build_template(args.video, args.template_time)
    print(f"template {tpl.shape}, scanning…", flush=True)
    fps, n, means, scores, widths = scan(args.video, tpl)
    entries = find_entries(scores, means, widths, fps)
    print(f"\nfps={fps:.3f} frames={n} entries={len(entries)}")

    rows = []
    for idx, (d0, d1, a, b) in enumerate(entries, 1):
        if b is None:
            rows.append((idx, d0 / fps, d1 / fps, a / fps, None, None, None,
                         "invalid"))
            print(f"#{idx}: A={a/fps:.3f}s  B=无（未启动/已退出）")
            continue
        df = b - a
        ms = df * 1000.0 / fps
        rows.append((idx, d0 / fps, d1 / fps, a / fps, b / fps, df, ms, "ok"))
        print(f"#{idx}: A={a/fps:7.3f}s  B={b/fps:7.3f}s  "
              f"间隔={df:3d}帧 {ms:7.1f}ms")

    ok = [r for r in rows if r[7] == "ok"]
    if ok:
        vals = np.array([r[5] for r in ok], dtype=float)
        ms = vals * 1000.0 / fps
        print(f"\n有效 {len(ok)} 段：帧数 {vals.min():.0f}~{vals.max():.0f} "
              f"均值 {vals.mean():.2f} 标准差 {vals.std(ddof=1) if len(vals)>1 else 0:.2f}")
        print(f"毫秒：{ms.min():.1f}~{ms.max():.1f} 均值 {ms.mean():.1f} "
              f"标准差 {ms.std(ddof=1) if len(ms)>1 else 0:.1f}")

    csv_path = os.path.join(args.out, "entry_delay.csv")
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["idx", "dark_start_s", "dark_end_s", "A_s", "B_s",
                    "interval_frames", "interval_ms", "status"])
        w.writerows(rows)
    print(f"\nCSV: {csv_path}")

    # 导出每段 A/B 截图
    cap = cv2.VideoCapture(args.video)
    for r in rows:
        idx, _, _, a, b, _, _, status = r
        for tag, sec in (("A", a), ("B", b)):
            if sec is None:
                continue
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(round(sec * fps)))
            okf, frame = cap.read()
            if not okf:
                continue
            cv2.putText(frame, f"#{idx} {tag} {sec:.3f}s", (30, 60),
                        cv2.FONT_HERSHEY_SIMPLEX, 1.4, (0, 255, 255), 3)
            path = os.path.join(args.out, f"entry{idx:02d}_{tag}.png")
            cv2.imwrite(path, frame)
    cap.release()
    print(f"截图: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
