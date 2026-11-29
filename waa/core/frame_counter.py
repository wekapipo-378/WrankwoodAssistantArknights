"""WAA 自己的计数器：费用条 + fp24 增长模型（真实 1920×1080 截图实测）。

坐标（客户区 1920×1080，UI 100%）：
  参考  x1728..1732（半透明底板；两态相同）
  条帽  x1737..1738（紧贴条槽左缘，1/30 会亮起来）
  边框  x1739
  条槽  x1740..1919（180px）
  条体  y811..816（6 行）

宽度不是“每费固定 30 帧”的动画，而是累加器相位的线性函数（见 cost_model）：
  相位 0..1/30   ：宽度 0；一段 0 宽里的最后一帧条帽亮（1/30）
  2/30..29/30    ：宽度 5/12/…/174
  周期最后一帧   ：31 帧周期里相位会到 ~1.0，整条 180（不是另一个 0/30）
回费帧本身（累加器刚减掉 required）相位是 0，画出来是空的。
"""

from __future__ import annotations

import csv
import math
import os
import time
from dataclasses import dataclass

import cv2
import numpy as np

from .cost_calib import infer_rate, split_cycles
from ..paths import bundle_root
from .cost_model import (
    EPS, SCALE, SPEED, measured_width, raw_width,
)
from .cost_sign import read_sign

BAR_X0 = 1740
BAR_X1 = 1920
BAR_Y0 = 811
BAR_Y1 = 817

REF_X0, REF_X1 = 1728, 1733
CAP_X0, CAP_X1 = 1737, 1739

# 2/30..29/30 的白条宽度（真实截图逐帧实测）
FILL_WIDTHS = [
    5, 12, 18, 24, 30, 37, 43, 49, 55, 62,
    68, 74, 80, 86, 93, 99, 105, 111, 118, 124,
    130, 136, 143, 149, 155, 161, 168, 174,
]

FULL_MIN = 178        # 180px：0/30（10 秒后）/ 30/30
CAP_DARK = 5.0        # 条帽-参考 < 5 → 0/30（前 10 秒的纯黑态）

STANDARD_FRAME = (1920, 1080)

# 最近一次 normalize_frame 的纵向缩放系数：底部锚定的 UI 在非 16:9 画面里
# 会比 16:9 低/高一点，费用条 ROI 要按这个系数换算（16:9 恒等于 1.0）。
_last_vscale = 1.0


def normalize_frame(frame: np.ndarray) -> np.ndarray:
    """把游戏画面缩到 1920×1080，固定像素 ROI 才能继续用。

    16:9 的任何分辨率都是纯缩放；16:10 时下面这块要配合 bar_rows()：
    UI 是按宽度缩放 + 上下贴边排的，底部元素在归一化图里会整体下移。
    """
    global _last_vscale
    if frame is None:
        return frame
    h, w = frame.shape[:2]
    if w == STANDARD_FRAME[0] and h == STANDARD_FRAME[1]:
        _last_vscale = 1.0
        return frame
    # (W/1920)·(1080/H)：16:9 恒为 1；2560x1600 时约 0.9
    _last_vscale = (w / float(STANDARD_FRAME[0])) * (1080.0 / h)
    interp = cv2.INTER_AREA if w > STANDARD_FRAME[0] else cv2.INTER_CUBIC
    return cv2.resize(frame, STANDARD_FRAME, interpolation=interp)


def bar_rows(margin: int = 2) -> tuple[int, int]:
    """费用条在 1920×1080 归一化图里的行范围。

    费用条贴着画面底部：16:9 实测 811~817；2560×1600 实测 838~843
    （271 的底部距离 ×0.9）。按底部锚点换算，16:9 原样返回。
    """
    k = _last_vscale
    if abs(k - 1.0) < 1e-3:
        return BAR_Y0, BAR_Y1
    h = STANDARD_FRAME[1]
    y0 = h - (h - BAR_Y0) * k
    y1 = h - (h - BAR_Y1) * k
    return (max(0, int(round(y0)) - margin),
            min(h, int(round(y1)) + margin))


def bar_body(gray: np.ndarray) -> np.ndarray:
    """取费用条那一行带（已按画面比例换算过位置）。"""
    y0, y1 = bar_rows()
    return gray[y0:y1, :]


@dataclass
class BarVisual:
    cap_diff: float
    width: int
    phase: int | None   # 当前周期内的第几帧（0 起）
    kind: str           # "0/30" / "1/30" / "fill" / "full"
    cycle_len: int = 30  # 当前周期总帧数（100%=30，50%=60……）
    uncertainty: int = 0  # 条连续多帧同宽时的可能帧数上限（实际帧 ∈ [frame, frame+uncertainty]）
    neg: bool = False    # 局内负费（数字左边减号），speed 减半
    # 执行器要读的字段（倍速/子弹时间先给默认值，后面接 WAA 的按钮识别）
    t: float = 0.0
    m: float = 1.0
    bullet: bool = False
    running: bool = True
    pause_drawn: bool = False
    speed_drawn: bool = False
    mode: str = "bar"


