"""按暂停键状态积分游戏运行时长，换算成战斗逻辑帧（30Hz）。

背景：方舟战斗用 Unity FixedUpdate，`fixedDeltaTime = 1/30`（NGA 机制帖
tid=23640215 的原话）。1X = 1/30 秒，2X = 0.5×，子弹时间 = 5×
（≈33.3333 / 16.6667 / 166.6667ms）。渲染帧率独立（40/60/120/240fps）。
不读费用条、不读内存、不注入、不按键，只看右上角暂停键（继续/暂停）和
倍速键（1X/2X/>>>），把运行态渲染帧的 `delta_t` 积分起来：

    period = (1/30) × (1 | 0.5 | 5)
    accumulated_game_time += delta_t        # 仅运行态
    while accumulated_game_time >= period:
        logic_frame_count += 1
        accumulated_game_time -= period     # 余数必须保留

时间基准一律用抓屏帧自带的时间戳（WGC/DXGI 的 Present timespan，100ns
单位，实测 166980 tick ≈ 60fps），不用识别完成时的系统时间。识别只决定
“这一帧算不算、按哪个周期算”，不参与计时。

倍速/子弹时间从右上角同一帧的倍速键 ROI 读（复用 buttons.read_speed_roi），
不读费用条、不依赖手动设置；读不到时沿用上一次的值。

对外接口：
    clock.logic_frame_count            当前逻辑帧号
    clock.accumulated_game_time        余数（ms）
    clock.snapshot()                   一次性拿全部字段（线程安全）
    LogicClockWorker.status_text()     控制台一行摘要
"""

from __future__ import annotations

import collections
import csv
import os
import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np

from windows_capture import WindowsCapture

from .buttons import SPEED_ROI, read_speed_roi
from .speed_icon import SpeedIconDetector, SpeedState
from .capture import client_offset, client_rect
from ..paths import app_root
from .pause_icon import (
    PAUSE_ICON_ROI_REF, REF_H, REF_W, ROI_H, ROI_W, IconState,
    PauseIconDetector, STATE_TEXT,
)

LOGIC_HZ = 30.0
TICK_S = 1.0 / LOGIC_HZ             # 游戏 fixedDeltaTime = 1/30
LOGIC_FRAME_S = TICK_S
LOGIC_FRAME_MS = TICK_S * 1000.0
# 速度用"倍率"统一表达（用户 2026-11-29 确认）：
#   1X = 1.0×、2X = 2.0×、子弹时间 = 0.2×
#   一逻辑帧的墙钟时长 = TICK_S / 倍率
# 所以子弹时间一帧 = TICK_S / 0.2 = 5/30 = 166.67ms。
# 费用累加器里的 69905/2^21 只是 WAA 的整数近似，不是游戏帧长。
SPEED_1X = 1.0
SPEED_2X = 2.0
SPEED_BULLET = 0.2
BULLET_FRAME_S = TICK_S / SPEED_BULLET
SPEED_ROI_W = SPEED_ROI[2] - SPEED_ROI[0]
SPEED_ROI_H = SPEED_ROI[3] - SPEED_ROI[1]


def logic_period_s(speed_m: float, bullet: bool = False) -> float:
    """当前倍率下一逻辑帧的墙钟时长 = (1/30) ÷ 倍率。

    倍率：1X = 1.0，2X = 2.0，子弹时间 = 0.2（与 1X/2X 互斥，直接覆盖）。
    """
    sp = SPEED_BULLET if bullet else float(speed_m)
    if sp <= 0:
        sp = SPEED_1X
    return TICK_S / sp
