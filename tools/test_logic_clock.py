"""逻辑帧积分回归：纯数学 + 真实截图上的暂停键识别。

不连游戏也能跑。积分部分覆盖需求里最容易写错的边界：
  - 暂停不涨帧
  - 一帧内多次暂停/恢复的短窗口照常累加
  - 余数保留、不漂移
  - 重复帧照样推进时间
  - 时间戳回退/大间隔不炸
识别部分用 archive/bar_shots/_startup_check.png（实机 PAUSE 画面，右上角三角）
和同一背景合成的双竖条，验证几何兜底 + 模板学习 + 分辨率缩放。
"""

from __future__ import annotations

import os
import sys

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from waa.core.buttons import read_speed_roi  # noqa: E402
from waa.core.logic_clock import (  # noqa: E402
    BULLET_FRAME_S, LOGIC_FRAME_MS, TICK_S, LogicClockWorker, LogicFrameClock,
    logic_period_s,
)
from waa.core.pause_icon import (  # noqa: E402
    IconState, PauseIconDetector, crop_pause_roi,
)

RUN, PAUSE, UNK = IconState.RUNNING, IconState.PAUSED, IconState.UNKNOWN
FRAME = 1.0 / 30.0
CHECKS: list[bool] = []


def check(cond: bool, label: str) -> None:
    CHECKS.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label)


def feed(clock: LogicFrameClock, t0: float, intervals, state=RUN):
    """intervals 是每段时长（秒）；state 可以是单个状态或与 intervals 等长。"""
    t = t0
    clock.push(t, state if not isinstance(state, list) else state[0])
    for i, dt in enumerate(intervals):
        t += dt
        st = state if not isinstance(state, list) else state[min(i + 1, len(state) - 1)]
        clock.push(t, st)
    return t


def test_math() -> None:
    c = LogicFrameClock()
    feed(c, 100.0, [1.0 / 60.0] * 60)
    check(c.logic_frame_count == 30,
          f"运行 1.000s @60fps -> 30 帧（实际 {c.logic_frame_count}）")
    check(abs(c.accumulated_game_time) < 1e-6,
          f"余数归零（实际 {c.accumulated_game_time:.9f}ms）")

    c = LogicFrameClock()
    feed(c, 0.0, [1.0 / 60.0] * 60, state=PAUSE)
    check(c.logic_frame_count == 0 and abs(c.accumulated_game_time) < 1e-9,
          "暂停 1.000s -> 0 帧、余数 0")

    # 10ms 运行 + 10ms 暂停 + 10ms 运行 + 10ms 暂停 + 3ms 运行 = 33ms
    # 这里验证严格规则（半帧分摊的用例在 test_split）
    c = LogicFrameClock(split=False)
    states = [RUN, RUN, PAUSE, RUN, PAUSE, RUN, RUN]
    dts = [0.010, 0.010, 0.010, 0.010, 0.003, 0.010]
    t = 0.0
    c.push(t, states[0])
    for dt, st in zip(dts, states[1:]):
        t += dt
        c.push(t, st)
    # 运行 10+10+3+10=33ms，最后一帧 10ms 是运行 -> 33ms < 33.333
    check(c.logic_frame_count == 0,
          f"短窗口抖动 33ms -> 0 帧（实际 {c.logic_frame_count}）")
    check(abs(c.accumulated_game_time - 33.0) < 1e-6,
          f"余数保留 33.000ms（实际 {c.accumulated_game_time:.6f}）")
    c.push(t + 0.002, RUN)
    check(c.logic_frame_count == 1,
          f"再运行 2ms 跨过 1/30 -> 1 帧（实际 {c.logic_frame_count}）")
    check(abs(c.accumulated_game_time - (35.0 - LOGIC_FRAME_MS)) < 1e-6,
          f"跨帧后余数 {35.0 - LOGIC_FRAME_MS:.3f}ms"
          f"（实际 {c.accumulated_game_time:.6f}）")

    # 30 秒、120fps：900 帧，余数不应漂移
    c = LogicFrameClock()
    feed(c, 0.0, [1.0 / 120.0] * 3600)
    check(c.logic_frame_count == 900,
          f"运行 30.000s @120fps -> 900 帧（实际 {c.logic_frame_count}）")
    check(abs(c.accumulated_game_time) < 1e-6,
          f"30s 后余数仍为 0（实际 {c.accumulated_game_time:.9f}ms）")

    # 10 秒、240fps：300 帧
    c = LogicFrameClock()
    feed(c, 0.0, [1.0 / 240.0] * 2400)
    check(c.logic_frame_count == 300,
          f"运行 10.000s @240fps -> 300 帧（实际 {c.logic_frame_count}）")

    # 交替 60fps：一半时间运行
    c = LogicFrameClock()
    c.push(0.0, RUN)
    t = 0.0
    for i in range(60):
        t += 1.0 / 60.0
        c.push(t, RUN if i % 2 == 0 else PAUSE)
    check(c.logic_frame_count == 15,
          f"交替运行/暂停 1s -> 15 帧（实际 {c.logic_frame_count}）")

    # 重复帧仍然推进时间
    c = LogicFrameClock()
    c.push(0.0, RUN, duplicate=True)
    t = 0.0
    for _ in range(60):
        t += 1.0 / 60.0
        c.push(t, RUN, duplicate=True)
    s = c.snapshot()
    check(s.logic_frame_count == 30 and s.duplicates == 61,
          f"重复帧 60 次 -> 30 帧、重复计数 61（实际 {s.logic_frame_count}/"
          f"{s.duplicates}）")

    # 时间戳回退
    c = LogicFrameClock()
    c.push(10.0, RUN)
    c.push(9.5, RUN)
    s = c.snapshot()
    check(s.logic_frame_count == 0 and s.regressions == 1,
          f"时间戳回退按 0 处理（帧={s.logic_frame_count} "
          f"回退={s.regressions}）")

    # 大间隔照整段积分，但记一次丢帧
    c = LogicFrameClock()
    c.push(0.0, RUN)
    c.push(2.0, RUN)
    s = c.snapshot()
    check(s.logic_frame_count == 60 and s.long_gaps == 1,
          f"2s 大间隔 -> 60 帧、丢帧 1（实际 {s.logic_frame_count}/"
          f"{s.long_gaps}）")


