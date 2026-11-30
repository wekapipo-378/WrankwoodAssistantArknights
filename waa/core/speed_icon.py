"""倍速键（1X / 2X / 子弹时间）识别。

用法与 `pause_icon` 一致：每帧只裁右上角一小块（1920 下 SPEED_ROI 的
100×105），模板匹配为主，连通块几何兜底。

    det = SpeedIconDetector()
    det.load_templates("waa/templates/speed_icon")
    st = det.classify_boosted(crop_speed_roi(frame))   # SPEED_1X / SPEED_2X
    det.last_bullet                                    # True = 子弹时间 >>>

为什么不只用几何（`buttons.read_speed_roi`）：
- 几何靠“数字宽度 22 vs 34”区分 1X/2X，HUD 半透明时宽度会被阈值切掉一截；
- 模板对亮度不敏感，把 ROI 的 p5~p95 拉满量程后，淡入期也能认出。

实测区分度（archive/bar_shots 里的实机素材）：

    1X 素材  对 1X 模板 1.000   对 2X 模板 0.657
    2X 素材  对 1X 模板 0.666   对 2X 模板 1.000

所以阈值取 0.85，两边余量都在 0.15 以上。
"""

from __future__ import annotations

import os
import json
import os
from enum import IntEnum

import cv2
import numpy as np

from .buttons import SPEED_ROI, read_speed_roi

REF_W, REF_H = 1920, 1080
ROI_W = SPEED_ROI[2] - SPEED_ROI[0]          # 100
ROI_H = SPEED_ROI[3] - SPEED_ROI[1]          # 105
TPL_MIN_SCORE = 0.85
# 几何兜底只在 HUD 真画出来了才用：编队/加载/切界面时 ROI 是暗噪声，
# 连通块会把噪点凑成"数字"，实测会报出根本不存在的 2X。
GEOM_MIN_P95 = 120.0
TPL_FILE = {1: "speed_1x.png", 2: "speed_2x.png"}
ANCHOR_FILE = "anchors.json"
ANCHOR_PAD = 2          # 按钮位置固定，只在锚点 ±2px 内搜
NO_ANCHOR_PAD = 10      # 旧模板没有 anchors.json 时的兜底窗口


class SpeedState(IntEnum):
    SPEED_1X = 1
    SPEED_2X = 2
    UNKNOWN = -1


STATE_TEXT = {SpeedState.SPEED_1X: "1X", SpeedState.SPEED_2X: "2X"}

# 倍率口径（与 logic_clock 一致）：1X = 1.0，2X = 2.0，子弹时间 = 0.2。
# 一逻辑帧的墙钟时长 = (1/30) ÷ 倍率。
SPEED_VALUES = {SpeedState.SPEED_1X: 1.0, SpeedState.SPEED_2X: 2.0}
BULLET_SPEED = 0.2


def speed_multiplier(state: SpeedState, bullet: bool = False):
    """按钮状态 -> 倍率。UNKNOWN 返回 None（调用方应沿用上一次的值）。"""
    if bullet:
        return BULLET_SPEED
    return SPEED_VALUES.get(state)


