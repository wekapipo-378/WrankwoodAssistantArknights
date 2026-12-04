"""Operator deployment card & avatar detector.

Upgrades legacy `waa/core/vision.py` with:
1. Axis-scoped matching (`set_scope` / `scope_units`) so verification only compares
   against operators appearing in the current axis (<=13 units).
2. Custom runtime template binding (`bind_custom_template` / `clear_custom_template`
   / `list_custom_bindings`) for new skins and summons, prioritized over official avatars.
3. Deterministic SHA-256 content-fingerprint template cache (`out/card_templates_v2.npz`)
   via `waa.resources.manager.compute_avatar_fingerprint`.
"""

from __future__ import annotations

import glob
import logging
import math
import os
import threading
from collections.abc import Iterable
from typing import Any

import cv2
import numpy as np

from ..paths import app_root, bundle_root
from ..resources.manager import (
    AVATAR_ROOT,
    OPERATOR_MAPPING_PATH,
    RESOURCE_LOCK,
    clean_name,
    compute_avatar_fingerprint,
    load_operator_mapping,
)

logger = logging.getLogger("waa.perception.card")

OPERATOR_AREA_RATIO = (0.0, 0.8, 1.0, 1.0)
AVATAR_STANDARD_SIZE = (120, 120)
AVATAR_CROP_SIZE = (60, 60)
MATCH_THRESHOLD = 0.80
STANDARD_SIZE = (1280, 720)
STRIP_Y0 = 540
STRIP_H = 180
AVATAR_SCALES = tuple(round(0.60 + 0.04 * i, 2) for i in range(11))

FLAG_TEMPLATE_PATH = os.path.join(bundle_root(), "waa", "resources", "BattleOpersFlag.png")
# x0, y0, w, h in 1280x720 bottom-aligned space. 选中的卡整张上移，「C」标记从 y=592 升到 579
# （实机 1920x1080，2026-12-04），所以上沿放到 570，不然选中的卡数不到、会去找别的卡。
FLAG_ROI = (35, 570, 1245, 36)
FLAG_THRESHOLD = 0.65
OPER_CLICK_MOVE = (-45, 6, 75, 120)
OPER_AVATAR_MOVE = (7, 32, 60, 60)
STANDARD_FLAG_PITCH = 118.5
CARD_AVATAR_SCALES = (0.70, 0.80, 0.90, 1.00)

CARD_AVAILABLE_V_THRESHOLD = 100.0
CARD_COOLING_HSV_LOW = np.array((0, 100, 0), dtype=np.uint8)
CARD_COOLING_HSV_HIGH = np.array((20, 255, 180), dtype=np.uint8)
CARD_COOLING_MIN_RATIO = 0.25
CARD_COOLING_MIN_PIXELS = 120

CARD_MATCH_SIZE = 40
CARD_MATCH_SCALE = CARD_MATCH_SIZE / 60.0
CARD_MATCH_THRESHOLD = 0.70
CARD_MIN_MATCH = 0.70
CARD_DIRECT_MATCH = 0.995
# 找某个干员的卡：卡面和它头像的匹配分低于这个就不算。实机真卡 >= 0.938，别人的卡 <= 0.727
# （伊内丝的卡对「芬」0.705）。核对只拿轴里的干员比，编队里其他人比不到，所以门槛要卡在中间。
CARD_LOCATE_MIN_MATCH = 0.85
LIVE_CACHE_BACKFILL_SCORE = 0.90
CARD_CACHE_VERSION = 2

_flag_template_lock = threading.Lock()
_flag_template_cache: np.ndarray | None = None


def default_cache_path() -> str:
    return os.path.join(app_root(), "out", "card_templates_v2.npz")


def _get_flag_template(template_path: str = FLAG_TEMPLATE_PATH) -> np.ndarray | None:
    global _flag_template_cache
    if template_path == FLAG_TEMPLATE_PATH:
        with _flag_template_lock:
            if _flag_template_cache is None and os.path.isfile(template_path):
                img = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
                if img is not None and img.size > 0:
                    _flag_template_cache = np.ascontiguousarray(img)
            return _flag_template_cache
    if not os.path.isfile(template_path):
        return None
    img = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
    return np.ascontiguousarray(img) if img is not None and img.size > 0 else None


def _to_gray(img: np.ndarray) -> np.ndarray:
    if img.ndim == 2:
        return np.ascontiguousarray(img)
    if img.shape[2] == 4:
        return np.ascontiguousarray(cv2.cvtColor(img, cv2.COLOR_BGRA2GRAY))
    return np.ascontiguousarray(cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2GRAY))


def _crop_bottom_strip_standard(frame_bgr: np.ndarray) -> tuple[np.ndarray, int]:
    """Crop only the bottom deployment-bar band and scale to 1280x180 (`STRIP_Y0 = 540`).

    Avoids full-frame `cv2.resize` on 2K/4K captures while remaining coordinate-equivalent
    (<=1px) to `_to_standard(frame_bgr)[STRIP_Y0:720, :]` for both 16:9 and 16:10
    bottom-aligned layouts. Never mutates `frame_bgr`.
    """
    if frame_bgr is None or frame_bgr.size == 0:
        raise ValueError("Empty frame")
    h, w = frame_bgr.shape[:2]
    if w <= 0 or h <= 0:
        raise ValueError("Empty frame")
    if (w, h) == STANDARD_SIZE:
        return frame_bgr[STRIP_Y0 : STANDARD_SIZE[1], :], STRIP_Y0

    src_h_f = STRIP_H * float(w) / float(STANDARD_SIZE[0])
    interp = cv2.INTER_AREA if w > STANDARD_SIZE[0] else cv2.INTER_CUBIC
    if src_h_f <= float(h):
        src_h = max(1, min(h, int(round(src_h_f))))
        patch = frame_bgr[h - src_h : h, :]
        strip = cv2.resize(patch, (STANDARD_SIZE[0], STRIP_H), interpolation=interp)
        return strip, STRIP_Y0

    scaled_h = max(1, int(round(h * STANDARD_SIZE[0] / float(w))))
    scaled = cv2.resize(frame_bgr, (STANDARD_SIZE[0], scaled_h), interpolation=interp)
    if scaled_h >= STRIP_H:
        return scaled[scaled_h - STRIP_H :, :], STRIP_Y0
    pad = STRIP_H - scaled_h
    border_val: int | tuple[int, ...] = 0 if scaled.ndim == 2 else (0,) * scaled.shape[2]
    return (
        cv2.copyMakeBorder(
            scaled, pad, 0, 0, 0, cv2.BORDER_CONSTANT, value=border_val
        ),
        STRIP_Y0,
    )


