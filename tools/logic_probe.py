"""独立测试暂停键计帧：不跑轴、不看费用条，只盯右上角暂停键。

用法：
    .venv\\Scripts\\python.exe tools\\logic_probe.py
    .venv\\Scripts\\python.exe tools\\logic_probe.py --seconds 30
    .venv\\Scripts\\python.exe tools\\logic_probe.py --interval 0.2

进战斗后运行；手动暂停/恢复，观察“逻辑帧”是否只在运行态上涨。
Ctrl+C 停止并打印汇总。只读画面，不注入、不按键、不需要管理员。
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import win32gui

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from waa.core.logic_clock import LogicClockWorker  # noqa: E402
from waa.core.pause_icon import STATE_TEXT  # noqa: E402

WINDOW_CLASS = "UnityWndClass"
WINDOW_TITLE = "明日方舟"


def _mode(s) -> str:
    if s.bullet:
        return "子弹"
    return "2X" if s.speed_m >= 1.5 else "1X"


def _line(s, source: str, score: float) -> str:
    return (f"{STATE_TEXT[s.state]:<2} 帧={s.logic_frame_count:<5d} "
            f"余={s.accumulated_game_time_ms:6.2f}ms "
            f"时长={s.game_time_ms / 1000.0:7.3f}s "
            f"{s.period_ms:6.2f}ms/{_mode(s):<2} "
            f"{s.render_fps:5.1f}fps 识别={source}({score:.2f}) "
            f"重复={s.duplicates:<4d} 丢帧={s.long_gaps:<3d} "
            f"未知={s.unknown_s:5.2f}s")


def main() -> int:
    parser = argparse.ArgumentParser(description="暂停键逻辑帧时钟测试")
    parser.add_argument("--seconds", type=float, default=0.0,
                        help="跑多少秒后自动停；0=一直跑到 Ctrl+C")
    parser.add_argument("--interval", type=float, default=0.5,
                        help="状态刷新间隔（秒），默认 0.5")
    parser.add_argument("--window-title", default=WINDOW_TITLE)
    parser.add_argument("--save-roi", action="store_true",
                        help="状态切换时存一张 90×80 的 ROI，便于排查误判")
    parser.add_argument("--start", type=int, default=0,
                        help="起始逻辑帧号，用来和 WAA 当前帧对齐")
    parser.add_argument("--min-interval-ms", type=int, default=None,
                        help="抓屏更新间隔下限（ms），只能压低抓屏频率；"
                             "默认 1ms（等效不限频）")
    parser.add_argument("--split", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="暂停/恢复切换那一帧对半分摊（默认开）；"
                             "--no-split 用严格规则")
    args = parser.parse_args()

    hwnd = win32gui.FindWindow(WINDOW_CLASS, args.window_title)
    if not hwnd:
        print(f"找不到游戏窗口（{WINDOW_CLASS} / {args.window_title}）")
        return 1

    roi_dir = os.path.join(ROOT, "out") if args.save_roi else None
    worker = LogicClockWorker(hwnd, save_roi_dir=roi_dir,
                              min_update_interval_ms=args.min_interval_ms,
                              split=args.split)
    try:
        worker.start()
    except Exception as exc:
        print(f"启动失败：{exc}")
        return 1

    if args.start:
        worker.reset(args.start)
    print("暂停键计帧测试：只读画面，不按键。Ctrl+C 停止。")
    print(f"窗口 hwnd={hwnd}  日志={worker.csv_path}")
    cap = (f"上限 {args.min_interval_ms}ms/帧"
           if args.min_interval_ms is not None
           else "默认 1ms（等效全速，减少帧合并）")
    print(f"抓屏：{cap}")
    print(f"状态切换：{'半帧分摊' if args.split else '严格（当前帧决定整段）'}")
    print("两根竖条=运行中，单个三角=已暂停；自动读 1X/2X/子弹时间。\n")

    t0 = time.monotonic()
    last_state = None
    last_tick = 0.0
    line_len = 0
    try:
        while True:
            time.sleep(0.08)
            s = worker.clock.snapshot()
            now = time.monotonic()
            source = worker.detector.last_source
            score = worker.detector.last_score
            if s.state != last_state:
                if line_len:
                    print()
                    line_len = 0
                prev = STATE_TEXT[last_state] if last_state is not None else "开始"
                print(f"[{now - t0:7.3f}s] {prev} → {STATE_TEXT[s.state]}  "
                      f"逻辑帧={s.logic_frame_count}  "
                      f"余量={s.accumulated_game_time_ms:.2f}ms  "
                      f"周期={s.period_ms:.2f}ms/{_mode(s)}  "
                      f"识别={source}({score:.2f})")
                last_state = s.state
            if now - last_tick >= max(0.1, args.interval):
                text = _line(s, source, score)
                print("\r" + text.ljust(line_len), end="", flush=True)
                line_len = max(line_len, len(text))
                last_tick = now
            if args.seconds > 0 and now - t0 >= args.seconds:
                break
    except KeyboardInterrupt:
        pass
    finally:
        if line_len:
            print()
        worker.stop()
        s = worker.clock.snapshot()
        print("\n汇总：")
        print(f"  逻辑帧={s.logic_frame_count}  "
              f"游戏时长={s.game_time_ms / 1000.0:.3f}s "
              f"（运行 {s.running_s:.3f}s / 暂停 {s.paused_s:.3f}s / "
              f"未识别 {s.unknown_s:.3f}s）")
        print(f"  余量={s.accumulated_game_time_ms:.3f}ms  "
              f"周期={s.period_ms:.2f}ms/{_mode(s)}  "
              f"采样={s.render_fps:.1f}fps 最大间隔={s.max_delta_ms:.1f}ms "
              f"帧={s.frames} "
              f"重复={s.duplicates} 丢帧={s.long_gaps} "
              f"时间戳回退={s.regressions}")
        print(f"  逐帧日志：{worker.csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