def fixture(name: str):
    for base in (os.path.join(ROOT, "out", "bar_shots"),
                 os.path.join(ROOT, "archive", "bar_shots")):
        path = os.path.join(base, name)
        if os.path.isfile(path):
            return cv2.imread(path)
    return None


def load_shot() -> np.ndarray:
    img = fixture("_startup_check.png")
    if img is None:
        raise SystemExit("找不到 _startup_check.png")
    return img


def synth_bars(background: np.ndarray) -> np.ndarray:
    """在同一块 ROI 的底色上画双竖条（形状按实机按钮尺寸），不带原三角。"""
    med = int(np.median(background))
    roi = np.full_like(background, med)
    cy, cx = 40, 42
    for off in (-14, 14):
        cv2.rectangle(roi, (cx + off - 11, cy - 22),
                      (cx + off + 11, cy + 22), 255, -1, cv2.LINE_AA)
    return cv2.GaussianBlur(roi, (3, 3), 0)


def test_split() -> None:
    """默认半帧分摊：切换那一帧对半，最坏误差从一整帧降到半帧。"""
    c = LogicFrameClock()
    check(c.split, "默认开启半帧分摊")
    c.push(0.0, RUN)
    c.push(0.090, RUN)
    c.push(0.110, PAUSE)
    s = c.snapshot()
    check(s.logic_frame_count == 3,
          f"分摊：90ms + 半个切换帧 -> 3 帧（实际 {s.logic_frame_count}）")
    check(abs(s.running_s * 1000 - 100.0) < 1e-6
          and abs(s.paused_s * 1000 - 10.0) < 1e-6,
          f"运行 100ms / 暂停 10ms（实际 {s.running_s * 1000:.3f}/"
          f"{s.paused_s * 1000:.3f}）")

    c = LogicFrameClock(split=False)
    c.push(0.0, RUN)
    c.push(0.090, RUN)
    c.push(0.110, PAUSE)
    s = c.snapshot()
    check(s.logic_frame_count == 2 and abs(s.running_s * 1000 - 90.0) < 1e-6,
          f"严格规则：2 帧 / 运行 90ms（实际 {s.logic_frame_count}/"
          f"{s.running_s * 1000:.3f}）")

    c = LogicFrameClock()
    c.push(0.0, RUN)
    c.push(0.090, RUN)
    c.push(0.110, PAUSE)
    c.push(0.210, PAUSE)
    c.push(0.230, RUN)
    s = c.snapshot()
    check(abs(s.running_s * 1000 - 110.0) < 1e-6
          and abs(s.paused_s * 1000 - 120.0) < 1e-6,
          f"恢复沿：运行 110ms / 暂停 120ms（实际 "
          f"{s.running_s * 1000:.3f}/{s.paused_s * 1000:.3f}）")
    check(abs((s.running_s + s.paused_s + s.unknown_s) * 1000 - 230.0) < 1e-6,
          "运行+暂停+未识别 = 总时长")

    c = LogicFrameClock()
    c.push(0.0, RUN)
    c.push(0.100, RUN)
    c.push(0.120, UNK)
    s = c.snapshot()
    check(abs(s.running_s * 1000 - 100.0) < 1e-6
          and abs(s.unknown_s * 1000 - 20.0) < 1e-6,
          f"未知边界不分摊（运行 {s.running_s * 1000:.1f} / 未知 "
          f"{s.unknown_s * 1000:.1f}）")

    c = LogicFrameClock()
    c.push(0.0, RUN)
    c.push(0.500, PAUSE)
    s = c.snapshot()
    check(abs(s.running_s) < 1e-9 and abs(s.paused_s - 0.5) < 1e-9,
          f"500ms 卡顿不分摊（运行 {s.running_s:.3f} / 暂停 "
          f"{s.paused_s:.3f}）")

    c = LogicFrameClock()
    c.set_split(False)
    check(not c.split and not c.snapshot().split, "set_split(False) 生效")