def _to_standard(frame_bgr: np.ndarray) -> np.ndarray:
    """Scale frame to 1280x720 using bottom-aligned horizontal-width scaling.

    On 16:9 this is a standard resize; on 16:10 (e.g. 2560x1600 -> 1280x800) it
    takes the bottom 720 rows so bottom-anchored operator cards and flags share
    identical coordinates with 16:9. Never mutates `frame_bgr`.
    """
    if frame_bgr is None or frame_bgr.size == 0:
        raise ValueError("Empty frame")
    h, w = frame_bgr.shape[:2]
    if (w, h) == STANDARD_SIZE:
        return frame_bgr
    if w <= 0 or h <= 0:
        return frame_bgr
    scaled_h = int(round(h * STANDARD_SIZE[0] / float(w)))
    interp = cv2.INTER_AREA if w > STANDARD_SIZE[0] else cv2.INTER_CUBIC
    img = cv2.resize(frame_bgr, (STANDARD_SIZE[0], scaled_h), interpolation=interp)
    if scaled_h == STANDARD_SIZE[1]:
        return img
    if scaled_h > STANDARD_SIZE[1]:
        return img[scaled_h - STANDARD_SIZE[1] :, :]
    pad = STANDARD_SIZE[1] - scaled_h
    return cv2.copyMakeBorder(
        img, pad, 0, 0, 0, cv2.BORDER_CONSTANT, value=(0, 0, 0)
    )


def to_frame_ratio(
    x_std: float,
    y_std: float,
    frame_bgr: np.ndarray | None,
) -> tuple[float, float]:
    """Convert bottom-aligned 1280x720 coordinates back to original frame ratios."""
    if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        return float(x_std) / STANDARD_SIZE[0], float(y_std) / STANDARD_SIZE[1]
    h, w = frame_bgr.shape[:2]
    if w <= 0 or h <= 0:
        return float(x_std) / STANDARD_SIZE[0], float(y_std) / STANDARD_SIZE[1]
    scaled_h = h * STANDARD_SIZE[0] / float(w)
    off = max(0.0, scaled_h - STANDARD_SIZE[1])
    return (
        float(x_std) / STANDARD_SIZE[0],
        (float(y_std) + off) / (STANDARD_SIZE[1] + off),
    )