def _run_from_slot_start(body: np.ndarray, threshold: float,
                         min_rows: int = 3) -> int:
    """填充是从条槽左端开始的一段连续亮区；只量这一段，避免背景亮点拉长跨度。

    第一列允许被抗锯齿压暗 1~2 列，起点在左端 3 列内找。
    """
    sub = body[:, BAR_X0:BAR_X1]
    if sub.size == 0:
        return 0
    cols = (sub > threshold).sum(axis=0) >= min_rows
    n = len(cols)
    start = None
    for i in range(min(3, n)):
        if cols[i]:
            start = i
            break
    if start is None:
        return 0
    end = start
    while end + 1 < n and cols[end + 1]:
        end += 1
    return end + 1  # 宽度从条槽左缘 x1740 算起


def _track_level(body: np.ndarray) -> float:
    """空槽亮度的稳健估计：最右 6 列的中位数。

    宽度 <=174 时右端必定还有空槽（整条 180 已在调用前判掉），
    所以最右几列就是当前帧的空槽颜色。用中位数而不是 min，
    避免背景里一根暗线把阈值拉低、把背景亮点误算成填充。
    """
    cm = body[:, BAR_X0:BAR_X1].mean(axis=0)
    if cm.size == 0:
        return 0.0
    return float(np.median(cm[-6:]))


# 双电平自适应阈值：把列均值分成“空槽”和“填充”两簇，阈值取两簇中点。
# 这样半透明白条在亮背景上变暗、空槽在亮背景上变亮时，阈值跟着整体移动，
# 不再依赖写死的 200 / +60。
ADAPTIVE_MIN_GAP = 12.0   # 两簇中位数差小于这个值，认为没有填充
ADAPTIVE_MIN_ROWS = 4     # 6 行里至少 4 行超过阈值，过滤背景细线/文字


def _otsu_threshold(values: np.ndarray) -> int:
    """0..255 一维数据的 Otsu 阈值。"""
    vals = np.clip(np.rint(np.asarray(values, dtype=np.float32)),
                   0, 255).astype(np.int32)
    if vals.size == 0:
        return 128
    hist = np.bincount(vals, minlength=256).astype(np.float64)
    total = float(hist.sum())
    if total <= 0:
        return 128
    prob = hist / total
    omega = np.cumsum(prob)
    mu = np.cumsum(prob * np.arange(256, dtype=np.float64))
    mu_total = float(mu[-1])
    denom = omega * (1.0 - omega)
    sigma = np.zeros(256, dtype=np.float64)
    valid = denom > 1e-12
    sigma[valid] = ((mu_total * omega[valid] - mu[valid]) ** 2
                    / denom[valid])
    # 0 和 255 不应作为分割点（否则空槽噪声会被分成两簇）
    return int(np.argmax(sigma[1:255]) + 1)


def _adaptive_levels(body: np.ndarray):
    """返回 (threshold, track, low, high, full)。

    threshold=None 表示没有找到可靠的两电平，宽度按 0 处理。
    """
    cm = body[:, BAR_X0:BAR_X1].mean(axis=0).astype(np.float32)
    if cm.size == 0:
        return None, 0.0, 0.0, 0.0, False

    track = float(np.median(cm[-6:]))
    # 满条：整条都是填充。用 230 的绝对下限，避免亮背景（空槽
    # 也可能超过 200）被误判成满条；真正的白色填充在 230 以上。
    full_width = _run_from_slot_start(body, 230.0,
                                      min_rows=ADAPTIVE_MIN_ROWS)
    if full_width >= FULL_MIN:
        return None, track, float(np.median(cm)), float(np.median(cm)), True

    # 全黑加载画面/纯色 UI 的列均值只有十几，Otsu 会把噪声切成两簇。
    # 真正的费用条空槽有半透明底板，亮度不会这么低。
    if track < 20.0:
        return None, track, track, track, False

    cut = _otsu_threshold(cm)
    low = cm[cm <= cut]
    high = cm[cm > cut]
    if low.size == 0 or high.size == 0:
        return None, track, track, track, False
    lo = float(np.median(low))
    hi = float(np.median(high))
    if hi - lo < ADAPTIVE_MIN_GAP:
        return None, track, lo, hi, False

    # 两簇中点。夹在 lo/hi 之间，避免 Otsu 在噪声上切出极端值。
    threshold = lo + 0.5 * (hi - lo)
    threshold = max(lo + 2.0, min(hi - 2.0, threshold))
    return threshold, track, lo, hi, False