TIMESPAN_UNIT_S = 1e-7          # WGC/DXGI timespan：100ns
_EPS = 1e-9
LONG_GAP_S = 0.15               # 超过这个帧间隔就记一条“丢帧”
# WGC 默认的更新间隔会让约 5% 的 60fps 呈现被合并成 33.4ms；请求 1ms
# 后实测 240 帧只剩 1 帧合并（默认 13 帧）。1ms 等效“不限频”。
MIN_UPDATE_INTERVAL_MS = 1
# 暂停/恢复切换的那一帧默认把 dt 对半。超过这个间隔视为抓屏卡顿，不猜中点。
SPLIT_MAX_GAP_S = 0.1
RING_SIZE = 240                 # 只留最近 240 帧的 ROI 元数据，不存图


@dataclass(frozen=True)
class LogicClockSnapshot:
    logic_frame_count: int
    accumulated_game_time_ms: float
    game_time_ms: float
    running_s: float
    paused_s: float
    unknown_s: float
    frames: int
    duplicates: int
    long_gaps: int
    regressions: int
    last_delta_ms: float
    regressed: bool
    state: IconState
    render_fps: float
    max_delta_ms: float
    period_ms: float
    speed_m: float
    bullet: bool
    split: bool


class LogicFrameClock:
    """纯积分器：不碰抓屏、不碰图像，方便离线回归。"""

    def __init__(self, split: bool = True) -> None:
        self._lock = threading.Lock()
        self._split = bool(split)
        self.reset()

    def set_split(self, enabled: bool) -> None:
        """半帧分摊开关（默认开）。运行中也可以切。"""
        self.clock.set_split(enabled)

    def reset(self, logic_frame_count: int = 0) -> None:
        with self._lock:
            self._count = max(0, int(logic_frame_count))
            self._acc_s = 0.0
            self._last_ts: float | None = None
            self._state = IconState.UNKNOWN
            self._frames = 0
            self._dups = 0
            self._running_s = 0.0
            self._paused_s = 0.0
            self._unknown_s = 0.0
            self._long_gaps = 0
            self._regressions = 0
            self._last_regressed = False
            self._last_delta_s = 0.0
            self._max_delta_s = 0.0
            self._period_s = LOGIC_FRAME_S
            self._speed_m = 1.0
            self._bullet = False
            self._intervals: collections.deque[float] = collections.deque(
                maxlen=120)

    # ---- 只读接口 ----
    @property
    def logic_frame_count(self) -> int:
        with self._lock:
            return self._count

    @property
    def accumulated_game_time(self) -> float:
        """余数，单位 ms（0 <= 值 < 33.333…）。"""
        with self._lock:
            return self._acc_s * 1000.0

    @property
    def accumulated_game_time_s(self) -> float:
        with self._lock:
            return self._acc_s

    def game_time_s(self) -> float:
        """已积分的运行墙钟总时长，秒（倍速/子弹时间下也成立）。"""
        with self._lock:
            return self._running_s

    @property
    def state(self) -> IconState:
        with self._lock:
            return self._state

    @property
    def split(self) -> bool:
        return self._split

    def set_split(self, enabled: bool) -> None:
        """默认 True：暂停/恢复切换的那一帧对半分摊；False 为严格规则。"""
        self._split = bool(enabled)

    def snapshot(self) -> LogicClockSnapshot:
        with self._lock:
            fps = 0.0
            valid = [d for d in self._intervals if d > 0]
            if valid:
                mean = sum(valid) / len(valid)
                fps = 1.0 / mean if mean > 0 else 0.0
            return LogicClockSnapshot(
                logic_frame_count=self._count,
                accumulated_game_time_ms=self._acc_s * 1000.0,
                game_time_ms=self._running_s * 1000.0,
                running_s=self._running_s,
                paused_s=self._paused_s,
                unknown_s=self._unknown_s,
                frames=self._frames,
                duplicates=self._dups,
                long_gaps=self._long_gaps,
                regressions=self._regressions,
                last_delta_ms=self._last_delta_s * 1000.0,
                regressed=self._last_regressed,
                state=self._state,
                render_fps=fps,
                max_delta_ms=self._max_delta_s * 1000.0,
                period_ms=self._period_s * 1000.0,
                speed_m=self._speed_m,
                bullet=self._bullet,
                split=self._split,
            )

    def _add_state_time(self, state: IconState, dt: float) -> None:
        if dt <= 0.0:
            return
        if state == IconState.RUNNING:
            self._acc_s += dt
            self._running_s += dt
        elif state == IconState.PAUSED:
            self._paused_s += dt
        else:
            self._unknown_s += dt

    # ---- 积分 ----
    def push(self, timestamp_s: float, state: IconState,
             duplicate: bool = False,
             period_s: float = LOGIC_FRAME_S,
             speed_m: float = 1.0, bullet: bool = False) -> int:
        """喂一张渲染帧。timestamp_s 必须是抓屏帧时间戳，不是识别完成时间。

        规则：
          - 只有运行态才把时长加进累计；
          - 暂停/未知不加，但帧间隔照常推进（否则恢复时会重复计一段）；
          - 暂停/恢复切换的那一帧默认把 dt 对半（旧状态一半、新状态一半），
            最坏误差从一整帧降到半帧；`split=False` 时整段按当前帧算；
          - 每跨过一个周期（1/30、1/60 或 5/30）加一帧，余数保留。
        """
        ts = float(timestamp_s)
        with self._lock:
            self._frames += 1
            self._last_regressed = False
            self._period_s = max(1e-4, float(period_s))
            self._speed_m = float(speed_m)
            self._bullet = bool(bullet)
            if duplicate:
                self._dups += 1
            prev_state = self._state
            self._state = state

            if self._last_ts is None:
                self._last_ts = ts
                self._last_delta_s = 0.0
                return self._count

            dt = ts - self._last_ts
            self._last_ts = ts
            if dt < 0.0:
                # 时间戳回退：不猜，按 0 处理并计数，等下一帧重新对齐。
                self._regressions += 1
                self._last_regressed = True
                dt = 0.0
            if dt > LONG_GAP_S:
                self._long_gaps += 1
            self._last_delta_s = dt
            if dt > self._max_delta_s:
                self._max_delta_s = dt
            if dt > 0:
                self._intervals.append(dt)

            split = (self._split and prev_state != state
                     and dt <= SPLIT_MAX_GAP_S
                     and prev_state in (IconState.RUNNING, IconState.PAUSED)
                     and state in (IconState.RUNNING, IconState.PAUSED))
            if split:
                half = dt * 0.5
                self._add_state_time(prev_state, half)
                self._add_state_time(state, half)
            else:
                self._add_state_time(state, dt)

            if self._acc_s > 0:
                n = int((self._acc_s + _EPS) / self._period_s)
                if n > 0:
                    self._count += n
                    self._acc_s -= n * self._period_s
                    if self._acc_s < 0.0:      # 只可能来自 _EPS
                        self._acc_s = 0.0
            return self._count

    def rebase(self, timestamp_s: float) -> None:
        """换时间基准（例如 timespan 不可用退回到达时间）时重设起点，
        不把两个时钟之间的差当成游戏时间。"""
        with self._lock:
            self._last_ts = float(timestamp_s)
            self._last_delta_s = 0.0
            self._last_regressed = False