def _find_operator_flags_in_strip(
    strip_gray: np.ndarray,
    y_offset: int,
    *,
    flag_template: np.ndarray | None = None,
) -> list[tuple[float, float, float]]:
    tpl = flag_template if flag_template is not None else _get_flag_template()
    if tpl is None or strip_gray is None or strip_gray.size == 0:
        return []
    tpl_gray = _to_gray(tpl) if tpl.ndim != 2 else np.ascontiguousarray(tpl)
    mask = (tpl_gray > 0).astype(np.uint8)
    if int(mask.sum()) == 0:
        return []
    x0, y0, w, h = FLAG_ROI
    roi_x0 = max(0, x0)
    roi_x1 = min(strip_gray.shape[1], x0 + w)
    roi_y0 = max(0, y0 - y_offset)
    roi_y1 = min(strip_gray.shape[0], y0 + h - y_offset)
    if roi_x1 <= roi_x0 or roi_y1 <= roi_y0:
        return []
    roi = strip_gray[roi_y0:roi_y1, roi_x0:roi_x1]
    if roi.shape[0] < tpl_gray.shape[0] or roi.shape[1] < tpl_gray.shape[1]:
        return []
    result = cv2.matchTemplate(roi, tpl_gray, cv2.TM_CCOEFF_NORMED, mask=mask)
    result = np.where(np.isfinite(result), result, 0.0)
    result = np.clip(result, -1.0, 1.0)
    ys, xs = np.where(result >= FLAG_THRESHOLD)
    candidates = sorted(
        (
            (float(result[y, x]), int(x) + roi_x0, int(y) + roi_y0 + y_offset)
            for y, x in zip(ys, xs)
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    flags: list[tuple[float, float, float]] = []
    for score, x, y in candidates:
        if any(abs(x - fx) < 25 and abs(y - fy) < 15 for fx, fy, _ in flags):
            continue
        flags.append((float(x), float(y), float(score)))
    flags.sort(key=lambda item: item[0])
    return flags


def find_operator_flags(
    frame_bgr: np.ndarray,
    *,
    flag_template: np.ndarray | None = None,
) -> list[tuple[float, float, float]]:
    """Locate MAA deployment card flags (`BattleOpersFlag.png`) in 1280x720 space.

    Returns sorted list of `(x, y, score)` left-to-right.
    """
    tpl = flag_template if flag_template is not None else _get_flag_template()
    if tpl is None or frame_bgr is None or frame_bgr.size == 0:
        return []
    strip, y_offset = _crop_bottom_strip_standard(frame_bgr)
    gray = _to_gray(strip)
    return _find_operator_flags_in_strip(gray, y_offset, flag_template=tpl)


def _check_card_available(
    strip_bgr: np.ndarray,
    fx: float,
    fy: float,
    y_offset: int,
) -> bool:
    """Return True if the card flag patch `[fx, fy, 10, 10]` has HSV-V mean >= 100.0."""
    sh, sw = strip_bgr.shape[:2]
    x0 = max(0, min(sw - 1, int(round(fx))))
    y0 = max(0, min(sh - 1, int(round(fy - y_offset))))
    x1 = max(x0 + 1, min(sw, x0 + 10))
    y1 = max(y0 + 1, min(sh, y0 + 10))
    patch = strip_bgr[y0:y1, x0:x1]
    if patch.size == 0:
        return False
    if patch.ndim == 2:
        v_mean = float(patch.mean())
    else:
        bgr = patch[:, :, :3] if patch.shape[2] == 4 else patch
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        v_mean = float(hsv[:, :, 2].mean())
    return v_mean >= CARD_AVAILABLE_V_THRESHOLD


def _check_card_cooling(
    strip_bgr: np.ndarray,
    fx: float,
    fy: float,
    scale: float,
    y_offset: int,
) -> bool:
    """Return True if a red redeploy cooldown bar is present along the card's bottom edge."""
    if strip_bgr.ndim == 2:
        return False
    sh, sw = strip_bgr.shape[:2]
    x0 = max(0, min(sw - 1, int(round(fx - 68.0 * scale))))
    x1 = max(x0 + 1, min(sw, int(round(fx - 68.0 * scale + 114.0 * scale))))
    y_top_std = int(round(fy + 124.0 * scale - 8.0))
    y_bot_std = min(STANDARD_SIZE[1], max(y_top_std + 8, int(round(fy + 124.0 * scale)) + 4))
    y0 = max(0, min(sh - 1, min(y_top_std, STANDARD_SIZE[1] - 8) - y_offset))
    y1 = max(y0 + 1, min(sh, y_bot_std - y_offset))
    patch = strip_bgr[y0:y1, x0:x1]
    if patch.size == 0:
        return False
    bgr = patch[:, :, :3] if patch.shape[2] == 4 else patch
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    red_mask = cv2.inRange(hsv, CARD_COOLING_HSV_LOW, CARD_COOLING_HSV_HIGH)
    red_pixels = int(np.count_nonzero(red_mask))
    total_pixels = int(patch.shape[0] * patch.shape[1])
    if total_pixels <= 0:
        return False
    return (
        red_pixels >= CARD_COOLING_MIN_PIXELS
        or (red_pixels / float(total_pixels)) >= CARD_COOLING_MIN_RATIO
    )


def _operator_cards_in_strip(
    strip_bgr: np.ndarray,
    y_offset: int,
    *,
    strip_gray: np.ndarray | None = None,
    flag_template: np.ndarray | None = None,
) -> list[dict[str, Any]]:
    gray = strip_gray if strip_gray is not None else _to_gray(strip_bgr)
    flags = _find_operator_flags_in_strip(gray, y_offset, flag_template=flag_template)
    if not flags:
        return []
    xs = [f[0] for f in flags]
    pitch = float(np.median(np.diff(sorted(xs)))) if len(xs) >= 2 else STANDARD_FLAG_PITCH
    scale = max(0.50, min(1.10, pitch / STANDARD_FLAG_PITCH))
    cards: list[dict[str, Any]] = []
    for fx, fy, score in flags:
        cx0 = fx + OPER_CLICK_MOVE[0] * scale
        cy0 = fy + OPER_CLICK_MOVE[1] * scale
        cw = OPER_CLICK_MOVE[2] * scale
        ch = OPER_CLICK_MOVE[3] * scale
        ax = cx0 + OPER_AVATAR_MOVE[0] * scale
        ay = cy0 + OPER_AVATAR_MOVE[1] * scale
        aw = OPER_AVATAR_MOVE[2] * scale
        ah = OPER_AVATAR_MOVE[3] * scale
        cards.append(
            {
                "click": (cx0 + cw / 2.0, cy0 + ch / 2.0),
                "avatar": (ax, ay, aw, ah),
                "scale": scale,
                "flag_score": score,
                "available": _check_card_available(strip_bgr, fx, fy, y_offset),
                "cooling": _check_card_cooling(strip_bgr, fx, fy, scale, y_offset),
            }
        )
    return cards


def operator_cards(
    frame_bgr: np.ndarray,
    *,
    flag_template: np.ndarray | None = None,
) -> list[dict[str, Any]]:
    """Return deployment card geometries and status (`available`, `cooling`) from MAA flags."""
    if frame_bgr is None or frame_bgr.size == 0:
        return []
    strip, y_offset = _crop_bottom_strip_standard(frame_bgr)
    return _operator_cards_in_strip(strip, y_offset, flag_template=flag_template)


def rightmost_card_info(
    frame_bgr: np.ndarray,
    *,
    flag_template: np.ndarray | None = None,
) -> dict[str, Any] | None:
    """Return rightmost deployment card info (with `avatar_center`), or None."""
    cards = operator_cards(frame_bgr, flag_template=flag_template)
    if not cards:
        return None
    for card in cards:
        ax, ay, aw, ah = card["avatar"]
        card["avatar_center"] = (float(ax + aw / 2.0), float(ay + ah / 2.0))
    return max(cards, key=lambda item: item["avatar_center"][0])


def rightmost_card_center(
    frame_bgr: np.ndarray,
    *,
    flag_template: np.ndarray | None = None,
) -> tuple[float, float] | None:
    """Return normalized frame ratio `(rx, ry)` for clicking the rightmost card."""
    card = rightmost_card_info(frame_bgr, flag_template=flag_template)
    if card is None:
        return None
    x, y = card["click"]
    return to_frame_ratio(x, y, frame_bgr)


def _process_official_avatar(path: str) -> np.ndarray:
    avatar = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    if avatar is None:
        raise FileNotFoundError(path)
    avatar = cv2.resize(avatar, AVATAR_STANDARD_SIZE, interpolation=cv2.INTER_AREA)
    h, w = avatar.shape
    cropx, cropy = AVATAR_CROP_SIZE
    sx = w // 2 - cropx // 2
    sy = h // 2 - cropy // 2
    return np.ascontiguousarray(avatar[sy : sy + cropy, sx : sx + cropx])


def _card_crop(
    gray: np.ndarray,
    card: dict[str, Any],
    *,
    y_offset: int = 0,
) -> np.ndarray | None:
    cx, cy = card["click"]
    cy_local = cy - y_offset
    x0 = max(0, int(cx - 42))
    x1 = min(gray.shape[1], int(cx + 42))
    y0 = max(0, int(cy_local - 60))
    y1 = min(gray.shape[0], int(cy_local + 60))
    crop = gray[y0:y1, x0:x1]
    if crop.size == 0:
        return None
    return cv2.resize(
        crop,
        None,
        fx=CARD_MATCH_SCALE,
        fy=CARD_MATCH_SCALE,
        interpolation=cv2.INTER_AREA,
    )


class CardDetector:
    """Scoped deployment-card & avatar matcher with custom bindings and SHA-256 cache."""

    def __init__(
        self,
        *,
        avatar_root: str = AVATAR_ROOT,
        mapping_path: str = OPERATOR_MAPPING_PATH,
        cache_path: str | None = None,
        flag_template_path: str = FLAG_TEMPLATE_PATH,
        mapping: dict[str, str] | None = None,
    ) -> None:
        self.avatar_root = avatar_root
        self.mapping_path = mapping_path
        self.cache_path = cache_path if cache_path is not None else default_cache_path()
        self.flag_template_path = flag_template_path

        self._lock = threading.RLock()
        self._build_lock = threading.Lock()
        self._mapping: dict[str, str] | None = dict(mapping) if mapping is not None else None
        self._mapping_injected = mapping is not None
        self._avatar_cache: dict[str, list[np.ndarray]] = {}
        self._avatar_scaled_cache: dict[tuple[str, float], list[np.ndarray]] = {}
        self._full_card_templates: list[tuple[str, np.ndarray]] | None = None
        self._generation = 0

        self._scope_units: tuple[str, ...] | None = None
        # unit -> (tpl_60x60, tpl_40x40)
        self._custom_templates: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        # Same-battle L1 live avatar cache: unit -> (tpl_60x60, tpl_40x40)
        self._live_templates: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    # ---- Resource & Mapping Helpers ----
    def operator_mapping(self) -> dict[str, str]:
        with self._lock:
            if self._mapping is None:
                with RESOURCE_LOCK:
                    self._mapping = load_operator_mapping(mapping_path=self.mapping_path)
            return self._mapping

    def get_unit_id(self, unit: str) -> str | None:
        if not unit:
            return None
        name = unit.strip()
        if not name:
            return None
        mapping = self.operator_mapping()
        uid = mapping.get(name)
        if uid:
            return uid
        cleaned = clean_name(name)
        if cleaned and cleaned != name:
            return mapping.get(cleaned)
        return None

    def is_token(self, unit: str) -> bool:
        """Return True if `unit` is a summon/device (`token_` prefix) rather than a `char_` operator."""
        if not unit:
            return False
        s = unit.strip()
        if s.startswith("token_"):
            return True
        uid = self.get_unit_id(s)
        return bool(uid and uid.startswith("token_"))

    def is_operator(self, unit: str) -> bool:
        """Return True if `unit` maps to a regular operator (`char_` prefix)."""
        if not unit:
            return False
        s = unit.strip()
        if s.startswith("char_"):
            return True
        uid = self.get_unit_id(s)
        return bool(uid and uid.startswith("char_"))

    def clear_cache(self) -> None:
        """Clear loaded official avatar caches (preserves custom bindings and scope)."""
        with self._lock:
            self._generation += 1
            if not self._mapping_injected:
                self._mapping = None
            self._avatar_cache.clear()
            self._avatar_scaled_cache.clear()
            self._full_card_templates = None

    # ---- Scope Control ----
    def set_scope(self, units: Iterable[str] | None) -> tuple[str, ...] | None:
        """Restrict verification matching to the given axis unit names (<=13 units).

        Pass `None` to reset to full-library matching.
        """
        with self._lock:
            if units is None:
                self._scope_units = None
                return None
            deduped: list[str] = []
            seen: set[str] = set()
            for u in units:
                if not u:
                    continue
                name = str(u).strip()
                if name and name not in seen:
                    seen.add(name)
                    deduped.append(name)
            self._scope_units = tuple(deduped) if deduped else None
            return self._scope_units

    def get_scope(self) -> tuple[str, ...] | None:
        with self._lock:
            return self._scope_units

    # ---- Custom Runtime Templates ----
    def bind_custom_template(self, unit: str, crop_bgr: np.ndarray) -> None:
        """Bind a temporary screenshot crop for `unit` (prioritized over official avatars)."""
        name = str(unit or "").strip()
        if not name:
            raise ValueError("Unit name must not be empty")
        if crop_bgr is None or getattr(crop_bgr, "size", 0) == 0:
            raise ValueError("Custom template crop is empty")
        gray = _to_gray(crop_bgr)
        if min(gray.shape[:2]) < 8:
            raise ValueError(f"Custom template crop too small: {gray.shape[:2]}")
        tpl60 = np.ascontiguousarray(
            cv2.resize(gray, AVATAR_CROP_SIZE, interpolation=cv2.INTER_AREA)
        )
        tpl40 = np.ascontiguousarray(
            cv2.resize(tpl60, (CARD_MATCH_SIZE, CARD_MATCH_SIZE), interpolation=cv2.INTER_AREA)
        )
        with self._lock:
            self._custom_templates[name] = (tpl60, tpl40)
            # Invalidate any scaled entries for this unit
            stale = [k for k in self._avatar_scaled_cache if k[0] == name]
            for k in stale:
                del self._avatar_scaled_cache[k]

    def clear_custom_template(self, unit: str) -> bool:
        name = str(unit or "").strip()
        with self._lock:
            existed = name in self._custom_templates
            self._custom_templates.pop(name, None)
            stale = [k for k in self._avatar_scaled_cache if k[0] == name]
            for k in stale:
                del self._avatar_scaled_cache[k]
            return existed

    def list_custom_bindings(self) -> list[str]:
        with self._lock:
            return sorted(self._custom_templates.keys())

    # ---- Same-Battle L1 Live Avatar Cache ----
    def cache_live_avatar(self, unit: str, crop_bgr: np.ndarray) -> None:
        """Cache a same-battle live avatar crop for `unit` (after custom bindings, before official art)."""
        name = str(unit or "").strip()
        if not name:
            raise ValueError("Unit name must not be empty")
        if crop_bgr is None or getattr(crop_bgr, "size", 0) == 0:
            raise ValueError("Live avatar crop is empty")
        gray = _to_gray(crop_bgr)
        if min(gray.shape[:2]) < 8:
            raise ValueError(f"Live avatar crop too small: {gray.shape[:2]}")
        interp60 = cv2.INTER_AREA if min(gray.shape[:2]) >= AVATAR_CROP_SIZE[0] else cv2.INTER_CUBIC
        interp40 = cv2.INTER_AREA if min(gray.shape[:2]) >= CARD_MATCH_SIZE else cv2.INTER_CUBIC
        tpl60 = np.ascontiguousarray(cv2.resize(gray, AVATAR_CROP_SIZE, interpolation=interp60))
        tpl40 = np.ascontiguousarray(
            cv2.resize(gray, (CARD_MATCH_SIZE, CARD_MATCH_SIZE), interpolation=interp40)
        )
        with self._lock:
            self._live_templates[name] = (tpl60, tpl40)
            stale = [k for k in self._avatar_scaled_cache if k[0] == name]
            for k in stale:
                del self._avatar_scaled_cache[k]

    def clear_live_cache(self) -> None:
        """Clear all same-battle L1 live avatar templates."""
        with self._lock:
            cached_units = set(self._live_templates.keys())
            self._live_templates.clear()
            if cached_units:
                stale = [k for k in self._avatar_scaled_cache if k[0] in cached_units]
                for k in stale:
                    del self._avatar_scaled_cache[k]

    def list_live_cache(self) -> list[str]:
        with self._lock:
            return sorted(self._live_templates.keys())

    # ---- Geometry Pass-Through Methods ----
    def find_operator_flags(self, frame_bgr: np.ndarray) -> list[tuple[float, float, float]]:
        return find_operator_flags(
            frame_bgr, flag_template=_get_flag_template(self.flag_template_path)
        )

    def operator_cards(self, frame_bgr: np.ndarray) -> list[dict[str, Any]]:
        return operator_cards(
            frame_bgr, flag_template=_get_flag_template(self.flag_template_path)
        )

    def rightmost_card_info(self, frame_bgr: np.ndarray) -> dict[str, Any] | None:
        return rightmost_card_info(
            frame_bgr, flag_template=_get_flag_template(self.flag_template_path)
        )

    @staticmethod
    def to_frame_ratio(
        x_std: float,
        y_std: float,
        frame_bgr: np.ndarray | None,
    ) -> tuple[float, float]:
        return to_frame_ratio(x_std, y_std, frame_bgr)

    # ---- Avatar Loading & SHA-256 Disk Cache ----
    def _get_official_avatars(self, name: str) -> list[np.ndarray]:
        with self._lock:
            cached = self._avatar_cache.get(name)
            if cached is not None:
                return cached

        mapping = self.operator_mapping()
        fragment = mapping.get(name) or mapping.get(clean_name(name))
        if not fragment:
            raise KeyError(f"干员表里没有: {name}")
        paths = sorted(glob.glob(os.path.join(self.avatar_root, f"*{fragment}*")))
        if not paths:
            raise FileNotFoundError(f"找不到头像: {name} -> {fragment}")
        avatars = [_process_official_avatar(p) for p in paths]
        with self._lock:
            self._avatar_cache[name] = avatars
        return avatars

    def get_avatars(self, unit: str) -> list[np.ndarray]:
        """Return 60x60 grayscale templates for `unit` (custom > live cache > official art)."""
        name = str(unit or "").strip()
        with self._lock:
            custom = self._custom_templates.get(name)
            if custom is not None:
                return [custom[0]]
            live = self._live_templates.get(name)
            if live is not None:
                return [live[0]]
        return self._get_official_avatars(name)

    def _scaled_avatars(self, unit: str, scale: float) -> list[np.ndarray]:
        key = (unit, scale)
        with self._lock:
            cached = self._avatar_scaled_cache.get(key)
            if cached is not None:
                return cached
        base = self.get_avatars(unit)
        if scale == 1.0:
            scaled = base
        else:
            scaled = [
                cv2.resize(a, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
                for a in base
            ]
        with self._lock:
            self._avatar_scaled_cache[key] = scaled
        return scaled

    def _compute_fingerprint(self) -> str:
        return compute_avatar_fingerprint(
            mapping_path=self.mapping_path,
            avatar_root=self.avatar_root,
        )

    def _load_disk_cache(self) -> list[tuple[str, np.ndarray]] | None:
        if not self.cache_path or not os.path.isfile(self.cache_path):
            return None
        try:
            with np.load(self.cache_path, allow_pickle=True) as data:
                version = int(data["version"])
                saved_fp = str(data["fingerprint"].item())
                current_fp = self._compute_fingerprint()
                if version != CARD_CACHE_VERSION or saved_fp != current_fp:
                    logger.info("Avatar cache invalidated (version=%s, fingerprint mismatch)", version)
                    return None
                templates = np.asarray(data["templates"])
                names = data["names"]
                if templates.ndim != 3 or templates.shape[1:] != (
                    CARD_MATCH_SIZE,
                    CARD_MATCH_SIZE,
                ):
                    return None
                if len(names) != templates.shape[0]:
                    return None
                result = [
                    (str(names[i]), np.ascontiguousarray(templates[i]))
                    for i in range(templates.shape[0])
                ]
            logger.info("Loaded %d card templates from SHA-256 cache %s", len(result), self.cache_path)
            return result
        except Exception as exc:
            logger.warning("Failed to load card template cache: %r", exc)
            return None

    def _save_disk_cache(self, templates: list[tuple[str, np.ndarray]]) -> None:
        if not templates or not self.cache_path:
            return
        try:
            parent = os.path.dirname(self.cache_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            names = np.array([name for name, _ in templates], dtype=object)
            arrays = np.stack([tpl for _, tpl in templates]).astype(np.uint8)
            fp = self._compute_fingerprint()
            tmp = f"{self.cache_path}.tmp.{os.getpid()}.{threading.get_ident()}.npz"
            np.savez_compressed(
                tmp,
                version=CARD_CACHE_VERSION,
                fingerprint=np.array(fp),
                names=names,
                templates=arrays,
            )
            os.replace(tmp, self.cache_path)
            logger.info("Saved %d card templates to %s (sha256=%s)", len(templates), self.cache_path, fp[:12])
        except Exception as exc:
            logger.warning("Failed to save card template cache: %r", exc)

    def _get_full_card_templates(self) -> list[tuple[str, np.ndarray]]:
        with self._lock:
            if self._full_card_templates is not None:
                return self._full_card_templates
        with self._build_lock:
            with self._lock:
                if self._full_card_templates is not None:
                    return self._full_card_templates
                generation = self._generation
            cached = self._load_disk_cache()
            if cached is not None:
                with self._lock:
                    if generation == self._generation:
                        self._full_card_templates = cached
                return cached
            mapping = dict(self.operator_mapping())
            seen_fragments: set[str] = set()
            templates: list[tuple[str, np.ndarray]] = []
            for name, fragment in mapping.items():
                if fragment in seen_fragments:
                    continue
                seen_fragments.add(fragment)
                try:
                    avatars = self._get_official_avatars(name)
                except Exception:
                    continue
                for avatar in avatars:
                    templates.append(
                        (
                            name,
                            np.ascontiguousarray(
                                cv2.resize(
                                    avatar,
                                    (CARD_MATCH_SIZE, CARD_MATCH_SIZE),
                                    interpolation=cv2.INTER_AREA,
                                )
                            ),
                        )
                    )
            with self._lock:
                if generation == self._generation:
                    self._full_card_templates = templates
            if templates and generation == self._generation:
                self._save_disk_cache(templates)
            return templates

    def _get_scoped_card_templates(
        self,
        scope_units: Iterable[str] | None,
    ) -> list[tuple[str, np.ndarray]]:
        """Build 40x40 verification templates for the requested scope.

        Priority order: custom bindings > same-battle L1 live cache > official art.
        """
        with self._lock:
            custom_snapshot = dict(self._custom_templates)
            live_snapshot = dict(self._live_templates)
            active_scope = (
                tuple(str(u).strip() for u in scope_units if str(u).strip())
                if scope_units is not None
                else self._scope_units
            )

        out: list[tuple[str, np.ndarray]] = []
        overridden: set[str] = set()

        if active_scope is not None:
            seen_units: set[str] = set()
            for unit in active_scope:
                if unit in seen_units:
                    continue
                seen_units.add(unit)
                if unit in custom_snapshot:
                    out.append((unit, custom_snapshot[unit][1]))
                    overridden.add(unit)
                    continue
                if unit in live_snapshot:
                    out.append((unit, live_snapshot[unit][1]))
                    overridden.add(unit)
                    continue
                try:
                    avatars = self._get_official_avatars(unit)
                except Exception:
                    continue
                for av in avatars:
                    out.append(
                        (
                            unit,
                            np.ascontiguousarray(
                                cv2.resize(
                                    av,
                                    (CARD_MATCH_SIZE, CARD_MATCH_SIZE),
                                    interpolation=cv2.INTER_AREA,
                                )
                            ),
                        )
                    )
            # Include custom-bound units outside scope first, then live-cached units outside scope
            for cname, (_, tpl40) in custom_snapshot.items():
                if cname not in overridden:
                    out.append((cname, tpl40))
                    overridden.add(cname)
            for lname, (_, tpl40) in live_snapshot.items():
                if lname not in overridden:
                    out.append((lname, tpl40))
                    overridden.add(lname)
            return out

        # Unscoped: custom templates first, then live cache, then full official library
        for cname, (_, tpl40) in custom_snapshot.items():
            out.append((cname, tpl40))
            overridden.add(cname)
        for lname, (_, tpl40) in live_snapshot.items():
            if lname not in overridden:
                out.append((lname, tpl40))
                overridden.add(lname)
        for name, tpl in self._get_full_card_templates():
            if name not in overridden:
                out.append((name, tpl))
        return out

    def preload(
        self,
        scope_units: Iterable[str] | None = None,
        *,
        force: bool = False,
    ) -> bool:
        """Warm avatar templates before a battle run.

        When `scope_units` is provided, only loads those <=13 units into memory
        (very fast, avoids scanning the whole official avatar directory).
        """
        if scope_units is not None:
            units = [str(u).strip() for u in scope_units if str(u).strip()]
            self.set_scope(units)
            loaded = 0
            for u in units:
                try:
                    self.get_avatars(u)
                    loaded += 1
                except Exception as exc:
                    logger.debug("Preload skipped unit %s: %r", u, exc)
            return loaded > 0 or not units

        with self._lock:
            if self._full_card_templates is not None:
                return True

        if force:
            templates = self._get_full_card_templates()
            return bool(templates)

        with self._build_lock:
            with self._lock:
                if self._full_card_templates is not None:
                    return True
            cached = self._load_disk_cache()
            if cached is not None:
                with self._lock:
                    self._full_card_templates = cached
                return True
            return False

    # ---- Matching Core ----
    def _same_operator(self, a: str | None, b: str | None) -> bool:
        if not a or not b:
            return False
        if a == b:
            return True
        id_a = self.get_unit_id(a)
        id_b = self.get_unit_id(b)
        return bool(id_a and id_a == id_b)

    def _match_target_card(
        self,
        gray: np.ndarray,
        card: dict[str, Any],
        unit: str,
        *,
        y_offset: int = 0,
    ) -> float:
        cx, cy = card["click"]
        cy_local = cy - y_offset
        x0 = max(0, int(cx - 42))
        x1 = min(gray.shape[1], int(cx + 42))
        y0 = max(0, int(cy_local - 60))
        y1 = min(gray.shape[0], int(cy_local + 60))
        raw = gray[y0:y1, x0:x1]
        if raw.size == 0:
            return 0.0
        ax, ay, aw, ah = card["avatar"]
        ax0 = max(0, int(round(ax)))
        ay0 = max(0, int(round(ay - y_offset)))
        ax1 = min(gray.shape[1], ax0 + max(8, int(round(aw))))
        ay1 = min(gray.shape[0], ay0 + max(8, int(round(ah))))
        avatar_box = gray[ay0:ay1, ax0:ax1]

        sizes = {60, CARD_MATCH_SIZE}
        if aw >= 10:
            sizes.add(int(round(aw)))

        best = 0.0
        avatars = self.get_avatars(unit)
        for avatar in avatars:
            for size in sizes:
                if size <= 0 or size > raw.shape[0] or size > raw.shape[1]:
                    continue
                tpl = (
                    avatar
                    if avatar.shape == (size, size)
                    else cv2.resize(avatar, (size, size), interpolation=cv2.INTER_AREA)
                )
                score = float(cv2.matchTemplate(raw, tpl, cv2.TM_CCOEFF_NORMED).max())
                if score > best:
                    best = score
            if avatar_box.size:
                for factor in CARD_AVATAR_SCALES:
                    tw = max(8, int(round(aw * factor)))
                    th = max(8, int(round(ah * factor)))
                    if tw > avatar_box.shape[1] or th > avatar_box.shape[0]:
                        continue
                    tpl = cv2.resize(avatar, (tw, th), interpolation=cv2.INTER_AREA)
                    score = float(cv2.matchTemplate(avatar_box, tpl, cv2.TM_CCOEFF_NORMED).max())
                    if score > best:
                        best = score
        return best

    def _best_card_identity(
        self,
        gray: np.ndarray,
        card: dict[str, Any],
        templates: list[tuple[str, np.ndarray]],
        *,
        y_offset: int = 0,
    ) -> tuple[str | None, float]:
        crop = _card_crop(gray, card, y_offset=y_offset)
        if crop is None or crop.size == 0:
            return None, 0.0
        best_name: str | None = None
        best_score = 0.0
        for name, template in templates:
            if template.shape[0] > crop.shape[0] or template.shape[1] > crop.shape[1]:
                continue
            score = float(cv2.matchTemplate(crop, template, cv2.TM_CCOEFF_NORMED).max())
            if score > best_score:
                best_score = score
                best_name = name
        return best_name, best_score

    def _maybe_backfill_live_avatar(
        self,
        unit: str,
        strip_gray: np.ndarray,
        card: dict[str, Any],
        y_offset: int,
        score: float,
    ) -> None:
        if score < LIVE_CACHE_BACKFILL_SCORE:
            return
        with self._lock:
            if unit in self._custom_templates or unit in self._live_templates:
                return
        # 卡多了只是挤得更密（间距变小），头像本身不缩小（实机 12 张卡时官方模板仍是 40 配得最好），
        # 所以固定剪标准大小 60x60；按间距缩成 54 会剪到局部，拿回去核对同一张卡也对不上。
        ax, ay, _aw, _ah = card["avatar"]
        side = AVATAR_CROP_SIZE[0]
        ax0 = max(0, int(round(ax)))
        ay0 = max(0, int(round(ay - y_offset)))
        ax1 = min(strip_gray.shape[1], ax0 + side)
        ay1 = min(strip_gray.shape[0], ay0 + side)
        crop = strip_gray[ay0:ay1, ax0:ax1]
        if crop.size == 0 or min(crop.shape[:2]) < 8:
            return
        try:
            self.cache_live_avatar(unit, crop)
        except Exception:
            pass

    def _locate_operator_internal(
        self,
        frame_bgr: np.ndarray,
        name: str,
        *,
        scope_units: Iterable[str] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        strip, y_offset = _crop_bottom_strip_standard(frame_bgr)
        gray = _to_gray(strip)
        flag_tpl = _get_flag_template(self.flag_template_path)
        cards = _operator_cards_in_strip(
            strip, y_offset, strip_gray=gray, flag_template=flag_tpl
        )

        # Build effective verification scope (always includes target `name` if scoped)
        eff_scope: tuple[str, ...] | None
        if scope_units is not None:
            eff_scope = tuple(
                dict.fromkeys([name, *(str(u).strip() for u in scope_units if str(u).strip())])
            )
        elif self._scope_units is not None:
            eff_scope = tuple(dict.fromkeys([name, *self._scope_units]))
        else:
            eff_scope = None

        if cards:
            scored = sorted(
                (
                    (self._match_target_card(gray, card, name, y_offset=y_offset), card)
                    for card in cards
                ),
                key=lambda item: item[0],
                reverse=True,
            )
            best_score = scored[0][0] if scored else 0.0
            verify_templates: list[tuple[str, np.ndarray]] | None = None
            for score, card in scored[:2]:
                if score < CARD_LOCATE_MIN_MATCH:
                    break
                if score < CARD_DIRECT_MATCH:
                    if verify_templates is None:
                        verify_templates = self._get_scoped_card_templates(eff_scope)
                    top_name, top_score = self._best_card_identity(
                        gray, card, verify_templates, y_offset=y_offset
                    )
                    logger.debug(
                        "avatar verify %s: card_score=%.3f top=%s top_score=%.3f scoped=%s",
                        name,
                        score,
                        top_name,
                        top_score,
                        eff_scope is not None,
                    )
                    if not (self._same_operator(top_name, name) and top_score >= CARD_MIN_MATCH):
                        continue
                self._maybe_backfill_live_avatar(name, gray, card, y_offset, float(score))
                cx, cy = card["click"]
                rx, ry = to_frame_ratio(cx, cy, frame_bgr)
                return (
                    {
                        "ratio": (float(rx), float(ry)),
                        "available": bool(card.get("available", True)),
                        "cooling": bool(card.get("cooling", False)),
                        "score": float(score),
                        "card": card,
                    },
                    "",
                )
            return (
                None,
                f"待部署区没找到 {name}，最高卡片匹配 {best_score:.3f}"
                "（费用不够时卡片会变灰、识别不到；也确认它没被选中/已部署）",
            )

        # Fallback when no MAA flags are detected: multi-scale search in bottom strip
        left_r, top_r, right_r, bottom_r = OPERATOR_AREA_RATIO
        y_start_std = int(top_r * STANDARD_SIZE[1])
        y_end_std = int(bottom_r * STANDARD_SIZE[1])
        area = gray[
            max(0, y_start_std - y_offset) : max(0, y_end_std - y_offset),
            int(left_r * STANDARD_SIZE[0]) : int(right_r * STANDARD_SIZE[0]),
        ]
        best_score = 0.0
        best_pos: tuple[int, int] | None = None
        best_avatar: np.ndarray | None = None
        for scale in AVATAR_SCALES:
            for avatar in self._scaled_avatars(name, scale):
                if avatar.shape[0] > area.shape[0] or avatar.shape[1] > area.shape[1]:
                    continue
                res = cv2.matchTemplate(area, avatar, cv2.TM_CCOEFF_NORMED)
                _, score, _, pos = cv2.minMaxLoc(res)
                if float(score) > best_score:
                    best_score = float(score)
                    best_pos = (int(pos[0]), int(pos[1]))
                    best_avatar = avatar

        if best_pos is None or best_avatar is None or best_score < MATCH_THRESHOLD:
            return None, f"待部署区没找到 {name}，最高匹配 {best_score:.3f}"

        x_std = best_pos[0] + best_avatar.shape[1] / 2.0
        y_std = y_start_std + best_pos[1] + best_avatar.shape[0] / 2.0
        rx, ry = to_frame_ratio(x_std, y_std, frame_bgr)
        fallback_card: dict[str, Any] = {
            "click": (float(x_std), float(y_std)),
            "avatar": (
                float(best_pos[0]),
                float(y_start_std + best_pos[1]),
                float(best_avatar.shape[1]),
                float(best_avatar.shape[0]),
            ),
            "scale": 1.0,
            "flag_score": 0.0,
            "available": True,
            "cooling": False,
        }
        return (
            {
                "ratio": (float(rx), float(ry)),
                "available": True,
                "cooling": False,
                "score": float(best_score),
                "card": fallback_card,
            },
            "",
        )

    def locate_operator_detail(
        self,
        frame_bgr: np.ndarray,
        unit: str,
        *,
        scope_units: Iterable[str] | None = None,
    ) -> dict[str, Any] | None:
        """Locate `unit` in the bottom deployment bar and return rich card metadata.

        Returns `{"ratio": (rx, ry), "available": bool, "cooling": bool, "score": float, "card": dict}`,
        or `None` if not found.
        """
        name = str(unit or "").strip()
        if not name or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return None
        try:
            detail, _ = self._locate_operator_internal(
                frame_bgr, name, scope_units=scope_units
            )
            return detail
        except (KeyError, FileNotFoundError):
            return None

    def locate_operator(
        self,
        frame_bgr: np.ndarray,
        unit: str,
        *,
        scope_units: Iterable[str] | None = None,
    ) -> tuple[float, float, float]:
        """Locate `unit` in the bottom deployment bar.

        Returns `(rx, ry, score)` in original frame normalized coordinates.
        Raises `RuntimeError` if not found above threshold.
        """
        name = str(unit or "").strip()
        if not name:
            raise ValueError("Unit name must not be empty")
        detail, err = self._locate_operator_internal(
            frame_bgr, name, scope_units=scope_units
        )
        if detail is None:
            raise RuntimeError(err)
        rx, ry = detail["ratio"]
        return float(rx), float(ry), float(detail["score"])

    def identify_cards(
        self,
        frame_bgr: np.ndarray,
        *,
        scope_units: Iterable[str] | None = None,
        threshold: float = CARD_MATCH_THRESHOLD,
    ) -> list[dict[str, Any]]:
        """Identify every visible deployment card using scoped + custom + live templates."""
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return []
        strip, y_offset = _crop_bottom_strip_standard(frame_bgr)
        gray = _to_gray(strip)
        flag_tpl = _get_flag_template(self.flag_template_path)
        cards = _operator_cards_in_strip(
            strip, y_offset, strip_gray=gray, flag_template=flag_tpl
        )
        templates = self._get_scoped_card_templates(scope_units)
        for card in cards:
            ax, ay, aw, ah = card["avatar"]
            card["avatar_center"] = (float(ax + aw / 2.0), float(ay + ah / 2.0))
            best_name, best_score = self._best_card_identity(
                gray, card, templates, y_offset=y_offset
            )
            card["candidate"] = best_name
            card["identify_score"] = best_score
            card["oper"] = best_name if (best_name is not None and best_score >= threshold) else None
        return cards

    def _collect_cached_templates(
        self,
        exclude: set[str],
    ) -> list[tuple[str, np.ndarray]]:
        """Collect already-loaded (or disk-cached) 40x40 templates without crashing on missing assets."""
        with self._lock:
            full = self._full_card_templates
            avatar_cache_snap = (
                {k: list(v) for k, v in self._avatar_cache.items()} if full is None else None
            )

        if full is None and self.cache_path and os.path.isfile(self.cache_path):
            loaded = self._load_disk_cache()
            if loaded is not None:
                with self._lock:
                    if self._full_card_templates is None:
                        self._full_card_templates = loaded
                    full = self._full_card_templates

        out: list[tuple[str, np.ndarray]] = []
        if full is not None:
            for name, tpl in full:
                if name not in exclude:
                    out.append((name, tpl))
            return out

        if avatar_cache_snap:
            for name, avatars in avatar_cache_snap.items():
                if name in exclude:
                    continue
                for av in avatars:
                    out.append(
                        (
                            name,
                            np.ascontiguousarray(
                                cv2.resize(
                                    av,
                                    (CARD_MATCH_SIZE, CARD_MATCH_SIZE),
                                    interpolation=cv2.INTER_AREA,
                                )
                            ),
                        )
                    )
        return out

    def identify_card_at(
        self,
        frame_bgr: np.ndarray,
        rx: float,
        ry: float,
        *,
        scope_units: Iterable[str] | None = None,
    ) -> str | None:
        """Identify the operator card clicked near normalized frame coordinates `(rx, ry)`.

        Finds all visible deployment cards via `operator_cards`, maps each card's click center
        back to original frame ratios via `to_frame_ratio`, selects the nearest card within
        reasonable card bounds, and matches its avatar crop against `custom_bindings`, live
        cache, and `scope_units` (falling back to already-loaded cached templates; never
        crashes when no templates are available). Returns the highest-scoring unit with
        score `>= CARD_MIN_MATCH`, or `None`.
        """
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return None

        strip, y_offset = _crop_bottom_strip_standard(frame_bgr)
        gray = _to_gray(strip)
        flag_tpl = _get_flag_template(self.flag_template_path)
        cards = _operator_cards_in_strip(
            strip, y_offset, strip_gray=gray, flag_template=flag_tpl
        )
        if not cards:
            return None

        target_rx = float(rx)
        target_ry = float(ry)
        nearest_card: dict[str, Any] | None = None
        nearest_dist = float("inf")
        for card in cards:
            cx, cy = card["click"]
            crx, cry = to_frame_ratio(cx, cy, frame_bgr)
            dist = math.hypot(crx - target_rx, cry - target_ry)
            if dist < nearest_dist:
                nearest_dist = dist
                nearest_card = card

        if nearest_card is None:
            return None

        cx, cy = nearest_card["click"]
        scale = float(nearest_card.get("scale", 1.0))
        half_w = max(OPER_CLICK_MOVE[2] * scale * 0.55, STANDARD_FLAG_PITCH * scale * 0.52)
        half_h = max(OPER_CLICK_MOVE[3] * scale * 0.60, 72.0 * scale)
        bx0, by0 = to_frame_ratio(cx - half_w, cy - half_h, frame_bgr)
        bx1, by1 = to_frame_ratio(cx + half_w, cy + half_h, frame_bgr)
        if not (bx0 <= target_rx <= bx1 and by0 <= target_ry <= by1):
            return None

        with self._lock:
            custom_snapshot = dict(self._custom_templates)
            live_snapshot = dict(self._live_templates)
            active_scope = (
                tuple(str(u).strip() for u in scope_units if str(u).strip())
                if scope_units is not None
                else self._scope_units
            )

        primary_templates: list[tuple[str, np.ndarray]] = []
        overridden: set[str] = set()
        for cname, (_, tpl40) in custom_snapshot.items():
            primary_templates.append((cname, tpl40))
            overridden.add(cname)
        for lname, (_, tpl40) in live_snapshot.items():
            if lname not in overridden:
                primary_templates.append((lname, tpl40))
                overridden.add(lname)

        if active_scope:
            for unit in active_scope:
                if unit in overridden:
                    continue
                overridden.add(unit)
                try:
                    avatars = self._get_official_avatars(unit)
                except Exception:
                    continue
                for av in avatars:
                    primary_templates.append(
                        (
                            unit,
                            np.ascontiguousarray(
                                cv2.resize(
                                    av,
                                    (CARD_MATCH_SIZE, CARD_MATCH_SIZE),
                                    interpolation=cv2.INTER_AREA,
                                )
                            ),
                        )
                    )

        best_name: str | None = None
        best_score = 0.0

        if primary_templates:
            best_name, best_score = self._best_card_identity(
                gray, nearest_card, primary_templates, y_offset=y_offset
            )

        if best_score < CARD_MIN_MATCH:
            cached_templates = self._collect_cached_templates(overridden)
            if cached_templates:
                fb_name, fb_score = self._best_card_identity(
                    gray, nearest_card, cached_templates, y_offset=y_offset
                )
                if fb_score > best_score:
                    best_name = fb_name
                    best_score = fb_score

        if best_name is not None and best_score >= CARD_MIN_MATCH:
            return best_name
        return None
