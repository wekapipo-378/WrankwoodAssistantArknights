"""Action verification helpers: card consumption double-check, tile safety, and debug snapshots."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import cv2
import numpy as np

from waa.domain.geometry import ViewportGeometry
from waa.domain.state import DeployedUnit, FramePacket
from waa.paths import app_root
from waa.perception.card_detector import CardDetector
from waa.platform.timing import hybrid_sleep
from waa.resources.manager import clean_name

logger = logging.getLogger("waa.engine.verifier")

# Rightmost deployment card bottom-anchored 16:9 reference ratio
DEPLOY_CARD_RATIO: tuple[float, float] = (15 / 16, 9 / 10)
RIGHTMOST_SCORE_MIN: float = 0.85
RIGHTMOST_TOL_X_RATIO: float = 0.035
RIGHTMOST_TOL_Y_RATIO: float = 0.05


def _unwrap_frame(obj: np.ndarray | FramePacket | None) -> np.ndarray | None:
    if obj is None:
        return None
    if isinstance(obj, FramePacket):
        return obj.bgr
    return obj


def _sanitize_filename_token(text: str | None) -> str:
    raw = str(text or "x")
    # 保留中文：以前中文名全变「_」，同一帧两个干员的失败截图互相覆盖（存图走 imencode+tofile，中文路径没问题）
    cleaned = "".join(
        ch if ((ch.isascii() and (ch.isalnum() or ch in "-_")) or "一" <= ch <= "鿿") else "_"
        for ch in raw
    )
    return cleaned or "x"


class ActionVerifier:
    """Visual verification and safety checks for deploy, skill, and retreat actions."""

    def __init__(
        self,
        card_detector: Any = None,
        *,
        debug_dir: str | None = None,
    ) -> None:
        self._card_detector = card_detector
        self._debug_dir = debug_dir

    @property
    def card_detector(self) -> Any:
        if self._card_detector is None:
            self._card_detector = CardDetector()
        return self._card_detector

    @property
    def debug_dir(self) -> str:
        if self._debug_dir is not None:
            return self._debug_dir
        return os.path.join(app_root(), "out", "debug")

    def target_at_rightmost(
        self,
        frame_bgr: np.ndarray | None,
        unit: str | None,
        *,
        geom: ViewportGeometry | None = None,
        scope_units: Iterable[str] | None = None,
    ) -> bool:
        """Return True if ``unit`` currently occupies the rightmost deployment card slot."""
        name = str(unit or "").strip()
        if not name or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return False

        try:
            ax, ay, score = self.card_detector.locate_operator(
                frame_bgr, name, scope_units=scope_units
            )
        except (RuntimeError, KeyError, FileNotFoundError, ValueError):
            return False
        except Exception as exc:
            logger.debug("target_at_rightmost failed for %s: %r", name, exc)
            return False

        if float(score) < RIGHTMOST_SCORE_MIN:
            return False

        h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
        if w <= 0 or h <= 0:
            return False
        vg = geom if geom is not None else ViewportGeometry(0, 0, w, h, 0, 0, w, h)

        fx, fy = vg.ui_bottom_ratio_to_screen(*DEPLOY_CARD_RATIO)
        px, py = vg.map_ratio_to_screen(float(ax), float(ay))
        tol_x = max(6, int(RIGHTMOST_TOL_X_RATIO * vg.content_w))
        tol_y = max(6, int(RIGHTMOST_TOL_Y_RATIO * vg.content_h))
        return abs(px - fx) <= tol_x and abs(py - fy) <= tol_y

    def target_card_present(
        self,
        frame_bgr: np.ndarray | None,
        unit: str | None,
        scope_units: Iterable[str] | None = None,
    ) -> bool | None:
        """Check whether ``unit`` is still in the bottom deployment card bar.

        Returns:
          - ``True`` if the card is located;
          - ``False`` if the card bar is visible (at least one flag) and ``unit`` is absent;
          - ``None`` if the frame is missing, occluded (no cards visible), or matching errored.
        """
        name = str(unit or "").strip()
        if not name or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return None
        try:
            self.card_detector.locate_operator(frame_bgr, name, scope_units=scope_units)
            return True
        except RuntimeError:
            try:
                if not self.card_detector.operator_cards(frame_bgr):
                    return None
            except Exception:
                return None
            return False
        except Exception as exc:
            logger.warning("target_card_present failed for %s: %r", name, exc)
            return None

    def card_count(self, frame_bgr: np.ndarray | None) -> int | None:
        """Return visible deployment card count detected via flags, or None on error."""
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return None
        try:
            return len(self.card_detector.operator_cards(frame_bgr))
        except Exception:
            return None

    def wait_target_card_consumed(
        self,
        get_frame_fn: Callable[[], np.ndarray | FramePacket | None],
        unit: str,
        cards_before: int | None = None,
        timeout_s: float = 0.9,
        scope_units: Iterable[str] | None = None,
        *,
        poll_interval_s: float = 0.12,
    ) -> bool:
        """部署成败（用户 2026-12-04 定）：

        1. 看到一次这张卡不在待部署区了 → 成功（不看卡数：望部署后会多出一张棋子卡）；
        2. 还在，但进了再部署时间（暗红冷却）→ 成功（棋子这类叠卡用了一张还在）；
        3. 还在、亮着 → 接着看（朝向还没选完时卡还在栏里），到 ``timeout_s`` 还亮着判失败。
        ``cards_before`` 不再参与判断。
        """
        deadline = time.perf_counter() + max(0.0, float(timeout_s))
        while True:
            frame = _unwrap_frame(get_frame_fn())
            present = self.target_card_present(frame, unit, scope_units=scope_units)
            if present is False:
                return True
            if present is True and self._target_card_cooling(frame, unit, scope_units):
                return True
            if time.perf_counter() >= deadline:
                return False
            hybrid_sleep(poll_interval_s)

    def _target_card_cooling(
        self, frame_bgr: np.ndarray | None, unit: str, scope_units: Iterable[str] | None
    ) -> bool:
        detail_fn = getattr(self.card_detector, "locate_operator_detail", None)
        if not callable(detail_fn) or frame_bgr is None:
            return False
        try:
            detail = detail_fn(frame_bgr, unit, scope_units=scope_units)
        except Exception as exc:
            logger.warning("查卡冷却失败 %s：%r", unit, exc)
            return False
        return bool(detail and detail.get("cooling"))

    def target_tile_check(
        self,
        unit: str | None,
        ocr_name: str | None,
        card_detector: Any = None,
        *,
        deployed: Sequence[DeployedUnit] | None = None,
        target_view: tuple[float, float] | None = None,
    ) -> bool:
        """Safety check before skill/retreat to prevent acting on the wrong unit.

        - Unnamed devices (``unit`` empty) bypass strict checks (return True).
        - Summons / devices (``token_`` prefix) may share a tile with operators and
          bypass ``char_`` ownership checks (return True).
        - Regular operators (``char_``):
          * If ``ocr_name`` is available, reject if OCR identifies a ``token_`` or a
            different operator.
          * If ``deployed`` + ``target_view`` are supplied, reject if the tile is
            occupied by a different unit or if ``unit`` is not in the deployed stack.
        """
        unit_s = str(unit or "").strip()
        if not unit_s:
            return True

        det = card_detector if card_detector is not None else self._card_detector

        unit_id: str | None = None
        if det is not None:
            try:
                if hasattr(det, "is_token") and det.is_token(unit_s):
                    return True
                if hasattr(det, "get_unit_id"):
                    unit_id = det.get_unit_id(unit_s)
            except Exception:
                unit_id = None
            if unit_id and not unit_id.startswith("char_"):
                return True

        ocr_s = str(ocr_name or "").strip()
        if ocr_s:
            unit_clean = clean_name(unit_s)
            ocr_clean = clean_name(ocr_s)
            ocr_id: str | None = None
            if det is not None:
                try:
                    if hasattr(det, "is_token") and det.is_token(ocr_s):
                        logger.warning(
                            "target_tile_check mismatch: target=%s (char) but selected token=%s",
                            unit_s,
                            ocr_s,
                        )
                        return False
                    if hasattr(det, "get_unit_id"):
                        ocr_id = det.get_unit_id(ocr_s)
                except Exception:
                    ocr_id = None

            if unit_id and ocr_id:
                if unit_id != ocr_id:
                    logger.warning(
                        "target_tile_check mismatch: target=%s(%s) vs ocr=%s(%s)",
                        unit_s,
                        unit_id,
                        ocr_s,
                        ocr_id,
                    )
                    return False
            elif unit_clean != ocr_clean:
                logger.warning(
                    "target_tile_check mismatch: target=%s vs ocr=%s",
                    unit_s,
                    ocr_s,
                )
                return False

        if deployed and target_view is not None:
            same_tile = [
                rec
                for rec in deployed
                if rec.view_front is not None
                and abs(float(rec.view_front[0]) - float(target_view[0])) < 0.01
                and abs(float(rec.view_front[1]) - float(target_view[1])) < 0.01
            ]
            owners = {rec.unit for rec in same_tile if rec.unit}
            if same_tile and unit_s not in owners:
                logger.warning(
                    "target_tile_check tile %s belongs to %s, not %s",
                    target_view,
                    "/".join(sorted(owners)),
                    unit_s,
                )
                return False
            if not any(rec.unit == unit_s for rec in deployed):
                logger.warning("target_tile_check unit %s is not in deployed stack", unit_s)
                return False

        return True

    def save_deploy_fail(
        self,
        frame_bgr: np.ndarray | None,
        frame: int,
        unit: str | None,
        drop_screen: tuple[int, int],
        geom: ViewportGeometry | None,
    ) -> str | None:
        """Save a debug PNG with a red cross at ``drop_screen`` into ``app_root()/out/debug/``.

        Always copies ``frame_bgr`` before drawing (safe for read-only shared frames) and
        encodes via ``cv2.imencode`` + ``tofile`` for Unicode path compatibility on Windows.
        """
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return None
        try:
            img = frame_bgr.copy()
            h, w = int(img.shape[0]), int(img.shape[1])
            if geom is not None:
                if w == geom.content_w and h == geom.content_h:
                    x = int(drop_screen[0] - (geom.client_left + geom.content_x))
                    y = int(drop_screen[1] - (geom.client_top + geom.content_y))
                else:
                    x = int(drop_screen[0] - geom.client_left)
                    y = int(drop_screen[1] - geom.client_top)
            else:
                x, y = int(drop_screen[0]), int(drop_screen[1])

            cv2.drawMarker(
                img,
                (x, y),
                (0, 0, 255),
                markerType=cv2.MARKER_CROSS,
                markerSize=24,
                thickness=2,
            )
            out_dir = self.debug_dir
            os.makedirs(out_dir, exist_ok=True)
            safe = _sanitize_filename_token(unit)
            path = os.path.join(out_dir, f"deploy_fail_{int(frame)}_{safe}.png")
            ok, buf = cv2.imencode(".png", img)
            if not ok:
                logger.warning("Failed to encode deploy failure screenshot")
                return None
            buf.tofile(path)
            logger.info("Saved deploy failure screenshot: %s", path)
            return path
        except Exception as exc:
            logger.warning("Failed to save deploy failure screenshot: %r", exc)
            return None

    def save_card_miss(
        self,
        frame_bgr: np.ndarray | None,
        frame: int,
        unit: str | None,
    ) -> str | None:
        """Save a read-only-safe screenshot when a deployment card cannot be located."""
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return None
        try:
            out_dir = self.debug_dir
            os.makedirs(out_dir, exist_ok=True)
            safe = _sanitize_filename_token(unit)
            path = os.path.join(out_dir, f"card_miss_{int(frame)}_{safe}.png")
            ok, buf = cv2.imencode(".png", frame_bgr)
            if not ok:
                return None
            buf.tofile(path)
            logger.info("Saved card miss screenshot: %s", path)
            return path
        except Exception as exc:
            logger.debug("Failed to save card miss screenshot: %r", exc)
            return None