class LogicClockWorker:
    """常驻抓屏线程：只裁暂停键 ROI，识别状态后喂给 LogicFrameClock。

    - 抓屏走 windows-capture 的 Windows Graphics Capture（DWM/DXGI 合成，
      帧自带 Present timespan）；抓的是游戏窗口，被遮挡也能拿到。
    - 每帧只复制 90×80 的灰度 ROI；全屏帧不落内存、不落盘。
    - 完全重复的 ROI 跳过识别（省 CPU），但时间照样按上一状态积分。
    - 每帧一行 CSV；控制台只打印状态切换和异常，避免刷屏。
    """

    def __init__(self, hwnd: int, clock: LogicFrameClock | None = None,
                 log_dir: str | None = None, log: bool = True,
                 gap_warn_s: float = LONG_GAP_S,
                 save_roi_dir: str | None = None,
                 min_update_interval_ms: int | None = None,
                 split: bool = True):
        self.hwnd = int(hwnd)
        self.clock = clock or LogicFrameClock(split=split)
        self.detector = PauseIconDetector()
        self.gap_warn_s = float(gap_warn_s)
        self._log_enabled = bool(log)
        self._log_dir = log_dir or os.path.join(app_root(), "out")
        self.csv_path: str | None = None
        self._csv_file = None
        self._csv_writer = None
        self._ring: collections.deque[tuple] = collections.deque(
            maxlen=RING_SIZE)
        self._stop = threading.Event()
        self._first = threading.Event()
        self._thread: threading.Thread | None = None
        self._cc = None                     # capture_control
        self._closed = False
        self._error: str | None = None
        self._warned_at = 0.0
        self._last_hash: int | None = None
        self._last_state = IconState.UNKNOWN
        self._seq = 0
        self._t0: float | None = None      # 只用于日志，把 t_s 变成相对时间
        self._buf_size: tuple[int, int] | None = None
        self._roi_box = (0, 0, 1, 1)
        self._speed_box = (0, 0, 1, 1)
        # 倍速/子弹时间：读不到就沿用上一次（和 is_running_icon 同策略）
        self._speed_m = 1.0
        self._bullet = False
        self._speed_seen = 0
        self._speed_hash: int | None = None
        # 预置模板（1X/2X）；找不到就退回纯几何
        self._speed_det = SpeedIconDetector()
        try:
            import os.path as _osp
            _dir = _osp.join(_osp.dirname(_osp.dirname(_osp.abspath(__file__))),
                             "templates", "speed_icon")
            if self._speed_det.load_templates(_dir) < 2:
                self._speed_det = None
        except Exception:
            self._speed_det = None
        self._printed_mode: tuple[float, bool] | None = None
        self._perf_clock = False            # timespan 不可用时退回到达时间
        self._bad_timespan = 0
        self._printed_state: IconState | None = None
        # 调试用：状态切换时存一张 90×80 的 ROI（最多 20 张），不存全屏
        self._save_roi_dir = save_roi_dir
        self._roi_saves = 0
        # WGC 的更新间隔下限（ms）：只能压低频率，不能超过游戏的呈现频率
        self._min_interval_ms = (int(min_update_interval_ms)
                                 if min_update_interval_ms is not None
                                 else MIN_UPDATE_INTERVAL_MS)

    # ---- 生命周期 ----
    def start(self, timeout: float = 4.0) -> None:
        if self._thread is not None:
            raise RuntimeError("logic 抓屏已经在运行")
        if self._log_enabled:
            self._open_csv()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="logic-clock")
        self._thread.start()
        if not self._first.wait(timeout):
            self._stop.set()
            self._close_csv()
            raise TimeoutError("没有拿到第一帧（游戏窗口是否在播放画面？）")
        if self._error:
            self.stop()
            raise RuntimeError(self._error)

    @property
    def alive(self) -> bool:
        return (self._thread is not None and self._thread.is_alive()
                and not self._stop.is_set())

    @property
    def error(self) -> str | None:
        return self._error

    def stop(self) -> None:
        self._stop.set()
        cc = self._cc
        if cc is not None:
            try:
                cc.stop()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self._close_csv()

    def set_split(self, enabled: bool) -> None:
        """半帧分摊开关（默认开）。运行中也可以切。"""
        self.clock.set_split(enabled)

    def reset(self, logic_frame_count: int = 0) -> None:
        self.clock.reset(logic_frame_count)
        self._last_hash = None
        self._last_state = IconState.UNKNOWN
        self._printed_state = None
        self._printed_mode = None
        self._speed_m = 1.0
        self._bullet = False
        self._speed_seen = 0
        self._speed_hash = None
        self._t0 = None

    # ---- 状态输出 ----
    def status_text(self) -> str:
        s = self.clock.snapshot()
        head = "运行中" if self.alive else (
            f"已停止（{self._error}）" if self._error else "已停止")
        mode = ("0.2X子弹" if s.bullet
                else ("2X" if s.speed_m >= 1.5 else "1X"))
        return (f"logic {head}：逻辑帧={s.logic_frame_count} "
                f"余量={s.accumulated_game_time_ms:.2f}ms "
                f"游戏时长={s.game_time_ms / 1000.0:.3f}s "
                f"周期={s.period_ms:.2f}ms({mode}) "
                f"分摊={'半帧' if s.split else '严格'} "
                f"采样={s.render_fps:.1f}fps 最大间隔={s.max_delta_ms:.1f}ms "
                f"帧={s.frames} 重复={s.duplicates} "
                f"丢帧={s.long_gaps} 未识别={s.unknown_s:.2f}s")

    def dump(self, n: int = 30) -> list[str]:
        """最近 n 帧的调试行（不存图，只有数值）。"""
        rows = list(self._ring)[-max(1, int(n)):]
        out = []
        for r in rows:
            (seq, ts, dt_ms, state, score, dup, acc_ms, count, mode,
             note) = r
            out.append(
                f"#{seq:05d} t={ts:12.4f}s dt={dt_ms:7.2f}ms "
                f"{STATE_TEXT[state]:<2} {mode:<4} score={score:.2f} "
                f"{'dup' if dup else '   '} acc={acc_ms:6.2f}ms "
                f"frame={count}{(' ' + note) if note else ''}")
        return out

    # ---- 抓屏 ----
    def _run(self) -> None:
        capture = WindowsCapture(
            window_hwnd=self.hwnd, cursor_capture=False, draw_border=False,
            minimum_update_interval=self._min_interval_ms)

        @capture.event
        def on_frame_arrived(frame, capture_control):
            self._cc = capture_control
            if self._stop.is_set():
                capture_control.stop()
                return
            try:
                self._handle_frame(frame)
                self._first.set()
            except Exception as exc:       # 抓屏回调里不能把异常抛给 Rust
                self._error = repr(exc)
                self._first.set()
                print(f"[logic] 抓帧异常：{exc!r}")
                try:
                    capture_control.stop()
                except Exception:
                    pass

        @capture.event
        def on_closed():
            self._closed = True
            self._stop.set()

        try:
            capture.start()
        except Exception as exc:
            self._error = repr(exc)
            self._first.set()

    def _handle_frame(self, frame) -> None:
        buf = frame.frame_buffer
        h, w = buf.shape[:2]
        if self._buf_size != (w, h):
            self._rebuild_geometry(w, h)

        ts = float(frame.timespan) * TIMESPAN_UNIT_S
        if ts <= 0.0:
            self._bad_timespan += 1
            if not self._perf_clock:
                self._perf_clock = True
                print("[logic] 帧时间戳为 0，改用到帧时刻计时")
            ts = time.perf_counter()
            self.clock.rebase(ts)
        elif self._perf_clock:
            ts = time.perf_counter()

        if self._t0 is None:
            self._t0 = ts
        rel_ts = ts - self._t0

        gray = self._gray_roi(buf, self._roi_box, (ROI_W, ROI_H))
        if gray is None:
            return
        speed_gray = self._gray_roi(buf, self._speed_box,
                                    (SPEED_ROI_W, SPEED_ROI_H))
        if speed_gray is not None:
            # 倍速图标长期不动，按内容哈希缓存，只有变化时才重跑识别
            speed_hash = hash(speed_gray.tobytes())
            if speed_hash != self._speed_hash:
                self._speed_hash = speed_hash
                m, bullet, drawn = self._read_speed(speed_gray)
                if drawn:
                    self._speed_m = m
                    self._bullet = bullet
                    self._speed_seen += 1
        period_s = logic_period_s(self._speed_m, self._bullet)

        prev_state = self._last_state
        roi_hash = hash(gray.tobytes())
        duplicate = (roi_hash == self._last_hash)
        if duplicate:
            state = self._last_state
            score = self.detector.last_score
        else:
            state = self.detector.classify(gray)
            score = self.detector.last_score
            self._last_hash = roi_hash
            self._last_state = state

        count = self.clock.push(ts, state, duplicate=duplicate,
                                period_s=period_s,
                                speed_m=self._speed_m,
                                bullet=self._bullet)
        self._seq += 1
        if (self._save_roi_dir and not duplicate
                and state != prev_state and self._roi_saves < 20):
            self._save_roi(gray, state)

        s = self.clock.snapshot()
        note = ""
        if s.regressed:
            note = "时间戳回退"
        elif s.last_delta_ms > self.gap_warn_s * 1000.0:
            note = "丢帧"
            self._warn_gap(s.last_delta_ms)

        acc_ms = s.accumulated_game_time_ms
        mode = self._mode_text()
        self._ring.append((self._seq, rel_ts, s.last_delta_ms, state, score,
                           duplicate, acc_ms, count, mode, note))
        self._write_csv(rel_ts, s, state, score, duplicate, note)
        self._print_transition(state, rel_ts, count, acc_ms)
        self._print_mode(period_s)

    def _read_speed(self, speed_gray) -> tuple[float, bool, bool]:
        """模板优先，几何只在模板认不出时用（且只用它判 >>>）。

        为什么不用纯几何：HUD 淡入期 ROI 很暗，连通块会把噪点凑成数字，
        实测会报出不存在的 2X，把周期从 1/30 变成 1/60。
        """
        if self._speed_det is not None:
            st = self._speed_det.classify_boosted(speed_gray)
            if st == SpeedState.SPEED_1X:
                return 1.0, False, True
            if st == SpeedState.SPEED_2X:
                return 2.0, False, True
            # 认不出：只采纳"确实画出了 >>>"这一种情况
            _, bullet, drawn = read_speed_roi(speed_gray)
            if drawn and bullet:
                return 1.0, True, True
            return 1.0, False, False
        return read_speed_roi(speed_gray)

    def _mode_text(self) -> str:
        if self._bullet:
            return "子弹"
        return "2X" if self._speed_m >= 1.5 else "1X"

    @staticmethod
    def _gray_roi(buf, box, size):
        x0, y0, x1, y1 = box
        patch = buf[y0:y1, x0:x1]
        if patch.size == 0:
            return None
        gray = patch
        if patch.ndim == 3:
            gray = (cv2.cvtColor(patch, cv2.COLOR_BGRA2GRAY)
                    if patch.shape[2] == 4
                    else cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY))
        if gray.shape[1] != size[0] or gray.shape[0] != size[1]:
            gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
        return np.ascontiguousarray(gray)

    def _print_mode(self, period_s: float) -> None:
        if not self._speed_seen:
            return
        key = (round(self._speed_m, 1), self._bullet)
        if key == self._printed_mode:
            return
        self._printed_mode = key
        text = "子弹时间" if self._bullet else f"{self._speed_m:g}X"
        print(f"[logic] 倍速 {text}，一逻辑帧 {period_s * 1000:.2f}ms")

    def _save_roi(self, gray: np.ndarray, state: IconState) -> None:
        try:
            os.makedirs(self._save_roi_dir, exist_ok=True)
            name = f"logic_roi_{self._seq:05d}_{state.name}.png"
            path = os.path.join(self._save_roi_dir, name)
            ok, buf = cv2.imencode(".png", gray)
            if ok:
                buf.tofile(path)
                self._roi_saves += 1
        except Exception:
            pass

    @staticmethod
    def _scaled_box(roi_ref, buf_w: int, buf_h: int,
                    ox: int, oy: int, sx: float, sy: float):
        x0 = max(0, min(buf_w - 1, ox + int(round(roi_ref[0] * sx))))
        y0 = max(0, min(buf_h - 1, oy + int(round(roi_ref[1] * sy))))
        x1 = max(x0 + 1,
                 min(buf_w, ox + int(round(roi_ref[2] * sx))))
        y1 = max(y0 + 1,
                 min(buf_h, oy + int(round(roi_ref[3] * sy))))
        return (x0, y0, x1, y1)

    def _rebuild_geometry(self, buf_w: int, buf_h: int) -> None:
        """窗口尺寸/位置变了就重算 ROI；只在尺寸变化时调用。"""
        ox, oy = client_offset(self.hwnd)
        _, _, cw, ch = client_rect(self.hwnd)
        sx = cw / REF_W if cw else 1.0
        sy = ch / REF_H if ch else 1.0
        self._roi_box = self._scaled_box(PAUSE_ICON_ROI_REF, buf_w, buf_h,
                                         ox, oy, sx, sy)
        self._speed_box = self._scaled_box(SPEED_ROI, buf_w, buf_h,
                                           ox, oy, sx, sy)
        self._buf_size = (buf_w, buf_h)

    def _print_transition(self, state: IconState, ts: float, count: int,
                          acc_ms: float) -> None:
        prev = self._printed_state
        if prev is state:
            return
        self._printed_state = state
        if state == IconState.UNKNOWN:
            print("[logic] 暂停键不可见（加载/切换界面？），暂停计时")
            return
        arrow = f"{STATE_TEXT[prev]} → " if prev is not None else ""
        print(f"[logic] {arrow}{STATE_TEXT[state]}  "
              f"t={ts:.3f}s  逻辑帧={count}  余量={acc_ms:.2f}ms")

    def _warn_gap(self, dt_ms: float) -> None:
        now = time.monotonic()
        if now - self._warned_at < 1.0:
            return
        self._warned_at = now
        print(f"[logic] 帧间隔 {dt_ms:.1f}ms（>{self.gap_warn_s * 1000:.0f}ms），"
              f"可能丢帧；该段仍按整段积分")

    # ---- 日志 ----
    def _open_csv(self) -> None:
        try:
            os.makedirs(self._log_dir, exist_ok=True)
            name = time.strftime("logic_frames_%Y%m%d_%H%M%S.csv")
            self.csv_path = os.path.join(self._log_dir, name)
            self._csv_file = open(self.csv_path, "w", encoding="utf-8",
                                  newline="", buffering=1)
            self._csv_writer = csv.writer(self._csv_file)
            self._csv_writer.writerow([
                "idx", "t_s", "delta_ms", "state", "speed", "bullet",
                "period_ms", "score", "dup", "acc_ms", "logic_frame",
                "game_ms", "note",
            ])
        except Exception as exc:
            print(f"[logic] 日志打开失败：{exc!r}")
            self._log_enabled = False
            self.csv_path = None

    def _write_csv(self, ts: float, s: LogicClockSnapshot, state: IconState,
                   score: float, duplicate: bool, note: str) -> None:
        if self._csv_writer is None:
            return
        try:
            self._csv_writer.writerow([
                self._seq, f"{ts:.6f}",
                f"{s.last_delta_ms:.3f}", int(state), f"{s.speed_m:g}",
                int(s.bullet), f"{s.period_ms:.3f}", f"{score:.3f}",
                int(duplicate), f"{s.accumulated_game_time_ms:.3f}",
                s.logic_frame_count, f"{s.game_time_ms:.2f}", note,
            ])
        except Exception:
            self._csv_writer = None

    def _close_csv(self) -> None:
        if self._csv_file is not None:
            try:
                self._csv_file.flush()
                self._csv_file.close()
            except Exception:
                pass
            self._csv_file = None
            self._csv_writer = None
