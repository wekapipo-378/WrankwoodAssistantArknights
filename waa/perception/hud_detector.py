"""Unified HUD state detector (pause/running, 1X/2X, bullet time).

Consolidates legacy `pause_icon.py` and `speed_icon.py` into a single
template-first detector consuming tiny ROI patches from `RoiTick`.
Never scales full frames and never mutates input arrays.
"""

from __future__ import annotations

import json
import logging
import os
from enum import IntEnum

import cv2
import numpy as np

from ..domain.geometry import ViewportGeometry
from ..domain.state import HudSnapshot, RoiTick
from ..paths import bundle_root

logger = logging.getLogger("waa.perception.hud")

REF_W, REF_H = 1920, 1080

# 1920x1080 top-anchored reference ROIs (x0, y0, x1, y1)
PAUSE_ICON_ROI_REF = (1770, 40, 1860, 120)
PAUSE_ROI_W = PAUSE_ICON_ROI_REF[2] - PAUSE_ICON_ROI_REF[0]  # 90
PAUSE_ROI_H = PAUSE_ICON_ROI_REF[3] - PAUSE_ICON_ROI_REF[1]  # 80

SPEED_ROI_REF = (1600, 20, 1700, 125)
SPEED_ROI_W = SPEED_ROI_REF[2] - SPEED_ROI_REF[0]  # 100
SPEED_ROI_H = SPEED_ROI_REF[3] - SPEED_ROI_REF[1]  # 105

# Pause icon thresholds (battle-tested on live captures)
PAUSE_TPL_MIN_SCORE = 0.82
PAUSE_MIN_AREA = 90
PAUSE_REL_THR = 0.35
PAUSE_MASK_IOU_MIN = 0.45
PAUSE_MASK_K = 0.5
PAUSE_ANCHOR_PAD = 2
PAUSE_NO_ANCHOR_PAD = 8
PAUSE_ABS_MIN_LUMA = 140

# Speed icon thresholds
SPEED_TPL_MIN_SCORE = 0.85
SPEED_GEOM_MIN_P95 = 120.0
SPEED_ANCHOR_PAD = 2
SPEED_NO_ANCHOR_PAD = 10
SPEED_REL_THR = 0.35
SPEED_MIN_AREA = 90

ANCHOR_FILE = "anchors.json"
SPEED_TPL_FILES = {1: "speed_1x.png", 2: "speed_2x.png"}


class IconState(IntEnum):
    UNKNOWN = -1
    PAUSED = 0
    RUNNING = 1


class SpeedState(IntEnum):
    SPEED_1X = 1
    SPEED_2X = 2
    UNKNOWN = -1


SPEED_VALUES = {SpeedState.SPEED_1X: 1.0, SpeedState.SPEED_2X: 2.0}
BULLET_SPEED = 0.2


def default_pause_template_dir() -> str:
    return os.path.join(bundle_root(), "waa", "templates", "pause_icon")


def default_speed_template_dir() -> str:
    return os.path.join(bundle_root(), "waa", "templates", "speed_icon")