def test_detector() -> None:
    shot = load_shot()
    check(shot is not None, "加载实机 PAUSE 截图")
    roi = crop_pause_roi(shot)
    check(roi.shape == (80, 90), f"ROI 归一化 90×80（实际 {roi.shape}）")

    det = PauseIconDetector()
    st = det.classify(roi)
    check(st == PAUSE and det.last_source == "geom",
          f"实机三角 -> 暂停（几何，实际 {st.name}/{det.last_source}）")
    check(PAUSE in det._templates, "已从实机画面学到三角模板")

    st = det.classify(roi)
    check(st == PAUSE and det.last_source == "tpl" and det.last_score > 0.99,
          f"第二次走模板匹配（{det.last_source}, {det.last_score:.3f}）")

    dim = np.clip(roi.astype(np.float32) * 0.35, 0, 255).astype(np.uint8)
    st = det.classify(dim)
    check(st == PAUSE, f"亮度 35% 仍识别为暂停（score={det.last_score:.3f}）")

    bars = synth_bars(roi)
    st = det.classify(bars)
    check(st == RUN, f"合成双竖条 -> 运行（实际 {st.name}）")
    check(RUN in det._templates, "双竖条模板已学习")

    st = det.classify(bars)
    check(st == RUN and det.last_source == "tpl",
          f"双竖条第二次走模板（{det.last_source}, {det.last_score:.3f}）")

    st = det.classify(roi)
    check(st == PAUSE,
          f"切回三角 -> 暂停（实际 {st.name}, score={det.last_score:.3f}）")

    flat = np.full((80, 90), 40, np.uint8)
    st = det.classify(flat)
    check(st == UNK, f"纯色 ROI -> 未知（实际 {st.name}）")

    # “行动结束”界面右上角的柔和亮斑：相对阈值会切出一块，但亮度不够
    yy, xx = np.mgrid[0:80, 0:90]
    blob = 62.0 + 28.0 * np.exp(-(((xx - 42) ** 2) / 500.0
                                  + ((yy - 42) ** 2) / 320.0))
    st = det.classify(np.clip(blob, 0, 255).astype(np.uint8))
    check(st == UNK, f"灰色渐变亮斑 -> 未知（实际 {st.name}）")

    # 即使足够亮，椭圆亮斑（填充率 ~0.8）也不能当成三角
    bright_blob = np.full((80, 90), 40, np.uint8)
    cv2.ellipse(bright_blob, (42, 40), (30, 22), 0, 0, 360, 255, -1)
    st = det.classify(bright_blob)
    check(st == UNK, f"椭圆亮斑 -> 未知（实际 {st.name}）")

    # 分辨率缩放：整图缩到 1280×720 再裁 ROI
    small = cv2.resize(shot, (1280, 720), interpolation=cv2.INTER_AREA)
    det2 = PauseIconDetector()
    st = det2.classify(crop_pause_roi(small))
    check(st == PAUSE, f"1280×720 缩放后仍识别暂停（实际 {st.name}）")


