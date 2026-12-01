#!/usr/bin/env python
"""进图后尽早暂停，并报告停在第几帧。

背景：进图时标题卡切到地图画面的那一帧（画面跳亮，A），暂停键同时出现；
之后游戏还要约 1.65~1.70s 才真正开始运行（开局帧，S）。S 之前按键会被
游戏丢弃。S 那一帧倍速键会从暗单帧跳成纯白。名词见 GLOSSARY.md。

两种触发方式：
  --trigger speed    （默认）认出暂停键后盯倍速键，一跳亮（= S）就按。
                     不会按在 S 之前，落点取决于识别 + 按键延迟。
  --trigger predict  暂停键出现后固定 --delay 秒就按，不看倍速键。
                     有机会停在 0 帧，但 A->S 有约 1.5 帧抖动，可能按早被吞。

不管哪种，按完都会读一次费用条，把**实际停在第几帧**报出来（0/1/2/...）。
补按是故意不做的：暂停是二值 toggle，盲按第二次就是把游戏点开。

用法：
  python tools/quick_pause.py                      默认 speed 触发
  python tools/quick_pause.py --trigger predict --delay 1.65
  python tools/quick_pause.py --video x.mp4        录像回放，验证触发时刻
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from collections import deque

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from waa.core.buttons import (  # noqa: E402
    SPEED_ROI, SPEED_WHITE_MIN, SPEED_WHITE_ROI, read_speed_roi,
)
from waa.core.frame_counter import (  # noqa: E402
    classify_frame, normalize_frame,
)
from waa.core.pause_icon import (  # noqa: E402
    IconState, PauseIconDetector, crop_pause_roi, white_ratio,
)

WINDOW_TITLE = "明日方舟"
# 学到的暂停键/继续键字形模板存这里，下次启动直接加载，不必再靠几何冷启动
TPL_DIR = os.path.join(ROOT, "waa", "templates", "pause_icon")
LOG_PATH = os.path.join(ROOT, "out", "quick_pause_log.csv")
VK_ESCAPE = 0x1B
VK_SPACE = 0x20

# A 之后这么久还没等到开局帧就放弃这一段（录像里 A->S 最长约 1.73s）
GIVE_UP_S = 3.0
# 开局帧判据（跳变）：倍速键区域最亮像素，前一帧低于 SPEED_DARK_MAX、
# 这一帧到 SPEED_WHITE_MIN（245）以上。录像 25 段真开局前一帧都在
# 128~185；AFA 的"有 ≥245 就算"会被前一帧已是 214~242 的画面误触发。
SPEED_DARK_MAX = 200
# 预测触发：A 之后多久按（录像 A->S 1.65~1.70s）
DEFAULT_DELAY_S = 1.65
# 按完多久读落点（要等按键生效 + 图标翻面）
SETTLE_S = 0.45


def speed_peak(frame: np.ndarray) -> int:
    """倍速键区域（AFA 同款 SPEED_WHITE_ROI）里最亮的像素值。"""
    gray = normalize_frame(gray_of(frame))
    x0, y0, x1, y1 = SPEED_WHITE_ROI
    roi = gray[y0:y1, x0:x1]
    return int(roi.max()) if roi.size else 0


def screen_sample(frame: np.ndarray) -> np.ndarray:
    """整屏每 8 像素取一个点的灰度图（float32），算整屏亮度/帧间差用。"""
    small = np.ascontiguousarray(frame[::8, ::8])
    return gray_of(small).astype(np.float32)


def screen_stats(small: np.ndarray,
                 prev: np.ndarray | None) -> tuple[float, float]:
    """(整屏平均亮度, 与上一帧的平均绝对差)。只做诊断记录，不参与判定。

    平均亮度看"标题卡切到地图"的单帧跳升；帧间差不受地图明暗影响——
    就算地图和标题卡一样亮，画面内容一换差值也会很大。
    """
    mean = float(small.mean())
    if prev is None or prev.shape != small.shape:
        return mean, 0.0
    return mean, float(np.abs(small - prev).mean())


def frame_clock(ts: float, now: float, t0: float) -> float:
    """这一帧的呈现时刻，换成"本局开始后多少秒"。

    WGC 帧时间戳（frame.timespan）和 time.perf_counter() 是同一个时钟
    （都是 QPC；2026-11-30 实测 perf - ts 在 -4~30ms，正好是抓屏延迟），
    所以直接 ts - t0 就是画面真实呈现的时刻，定时器目标 t0 + A + delay
    才准。以前用"第一帧对齐"换算，会把第一帧的抓屏延迟（几十毫秒、每次
    不同）当成固定偏移加到所有帧上，定时器因此偏晚、被主循环抢先按。
    时间戳缺失或和 perf_counter 差超过 1s（不是同一个时钟）时，退回用
    "拿到这一帧的时刻"。
    """
    if ts > 0 and abs(now - ts) < 1.0:
        return ts - t0
    return now - t0


def is_game_start(prev_peak: int | None, peak: int) -> bool:
    """倍速键是否在这一帧从暗跳成纯白（= 开局帧 S）。"""
    return (prev_peak is not None and prev_peak < SPEED_DARK_MAX
            and peak >= SPEED_WHITE_MIN)


def gray_of(frame: np.ndarray) -> np.ndarray:
    if frame.ndim == 3 and frame.shape[2] == 4:
        return cv2.cvtColor(frame, cv2.COLOR_BGRA2GRAY)
    return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)


def read_landing(frame: np.ndarray) -> tuple[int | None, int]:
    """读当前费用条落在第几帧，返回 (phase, 条宽)。

    帧号直接来自 WAA 的宽度表：5 -> 2/30，<4 且条帽暗 -> 0/30。
    """
    gray = normalize_frame(gray_of(frame))
    bar = classify_frame(gray)
    return bar.phase, int(bar.width)


_SPEED_DET = None


def _speed_detector():
    """倍速键模板识别（与 logic_clock 同一套）。"""
    global _SPEED_DET
    if _SPEED_DET is None:
        from waa.core.speed_icon import SpeedIconDetector
        det = SpeedIconDetector()
        folder = os.path.join(ROOT, "waa", "templates", "speed_icon")
        _SPEED_DET = det if det.load_templates(folder) == 2 else False
    return _SPEED_DET or None


def read_period(frame: np.ndarray):
    """当前一逻辑帧多少秒 + 倍速标签；读不到返回 (None, None)。

    周期 = (1/30) ÷ 倍率：1X = 1.0、2X = 2.0、子弹时间 = 0.2。
    倍率来自右上角倍速键：模板优先，模板认不出才退回几何（仅认 >>>）。
    """
    from waa.core.speed_icon import SpeedState, crop_speed_roi

    det = _speed_detector()
    st = SpeedState.UNKNOWN
    bullet = False
    if det is not None:
        st = det.classify_boosted(crop_speed_roi(frame))
        bullet = bool(det.last_bullet)
    if st == SpeedState.UNKNOWN and not bullet:
        gray = normalize_frame(gray_of(frame))
        x0, y0, x1, y1 = SPEED_ROI
        m, b2, drawn = read_speed_roi(gray[y0:y1, x0:x1])
        if not drawn:
            return None, None
        if b2:
            return 5.0 / 30.0, "0.2X子弹"
        return (1.0 / 30.0) / max(1.0, float(m)), f"{m:g}X"
    if bullet:
        return 5.0 / 30.0, "0.2X子弹"
    if st == SpeedState.SPEED_2X:
        return 0.5 / 30.0, "2X"
    return 1.0 / 30.0, "1X"


class EntryPause:
    """IDLE -> ICON -> (SPEED | WAIT) -> REPORT。

    A（暂停键出现）在 speed 模式里只是进关闸门：防止在菜单里看到倍速键
    变亮就按 Esc（菜单里 Esc 是返回）。真正的按键时刻是开局帧 S。
    """

    def __init__(self, trigger: str = "speed", delay: float = DEFAULT_DELAY_S,
                 simulate: bool = False, auto_reset: bool = False,
                 low_score: float = 0.65, detect: str = "white"):
        if trigger not in ("speed", "predict"):
            raise ValueError(trigger)
        self.detector = PauseIconDetector(low_score=low_score)
        # 暂停键是固定 UI，模板随仓库预置；加载到就不用冷启动几何了
        self.detect = detect
        self.loaded = self.detector.load_templates(TPL_DIR)
        self._last_st = None
        self._ratio = 0.0
        self._timer_armed = False        # 定时器已代按，feed 不要再按
        # 定时器和主循环会同时到点（实测差 3ms），必须仲裁，否则一局按两次，
        # 游戏可能"暂停又继续"。
        self._press_lock = threading.Lock()
        self._pressed = False
        self._sp_prev: int | None = None   # 上一帧倍速键最亮像素
        self._t_start: float | None = None  # 开局帧 S 的时刻
        self._t_keydown: float | None = None  # 真正发出 key_down 的时刻
        self.trigger = trigger
        self.delay = float(delay)
        self.simulate = simulate
        self.auto_reset = auto_reset
        self.save_roi = os.path.join(ROOT, "out", "quick_pause_roi")
        self.state = "IDLE"
        self.events: list[dict] = []
        self._run = 0
        self._gap = 99                   # 距上一次 RUNNING 隔了几帧
        self._trace: deque = deque(maxlen=200)
        self._prev_small: np.ndarray | None = None   # 上一帧整屏采样（诊断用）
        self._t_first_run = None          # 第一次看到 RUNNING 的时刻
        self._t_icon: float | None = None
        self._t_press: float | None = None
        self._report_at = 0.0

    # ---- 对外 ----
    def _state(self, frame: np.ndarray) -> IconState:
        """当前帧判运行/暂停/未知。

        white：数 ROI 里"偏白"的像素占比。暂停键是纯白，半透明后仍然偏白，
        地图背景有色偏。实测该关 0.000 -> 0.056 -> 0.485。带迟滞避免抖动。
        tpl：老的模板+形状四层判据。
        """
        if self.detect == "white":
            r = white_ratio(frame)
            self._ratio = r
            if r <= 0.008:
                st = IconState.UNKNOWN
            elif r >= 0.02:
                # 光有白点不够：战斗里干员、特效、敌人都是白的。
                # 还要求这些白点排成"两段竖直亮柱"，才算暂停键。
                roi = crop_pause_roi(frame)
                lo = float(np.percentile(roi, 5))
                hi = float(np.percentile(roi, 95))
                if hi - lo < 12.0:
                    st = IconState.UNKNOWN
                else:
                    boosted = np.clip((roi.astype(np.float32) - lo) * 255.0
                                      / (hi - lo), 0, 255).astype(np.uint8)
                    ok = self.detector._vbar_segments(
                        np.ascontiguousarray(boosted)) >= 2
                    st = IconState.RUNNING if ok else IconState.UNKNOWN
            else:
                st = self._last_st or IconState.UNKNOWN
        else:
            st = self.detector.classify_boosted(crop_pause_roi(frame))
            self._ratio = self.detector.last_score
        self._last_st = st
        return st

    def feed(self, frame: np.ndarray, t: float) -> str | None:
        """喂一帧；返回 "press" 表示该按键了。"""
        if self.state == "DONE":
            return None
        st = self._state(frame)
        src = "white" if self.detect == "white" else self.detector.last_source
        score = self._ratio if self.detect == "white" else self.detector.last_score
        # ratio 一起记：排查"B 是不是透明度台阶"用
        try:
            ratio = white_ratio(frame)
        except Exception:
            ratio = 0.0
        # 诊断：整屏亮度和帧间差，评估"画面跳亮"能不能替代认暂停键来定 A
        try:
            small = screen_sample(frame)
            mean, diff = screen_stats(small, self._prev_small)
            self._prev_small = small
        except Exception:
            mean, diff = 0.0, 0.0
        self._trace.append((t, st, src, score, ratio, mean, diff))

        if (self.trigger == "predict" and self._t_start is None
                and self.state in ("WAIT", "REPORT")):
            # predict 不靠 S 按键，但按前按后都继续盯倍速键，把 S 记下来：
            # 每局就能直接算出"按键比开局帧早/晚多少"。只记录，不影响按键。
            self._watch_start(frame, t)

        if self.state == "IDLE":
            # 只认 UNKNOWN -> RUNNING：进图时暂停键是从"不存在"画出来的；
            # PAUSED -> RUNNING 是用户点继续，不能当成一次进关。
            if st == IconState.UNKNOWN:
                self.state = "ICON"
                self._run = 0
            return None

        if self.state == "ICON":
            if st == IconState.RUNNING:
                # 上一次 RUNNING 在 2 帧以内就接着数：HUD 淡入期分数会抖，
                # 中间掉一帧 UNKNOWN 不该把 A 整个推后（实测能把 A 推晚 1s）
                if self._gap <= 2:
                    self._run += 1
                else:
                    self._run = 1
                    self._t_first_run = t    # 新一段的第一帧
                self._gap = 0
                if self._run >= 2:
                    # A 记"第一次看到"的时刻，不是确认的那一帧（否则白晚 1 帧）
                    self._t_icon = self._t_first_run or t
                    # 确认 A 的这一帧就开始记倍速键亮度，下一帧才能判跳变
                    # （speed 用它按键，predict 只用它记录 S）
                    self._sp_prev = speed_peak(frame)
                    self._t_start = None
                    if self.trigger == "predict":
                        self.state, kind = "WAIT", ("预测 %g s 后按" % self.delay)
                    else:
                        self.state, kind = "SPEED", "等开局帧（倍速键跳亮）"
                    print(f"[quick] 暂停键出现 A={self._t_icon:.3f}s，{kind}")
                    self._dump_trace()
            else:
                self._gap += 1
                if self._gap > 2:
                    self._run = 0
            return None

        if self.state == "SPEED":
            # 开局帧 S：倍速键从暗单帧跳成纯白。看到就按，不预测、不补偿。
            peak = speed_peak(frame)
            prev, self._sp_prev = self._sp_prev, peak
            if is_game_start(prev, peak):
                self._t_start = t
                return self._do_press(t, "speed")
            if t - (self._t_icon or t) > GIVE_UP_S:
                self._finish(None, None, "超时：没等到开局帧")
            return None

        if self.state == "WAIT":
            # 严格按 delay：A 之后固定这么久按，不看费用条。A 晚了就一起晚，
            # 不做任何补偿（用户 2026-11-29 明确要求）。
            # 实机模式下只由 run_live 的定时器在准确时刻按（见 note_press）；
            # 主循环在这里按会把按键时刻取整到画面帧，所以只有录像回放走这里。
            if self._timer_armed or not self.simulate:
                return None
            if t - (self._t_icon or t) >= self.delay:
                return self._do_press(t, "predict")
            return None

        if self.state == "REPORT":
            if t >= self._report_at:
                self._report(frame, t)
            return None
        return None

    def reset_run(self) -> None:
        """开始新一局：清状态，保留学到的模板。"""
        self.state = "IDLE"
        self._run = 0
        self._gap = 99
        self._t_icon = None
        self._t_press = None
        self._timer_armed = False
        self._pressed = False
        self._sp_prev = None
        self._t_start = None
        self._t_keydown = None

    def set_delay(self, value: float) -> None:
        self.delay = float(value)

    def note_key_down(self, t: float) -> None:
        """记下真正发出 key_down 的时刻（与 t 同一时间轴）。只记录。"""
        self._t_keydown = t

    def note_press(self, t: float, how: str) -> bool:
        """由外部定时器在真正按键的时刻调用一次：记账、进入读落点阶段。

        必须同步把状态推到 REPORT，否则（只按键、不改状态）feed 会一直停在
        WAIT，永远读不到落点。
        """
        if not self._claim():
            return False
        self._t_press = t
        self._press_why = how
        self._timer_armed = True
        settle = 0.0 if self.simulate else SETTLE_S
        self._report_at = t + settle
        self.state = "REPORT"
        gap = t - (self._t_icon or t)
        print(f"[quick] 按下 t={t:.3f}s（A+{gap:.3f}s，{how}）")
        self._dump_trace("PRESS", t)
        return True

    def press_deadline(self) -> float | None:
        """A 确认后，应该在哪个 t 上按下（predict 模式）。"""
        if self.trigger != "predict" or self._t_icon is None:
            return None
        return self._t_icon + self.delay

    @property
    def done(self) -> bool:
        return self.state == "DONE"

    # ---- 内部 ----
    def _watch_start(self, frame: np.ndarray, t: float) -> None:
        """只记录：倍速键一跳亮就把这一帧记成开局帧 S。"""
        peak = speed_peak(frame)
        prev, self._sp_prev = self._sp_prev, peak
        if is_game_start(prev, peak):
            self._t_start = t

    def _format_trace(self) -> str:
        """轨迹拼成一行（单独拆出来，好测：_dump_trace 会吞掉所有异常）。"""
        return " ".join(
            f"{tt:.3f}:{ss.name[:4]}/{src}/{sc:.2f}/{ra:.3f}"
            f"/m{me:.1f}/d{di:.1f}"
            for tt, ss, src, sc, ra, me, di in self._trace)

    def _dump_trace(self, tag: str = "A", at: float | None = None) -> None:
        """把最近 200 帧的判定轨迹写成一行。

        tag=A 在确认进关时写（看 A 有没有被拖晚）；tag=PRESS 在按键时再写一次
        （看 A 到按下之间到底发生了什么，例如"B 处透明度是否有台阶"）。
        格式：时间:状态/来源/分数/白点占比/m整屏亮度/d帧间差
        （m、d 是 2026-11-30 加的，之前的行没有）
        """
        if self.simulate or not self._trace:
            return
        try:
            path = os.path.join(ROOT, "out", "quick_pause_trace.txt")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            seq = self._format_trace()
            head = (f"A={self._t_icon:.3f}" if self._t_icon is not None else "A=?")
            if at is not None:
                head += f" press={at:.3f}"
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%H:%M:%S')} [{tag}] {head} | {seq}\n")
        except Exception:
            pass

    def _claim(self) -> bool:
        """抢占"这一局还没按过"。定时器和主循环都会调。"""
        with self._press_lock:
            if self._pressed:
                return False
            self._pressed = True
            return True

    def _do_press(self, t: float, why: str) -> str | None:
        if not self._claim():
            return None
        self._t_press = t
        self._press_why = why
        settle = 0.0 if self.simulate else SETTLE_S
        self._report_at = t + settle
        self.state = "REPORT"
        gap = t - (self._t_icon or t)
        print(f"[quick] 按下 t={t:.3f}s（A+{gap:.3f}s，{why}）")
        self._dump_trace("PRESS", t)
        return "press"

    def _report(self, frame: np.ndarray, t: float) -> None:
        roi = crop_pause_roi(frame)
        st = self.detector.classify_boosted(roi)
        if self.save_roi:
            # 诊断用：把这一帧的 90x80 ROI 放大存下来，肉眼一看就知道读的是什么
            try:
                os.makedirs(self.save_roi, exist_ok=True)
                name = time.strftime("%H%M%S") + f"_{st.name}.png"
                cv2.imwrite(os.path.join(self.save_roi, name),
                            cv2.resize(roi, None, fx=4, fy=4,
                                       interpolation=cv2.INTER_NEAREST))
            except Exception:
                pass
        num, width = read_landing(frame)
        self._advice = None
        self._advice_guess = False
        stopped = st == IconState.PAUSED
        period, label = read_period(frame)
        self._speed_label = label
        self._period = period
        if period is None:
            period = 1.0 / 30.0
            self._advice_guess = True
        if num and stopped and self.trigger == "predict":
            self._advice = self.delay - num * period
        if self.simulate:
            note = "模拟：按下瞬间的位置"
        elif st == IconState.PAUSED:
            note = "已停住"
        elif st == IconState.RUNNING:
            # 费用条的 phase 是"每个费用周期内的进度"，涨一次费就归零。
            # 没停住时游戏还在跑，这时读到的数只是当前周期位置，跟开局无关，
            # 直接置空，避免被当成"晚了 N 帧"。
            note = "没停住（被吞）"
            num = None
            width = None
        else:
            note = "图标读不到"
        if not self.simulate:
            note += (f"｜图标={st.name}({self.detector.last_source},"
                     f"{self.detector.last_score:.2f})")
        self._finish(num, width, note)

    def _finish(self, num: int | None, width: int | None, note: str) -> None:
        gap = ((self._t_press or 0) - (self._t_icon or 0)) if self._t_icon else None
        # A->S：攒实机数据，看 predict 的 delay 该定多少（speed / predict 都记）
        a_to_s = (self._t_start - self._t_icon
                  if self._t_start is not None and self._t_icon is not None
                  else None)
        self.events.append({
            "t_icon": self._t_icon,
            "t_press": self._t_press,
            "gap": gap,
            "a_to_s": a_to_s,
            "t_keydown": self._t_keydown,
            "frame": num,
            "width": width,
            "note": note,
            "advice": getattr(self, "_advice", None),
            "period": getattr(self, "_period", None),
        })
        spd = getattr(self, "_speed_label", None) or "?"
        label = "预计落点(未按键)" if self.simulate else "落点"
        show = "-" if num is None else num
        print(f"[quick] {note}：{label} = {show}/30 帧，"
              f"条宽 {width}，倍速 {spd}")
        if a_to_s is not None:
            print(f"[quick] A->S（画面跳亮到开局帧）= {a_to_s:.3f}s")
        if self._t_keydown is not None and self._t_press is not None:
            late = (self._t_keydown - self._t_press) * 1000.0
            print(f"[quick] 真正发出按键 t={self._t_keydown:.4f}s"
                  f"（比记账的按下时刻晚 {late:.1f} ms）")
        if self._t_keydown is not None and self._t_start is not None:
            rel = (self._t_keydown - self._t_start) * 1000.0
            side = "晚" if rel >= 0 else "早"
            print(f"[quick] 按键比开局帧 S {side} {abs(rel):.1f} ms")
        adv = getattr(self, "_advice", None)
        if adv is not None:
            guess = "（倍速读不到，按 1X 估）" if self._advice_guess else ""
            print(f"[quick] 下一局建议 --delay {adv:.3f}"
                  f"（落点 {num} 帧 × 当前周期）{guess}")
        self.state = "DONE"
        if self.auto_reset:
            self.state = "IDLE"
            self._run = 0
            self._t_icon = None
            self._t_press = None
            self._pressed = False          # 否则下一段永远按不下去
            self._timer_armed = False
            self._sp_prev = None
            self._t_start = None
            self._t_keydown = None


def _tune_next(delay: float, ev: dict, tuning: bool) -> float:
    """按落点算下一局的 delay。停住就减去落点对应的时长；被吞就退一档。"""
    if not tuning:
        return delay
    period = ev.get("period") or (1.0 / 30.0)
    num = ev.get("frame")
    note = str(ev.get("note") or "")
    if num is None:
        return delay
    if note.startswith("已停住"):
        if num > 0:
            new = delay - num * period
            print(f"[quick] 落点 {num} 帧 -> delay {delay:.3f} → {new:.3f}")
            return max(1.0, new)
        print("[quick] 落点 0 帧，保持")
        return delay
    new = delay + max(0.03, period * 1.5)
    print(f"[quick] 没停住（被吞）-> delay {delay:.3f} → {new:.3f}（退一档）")
    return new


def _wait_until(target: float, spin_s: float = 0.0015) -> None:
    """等到 perf_counter 的 target 时刻。

    直接 time.sleep 会晚 8ms 左右：Windows 默认定时器精度 15.6ms，
    threading.Timer 也是按这个粒度唤醒（实测均值 +8.3ms）。先 sleep 到
    目标前 1.5ms，再忙等，实测误差降到 +0.6ms。
    """
    while True:
        left = target - time.perf_counter()
        if left <= 0.0:
            return
        if left > spin_s:
            time.sleep(left - spin_s * 0.8)


def _fire(ep: EntryPause, args: argparse.Namespace, deadline: float,
          target_perf: float) -> None:
    """定时器回调：在 A+delay 的准确墙钟时刻按键。"""
    try:
        _wait_until(target_perf)
        if ep.note_press(deadline, "predict/定时") and not args.dry_run:
            t_down = press_once(args.key, args.hold_ms)
            # target_perf = t0 + deadline，换回本局时间轴
            ep.note_key_down(t_down - (target_perf - deadline))
    except Exception as exc:
        print(f"[quick] 定时按键失败：{exc!r}")


def write_log(args: argparse.Namespace, ev: dict,
              delay: float | None = None) -> None:
    """每局追加一行，攒几局就能看出 A->B 的真实分布、该取哪个 delay。"""
    import csv
    # a_to_s、t_keydown 是 2026-11-30 加在末尾的列，之前的旧行为空；
    # 已有的 csv 表头是旧的（只在新建文件时写表头），按列序对应即可。
    # t_keydown = 真正发出 key_down 的时刻（与 t_icon/t_press 同一时间轴）
    header = ["time", "trigger", "delay", "t_icon", "t_press", "gap",
              "frame", "width", "note", "advice", "a_to_s", "t_keydown"]
    new = not os.path.isfile(LOG_PATH)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if new:
                w.writerow(header)
            w.writerow([
                time.strftime("%Y-%m-%d %H:%M:%S"), args.trigger,
                f"{(delay if delay is not None else args.delay):.3f}",
                f"{ev.get('t_icon') or 0:.3f}", f"{ev.get('t_press') or 0:.3f}",
                f"{ev.get('gap') or 0:.3f}", ev.get("frame"),
                ev.get("width"), ev.get("note"), ev.get("advice"),
                "" if ev.get("a_to_s") is None else f"{ev['a_to_s']:.3f}",
                "" if ev.get("t_keydown") is None else f"{ev['t_keydown']:.4f}",
            ])
        print(f"[quick] 已记一行到 {LOG_PATH}")
    except Exception as exc:
        print(f"[quick] 写日志失败：{exc!r}")


def is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return True


def relaunch_as_admin() -> bool:
    """以管理员身份重启自己。

    明日方舟通常以管理员运行，而 Windows 的 UIPI 会把非管理员进程发出的
    SendInput 直接丢掉——表现就是"按了没反应、条一直涨"，跟按住多久无关。
    """
    import ctypes
    params = " ".join(f'"{a}"' for a in sys.argv[1:])
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, os.getcwd(), 1)
        return rc > 32
    except Exception:
        return False


def focus_game(hwnd: int) -> bool:
    """把游戏窗口切到前台。

    SendInput 是发给**当前前台窗口**的：你切回 cmd 看输出时，Space 就送到
    cmd 了，游戏照跑。SetForegroundWindow 有前台锁（只有前台进程能抢），
    所以先敲一次 Alt 解锁再设。
    """
    import win32api
    import win32con
    import win32gui
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        if win32gui.GetForegroundWindow() == hwnd:
            return True
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.08)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        return False


def _boost_timing() -> None:
    """把系统定时器精度提到 1ms、进程提到高优先级。

    输入延迟由三段构成：我们这侧的唤醒精度、系统输入队列、游戏自己的帧轮询。
    第三段改不了，第一段可以：默认定时器粒度 15.6ms，会让按键平均晚 8ms。
    """
    try:
        import ctypes
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass
    try:
        import ctypes
        # HIGH_PRIORITY_CLASS = 0x80，降低被调度器挂起的概率
        ctypes.windll.kernel32.SetPriorityClass(
            ctypes.windll.kernel32.GetCurrentProcess(), 0x80)
    except Exception:
        pass


def _restore_timing() -> None:
    try:
        import ctypes
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass


def press_once(key: str, hold_ms: float = 50.0) -> float:
    """发一次按键，按住时间可调。

    为什么是 50ms 而不是更短：按键被游戏轮询到才算数，而**进图期游戏只有
    20~25fps（一帧 40~50ms）**。8ms 的按键如果整个落在两帧之间，游戏那一帧
    只看到 key_up，`GetKeyDown` 永远为 false，表现就是偶发被吞（实测失败
    率约一半）。50ms 能盖住一帧，基本不会被漏。

    按住时长不影响落点：游戏响应的是 key_down，key_up 只负责放开。所以
    宁可长一点。战斗中 60fps 时 4ms 都能过，但进图期不行。

    返回发出 key_down 那一刻的 perf_counter（排查按键是否迟到用）。
    """
    from waa.core.send_input import key_down, key_up
    vk = VK_ESCAPE if key == "esc" else VK_SPACE
    t_down = time.perf_counter()
    key_down(vk)
    time.sleep(max(1.0, hold_ms) / 1000.0)
    key_up(vk)
    return t_down


def run_live(args: argparse.Namespace) -> int:
    from waa.core.capture_stream import CaptureStream
    import win32gui

    hwnd = win32gui.FindWindow("UnityWndClass", args.window_title)
    if not hwnd:
        print(f"找不到游戏窗口：{args.window_title}")
        return 2
    print(f"窗口 hwnd={hwnd}；先回编队界面（暂停键消失），再点开始行动")
    _boost_timing()
    stream = CaptureStream(hwnd)
    stream.start()
    ep = EntryPause(trigger=args.trigger, delay=args.delay,
                    low_score=args.min_score, detect=args.detect)
    if ep.loaded:
        print(f"[quick] 已加载 {ep.loaded} 个预置模板（直接走模板，不用几何）")
    else:
        print("[quick] 没有预置模板，第一段进关靠几何认，跑完会自动存下来")
    total = max(1, int(args.tune))
    delay = float(args.delay)
    last_seq = -1
    last_state = None
    last_frame = None
    t_last = 0.0
    last_new = time.perf_counter()
    try:
        for r in range(total):
            ep.set_delay(delay)
            ep.reset_run()
            if total > 1:
                print(f"\n[quick] === 第 {r + 1}/{total} 局，delay={delay:.3f} ===")
            t0 = time.perf_counter()
            while not ep.done:
                if time.perf_counter() - t0 > args.timeout:
                    print(f"[quick] {args.timeout:g}s 内没有进关，退出")
                    return 3
                seq = stream.latest_seq()
                if seq == last_seq:
                    # 暂停后画面静止，游戏可能不再 present 新帧，REPORT 会卡住：
                    # 超过 80ms 没有新帧就用最后一帧补读一次落点。
                    if (ep.state == "REPORT" and last_frame is not None
                            and time.perf_counter() - last_new > 0.08):
                        ep.feed(last_frame, t_last)
                    time.sleep(0.002)
                    continue
                last_seq = seq
                frame = stream.latest()
                if frame is None:
                    continue
                # 用帧自带的呈现时刻，不用"我处理到这一帧"的时刻：后者比画面
                # 真实呈现晚一个回调延迟（进图期 10~100ms 且抖动），会让 A
                # 和按键时刻一起抖。帧时间戳与 perf_counter 同一时钟（见
                # frame_clock），目标按键墙钟 = t0 + A + delay，与回调延迟无关。
                now = time.perf_counter()
                t = frame_clock(stream.latest_ts(), now, t0)
                action = ep.feed(frame, t)
                # dry-run 也走定时器（_fire 里不真按），否则会一直停在 WAIT
                if ep.state == "WAIT" and last_state != "WAIT":
                    deadline = ep.press_deadline()
                    if deadline is not None:
                        target_perf = t0 + deadline
                        th = threading.Thread(
                            target=_fire, args=(ep, args, deadline, target_perf),
                            daemon=True)
                        th.start()
                last_frame, t_last = frame, t
                last_new = now
                last_state = ep.state
                if action and not args.dry_run:
                    # 不抢焦点：使用者自己保证游戏在前台
                    t_down = press_once(args.key, args.hold_ms)
                    ep.note_key_down(t_down - t0)
            ev = ep.events[-1]
            ev["delay_used"] = delay
            if args.log:
                write_log(args, ev, delay)
            # 只有 predict 用 delay；speed 模式 --tune 只是连跑 N 局
            delay = _tune_next(delay, ev,
                               total > 1 and args.trigger == "predict")
    except KeyboardInterrupt:
        print("\n[quick] 手动中止")
    finally:
        _restore_timing()
        stream.stop()
        if ep.loaded == 0:
            # 只有本来就没有预置模板时才回写；有预置还写就会把仓库里的好模板
            # 换成运行时随手学到的、可能带背景噪声的版本
            try:
                saved = ep.detector.save_templates(TPL_DIR)
                if saved:
                    print(f"[quick] 已保存 {saved} 个字形模板到 {TPL_DIR}")
            except Exception:
                pass
    if total > 1:
        nums = [e.get("frame") for e in ep.events]
        print(f"\n[quick] 各局落点：{nums}")
        if args.trigger == "predict":
            print(f"[quick] 收敛后的 delay = {delay:.3f}"
                  f"（下次直接用它，不用再 --tune）")
    ev = ep.events[-1] if ep.events else {}
    if "没停住" in str(ev.get("note")):
        import win32gui as _wg
        fg = _wg.GetForegroundWindow()
        same = (fg == hwnd)
        print(f"[quick] 按键发出后：前台窗口={'游戏' if same else fg}"
              f"（游戏={hwnd}）")
        if not is_admin():
            print("[quick] 当前不是管理员，按键会被 UIPI 拦掉")
        elif not same:
            print("[quick] 焦点不在游戏上：有别的窗口抢了前台")
        else:
            print("[quick] 焦点正常仍没停住：游戏吞了这个键，"
                  "可以试 --key esc")
    print(f"[quick] 结束：{ev.get('note')} 落点 {ev.get('frame')}/30")
    return 0 if ev.get("frame") is not None and "停住" in str(ev.get("note")) else 1


def run_video(args: argparse.Namespace) -> int:
    """录像回放：不按键，报告每次进关会在哪一刻按、那一刻在第几帧。"""
    cap = cv2.VideoCapture(args.video)
    if not cap.isOpened():
        print(f"打不开视频：{args.video}")
        return 2
    fps = cap.get(cv2.CAP_PROP_FPS) or 60.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    print(f"回放 {args.video}  {fps:.1f}fps  {total} 帧  {total / fps:.1f}s")

    ep = EntryPause(trigger=args.trigger, delay=args.delay,
                    simulate=True, auto_reset=True, low_score=args.min_score,
                    detect=args.detect)
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        t = idx / fps
        idx += 1
        ep.feed(frame, t)

    print(f"\n共 {len(ep.events)} 段进关")
    frames = [e["frame"] for e in ep.events if e["frame"] is not None]
    for e in ep.events:
        gap = f"{e['gap']:.3f}s" if e["gap"] is not None else "  -   "
        a2s = f"{e['a_to_s']:.3f}s" if e.get("a_to_s") is not None else "  -   "
        print(f"  A={e['t_icon'] or 0:7.3f}s  模拟按下={e['t_press'] or 0:7.3f}s  "
              f"间隔={gap}  A->S={a2s}  预计={e['frame']}/30  条宽={e['width']}"
              f"  {e['note']}")
    if frames:
        arr = np.array(frames)
        print(f"\n预计落点分布（未真正按键）：{sorted(arr.tolist())}  "
              f"均值 {arr.mean():.2f} 帧")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="进图后尽早暂停并报告落点")
    ap.add_argument("--window-title", default=WINDOW_TITLE)
    ap.add_argument("--key", choices=("space", "esc"), default="esc",
                    help="默认 esc；space 在某些状态下会被吞")
    ap.add_argument("--detect", choices=("white", "tpl"), default="tpl",
                    help="tpl=模板+形状(默认，误判少)；white=数白点(会误判)")
    ap.add_argument("--min-score", type=float, default=0.65,
                    help="低分兜底的分数门槛（默认 0.65；真图标实测 0.74+）")
    ap.add_argument("--press-ms", "--hold-ms", dest="hold_ms", type=float,
                    default=50.0,
                    help="点按时按住多少毫秒（默认 50）")
    ap.add_argument("--trigger", choices=("speed", "predict"), default="speed",
                    help="speed=倍速键跳亮（开局帧）即按(默认)；"
                         "predict=暂停键出现后定时 --delay 秒按")
    ap.add_argument("--delay", type=float, default=DEFAULT_DELAY_S,
                    help="predict 模式下 A 之后多久按（秒）")
    ap.add_argument("--dry-run", action="store_true", help="不按键，只打印判定")
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--tune", type=int, default=1,
                    help="连续跑 N 局并自动调整 delay（每局要手动进一次关卡）")
    ap.add_argument("--log", action=argparse.BooleanOptionalAction, default=True,
                    help="每局把结果追加到 out/quick_pause_log.csv（默认开）")
    ap.add_argument("--video", default=None, help="录像回放验证，不按键")
    ap.add_argument("--no-elevate", action="store_true",
                    help="不提权（默认会尝试管理员，否则按键会被系统拦掉）")
    args = ap.parse_args()
    if args.video:
        return run_video(args)
    if not is_admin() and not args.no_elevate and not args.dry_run:
        print("[quick] 游戏一般以管理员运行，非管理员进程的按键会被 UIPI 拦掉；"
              "正在以管理员重启…")
        if relaunch_as_admin():
            return 0
        print("[quick] 提权失败或被你取消：按键不会生效，已退出。"
              "请手动用管理员终端跑，或 --no-elevate 强制继续")
        return 4
    return run_live(args)


if __name__ == "__main__":
    raise SystemExit(main())