def _snap_fill_width(width: int) -> int:
    """把阈值量到的宽度吸附到实测的 FILL_WIDTHS，容忍边缘 1~2px 抖动。"""
    if width < 4:
        return width
    nearest = min(FILL_WIDTHS, key=lambda w: abs(w - width))
    return nearest if abs(nearest - width) <= 2 else width


def _adaptive_width(body: np.ndarray) -> int:
    """双电平自适应阈值量宽度（背景亮暗自适应）。"""
    threshold, _track, _lo, _hi, full = _adaptive_levels(body)
    if full:
        return BAR_X1 - BAR_X0
    if threshold is None:
        return 0
    sub = body[:, BAR_X0:BAR_X1]
    cols = (sub > threshold).sum(axis=0) >= ADAPTIVE_MIN_ROWS
    n = len(cols)
    start = None
    for i in range(min(3, n)):
        if cols[i]:
            start = i
            break
    if start is None:
        return 0
    end = start
    while end + 1 < n and cols[end + 1]:
        end += 1
    return _snap_fill_width(end + 1)


def classify_frame(gray: np.ndarray) -> BarVisual:
    """输入完整客户区灰度图（1920×1080），双电平自适应阈值。"""
    width, cap_bright, cap_diff = measure_bar(gray)
    if width >= FULL_MIN:
        return BarVisual(cap_diff, 180, 30, "full")
    if width >= 4:
        idx = min(range(len(FILL_WIDTHS)),
                  key=lambda i: abs(FILL_WIDTHS[i] - width))
        return BarVisual(cap_diff, width, idx + 2, "fill")
    if cap_diff < CAP_DARK:
        return BarVisual(cap_diff, width, 0, "0/30")
    return BarVisual(cap_diff, width, 1, "1/30")


_START_TEMPLATES = None
_START_TEMPLATE_TRIED = False
START_ROI = (1400, 500, 1900, 1000)
START_SCALE = 0.5


def _get_start_templates():
    global _START_TEMPLATES, _START_TEMPLATE_TRIED
    if not _START_TEMPLATE_TRIED:
        _START_TEMPLATE_TRIED = True
        path = os.path.join(bundle_root(), "waa", "resources",
                            "StartOperation.png")
        tpl = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if tpl is None:
            _START_TEMPLATES = []
        else:
            _START_TEMPLATES = [
                cv2.resize(tpl, None, fx=START_SCALE * s,
                           fy=START_SCALE * s, interpolation=cv2.INTER_AREA)
                for s in (1.0, 0.9)
            ]
    return _START_TEMPLATES


def start_screen_score(gray: np.ndarray) -> float:
    """编队界面“开始行动”按钮的模板分数。

    编队界面的右上角“快捷编队”也可能被按钮识别误看成暂停图标，
    所以战斗判断里要先把编队界面排除掉。ROI 和模板都缩到一半再匹配，
    每帧约 1.5ms；全分辨率要 6ms，60 帧下会白吃 CPU。
    """
    templates = _get_start_templates()
    if not templates or gray is None:
        return -1.0
    x0, y0, x1, y1 = START_ROI
    roi = gray[y0:y1, x0:x1]
    if roi.size == 0:
        return -1.0
    roi = cv2.resize(roi, None, fx=START_SCALE, fy=START_SCALE,
                     interpolation=cv2.INTER_AREA)
    best = -1.0
    for t in templates:
        if t.shape[0] > roi.shape[0] or t.shape[1] > roi.shape[1]:
            continue
        best = max(best, float(cv2.matchTemplate(
            roi, t, cv2.TM_CCOEFF_NORMED).max()))
    return best


def looks_like_start_screen(gray: np.ndarray, threshold: float = 0.55) -> bool:
    return start_screen_score(gray) >= threshold


def looks_like_cost_bar(gray: np.ndarray) -> bool:
    """这一帧像不像战斗里的费用条（用来等开局/防止在别界面起锚）。

    不再假设空槽一定是 40~140 的深灰：半透明条在亮背景上会整体变亮。
    用最右 6 列的中位数做空槽参考，范围放宽；编队/加载界面由
    looks_like_start_screen 和 HUD 按钮另外兜底。16:10 画面用 bar_body
    按底部锚点换算行范围。
    """
    body = bar_body(gray)
    if body.shape[0] < 6:
        return False
    v = classify_frame(gray)
    if v.kind == "full":
        return True
    track = _track_level(body)
    if not (25.0 <= track <= 235.0):
        return False
    right = body[:, BAR_X1 - 6:BAR_X1]
    return (25.0 <= float(right.mean()) <= 240.0
            and float(right.std()) < 35.0)


def measure_bar(gray: np.ndarray):
    """返回 (width, cap_bright, cap_diff)。

    宽度用“从槽左端开始的连续亮段”；阈值由空槽/填充两簇的中位数动态
    给出（双电平自适应），不再写死 200 / track+60。实测宽度会吸附到
    FILL_WIDTHS，容忍边缘 1~2px 抖动。
    """
    body = bar_body(gray)
    if body.size == 0:
        return 0, False, 0.0
    ref = float(body[:, REF_X0:REF_X1].mean())
    cap = float(body[:, CAP_X0:CAP_X1].mean())
    cap_diff = cap - ref
    width = _adaptive_width(body)
    return width, cap_diff >= CAP_DARK, cap_diff