def crop_speed_roi(frame: np.ndarray) -> np.ndarray:
    """裁出倍速键 ROI（灰度，固定 100×105）。

    输入可以是整帧（任意分辨率，按 1920×1080 比例换算）或已经是 ROI。
    """
    if frame is None or frame.size == 0:
        raise ValueError("空帧")
    gray = frame
    if frame.ndim == 3:
        gray = (cv2.cvtColor(frame, cv2.COLOR_BGRA2GRAY)
                if frame.shape[2] == 4
                else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    if gray.shape[1] == ROI_W and gray.shape[0] == ROI_H:
        return np.ascontiguousarray(gray)
    h, w = gray.shape[:2]
    x0 = max(0, min(int(round(SPEED_ROI[0] * w / REF_W)), w - 1))
    y0 = max(0, min(int(round(SPEED_ROI[1] * h / REF_H)), h - 1))
    x1 = max(x0 + 1, min(int(round(SPEED_ROI[2] * w / REF_W)), w))
    y1 = max(y0 + 1, min(int(round(SPEED_ROI[3] * h / REF_H)), h))
    roi = gray[y0:y1, x0:x1]
    if roi.shape[1] != ROI_W or roi.shape[0] != ROI_H:
        roi = cv2.resize(roi, (ROI_W, ROI_H), interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(roi)


def _boost(roi: np.ndarray) -> np.ndarray:
    """p5~p95 拉满量程；对比度太低返回 None。"""
    lo = float(np.percentile(roi, 5))
    hi = float(np.percentile(roi, 95))
    if hi - lo < 12.0:
        return None
    return np.clip((roi.astype(np.float32) - lo) * 255.0 / (hi - lo),
                   0, 255).astype(np.uint8)


class SpeedIconDetector:
    def __init__(self, threshold: float = TPL_MIN_SCORE):
        self.threshold = float(threshold)
        self._templates: dict[int, np.ndarray] = {}
        self._anchors: dict[int, tuple[int, int]] = {}
        self.last_source = "none"      # tpl / tpl+ / geom / none
        self.last_score = 0.0
        self.last_bullet = False

    # ---- 模板 ----
    def load_templates(self, folder: str) -> int:
        n = 0
        for key, name in TPL_FILE.items():
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
            if img is None or img.size == 0:
                continue
            self._templates[int(key)] = img
            n += 1
        path = os.path.join(folder, ANCHOR_FILE)
        if os.path.isfile(path):
            try:
                raw = json.loads(open(path, encoding="utf-8").read())
                for key, val in raw.items():
                    k = int(key)
                    if k in self._templates and len(val) == 2:
                        self._anchors[k] = (int(val[0]), int(val[1]))
            except Exception:
                pass
        return n

    def save_templates(self, folder: str) -> int:
        os.makedirs(folder, exist_ok=True)
        n = 0
        for key, tpl in self._templates.items():
            name = TPL_FILE.get(int(key))
            if not name:
                continue
            ok, buf = cv2.imencode(".png", tpl)
            if ok:
                buf.tofile(os.path.join(folder, name))
                n += 1
        if self._anchors:
            try:
                data = {str(k): [int(cx), int(cy)]
                        for k, (cx, cy) in self._anchors.items()}
                with open(os.path.join(folder, ANCHOR_FILE), "w",
                          encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
            except Exception:
                pass
        return n

    def has_templates(self) -> bool:
        return len(self._templates) == len(TPL_FILE)

    # ---- 判读 ----
    def _match(self, roi: np.ndarray):
        """只在锚点 ±ANCHOR_PAD 内匹配（按钮固定，不全图扫描）。"""
        best_state, best_score = SpeedState.UNKNOWN, 0.0
        rh, rw = roi.shape[:2]
        for key, tpl in self._templates.items():
            th, tw = tpl.shape[:2]
            if th > rh or tw > rw:
                continue
            anchor = self._anchors.get(int(key))
            if anchor is None:
                anchor, pad = (ROI_W // 2, ROI_H // 2), NO_ANCHOR_PAD
            else:
                pad = ANCHOR_PAD
            cx, cy = anchor
            x0 = max(0, min(rw - tw, cx - tw // 2 - pad))
            y0 = max(0, min(rh - th, cy - th // 2 - pad))
            x1 = min(rw, x0 + tw + 2 * pad)
            y1 = min(rh, y0 + th + 2 * pad)
            if x1 - x0 < tw or y1 - y0 < th:
                continue
            try:
                res = cv2.matchTemplate(roi[y0:y1, x0:x1], tpl,
                                        cv2.TM_CCOEFF_NORMED)
            except cv2.error:
                continue
            score = float(res.max())
            if score > best_score:
                best_score = score
                best_state = SpeedState(int(key))
        return best_state, best_score

    def classify(self, gray_roi: np.ndarray,
                 allow_geom: bool = False) -> SpeedState:
        """原图模板匹配；`allow_geom=True` 时再用连通块兜底。

        默认不开几何：实测 HUD 淡入期（尤其 16-11-14 那种更暗的淡入）模板
        分数不够，几何会把噪点凑成"数字"，报出根本不存在的 2X（分数 0.00）。
        那时返回 UNKNOWN 才是对的——HUD 还没画清楚。
        """
        if gray_roi is None or gray_roi.size == 0:
            self.last_source, self.last_score = "none", 0.0
            return SpeedState.UNKNOWN
        if self._templates:
            st, sc = self._match(gray_roi)
            if sc >= self.threshold:
                self.last_source, self.last_score = "tpl", sc
                self.last_bullet = False
                return st
        p95 = float(np.percentile(gray_roi, 95))
        if allow_geom and p95 >= GEOM_MIN_P95:
            m, bullet, drawn = read_speed_roi(gray_roi)
            if drawn:
                self.last_source = "geom"
                self.last_score = 0.0
                self.last_bullet = bool(bullet)
                return (SpeedState.SPEED_1X if bullet
                        else (SpeedState.SPEED_2X if m >= 1.5
                              else SpeedState.SPEED_1X))
        self.last_source, self.last_score = "none", 0.0
        self.last_bullet = False
        return SpeedState.UNKNOWN

    def classify_boosted(self, gray_roi: np.ndarray,
                         allow_geom: bool = False) -> SpeedState:
        """对比度归一化后再匹配：HUD 淡入期（半透明）也能认。"""
        if gray_roi is None or gray_roi.size == 0:
            self.last_source, self.last_score = "none", 0.0
            return SpeedState.UNKNOWN
        boosted = _boost(gray_roi)
        if boosted is not None and self._templates:
            st, sc = self._match(boosted)
            if sc >= self.threshold:
                self.last_source, self.last_score = "tpl+", sc
                self.last_bullet = False
                return st
        return self.classify(gray_roi, allow_geom=allow_geom)