def feed_period(clock, t0, n, dt, period, m=1.0, bullet=False):
    t = t0
    clock.push(t, RUN, period_s=period, speed_m=m, bullet=bullet)
    for _ in range(n):
        t += dt
        clock.push(t, RUN, period_s=period, speed_m=m, bullet=bullet)
    return t


def test_speed() -> None:
    """倍速/子弹时间的周期映射：1/30 的 1× / 0.5× / 5×。"""
    for m, bullet, want, label in (
            (1.0, False, TICK_S, "1X(1.0×)"),
            (2.0, False, 0.5 * TICK_S, "2X(2.0×)"),
            (0.2, False, 5.0 * TICK_S, "直接给 0.2×"),
            (1.0, True, 5.0 * TICK_S, "1X 子弹(0.2×)"),
            (2.0, True, 5.0 * TICK_S, "2X 子弹(0.2×)"),
            (0.0, False, TICK_S, "倍率 0 兜底 1X")):
        got = logic_period_s(m, bullet)
        check(abs(got - want) < 1e-12,
              f"{label} 周期 {got * 1000:.3f}ms（期望 {want * 1000:.3f}）")

    c = LogicFrameClock()
    feed_period(c, 0.0, 60, 1.0 / 60.0, 1.0 / 60.0, 2.0)
    check(c.logic_frame_count == 60,
          f"2X 运行 1.000s -> 60 帧（实际 {c.logic_frame_count}）")

    c = LogicFrameClock()
    feed_period(c, 0.0, 60, 1.0 / 60.0, BULLET_FRAME_S, 2.0, True)
    check(c.logic_frame_count == 6,
          f"子弹时间 1.000s -> 6 帧（实际 {c.logic_frame_count}）")

    # 0.5s 1X（15 帧）接着 0.5s 2X（30 帧）
    c = LogicFrameClock()
    t = feed_period(c, 0.0, 30, 1.0 / 60.0, 1.0 / 30.0, 1.0)
    t = feed_period(c, t, 30, 1.0 / 60.0, 1.0 / 60.0, 2.0)
    check(c.logic_frame_count == 45,
          f"1X 0.5s + 2X 0.5s -> 45 帧（实际 {c.logic_frame_count}）")

    # 周期切换时余数必须带过去：20ms@1X + 20ms@2X = 40ms -> 2 帧
    c = LogicFrameClock()
    c.push(0.0, RUN, period_s=TICK_S)
    c.push(0.020, RUN, period_s=TICK_S)
    c.push(0.040, RUN, period_s=0.5 * TICK_S, speed_m=2.0)
    check(c.logic_frame_count == 2
          and abs(c.accumulated_game_time - 6.6667) < 0.001,
          f"跨周期余数 2 帧/6.667ms（实际 {c.logic_frame_count}/"
          f"{c.accumulated_game_time:.4f}ms）")

    for name, want in (("_speed_1x_roi.png", 1.0),
                       ("_speed_2x_roi.png", 2.0)):
        roi = fixture(name)
        if roi is None:
            raise SystemExit(f"找不到 {name}")
        if roi.ndim == 3:
            roi = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        m, bullet, drawn = read_speed_roi(roi)
        check(drawn and abs(m - want) < 0.01 and not bullet,
              f"{name} -> {m:g}X（实际 {m}/{bullet}/{drawn}）")


