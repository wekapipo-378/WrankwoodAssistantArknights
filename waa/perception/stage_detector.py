"""Stage / squad-screen and battle-entry visual detectors.

Zero global mutable scaling state and zero full-frame `cv2.resize` calls:
only small proportional ROIs are sliced and resized for template matching.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Sequence
from typing import Any

import cv2
import numpy as np

from ..paths import bundle_root
from .ocr_service import ocr_text_boxes as _default_ocr_text_boxes

logger = logging.getLogger("waa.perception.stage")

# Reference coordinates for StartOperation.png (1920x1080)
START_REF_W, START_REF_H = 1920, 1080
START_ROI_REF = (1400, 500, 1900, 1000)  # x0, y0, x1, y1
START_WORK_SCALE = 0.5
START_WORK_W = int(round((START_ROI_REF[2] - START_ROI_REF[0]) * START_WORK_SCALE))  # 250
START_WORK_H = int(round((START_ROI_REF[3] - START_ROI_REF[1]) * START_WORK_SCALE))  # 250
START_TEMPLATE_SCALES = (1.0, 0.9)
START_DEFAULT_THRESHOLD = 0.55

# Reference coordinates for BattleOfficiallyBegin.png (1280x720)
HUD_BEGIN_REF_W, HUD_BEGIN_REF_H = 1280, 720
HUD_BEGIN_ROI_REF = (1165, 20, 1240, 85)  # x0, y0, x1, y1
HUD_BEGIN_WORK_W = HUD_BEGIN_ROI_REF[2] - HUD_BEGIN_ROI_REF[0]  # 75
HUD_BEGIN_WORK_H = HUD_BEGIN_ROI_REF[3] - HUD_BEGIN_ROI_REF[1]  # 65

# OCR fallback ROI (x0, y0, w, h) in 1920x1080 for "开始行动" button
START_OCR_ROI_REF = (1000, 550, 920, 530)
START_TEXTS = (
    "开始行动",
    "开始作战",
    "开始推演",
    "开始突袭",
    "开始试炼",
    "开始测试",
    "开始",
)
START_BUTTON_CHARS = frozenset("开始行动作战推演突袭试炼测试")

_tpl_lock = threading.Lock()
_start_templates_cache: list[np.ndarray] | None = None
_hud_begin_template_cache: np.ndarray | None = None


def _to_gray_patch(patch: np.ndarray) -> np.ndarray:
    if patch.ndim == 2:
        return np.ascontiguousarray(patch)
    if patch.shape[2] == 4:
        return np.ascontiguousarray(cv2.cvtColor(patch, cv2.COLOR_BGRA2GRAY))
    return np.ascontiguousarray(cv2.cvtColor(patch[:, :, :3], cv2.COLOR_BGR2GRAY))


def _get_start_templates() -> list[np.ndarray]:
    global _start_templates_cache
    with _tpl_lock:
        if _start_templates_cache is not None:
            return _start_templates_cache
        path = os.path.join(bundle_root(), "waa", "resources", "StartOperation.png")
        tpl = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if tpl is None or tpl.size == 0:
            logger.warning("Missing StartOperation.png template at %s", path)
            _start_templates_cache = []
        else:
            _start_templates_cache = [
                np.ascontiguousarray(
                    cv2.resize(
                        tpl,
                        None,
                        fx=START_WORK_SCALE * s,
                        fy=START_WORK_SCALE * s,
                        interpolation=cv2.INTER_AREA,
                    )
                )
                for s in START_TEMPLATE_SCALES
            ]
        return _start_templates_cache


def _get_hud_begin_template() -> np.ndarray | None:
    global _hud_begin_template_cache
    with _tpl_lock:
        if _hud_begin_template_cache is not None:
            return _hud_begin_template_cache
        path = os.path.join(bundle_root(), "waa", "resources", "BattleOfficiallyBegin.png")
        tpl = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if tpl is None or tpl.size == 0:
            logger.warning("Missing BattleOfficiallyBegin.png template at %s", path)
            return None
        _hud_begin_template_cache = np.ascontiguousarray(tpl)
        return _hud_begin_template_cache


def _match_start_template(
    frame_bgr: np.ndarray,
) -> tuple[float, tuple[float, float] | None]:
    """Match `StartOperation.png` inside the proportional bottom-right ROI.

    Returns `(best_score, normalized_center_or_None)`.
    """
    templates = _get_start_templates()
    if not templates or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        return -1.0, None
    h, w = frame_bgr.shape[:2]
    if w <= 0 or h <= 0:
        return -1.0, None

    x0 = max(0, min(w - 1, int(round(START_ROI_REF[0] * w / START_REF_W))))
    y0 = max(0, min(h - 1, int(round(START_ROI_REF[1] * h / START_REF_H))))
    x1 = max(x0 + 1, min(w, int(round(START_ROI_REF[2] * w / START_REF_W))))
    y1 = max(y0 + 1, min(h, int(round(START_ROI_REF[3] * h / START_REF_H))))
    patch = _to_gray_patch(frame_bgr[y0:y1, x0:x1])
    if patch.size == 0:
        return -1.0, None

    roi = cv2.resize(patch, (START_WORK_W, START_WORK_H), interpolation=cv2.INTER_AREA)

    best_score = -1.0
    best_center: tuple[float, float] | None = None
    for tpl in templates:
        th, tw = tpl.shape[:2]
        if th > roi.shape[0] or tw > roi.shape[1]:
            continue
        res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(res)
        score = float(score)
        if score > best_score:
            best_score = score
            cx_work = loc[0] + tw / 2.0
            cy_work = loc[1] + th / 2.0
            cx = x0 + cx_work * (x1 - x0) / float(START_WORK_W)
            cy = y0 + cy_work * (y1 - y0) / float(START_WORK_H)
            best_center = (float(cx / w), float(cy / h))
    return best_score, best_center


def start_screen_score(frame_bgr: np.ndarray) -> float:
    """Return `StartOperation.png` template similarity score in [-1.0, 1.0]."""
    score, _ = _match_start_template(frame_bgr)
    return score


def is_start_screen(
    frame_bgr: np.ndarray,
    *,
    threshold: float = START_DEFAULT_THRESHOLD,
) -> bool:
    """Return True if the frame matches the squad/start-operation screen."""
    return start_screen_score(frame_bgr) >= float(threshold)


def hud_begin_score(frame_bgr: np.ndarray) -> float:
    """Return `BattleOfficiallyBegin.png` template similarity score in [-1.0, 1.0]."""
    tpl = _get_hud_begin_template()
    if tpl is None or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        return -1.0
    h, w = frame_bgr.shape[:2]
    if w <= 0 or h <= 0:
        return -1.0
    x0 = max(0, min(w - 1, int(round(HUD_BEGIN_ROI_REF[0] * w / HUD_BEGIN_REF_W))))
    y0 = max(0, min(h - 1, int(round(HUD_BEGIN_ROI_REF[1] * h / HUD_BEGIN_REF_H))))
    x1 = max(x0 + 1, min(w, int(round(HUD_BEGIN_ROI_REF[2] * w / HUD_BEGIN_REF_W))))
    y1 = max(y0 + 1, min(h, int(round(HUD_BEGIN_ROI_REF[3] * h / HUD_BEGIN_REF_H))))
    patch = _to_gray_patch(frame_bgr[y0:y1, x0:x1])
    if patch.size == 0:
        return -1.0
    roi = cv2.resize(patch, (HUD_BEGIN_WORK_W, HUD_BEGIN_WORK_H), interpolation=cv2.INTER_AREA)
    if tpl.shape[0] > roi.shape[0] or tpl.shape[1] > roi.shape[1]:
        return -1.0
    res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
    return float(res.max())


def _pick_start_point(lines: Sequence[dict[str, Any]]) -> tuple[float, float] | None:
    """Select the pixel center `(cx, cy)` of the start-operation text from OCR boxes."""
    best: tuple[int, tuple[float, float]] | None = None
    for line in lines:
        text = "".join(str(line.get("text") or "").split())
        if not any(key in text for key in START_TEXTS):
            continue
        boxes = []
        for word in line.get("words") or []:
            wt = "".join(str(word.get("text") or "").split())
            if any(ch in START_BUTTON_CHARS for ch in wt):
                boxes.append(word)
        if not boxes:
            boxes = [line]
        x0 = min(int(b.get("x", 0)) for b in boxes)
        y0 = min(int(b.get("y", 0)) for b in boxes)
        x1 = max(int(b.get("x", 0)) + int(b.get("w", 0)) for b in boxes)
        y1 = max(int(b.get("y", 0)) + int(b.get("h", 0)) for b in boxes)
        if x1 <= x0 or y1 <= y0:
            continue
        area = (x1 - x0) * (y1 - y0)
        if best is None or area > best[0]:
            best = (area, ((x0 + x1) / 2.0, (y0 + y1) / 2.0))
    return best[1] if best is not None else None


def find_start_button(
    frame_bgr: np.ndarray,
    ocr_service: Any = None,
    *,
    threshold: float = START_DEFAULT_THRESHOLD,
    use_ocr_fallback: bool = True,
) -> tuple[float, float] | None:
    """Locate the "开始行动" button and return normalized `(rx, ry)` coordinates.

    Strategy:
    1. Primary: template match `StartOperation.png` in the scaled bottom-right ROI.
    2. Fallback: run `ocr_text_boxes` in the bottom-right ROI searching for
       「开始行动 / 开始作战 / 开始」 text boxes.
    """
    if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        return None
    h, w = frame_bgr.shape[:2]
    if w <= 0 or h <= 0:
        return None

    score, center = _match_start_template(frame_bgr)
    if center is not None and score >= float(threshold):
        return center

    if not use_ocr_fallback:
        return None

    rx0 = int(round(START_OCR_ROI_REF[0] * w / START_REF_W))
    ry0 = int(round(START_OCR_ROI_REF[1] * h / START_REF_H))
    rw = max(1, int(round(START_OCR_ROI_REF[2] * w / START_REF_W)))
    rh = max(1, int(round(START_OCR_ROI_REF[3] * h / START_REF_H)))
    roi = (rx0, ry0, min(rw, w - rx0), min(rh, h - ry0))

    try:
        if ocr_service is not None:
            lines = ocr_service.ocr_text_boxes(frame_bgr, roi=roi)
        else:
            lines = _default_ocr_text_boxes(frame_bgr, roi=roi)
    except Exception as exc:
        logger.debug("find_start_button OCR fallback failed: %r", exc)
        return None

    pt = _pick_start_point(lines)
    if pt is None:
        return None
    return float(pt[0] / w), float(pt[1] / h)


class StageDetector:
    """Stateful-free convenience wrapper around stage screen detection helpers."""

    def __init__(self, *, threshold: float = START_DEFAULT_THRESHOLD) -> None:
        self.threshold = float(threshold)

    def start_screen_score(self, frame_bgr: np.ndarray) -> float:
        return start_screen_score(frame_bgr)

    def is_start_screen(self, frame_bgr: np.ndarray) -> bool:
        return is_start_screen(frame_bgr, threshold=self.threshold)

    def hud_begin_score(self, frame_bgr: np.ndarray) -> float:
        return hud_begin_score(frame_bgr)

    def find_start_button(
        self,
        frame_bgr: np.ndarray,
        ocr_service: Any = None,
        *,
        use_ocr_fallback: bool = True,
    ) -> tuple[float, float] | None:
        return find_start_button(
            frame_bgr,
            ocr_service=ocr_service,
            threshold=self.threshold,
            use_ocr_fallback=use_ocr_fallback,
        )