def _to_gray_roi(
    arr: np.ndarray,
    target_w: int,
    target_h: int,
) -> np.ndarray:
    """Ensure ROI is a contiguous 2D uint8 grayscale array of shape (target_h, target_w)."""
    if arr is None or arr.size == 0:
        raise ValueError("Empty ROI array")
    gray = arr
    if gray.ndim == 3:
        if gray.shape[2] == 4:
            gray = cv2.cvtColor(gray, cv2.COLOR_BGRA2GRAY)
        else:
            gray = cv2.cvtColor(gray[:, :, :3], cv2.COLOR_BGR2GRAY)
    if gray.shape[1] != target_w or gray.shape[0] != target_h:
        gray = cv2.resize(gray, (target_w, target_h), interpolation=cv2.INTER_AREA)
    if gray.dtype != np.uint8:
        gray = np.clip(gray, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(gray)


def _crop_top_roi(
    frame: np.ndarray,
    ref_box: tuple[int, int, int, int],
    target_w: int,
    target_h: int,
    geom: ViewportGeometry | None = None,
) -> np.ndarray:
    if frame is None or frame.size == 0:
        raise ValueError("Empty frame")
    h, w = frame.shape[:2]
    if geom is not None:
        x0, y0, x1, y1 = geom.ui_top_box_ref_to_content(*ref_box)
        if w == geom.client_w and h == geom.client_h:
            x0 += geom.content_x
            x1 += geom.content_x
            y0 += geom.content_y
            y1 += geom.content_y
    else:
        x0 = int(round(ref_box[0] * w / REF_W))
        y0 = int(round(ref_box[1] * h / REF_H))
        x1 = int(round(ref_box[2] * w / REF_W))
        y1 = int(round(ref_box[3] * h / REF_H))
    x0 = max(0, min(x0, w - 1))
    y0 = max(0, min(y0, h - 1))
    x1 = max(x0 + 1, min(x1, w))
    y1 = max(y0 + 1, min(y1, h))
    patch = frame[y0:y1, x0:x1]
    return _to_gray_roi(patch, target_w, target_h)


def crop_pause_roi(
    frame: np.ndarray,
    geom: ViewportGeometry | None = None,
) -> np.ndarray:
    """Crop pause button ROI from a full frame into a (80, 90) grayscale patch."""
    return _crop_top_roi(frame, PAUSE_ICON_ROI_REF, PAUSE_ROI_W, PAUSE_ROI_H, geom=geom)


def crop_speed_roi(
    frame: np.ndarray,
    geom: ViewportGeometry | None = None,
) -> np.ndarray:
    """Crop speed button ROI from a full frame into a (105, 100) grayscale patch."""
    if frame is not None and frame.ndim == 2 and frame.shape == (SPEED_ROI_H, SPEED_ROI_W):
        return np.ascontiguousarray(frame)
    return _crop_top_roi(frame, SPEED_ROI_REF, SPEED_ROI_W, SPEED_ROI_H, geom=geom)


def _pause_components(
    roi: np.ndarray,
) -> tuple[list[tuple[int, int, int, int, int]], np.ndarray | None]:
    if roi.size == 0:
        return [], None
    med = float(np.median(roi))
    mx = float(roi.max())
    if mx < PAUSE_ABS_MIN_LUMA:
        return [], None
    thr = max(PAUSE_ABS_MIN_LUMA, med + PAUSE_REL_THR * (mx - med))
    mask = (roi > thr).astype(np.uint8)
    n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
    comps: list[tuple[int, int, int, int, int]] = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        if area >= PAUSE_MIN_AREA:
            comps.append((x, y, w, h, area))
    return comps, mask


def _mask_of(gray: np.ndarray) -> np.ndarray | None:
    if gray is None or gray.size == 0:
        return None
    med = float(np.median(gray))
    mx = float(gray.max())
    if mx - med < 20.0:
        return None
    return (gray > med + PAUSE_MASK_K * (mx - med)).astype(np.uint8)


def _glyph(
    roi: np.ndarray,
    boxes: list[tuple[int, int, int, int, int]] | None,
) -> tuple[np.ndarray, int, int] | None:
    if not boxes:
        return None
    x0 = max(0, min(b[0] for b in boxes) - 1)
    y0 = max(0, min(b[1] for b in boxes) - 1)
    x1 = min(roi.shape[1], max(b[0] + b[2] for b in boxes) + 1)
    y1 = min(roi.shape[0], max(b[1] + b[3] for b in boxes) + 1)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    return roi[y0:y1, x0:x1].copy(), x0, y0


def _speed_mask(roi: np.ndarray) -> np.ndarray | None:
    if roi.size == 0:
        return None
    med = float(np.median(roi))
    mx = float(roi.max())
    if mx - med < 20.0:
        return None
    thr = med + SPEED_REL_THR * (mx - med)
    return (roi > thr).astype(np.uint8)


def _speed_components(roi: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    mask = _speed_mask(roi)
    if mask is None:
        return []
    n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
    out: list[tuple[int, int, int, int, int]] = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        if area >= SPEED_MIN_AREA:
            out.append((x, y, w, h, area))
    return out


def read_speed_roi_geom(roi: np.ndarray) -> tuple[float, bool, bool]:
    """Geometry-only speed & bullet-time (>>>) detector on (105, 100) grayscale ROI.

    Returns (speed_m, bullet, drawn).
    """
    comps = _speed_components(roi)

    tall = [
        c
        for c in comps
        if c[3] >= 33 and c[2] >= 18 and 0 <= c[0] <= 70 and 15 <= c[1] <= 45
    ]
    if tall:
        digit_w = min(c[2] for c in tall)
        arrow_w = max((c[2] for c in comps if c[1] >= 60 and c[3] <= 32), default=0)
        m = 2.0 if (arrow_w >= 38 or digit_w >= 28) else 1.0
        return m, False, True

    # No "1"/"2"/"X" digits: check bullet-time >>> arrows (3 chevrons, possibly merged)
    wide = [
        c
        for c in comps
        if 10 <= c[0] <= 45
        and 35 <= c[1] <= 62
        and 45 <= c[2] <= 85
        and 20 <= c[3] <= 32
    ]
    mid = [
        c
        for c in comps
        if 10 <= c[0] <= 90
        and 38 <= c[1] <= 80
        and 18 <= c[2] <= 40
        and 18 <= c[3] <= 32
    ]
    if wide or len(mid) >= 3 or _wide_with_blob_below(roi, comps):
        return 1.0, True, True
    return 1.0, False, False


def _wide_with_blob_below(roi: np.ndarray, comps: list[tuple[int, int, int, int, int]]) -> bool:
    """「>>>」下面贴着别的亮东西（比如站在按钮后面的敌人）连成一块、整块太高时：
    只量左边 60%（前两个箭头）的高度，还是箭头的高度就算子弹时间。"""
    cands = [c for c in comps if 10 <= c[0] <= 45 and 35 <= c[1] <= 62 and 45 <= c[2] <= 85 and 32 < c[3] <= 50]
    if not cands:
        return False
    mask = _speed_mask(roi)
    if mask is None:
        return False
    for x, y, w, h, _area in cands:
        left = mask[y : y + h, x : x + int(w * 0.6)]
        rows = np.flatnonzero(left.any(axis=1))
        if rows.size and 20 <= int(rows[-1] - rows[0] + 1) <= 32:
            return True
    return False


def _boost_contrast(roi: np.ndarray, min_span: float) -> np.ndarray | None:
    lo = float(np.percentile(roi, 5))
    hi = float(np.percentile(roi, 95))
    if hi - lo < min_span:
        return None
    boosted = np.clip((roi.astype(np.float32) - lo) * 255.0 / (hi - lo), 0, 255).astype(np.uint8)
    return np.ascontiguousarray(boosted)


class PauseIconDetector:
    """Template-first detector for the top-right pause/running button (80x90 ROI)."""

    def __init__(
        self,
        threshold: float = PAUSE_TPL_MIN_SCORE,
        low_score: float = 0.65,
    ) -> None:
        self.threshold = float(threshold)
        self.low_score = float(low_score)
        self._templates: dict[IconState, np.ndarray] = {}
        self._anchors: dict[IconState, tuple[int, int]] = {}
        self._masks: dict[IconState, np.ndarray | None] = {}
        self.last_score: float = 0.0
        self.last_source: str = "none"
        self.learned: dict[IconState, int] = {IconState.PAUSED: 0, IconState.RUNNING: 0}

    @property
    def has_templates(self) -> bool:
        return bool(self._templates)

    def reset_templates(self) -> None:
        self._templates.clear()
        self._anchors.clear()
        self._masks.clear()
        self.last_score = 0.0
        self.last_source = "none"
        self.learned = {IconState.PAUSED: 0, IconState.RUNNING: 0}

    def load_templates(self, folder: str) -> int:
        loaded = 0
        for state in (IconState.PAUSED, IconState.RUNNING):
            path = os.path.join(folder, f"{state.name.lower()}.png")
            if not os.path.isfile(path):
                continue
            img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
            if img is None or img.size == 0 or min(img.shape[:2]) < 8:
                continue
            self._templates[state] = np.ascontiguousarray(img)
            self._masks[state] = _mask_of(img)
            loaded += 1
        anchor_path = os.path.join(folder, ANCHOR_FILE)
        if os.path.isfile(anchor_path):
            try:
                with open(anchor_path, encoding="utf-8") as fh:
                    raw = json.load(fh)
                for key, val in raw.items():
                    try:
                        st = IconState[key]
                    except KeyError:
                        continue
                    if st in self._templates and isinstance(val, list) and len(val) == 2:
                        self._anchors[st] = (int(val[0]), int(val[1]))
            except Exception:
                logger.debug("Failed to parse pause anchors: %s", anchor_path)
        return loaded

    def classify(self, gray_roi: np.ndarray) -> IconState:
        tpl_state, tpl_score, loc = self._match_templates(gray_roi)
        if tpl_state != IconState.UNKNOWN and tpl_score >= self.threshold:
            self._lock_anchor(tpl_state, loc)
            self.last_score = tpl_score
            self.last_source = "tpl"
            return tpl_state

        state, boxes = self._geometry(gray_roi)
        self.last_score = max(0.0, tpl_score)
        self.last_source = "geom" if state != IconState.UNKNOWN else "none"
        if state != IconState.UNKNOWN:
            found = _glyph(gray_roi, boxes)
            if found is not None:
                self._learn(state, *found)
        return state

    def classify_boosted(self, gray_roi: np.ndarray) -> IconState:
        """Template + contrast-boosted fade-in classifier."""
        st = self.classify(gray_roi)
        if st != IconState.UNKNOWN:
            return st
        boosted = _boost_contrast(gray_roi, min_span=25.0)
        if boosted is None:
            return IconState.UNKNOWN

        tpl_state, tpl_score, loc = self._match_templates(boosted)
        if tpl_state != IconState.UNKNOWN and tpl_score >= self.threshold:
            self._lock_anchor(tpl_state, loc)
            self.last_score = tpl_score
            self.last_source = "tpl+"
            return tpl_state

        roi_mask = _mask_of(boosted)
        if roi_mask is not None:
            iou = self._mask_iou(roi_mask, IconState.RUNNING)
            if iou >= PAUSE_MASK_IOU_MIN and self._vbar_segments(boosted) >= 2:
                self.last_score = iou
                self.last_source = "mask"
                return IconState.RUNNING

        state, boxes = self._geometry(boosted)
        self.last_score = max(0.0, tpl_score)
        self.last_source = "geom+" if state != IconState.UNKNOWN else "none"
        if state != IconState.UNKNOWN and state not in self._templates:
            found = _glyph(boosted, boxes)
            if found is not None:
                self._learn(state, *found)
        return state

    def _lock_anchor(self, state: IconState, loc: tuple[int, int]) -> None:
        tpl = self._templates.get(state)
        if tpl is None:
            return
        cx = int(loc[0] + tpl.shape[1] // 2)
        cy = int(loc[1] + tpl.shape[0] // 2)
        self._anchors[state] = (cx, cy)

    def _mask_iou(self, roi_mask: np.ndarray, state: IconState, pad: int = 2) -> float:
        tpl_mask = self._masks.get(state)
        if tpl_mask is None or roi_mask is None:
            return 0.0
        th, tw = tpl_mask.shape
        cx, cy = self._anchors.get(state, (PAUSE_ROI_W // 2, PAUSE_ROI_H // 2))
        best = 0.0
        for dy in range(-pad, pad + 1):
            for dx in range(-pad, pad + 1):
                x = int(round(cx - tw / 2.0)) + dx
                y = int(round(cy - th / 2.0)) + dy
                if x < 0 or y < 0 or y + th > roi_mask.shape[0] or x + tw > roi_mask.shape[1]:
                    continue
                sub = roi_mask[y : y + th, x : x + tw]
                inter = int(np.logical_and(sub, tpl_mask).sum())
                union = int(np.logical_or(sub, tpl_mask).sum())
                if union:
                    best = max(best, inter / union)
        return best

    @staticmethod
    def _vbar_segments(boosted: np.ndarray) -> int:
        if boosted.size == 0:
            return 0
        thr = max(150.0, float(np.percentile(boosted, 60)))
        col = (boosted > thr).sum(axis=0).astype(np.float32)
        if col.size == 0 or col.max() < 6.0:
            return 0
        col /= col.max()
        segs = 0
        prev = False
        for v in col > 0.45:
            if v and not prev:
                segs += 1
            prev = bool(v)
        return segs

    def _match_templates(self, roi: np.ndarray) -> tuple[IconState, float, tuple[int, int]]:
        best_state = IconState.UNKNOWN
        best = -1.0
        best_loc = (0, 0)
        rh, rw = roi.shape[:2]
        for state, tpl in self._templates.items():
            th, tw = tpl.shape[:2]
            if th > rh or tw > rw:
                continue
            anchor = self._anchors.get(state)
            if anchor is None:
                cx, cy = PAUSE_ROI_W // 2, PAUSE_ROI_H // 2
                pad = PAUSE_NO_ANCHOR_PAD
            else:
                cx, cy = anchor
                pad = PAUSE_ANCHOR_PAD
            x0 = max(0, min(rw - tw, cx - tw // 2 - pad))
            y0 = max(0, min(rh - th, cy - th // 2 - pad))
            x1 = min(rw, x0 + tw + 2 * pad)
            y1 = min(rh, y0 + th + 2 * pad)
            search, off = (roi[y0:y1, x0:x1], (x0, y0)) if (x1 - x0 >= tw and y1 - y0 >= th) else (roi, (0, 0))
            try:
                res = cv2.matchTemplate(search, tpl, cv2.TM_CCOEFF_NORMED)
            except cv2.error:
                continue
            _, score, _, loc = cv2.minMaxLoc(res)
            score = float(score)
            if score > best:
                best = score
                best_state = state
                best_loc = (off[0] + int(loc[0]), off[1] + int(loc[1]))
        return best_state, best, best_loc

    def _learn(self, state: IconState, glyph: np.ndarray, gx: int, gy: int) -> None:
        cx = gx + glyph.shape[1] // 2
        cy = gy + glyph.shape[0] // 2
        old = self._templates.get(state)
        anchor = self._anchors.get(state)
        if old is not None and anchor is not None:
            size_changed = abs(old.shape[0] - glyph.shape[0]) > 3 or abs(old.shape[1] - glyph.shape[1]) > 3
            far = abs(cx - anchor[0]) > 8 or abs(cy - anchor[1]) > 8
            if far and not size_changed:
                return
        self._templates[state] = glyph
        self._anchors[state] = (cx, cy)
        self._masks[state] = _mask_of(glyph)
        self.learned[state] = self.learned.get(state, 0) + 1

    @staticmethod
    def _centered(c: tuple[int, int, int, int, int], tol: float = 18.0) -> bool:
        cx = c[0] + c[2] / 2.0
        cy = c[1] + c[3] / 2.0
        return abs(cx - PAUSE_ROI_W / 2.0) <= tol and abs(cy - PAUSE_ROI_H / 2.0) <= tol

    def _geometry(
        self, roi: np.ndarray
    ) -> tuple[IconState, list[tuple[int, int, int, int, int]] | None]:
        comps, _mask = _pause_components(roi)
        if not comps:
            return IconState.UNKNOWN, None

        bars = [c for c in comps if 20 <= c[2] <= 38 and 36 <= c[3] <= 55]
        if len(bars) >= 2:
            bars.sort(key=lambda c: c[0])
            pair = bars[:2]
            ys = [c[1] for c in pair]
            hs = [c[3] for c in pair]
            solid = all(c[4] / float(c[2] * c[3]) >= 0.55 for c in pair)
            union = (
                min(c[0] for c in pair),
                min(c[1] for c in pair),
                max(c[0] + c[2] for c in pair) - min(c[0] for c in pair),
                max(c[1] + c[3] for c in pair) - min(c[1] for c in pair),
                0,
            )
            if solid and self._centered(union) and max(ys) - min(ys) <= 8 and max(hs) - min(hs) <= 8:
                return IconState.RUNNING, pair

        tri = [c for c in comps if 42 <= c[2] <= 72 and 30 <= c[3] <= 50]
        if len(tri) == 1 and len(comps) == 1:
            c = tri[0]
            fill = c[4] / float(c[2] * c[3])
            if 0.40 <= fill <= 0.70 and self._centered(c):
                return IconState.PAUSED, tri

        return IconState.UNKNOWN, None


class SpeedIconDetector:
    """Template-first detector for the top-right 1X/2X speed button (105x100 ROI)."""

    def __init__(self, threshold: float = SPEED_TPL_MIN_SCORE) -> None:
        self.threshold = float(threshold)
        self._templates: dict[int, np.ndarray] = {}
        self._anchors: dict[int, tuple[int, int]] = {}
        self.last_source: str = "none"
        self.last_score: float = 0.0
        self.last_bullet: bool = False

    @property
    def has_templates(self) -> bool:
        return len(self._templates) == len(SPEED_TPL_FILES)

    def load_templates(self, folder: str) -> int:
        loaded = 0
        for key, name in SPEED_TPL_FILES.items():
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
            if img is None or img.size == 0:
                continue
            self._templates[int(key)] = np.ascontiguousarray(img)
            loaded += 1
        anchor_path = os.path.join(folder, ANCHOR_FILE)
        if os.path.isfile(anchor_path):
            try:
                with open(anchor_path, encoding="utf-8") as fh:
                    raw = json.load(fh)
                for key, val in raw.items():
                    k = int(key)
                    if k in self._templates and isinstance(val, list) and len(val) == 2:
                        self._anchors[k] = (int(val[0]), int(val[1]))
            except Exception:
                logger.debug("Failed to parse speed anchors: %s", anchor_path)
        return loaded

    def _match(self, roi: np.ndarray) -> tuple[SpeedState, float]:
        best_state = SpeedState.UNKNOWN
        best_score = 0.0
        rh, rw = roi.shape[:2]
        for key, tpl in self._templates.items():
            th, tw = tpl.shape[:2]
            if th > rh or tw > rw:
                continue
            anchor = self._anchors.get(int(key))
            if anchor is None:
                cx, cy = SPEED_ROI_W // 2, SPEED_ROI_H // 2
                pad = SPEED_NO_ANCHOR_PAD
            else:
                cx, cy = anchor
                pad = SPEED_ANCHOR_PAD
            x0 = max(0, min(rw - tw, cx - tw // 2 - pad))
            y0 = max(0, min(rh - th, cy - th // 2 - pad))
            x1 = min(rw, x0 + tw + 2 * pad)
            y1 = min(rh, y0 + th + 2 * pad)
            if x1 - x0 < tw or y1 - y0 < th:
                continue
            try:
                res = cv2.matchTemplate(roi[y0:y1, x0:x1], tpl, cv2.TM_CCOEFF_NORMED)
            except cv2.error:
                continue
            score = float(res.max())
            if score > best_score:
                best_score = score
                best_state = SpeedState(int(key))
        return best_state, best_score

    def classify(self, gray_roi: np.ndarray, *, allow_geom: bool = False) -> SpeedState:
        if gray_roi is None or gray_roi.size == 0:
            self.last_source, self.last_score, self.last_bullet = "none", 0.0, False
            return SpeedState.UNKNOWN
        if self._templates:
            st, sc = self._match(gray_roi)
            if sc >= self.threshold:
                self.last_source, self.last_score, self.last_bullet = "tpl", sc, False
                return st
        p95 = float(np.percentile(gray_roi, 95))
        if allow_geom and p95 >= SPEED_GEOM_MIN_P95:
            m, bullet, drawn = read_speed_roi_geom(gray_roi)
            if drawn:
                self.last_source = "geom"
                self.last_score = 0.0
                self.last_bullet = bool(bullet)
                if bullet:
                    return SpeedState.SPEED_1X
                return SpeedState.SPEED_2X if m >= 1.5 else SpeedState.SPEED_1X
        self.last_source, self.last_score, self.last_bullet = "none", 0.0, False
        return SpeedState.UNKNOWN

    def classify_boosted(self, gray_roi: np.ndarray, *, allow_geom: bool = False) -> SpeedState:
        if gray_roi is None or gray_roi.size == 0:
            self.last_source, self.last_score, self.last_bullet = "none", 0.0, False
            return SpeedState.UNKNOWN
        boosted = _boost_contrast(gray_roi, min_span=12.0)
        if boosted is not None and self._templates:
            st, sc = self._match(boosted)
            if sc >= self.threshold:
                self.last_source, self.last_score, self.last_bullet = "tpl+", sc, False
                return st
        return self.classify(gray_roi, allow_geom=allow_geom)


class HudDetector:
    """Unified HUD state detector consuming `RoiTick` pause/speed ROIs.

    Automatically loads bundled templates from `bundle_root()/waa/templates/{pause_icon,speed_icon}`
    and maintains content-hash caches on speed & pause ROIs to avoid redundant template matches.
    """

    def __init__(
        self,
        *,
        pause_template_dir: str | None = None,
        speed_template_dir: str | None = None,
        pause_threshold: float = PAUSE_TPL_MIN_SCORE,
        speed_threshold: float = SPEED_TPL_MIN_SCORE,
    ) -> None:
        self.pause_detector = PauseIconDetector(threshold=pause_threshold)
        self.speed_detector = SpeedIconDetector(threshold=speed_threshold)

        p_dir = pause_template_dir if pause_template_dir is not None else default_pause_template_dir()
        s_dir = speed_template_dir if speed_template_dir is not None else default_speed_template_dir()
        if p_dir and os.path.isdir(p_dir):
            n_p = self.pause_detector.load_templates(p_dir)
            logger.debug("Loaded %d pause templates from %s", n_p, p_dir)
        if s_dir and os.path.isdir(s_dir):
            n_s = self.speed_detector.load_templates(s_dir)
            logger.debug("Loaded %d speed templates from %s", n_s, s_dir)

        self._speed_hash: int | None = None
        self._speed_cached: tuple[float, bool, bool] = (1.0, False, False)
        self._last_speed_m: float = 1.0

        self._pause_hash: int | None = None
        self._pause_cached: tuple[bool | None, bool, float] = (None, False, 0.0)

    def reset_cache(self) -> None:
        self._speed_hash = None
        self._speed_cached = (1.0, False, False)
        self._last_speed_m = 1.0
        self._pause_hash = None
        self._pause_cached = (None, False, 0.0)

    def detect_pause_roi(
        self,
        roi_80x90: np.ndarray,
        *,
        boosted: bool = True,
    ) -> tuple[bool | None, bool, float]:
        """Classify a (80, 90) grayscale pause-button ROI.

        Returns `(running, drawn, score)`:
          - `(True, True, score)` when battle is running (double vertical bars)
          - `(False, True, score)` when battle is paused (single right triangle)
          - `(None, False, score)` when not drawn / uncertain
        """
        if roi_80x90 is None or getattr(roi_80x90, "size", 0) == 0:
            return None, False, 0.0
        gray = _to_gray_roi(roi_80x90, PAUSE_ROI_W, PAUSE_ROI_H)
        state = (
            self.pause_detector.classify_boosted(gray)
            if boosted
            else self.pause_detector.classify(gray)
        )
        score = float(self.pause_detector.last_score)
        if state == IconState.RUNNING:
            return True, True, score
        if state == IconState.PAUSED:
            return False, True, score
        return None, False, score

    def detect_speed_roi(
        self,
        roi_105x100: np.ndarray,
    ) -> tuple[float, bool, bool]:
        """Classify a (105, 100) grayscale speed-button ROI.

        Template-first for 1X/2X (immune to fade-in noise); falls back to
        connected-component geometry only for bullet-time (`>>>`), or full
        geometry if templates are unavailable.

        Returns `(speed_m, bullet, drawn)`.
        """
        if roi_105x100 is None or getattr(roi_105x100, "size", 0) == 0:
            return 1.0, False, False
        gray = _to_gray_roi(roi_105x100, SPEED_ROI_W, SPEED_ROI_H)

        if self.speed_detector.has_templates or self.speed_detector._templates:
            st = self.speed_detector.classify_boosted(gray, allow_geom=False)
            if st == SpeedState.SPEED_1X:
                return 1.0, False, True
            if st == SpeedState.SPEED_2X:
                return 2.0, False, True
            # Template missed: only accept bullet-time (>>>) from geometry to avoid
            # false 2X detections during dark HUD fade-in.
            _, bullet, drawn = read_speed_roi_geom(gray)
            if drawn and bullet:
                return 1.0, True, True
            return 1.0, False, False

        p95 = float(np.percentile(gray, 95))
        if p95 >= SPEED_GEOM_MIN_P95:
            return read_speed_roi_geom(gray)
        _, bullet, drawn = read_speed_roi_geom(gray)
        if drawn and bullet:
            return 1.0, True, True
        return 1.0, False, False

    def detect_tick(
        self,
        tick: RoiTick,
        *,
        start_screen: bool = False,
    ) -> HudSnapshot:
        """Consume a `RoiTick` directly and return an immutable `HudSnapshot`."""
        running: bool | None = None
        pause_drawn = False
        if tick.pause_roi is not None and getattr(tick.pause_roi, "size", 0) > 0:
            p_gray = _to_gray_roi(tick.pause_roi, PAUSE_ROI_W, PAUSE_ROI_H)
            p_hash = hash(p_gray.tobytes())
            if p_hash == self._pause_hash:
                running, pause_drawn, _ = self._pause_cached
            else:
                res = self.detect_pause_roi(p_gray)
                self._pause_hash = p_hash
                self._pause_cached = res
                running, pause_drawn, _ = res

        speed_m = self._last_speed_m
        bullet = False
        speed_drawn = False
        if tick.speed_roi is not None and getattr(tick.speed_roi, "size", 0) > 0:
            s_gray = _to_gray_roi(tick.speed_roi, SPEED_ROI_W, SPEED_ROI_H)
            s_hash = hash(s_gray.tobytes())
            if s_hash == self._speed_hash:
                m, bullet, speed_drawn = self._speed_cached
            else:
                m, bullet, speed_drawn = self.detect_speed_roi(s_gray)
                self._speed_hash = s_hash
                self._speed_cached = (m, bullet, speed_drawn)
            if speed_drawn:
                speed_m = m
                if not bullet:
                    self._last_speed_m = m

        sample_ts = tick.timespan_s if tick.timespan_s > 0.0 else tick.mono_s
        return HudSnapshot(
            pkt_seq=tick.seq,
            sample_ts=sample_ts,
            running=running,
            pause_drawn=pause_drawn,
            speed_m=speed_m,
            bullet=bullet,
            speed_drawn=speed_drawn,
            start_screen=bool(start_screen),
        )