def test_real_running() -> None:
    """实机运行态：两根白色斜竖条（不是矩形，填充率约 0.64）。

    这个夹具是 2026-11-25 实抓的；斜条曾被三角形的 0.70 填充率门槛误伤，
    必须锁进回归。
    """
    roi = fixture("_pause_running_roi.png")
    if roi is None:
        raise SystemExit("找不到 _pause_running_roi.png")
    if roi.ndim == 3:
        roi = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    check(roi.shape == (80, 90), f"运行态夹具 90×80（实际 {roi.shape}）")

    det = PauseIconDetector()
    st = det.classify(roi)
    check(st == RUN, f"实机双斜竖条 -> 运行（实际 {st.name}/{det.last_source}）")
    st = det.classify(roi)
    check(st == RUN and det.last_source == "tpl" and det.last_score > 0.95,
          f"运行态模板匹配（{det.last_source}, {det.last_score:.3f}）")


def test_snapshot() -> None:
    c = LogicFrameClock()
    feed(c, 5.0, [1.0 / 60.0] * 90)
    s = c.snapshot()
    ok = (abs(s.game_time_ms - (s.logic_frame_count * LOGIC_FRAME_MS
                                + s.accumulated_game_time_ms)) < 1e-6
          and 50 < s.render_fps < 70)
    check(ok, f"快照字段自洽（帧={s.logic_frame_count} "
              f"时长={s.game_time_ms:.3f}ms fps={s.render_fps:.1f}）")


def test_worker_pipeline() -> None:
    """不连游戏，直接喂整帧，验证 ROI 裁剪/去重/积分/环形缓存整条链。"""
    shot = load_shot()
    roi = crop_pause_roi(shot)
    speed = fixture("_speed_2x_roi.png")
    if speed is None:
        raise SystemExit("找不到 _speed_2x_roi.png")
    if speed.ndim == 3:
        speed = cv2.cvtColor(speed, cv2.COLOR_BGR2GRAY)
    canvas_pause = np.zeros((1080, 1920, 3), np.uint8)
    canvas_pause[40:120, 1770:1860] = cv2.cvtColor(roi, cv2.COLOR_GRAY2BGR)
    canvas_pause[20:125, 1600:1700] = cv2.cvtColor(speed, cv2.COLOR_GRAY2BGR)

    bars = synth_bars(roi)
    canvas_run = np.zeros((1080, 1920, 3), np.uint8)
    canvas_run[40:120, 1770:1860] = cv2.cvtColor(bars, cv2.COLOR_GRAY2BGR)
    canvas_run[20:125, 1600:1700] = cv2.cvtColor(speed, cv2.COLOR_GRAY2BGR)

    class FakeFrame:
        def __init__(self, buf, ts):
            self.frame_buffer = buf
            self.timespan = int(round(ts * 1e7))

    w = LogicClockWorker(0, log=False, split=False)
    w._buf_size = (1920, 1080)
    w._roi_box = (1770, 40, 1860, 120)
    w._speed_box = (1600, 20, 1700, 125)
    seq = [(canvas_pause, 10.000), (canvas_pause, 10.500),
           (canvas_run, 11.000), (canvas_run, 11.500),
           (canvas_pause, 11.600)]
    for buf, ts in seq:
        w._handle_frame(FakeFrame(buf, ts))

    s = w.clock.snapshot()
    ok = (s.logic_frame_count == 60 and s.duplicates == 2
          and abs(s.accumulated_game_time_ms) < 0.01
          and s.paused_s > 0 and s.running_s > 0
          and abs(s.period_ms - 0.5 * TICK_S * 1000.0) < 1e-9)
    check(ok, f"整帧管线（2X）：60 帧、重复 2、周期 16.667ms"
              f"（实际 {s.logic_frame_count}/{s.duplicates}/"
              f"{s.accumulated_game_time_ms:.3f}ms/{s.period_ms:.3f}ms）")
    check(len(w.dump(10)) == 5, f"环形缓存留 5 行（实际 {len(w.dump(10))}）")
    check(w.dump(1)[0].startswith("#00005"), f"末行序号 5（{w.dump(1)[0]}）")


def main() -> int:
    test_math()
    test_split()
    test_detector()
    test_speed()
    test_real_running()
    test_snapshot()
    test_worker_pipeline()
    bad = len([x for x in CHECKS if not x])
    text = "ALL PASS" if bad == 0 else f"{bad} FAILED"
    print(f"\nRESULT: {text}（{len(CHECKS)} 项）")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