class WAAFrameCounter:
    """费用条 + fp24 累加器：视觉宽度 -> 全局逻辑帧（0 基）。

    每个逻辑帧 acc += speed；acc + eps >= required 时回一费并 acc -= required。
    宽度 = round(1.03892×180×phase − 7.0056) + 1（再转成实测量法，见 cost_model）。
    每次采样从当前累加器向前模拟 0..窗口 帧，取第一个对得上的状态：
      - 状态没变 = 同一游戏帧的重复采样，不涨帧（暂停时正好冻结）
      - 向前 k 帧 = 中间漏采了 k 帧，补 k
      - 都对不上 = 误判，冻结这一帧；连续失配则重新对齐状态
    窗口不再是固定 12 帧：按两次采样的真实间隔估（见 _jump_limit），
    抓屏卡顿漏采 20 帧也能补回来；跨过整圈无法反推时明确报不可用。
    局内负费（费用数字左边有减号）时 speed 从 SCALE//30 切成 SCALE//60，
    累加器/相位原样保留，不重新起锚；减号要连续两帧都读到才算数。
    """

    MAX_JUMP = 12
    MATCH_TOL = 1
    # 抓屏一卡就会漏采十几帧，固定 12 帧窗口一旦跨不过去，后面每一拍都跨
    # 不过去，帧号永久冻结。窗口按两次采样的真实间隔放大（游戏最高 2 倍速
    # = 60 帧/秒），再夹在“一个回费周期以内”，保证同一宽度在窗口里只出现
    # 一次、不会吸到错误相位。
    MAX_JUMP_CAP = 120
    FRAME_RATE_MAX = 60.0
    FAIL_RELOCK_COUNT = 3     # 连续失配这么多拍就重新对齐状态（帧号不退）
    NEG_CONFIRM_FRAMES = 2    # 负号要连续这么多帧都读到才算数

    def __init__(self, rate_percent: float = 100.0,
                 max_frames: int = 200000,
                 neg_override: bool | None = None,
                 neg_speed: int | None = None,
                 neg_declared: bool = True,
                 rate_candidates: list[float] | None = None,
                 auto_detect: bool = True):
        self.rate_percent = float(rate_percent)
        self.neg_override = neg_override
        self.neg_declared = bool(neg_declared)
        self.spec_error = ""
        # 自动检测只在轴里声明的候选档位之间切换；负费用候选 // 2。
        self.rate_candidates = self._normalize_candidates(
            rate_candidates, self.rate_percent)
        self.auto_detect = bool(auto_detect and self.rate_candidates)
        self._pending_rate: float | None = None
        self._pending_hits = 0
        # 周期级检测：攒一个完整回费周期的条宽，反推当前档位。
        self._rate_samples: list[tuple[int, bool, bool | None]] = []
        self._cycle_pending_rate: float | None = None
        self._cycle_pending_hits = 0
        # 冷却范围固定为 1（2^24）；回费速度只改每帧 speed。
        self.required = SCALE
        self.eps = EPS
        self.normal_speed = (
            max(1, int(round(SPEED * self.rate_percent / 100.0)))
            if self.rate_percent > 0 else 0)
        self.neg_speed = (int(neg_speed) if neg_speed
                          else max(1, self.normal_speed // 2))
        self.speed = self.normal_speed
        self.neg = False
        self.acc = 0
        self.since = 0
        self.cycles = 0
        self.frame = 0
        self.uncertainty = 0
        self.last: BarVisual | None = None
        self.warn = ""
        self.csv_path: str | None = None
        self.last_delta = 0
        self.manual_rate: float | None = None  # 当前手动回费速度；None=默认/自动
        self._need_anchor = True
        self._t0 = time.perf_counter()
        self._n = 0
        self._last_update_t: float | None = None
        self._fail_streak = 0
        self._neg_pending: bool | None = None
        self._neg_hits = 0
        self._csv_file = None
        self._csv_writer = None

    @staticmethod
    def _normalize_candidates(values, fallback: float) -> list[float]:
        if values is None:
            values = []
        elif not isinstance(values, (list, tuple, set)):
            values = [values]
        out = []
        seen = set()
        for v in list(values) + [fallback]:
            try:
                rate = float(v)
            except (TypeError, ValueError):
                continue
            if rate <= 0:
                continue
            rate = round(rate, 4)
            if rate in seen:
                continue
            seen.add(rate)
            out.append(rate)
        return sorted(out)

    # ---- 对外接口 ----
    def reset(self, frame: int = 0) -> None:
        self.frame = int(frame)
        self.acc = 0
        self.since = 0
        self.cycles = 0
        self.uncertainty = 0
        # 新的一局/重新起锚从正常回费开始；负费由下一帧画面重新判断。
        self.neg = False
        self.speed = self.normal_speed
        self.spec_error = ""
        self._pending_rate = None
        self._pending_hits = 0
        self._rate_samples.clear()
        self._cycle_pending_rate = None
        self._cycle_pending_hits = 0
        self._need_anchor = True
        self.last = None
        self.warn = ""
        self._t0 = time.perf_counter()
        self._last_update_t = None
        self._fail_streak = 0
        self._neg_pending = None
        self._neg_hits = 0

    def resync(self) -> None:
        """下一个视觉状态重新对齐，帧号保持当前值。"""
        self._need_anchor = True

    def advance_blind(self, frames: int = 1) -> int:
        """盲步进：费用条静止时，按当前 speed 把模型推进 frames 帧。

        只在执行器确认游戏停住、子弹时间仍在、且目标落在当前
        uncertainty 区间内时调用。它不产生新的视觉信息，只是把
        “输入已走了一帧”记进模型。
        """
        n = max(0, int(frames))
        for _ in range(n):
            self.acc, self.since, _ = self._advance(
                self.acc, self.since, self.speed)
            self.frame += 1
        if n:
            self.uncertainty = max(0, self.uncertainty - n)
            self.last_delta = n
            self.warn = ""
            # 盲步进已经把这段时间算进帧号了，下一次视觉采样不能再用
            # 这段 dt 去放大搜索窗口/判漏采。
            self._last_update_t = time.perf_counter()
        return self.frame

    def set_initial_frame(self, frame: int) -> None:
        """中途启动/调试：强制当前全局帧。"""
        self.reset(max(0, int(frame)))

    def current_frame(self) -> int:
        return self.frame

    # ---- fp24 ----
    def _width_at(self, acc: int) -> int:
        if self.required <= 0:
            return 0
        return measured_width(raw_width(acc / float(self.required)))

    def _cap_at(self, acc: int, speed: int) -> bool:
        """当前帧宽 0 时条帽亮不亮 = 下一帧是否开始画出填充。"""
        nxt = acc + speed
        if nxt + self.eps >= self.required:
            nxt -= self.required
        return self._width_at(nxt) > 0

    def _error(self, acc: int, width: int, cap_bright: bool,
               speed: int) -> int:
        """这个状态和实测画面的像素误差；0 最好。"""
        model = self._width_at(acc)
        obs_full = width >= FULL_MIN
        if model >= FULL_MIN:
            return 0 if obs_full else 40 + abs(model - width)
        if obs_full:
            return 40 + abs(model - width)
        if model == 0:
            if width != 0:
                return 40 + width
            return 0 if self._cap_at(acc, speed) == cap_bright else 30
        return abs(model - width)

    def _state_ok(self, acc: int, width: int, cap_bright: bool,
                  speed: int) -> bool:
        return self._error(acc, width, cap_bright, speed) <= self.MATCH_TOL

    def _advance(self, acc: int, since: int, speed: int):
        acc += speed
        grant = acc + self.eps >= self.required
        if grant:
            acc -= self.required
            since = 0
        else:
            since += 1
        return acc, since, grant

    def _search(self, width: int, cap_bright: bool, limit: int, speed: int,
                return_error: bool = False):
        """从当前状态向前找 0..limit 帧里像素误差最小的状态。

        不能“第一个落在 ±1px 内就收”：慢速档（比如 50% 战前 + 负费 =
        120 帧/费）相邻两帧宽度只差 1px，第一个命中的永远是上一帧，显示会
        一直慢 1 帧。取整段里误差最小的那个才对。

        返回 (k, acc, since, uncertainty)。uncertainty = 与最优误差相同的
        状态里最靠后的那个多走了几帧；条连续多帧同宽时实际帧不确定，
        显示要给出 [frame, frame+uncertainty] 区间。
        return_error=True 时额外返回 best_err，供候选档位比较。
        """
        acc, since = self.acc, self.since
        states = []
        for k in range(limit + 1):
            err = self._error(acc, width, cap_bright, speed)
            states.append((k, acc, since, err))
            if k == limit:
                break
            acc, since, _ = self._advance(acc, since, speed)
        best_err = min(s[3] for s in states)
        if best_err > self.MATCH_TOL:
            return None
        tied = [s for s in states if s[3] == best_err]
        k, acc, since, _ = min(tied, key=lambda s: s[0])
        k_max = max(s[0] for s in tied)
        result = (k, acc, since, k_max - k)
        if return_error:
            return result + (best_err,)
        return result

    def _candidate_speeds(self, negative: bool):
        """把声明的候选回费率展开成 (rate, normal_speed, speed)。"""
        out = []
        for rate in self.rate_candidates:
            normal = max(1, int(round(SPEED * rate / 100.0)))
            speed = max(1, normal // 2) if negative else normal
            out.append((float(rate), normal, speed))
        return out

    def _active_speeds(self, negative: bool):
        """自动检测开时用候选集；手动速度时只用当前这一档。"""
        if self.auto_detect:
            return self._candidate_speeds(negative)
        speed = self.neg_speed if negative else self.normal_speed
        return [(float(self.rate_percent), int(self.normal_speed), int(speed))]

    def _apply_rate(self, rate: float, negative: bool) -> None:
        """切换到某个声明档位；保留 acc/since 的相位。"""
        old = float(self.rate_percent)
        rate = float(rate)
        normal = max(1, int(round(SPEED * rate / 100.0)))
        self.rate_percent = rate
        self.normal_speed = normal
        self.neg_speed = max(1, normal // 2)
        self.neg = bool(negative)
        self.speed = self.neg_speed if self.neg else self.normal_speed
        self._pending_rate = None
        self._pending_hits = 0
        self._rate_samples.clear()
        self._cycle_pending_rate = None
        self._cycle_pending_hits = 0
        if abs(old - rate) > 1e-9:
            print(f"[rate] 自动切换 {old:g}% -> {rate:g}%"
                  f"{'（负费）' if negative else ''}")

    def _best_candidate(self, width: int, cap_bright: bool, negative: bool,
                        limit: int | None = None):
        """当前档对不上时，在候选档里找误差最小的一个。"""
        win = self.MAX_JUMP if limit is None else int(limit)
        best = None
        for rate, normal, speed in self._candidate_speeds(negative):
            if speed == self.speed:
                continue
            found = self._search(width, cap_bright, win, speed,
                                 return_error=True)
            if found is None:
                continue
            err = found[4]
            key = (err, abs(rate - self.rate_percent), rate)
            if best is None or key < best[0]:
                best = (key, rate, normal, speed, found)
        if best is None:
            return None
        return best[1], best[2], best[3], best[4]

    def _confirm_candidate(self, rate: float) -> bool:
        """新档位连续命中若干拍才切换，避免单帧抖动。"""
        if (self._pending_rate is not None
                and abs(self._pending_rate - rate) < 1e-9):
            self._pending_hits += 1
        else:
            self._pending_rate = float(rate)
            self._pending_hits = 1
        return self._pending_hits >= 2

    def _feed_rate_samples(self, width: int, cap_bright: bool,
                           neg_obs: bool | None) -> None:
        """用完整回费周期反推档位：21% 这类检测值会被吸附到 20%。

        逐帧候选匹配分不清 100% 和 110%（12 帧窗口内条宽太接近），
        但整个周期的宽度集合可以。只在候选集大于一档时启用。
        """
        if not self.auto_detect or len(self.rate_candidates) <= 1:
            self._rate_samples.clear()
            return
        self._rate_samples.append((int(width), bool(cap_bright), neg_obs))
        if len(self._rate_samples) > 2000:
            del self._rate_samples[:-1200]
        widths = [s[0] for s in self._rate_samples]
        caps = [s[1] for s in self._rate_samples]
        negs = [s[2] for s in self._rate_samples]
        cycles = split_cycles(widths, caps, negs)
        if not cycles:
            return
        seg, cneg, _seg_caps, _start, _end = cycles[-1]
        # 只接受从回费后的低宽度开始的完整周期。缓冲区如果是在中途
        # 被清空的，第一段会从任意宽度开始，这种残周期不能用来判定档位。
        if cneg is None or len(seg) < 10 or int(seg[0]) > 12:
            return
        cands = infer_rate(seg, cneg, rates=self.rate_candidates)
        if not cands or not cands[0].ok or cands[0].extra > 0:
            return
        rate = float(cands[0].rate)
        if abs(rate - self.rate_percent) < 1e-9:
            self._cycle_pending_rate = None
            self._cycle_pending_hits = 0
            return
        if (self._cycle_pending_rate is not None
                and abs(self._cycle_pending_rate - rate) < 1e-9):
            self._cycle_pending_hits += 1
        else:
            self._cycle_pending_rate = rate
            self._cycle_pending_hits = 1
        if self._cycle_pending_hits >= 2:
            self._apply_rate(rate, cneg)

    def _reset_pending(self) -> None:
        self._pending_rate = None
        self._pending_hits = 0

    def _period(self, speed: int) -> int:
        if self.required <= 0:
            return 0
        acc = 0
        for n in range(1, 10001):
            acc += speed
            if acc + self.eps >= self.required:
                return n
        return 10000

    def _frames_until_grant(self, speed: int) -> int:
        if self.required <= 0:
            return 0
        acc, since = self.acc, self.since
        for n in range(1, 10001):
            acc, since, grant = self._advance(acc, since, speed)
            if grant:
                return n
        return 0

    def _set_visual(self, v: BarVisual, since: int, speed: int) -> None:
        v.phase = since
        v.cycle_len = since + self._frames_until_grant(speed)
        v.neg = self.neg
        v.uncertainty = self.uncertainty

    def _jump_limit(self, dt: float | None, speed: int) -> int:
        """这一拍最多向前搜多少帧。

        抓屏卡顿时 dt 会到几百毫秒，固定 12 帧根本跨不过去；按
        dt × 60（游戏最高 2 倍速）估需要走的帧数。上限卡在一个回费
        周期以内，避免窗口里出现两个同宽状态、吸到上一圈。
        """
        period = self._period(speed)
        cap = self.MAX_JUMP_CAP
        if period > 1:
            cap = min(cap, period - 1)
        cap = max(self.MAX_JUMP, cap)
        if dt is None or dt <= 0.0:
            return min(self.MAX_JUMP, cap)
        est = int(math.ceil(dt * self.FRAME_RATE_MAX)) + 2
        return max(self.MAX_JUMP, min(est, cap))

    def _gap_ambiguous(self, dt: float | None, k: int, limit: int,
                       speed: int) -> bool:
        """匹配到了，但真实漏采可能比 k 多整整几圈。

        条宽每圈重复：漏采 72 帧和 12 帧画出来一模一样。用采样间隔
        估一个“可能走了多少帧”，和 k 差出接近一圈就判不可区分。
        游戏暂停时 k=0、画面本来就不动，不会误报。
        已知盲区：正好漏掉整一圈（30 帧）时 k=0，和“暂停”在画面上完全
        一样，这里按暂停处理（宁可少报，也不凭猜多涨帧）。
        """
        if dt is None or dt <= 0.0 or k <= 1:
            return False
        period = self._period(speed)
        if period <= 1:
            return False
        est = int(math.ceil(dt * self.FRAME_RATE_MAX)) + 2
        if est <= limit:
            return False
        return (est - k) >= period - 2

    def _confirmed_neg(self, neg_obs: bool | None) -> bool | None:
        """负号连续两帧都读到才认。

        费用数字左边那条减号横杠和数字笔画只差几像素，亮背景/低对比度
        下会单帧误判；一旦误判就把回费速度砍半，帧号直接翻倍。真实负费
        会一直挂着，两帧确认不会漏。
        """
        if neg_obs is None:
            return None
        obs = bool(neg_obs)
        if self._neg_pending is not None and obs == self._neg_pending:
            self._neg_hits += 1
        else:
            self._neg_pending = obs
            self._neg_hits = 1
        if self._neg_hits >= self.NEG_CONFIRM_FRAMES:
            return obs
        return None

    def update(self, gray: np.ndarray) -> BarVisual:
        now = time.perf_counter()
        dt = (None if self._last_update_t is None
              else now - self._last_update_t)
        self._last_update_t = now
        width, cap_bright, cap_diff = measure_bar(gray)
        if width >= FULL_MIN:
            kind = "full"
        elif width > 0:
            kind = "fill"
        else:
            kind = "1/30" if cap_bright else "0/30"
        v = BarVisual(cap_diff, width, None, kind)
        v.t = time.perf_counter() - self._t0
        self._n += 1

        if self.required <= 0:
            self.warn = "回费速度为 0：费用条不增长，帧号不可用；请检查回费速度设置"
            self.last_delta = 0
            self._log(v, 0)
            self.last = v
            return v

        neg_obs = (self.neg_override if self.neg_override is not None
                   else read_sign(gray))
        # 单帧负号有可能是把数字笔画看成长横杠，必须连续两帧才算。
        neg_obs = self._confirmed_neg(neg_obs)
        # 负费固定按当前速度 ÷ 2；不再要求轴里额外声明“负费档”。
        self._feed_rate_samples(width, cap_bright, neg_obs)

        if self._need_anchor:
            neg_state = self.neg if neg_obs is None else bool(neg_obs)
            best = None
            for rate, _normal, speed in self._active_speeds(neg_state):
                period = max(1, self._period(speed))
                found = self._search(width, cap_bright, period, speed,
                                     return_error=True)
                if found is None and width >= FULL_MIN:
                    # 满条只出现在“这一帧还没回费、相位贴在 1.0 上”的那一拍。
                    # 从 acc=0 推进的普通周期里这个状态会被回费扣掉，补两个候选。
                    for start_acc in (self.required - 1,
                                      self.required - speed // 2):
                        if self._state_ok(start_acc, width, cap_bright, speed):
                            found = (0, start_acc, max(0, period - 1), 0, 0)
                            break
                if found is None:
                    continue
                err = found[4]
                key = (err, abs(rate - self.rate_percent), rate)
                if best is None or key < best[0]:
                    best = (key, rate, speed, found)
            if best is None:
                self.warn = (
                    f"费用条起锚失败（width={width}）：帧号不可用；"
                    "请检查费用条是否被遮挡、游戏 UI 是否为 100%")
                self.last_delta = 0
                self.uncertainty = 0
                self._log(v, 0)
                self.last = v
                return v
            _, rate, speed, found = best
            self._apply_rate(rate, neg_state)
            _, acc, since, unc, _ = found
            self.acc = acc
            self.since = since
            self.uncertainty = unc
            self._need_anchor = False
            self._fail_streak = 0
            self.warn = ""
            self.last_delta = 0
            self._set_visual(v, since, speed)
            self._log(v, 0)
            self.last = v
            return v

        # 负号和速度在游戏里同步生效，但这一拍看到的条宽是**上一帧**用
        # 上一帧 speed 画出来的；所以先用旧速度匹配，减号刚翻转时用新
        # 速度做兜底。这不是“负费检测延迟”，只是画面更新顺序。
        use_neg = self.neg if neg_obs is None else bool(neg_obs)
        switched = False
        limit = self._jump_limit(dt, self.speed)
        found = self._search(width, cap_bright, limit, self.speed,
                             return_error=True)
        if found is None and neg_obs is not None and bool(neg_obs) != self.neg:
            alt_speed = self.neg_speed if neg_obs else self.normal_speed
            if alt_speed != self.speed:
                found = self._search(width, cap_bright,
                                     self._jump_limit(dt, alt_speed),
                                     alt_speed, return_error=True)
                if found is not None:
                    self._apply_rate(self.rate_percent, use_neg)
                    switched = True
        if found is None and self.auto_detect:
            best = self._best_candidate(width, cap_bright, use_neg, limit)
            if best is not None:
                rate, _normal, _speed, candidate_found = best
                if self._confirm_candidate(rate):
                    self._apply_rate(rate, use_neg)
                    found = candidate_found
                    switched = True
                else:
                    self.warn = f"检测到回费速度 {rate:g}%，确认中"
                    self.last_delta = 0
                    self.uncertainty = 0
                    self._set_visual(v, self.since, self.speed)
                    self._log(v, 0)
                    self.last = v
                    return v
        if found is None:
            self._reset_pending()
            self._fail_streak += 1
            if self._fail_streak >= self.FAIL_RELOCK_COUNT:
                # 一直对不上（条被遮、画面切换）：别死锁在这里，下一帧按
                # 一整圈重新找相位。帧号不退，只是不再继续涨。
                self._need_anchor = True
            self.warn = (
                f"费用条匹配失败（width={width}）：帧号暂时冻结；"
                f"窗口 {limit} 帧内没有对得上的状态（条被遮挡或画面切换）")
            self.last_delta = 0
            self.uncertainty = 0
            self._set_visual(v, self.since, self.speed)
            self._log(v, 0)
            self.last = v
            return v

        k, acc, since, unc, _err = found
        if self._gap_ambiguous(dt, k, limit, self.speed):
            # 条宽每圈重复一次：真实漏采可能比 k 多整整几圈，光看画面对不上。
            # 不猜（猜错整轴帧号全偏），报“不可用”并重新对齐。
            self._reset_pending()
            self._need_anchor = True
            self.warn = (
                f"漏采 {dt * 1000:.0f}ms 可能超过一个回费周期：无法唯一反推帧数，"
                f"帧号冻结在 {self.frame}；请 resync 后重跑")
            self.last_delta = 0
            self.uncertainty = 0
            self._set_visual(v, self.since, self.speed)
            self._log(v, 0)
            self.last = v
            return v
        self._reset_pending()
        self._fail_streak = 0
        self.acc = acc
        self.since = since
        self.uncertainty = unc
        self.frame += k
        self.last_delta = k
        self.warn = ""
        if neg_obs is not None:
            self.neg = use_neg
            if not switched:
                self.speed = self.neg_speed if self.neg else self.normal_speed
        self._set_visual(v, since, self.speed)
        self._log(v, k)
        self.last = v
        return v

    def _log(self, v: BarVisual, delta: int) -> None:
        if not self.csv_path:
            return
        if self._csv_file is None:
            self._csv_file = open(self.csv_path, "w", encoding="utf-8",
                                  newline="", buffering=1)
            self._csv_writer = csv.writer(self._csv_file)
            self._csv_writer.writerow([
                "idx", "t", "frame", "unc", "delta", "phase", "width",
                "cap_diff", "kind", "neg", "warn",
            ])
        self._csv_writer.writerow([
            self._n, f"{v.t:.4f}", self.frame, v.uncertainty, delta,
            v.phase, v.width, f"{v.cap_diff:.1f}", v.kind, int(v.neg),
            self.warn,
        ])

    def close_log(self) -> None:
        if self._csv_file is not None:
            self._csv_file.close()
            self._csv_file = None
            self._csv_writer = None
