"""Persistent Windows OCR service for HUD stats, cost/deploy-left, and stage text boxes.

Architecture upgrades over legacy `waa/core/ocr_name.py`:
- Single persistent daemon worker thread owning one `asyncio` event loop and one
  reused WinRT `OcrEngine` instance (eliminates per-call `asyncio.run()` overhead).
- Zero-PNG fast path via `SoftwareBitmap.create_copy_from_buffer` (BGRA8 direct buffer),
  with smooth fallback to PNG `BitmapDecoder` if unsupported.
- Dual execution modes:
  1. Background coalesced latest-frame refresh (`submit` + `latest`)
  2. On-demand synchronous recognition (`recognize_sync`) for Unit-panel conditions
     such as `hp_cur < 100` immediately after selecting an operator.
- Bottom-anchored 16:10-compatible cropping via `ViewportGeometry`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import math
import re
import threading
import time
from collections.abc import Sequence
from typing import Any

import cv2
import numpy as np

from ..domain.geometry import ViewportGeometry
from ..domain.state import OcrSnapshot

logger = logging.getLogger("waa.perception.ocr")

# Reference boxes on 1920x1080 (UI 100%)
LEFT_HUD_RATIO = (0.0, 0.25, 0.375, 0.50)
RIGHT_HUD_REF_BOX = (1536, 691, 1920, 886)  # 0.80..1.00 x, 0.64..0.82 y (bottom-anchored)

BG_CORR_THRESHOLD = 0.98
BG_CORR_THUMB_WIDTH = 160

_OCR_DIGIT_TRANS = str.maketrans(
    {
        "O": "0",
        "o": "0",
        "D": "0",
        "I": "1",
        "i": "1",
        "l": "1",
        "|": "1",
        "Z": "2",
        "z": "2",
        "S": "5",
        "s": "5",
        "B": "8",
    }
)

_BAD_NAME_KEYWORDS = (
    "攻击",
    "防御",
    "法抗",
    "阻挡",
    "生命",
    "技能",
    "特性",
    "天赋",
    "等级",
    "精英",
    "自动",
    "手动",
    "部署",
    "费用",
)
_BAD_NAME_EXACT = frozenset({"lv", "tacx", "max", "hp", "sp"})


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def fix_ocr_digits(text: str) -> str:
    """Fix common OCR look-alike characters in numeric strings (MAA `NumberOcrReplace`).

    Maps: `O/o/D -> 0`, `I/i/l/| -> 1`, `Z/z -> 2`, `S/s -> 5`, `B -> 8`.
    Leaves Chinese characters, digits, signs, and punctuation untouched.
    """
    if not text:
        return ""
    return text.translate(_OCR_DIGIT_TRANS)


def _make_corr_thumb(
    image: np.ndarray | None,
    *,
    width: int = BG_CORR_THUMB_WIDTH,
) -> np.ndarray | None:
    """Build a small grayscale thumbnail for background ROI frame-correlation caching."""
    if image is None or getattr(image, "size", 0) == 0:
        return None
    if image.ndim == 2:
        gray = image
    elif image.shape[2] == 4:
        gray = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
    else:
        gray = cv2.cvtColor(image[:, :, :3], cv2.COLOR_BGR2GRAY)
    h, w = gray.shape[:2]
    if w <= 0 or h <= 0:
        return None
    if w > width:
        target_h = max(1, int(round(h * float(width) / float(w))))
        return np.ascontiguousarray(cv2.resize(gray, (width, target_h), interpolation=cv2.INTER_AREA))
    return np.ascontiguousarray(gray)


def _roi_is_similar(
    prev_thumb: np.ndarray | None,
    curr_thumb: np.ndarray | None,
    *,
    threshold: float = BG_CORR_THRESHOLD,
) -> bool:
    """Return True when two same-shaped thumbnails correlate strictly above `threshold`.

    Explicitly guards flat/constant images because OpenCV `TM_CCOEFF_NORMED` returns
    `1.0` whenever either image has zero variance (even flat-black vs textured!).
    """
    if prev_thumb is None or curr_thumb is None:
        return False
    if prev_thumb.shape != curr_thumb.shape or prev_thumb.size == 0:
        return False
    std_prev = float(prev_thumb.std())
    std_curr = float(curr_thumb.std())
    if std_prev < 1.0 and std_curr < 1.0:
        return abs(float(prev_thumb.mean()) - float(curr_thumb.mean())) < 2.0
    if std_prev < 1.0 or std_curr < 1.0:
        return False
    score = float(cv2.matchTemplate(curr_thumb, prev_thumb, cv2.TM_CCOEFF_NORMED)[0, 0])
    return math.isfinite(score) and score > threshold


_NAME_EDGE_NOISE = re.compile(r"^[^0-9A-Za-z一-鿿]+|[^0-9A-Za-z一-鿿]+$")
_LEVEL_ONLY = re.compile(r"[A-Za-z]?v?\d+", re.IGNORECASE)


def _is_cjk(ch: str) -> bool:
    return "一" <= ch <= "鿿"


def panel_name(line: str) -> str | None:
    """左侧面板的一行字像不像干员名；像就返回去掉两头杂点后的名字，不像返回 None。

    实机（2026-12-04）Castle-3 面板读出「Castle-3」「wLV30」「法 抗 O」……以前带横杠数字的名字
    一律扔掉，又把「法抗 0」读歪成的「氵去抗O」当名字，撤退防误撤因此挡下了 Castle-3。
    - 去掉两头的标点杂点（「。。机械师」→ 机械师）；
    - 汉字名不以数字结尾：含汉字又以数字（或像数字的 O、l）结尾的，是「法抗 0」「又 30」这类数值行；
    - 不含汉字的：带 lv 的是等级行，「v90」「90」也是；其余接受（Castle-3、12F、THRM-EX）。
    """
    s = _NAME_EDGE_NOISE.sub("", _norm(line))
    if not 2 <= len(s) <= 16:
        return None
    if s.lower() in _BAD_NAME_EXACT or any(k in s for k in _BAD_NAME_KEYWORDS):
        return None
    if not all(_is_cjk(ch) or ch.isalnum() or ch in "-.·" for ch in s):
        return None
    if not any(_is_cjk(ch) or ch.isalpha() for ch in s):
        return None
    if any(_is_cjk(ch) for ch in s):
        return None if fix_ocr_digits(s)[-1].isdigit() else s
    if "lv" in s.lower() or _LEVEL_ONLY.fullmatch(s):
        return None
    return s


def parse_hud_lines(
    left_lines: Sequence[str],
    right_lines: Sequence[str],
    *,
    seq: int = 0,
    ts: float = 0.0,
) -> OcrSnapshot:
    """Pure offline parser turning OCR text lines into an immutable `OcrSnapshot`.

    Handles:
    - Unit name filtering (rejects stat labels and pure digits; preserves raw text)
    - Digit OCR error correction (`fix_ocr_digits`) for all numeric HUD fields
    - HP `cur/max` (chooses largest max value to avoid picking skill charges like `1/2`)
    - Attack / defense / resist / block integers
    - Positive and negative cost (ASCII `-`, fullwidth `－`, Unicode minus `−`,
      en/em dashes `–`/`—`, and standalone minus sign line preceding digits)
    - Remaining deployable unit count (`剩余可放置角色`)
    """
    left = [_norm(x) for x in left_lines if x]
    right = [_norm(x) for x in right_lines if x]

    name: str | None = None
    for line in left:
        name = panel_name(line)
        if name is not None:
            break

    joined_left_digits = fix_ocr_digits("".join(left))
    stats: dict[str, int | None] = {
        "attack": None,
        "defense": None,
        "resist": None,
        "block": None,
    }
    for key, label in (
        ("attack", "攻击"),
        ("defense", "防御"),
        ("resist", "法抗"),
        ("block", "阻挡"),
    ):
        m = re.search(label + r"\D{0,8}?(\d{1,5})", joined_left_digits)
        if m:
            stats[key] = int(m.group(1))

    hp_cur: int | None = None
    hp_max: int | None = None
    hp_matches = re.findall(r"(\d{1,6})/(\d{1,6})", joined_left_digits)
    if hp_matches:
        cur_s, max_s = max(hp_matches, key=lambda pair: int(pair[1]))
        hp_cur, hp_max = int(cur_s), int(max_s)

    deploy_left: int | None = None
    for line in right:
        m = re.search(r"剩余可放置(?:角色)?[：:]*(\d{1,3})", fix_ocr_digits(line))
        if m:
            deploy_left = int(m.group(1))
            break

    cost: int | None = None
    pending_minus = False
    for line in right:
        if "剩余" in line or "MAX" in line.upper():
            continue
        cleaned = re.sub(r"[−－–—]", "-", line)
        if cleaned and set(cleaned) == {"-"}:
            pending_minus = True
            continue
        fixed = fix_ocr_digits(cleaned)
        m = re.search(r"(-?)(\d{1,5})", fixed)
        if m:
            value = int(m.group(2))
            if m.group(1) or pending_minus:
                value = -value
            cost = value
            break

    return OcrSnapshot(
        seq=int(seq),
        ts=float(ts),
        name=name,
        hp_cur=hp_cur,
        hp_max=hp_max,
        attack=stats["attack"],
        defense=stats["defense"],
        resist=stats["resist"],
        block=stats["block"],
        cost=cost,
        deploy_left=deploy_left,
    )


def _content_slice_bounds(
    frame_bgr: np.ndarray,
    geom: ViewportGeometry | None,
) -> tuple[int, int, int, int, ViewportGeometry]:
    """Return `(ox, oy, cw, ch, effective_geom)` for slicing content pixels."""
    h, w = frame_bgr.shape[:2]
    if geom is None:
        return 0, 0, w, h, ViewportGeometry.from_16_9(w, h)
    if w == geom.client_w and h == geom.client_h:
        return geom.content_x, geom.content_y, geom.content_w, geom.content_h, geom
    if w == geom.content_w and h == geom.content_h:
        return 0, 0, geom.content_w, geom.content_h, geom
    return 0, 0, w, h, ViewportGeometry.from_16_9(w, h)


def crop_hud_left(
    frame_bgr: np.ndarray,
    geom: ViewportGeometry | None = None,
    *,
    upscale: float = 2.0,
) -> np.ndarray | None:
    """Crop the left operator stat panel and optionally upscale 2x for OCR."""
    if frame_bgr is None or frame_bgr.size == 0:
        return None
    fh, fw = frame_bgr.shape[:2]
    ox, oy, cw, ch, _ = _content_slice_bounds(frame_bgr, geom)
    l_r, t_r, r_r, b_r = LEFT_HUD_RATIO
    x0 = max(0, min(fw - 1, ox + int(cw * l_r)))
    y0 = max(0, min(fh - 1, oy + int(ch * t_r)))
    x1 = max(x0 + 1, min(fw, ox + int(cw * r_r)))
    y1 = max(y0 + 1, min(fh, oy + int(ch * b_r)))
    patch = frame_bgr[y0:y1, x0:x1]
    if patch.size == 0:
        return None
    if upscale > 1.0:
        return cv2.resize(patch, None, fx=upscale, fy=upscale, interpolation=cv2.INTER_CUBIC)
    return np.ascontiguousarray(patch)


def crop_hud_right(
    frame_bgr: np.ndarray,
    geom: ViewportGeometry | None = None,
    *,
    upscale: float = 2.0,
) -> np.ndarray | None:
    """Crop bottom-anchored right cost / deploy-left area (16:9 & 16:10 compatible)."""
    if frame_bgr is None or frame_bgr.size == 0:
        return None
    fh, fw = frame_bgr.shape[:2]
    ox, oy, _cw, _ch, eff_geom = _content_slice_bounds(frame_bgr, geom)
    bx0, by0, bx1, by1 = eff_geom.ui_bottom_box_ref_to_content(*RIGHT_HUD_REF_BOX)
    x0 = max(0, min(fw - 1, ox + bx0))
    y0 = max(0, min(fh - 1, oy + by0))
    x1 = max(x0 + 1, min(fw, ox + bx1))
    y1 = max(y0 + 1, min(fh, oy + by1))
    patch = frame_bgr[y0:y1, x0:x1]
    if patch.size == 0:
        return None
    if upscale > 1.0:
        return cv2.resize(patch, None, fx=upscale, fy=upscale, interpolation=cv2.INTER_CUBIC)
    return np.ascontiguousarray(patch)


def _to_bgra(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        return np.ascontiguousarray(cv2.cvtColor(image, cv2.COLOR_GRAY2BGRA))
    if image.shape[2] == 4:
        return np.ascontiguousarray(image)
    return np.ascontiguousarray(cv2.cvtColor(image[:, :, :3], cv2.COLOR_BGR2BGRA))


class OcrService:
    """Persistent WinRT OCR service with single worker thread, event loop, and reused engine."""

    def __init__(
        self,
        *,
        language_tag: str = "zh-Hans-CN",
        bg_corr_threshold: float = BG_CORR_THRESHOLD,
        bg_corr_thumb_width: int = BG_CORR_THUMB_WIDTH,
    ) -> None:
        self._language_tag = language_tag
        self._bg_corr_threshold = float(bg_corr_threshold)
        self._bg_corr_thumb_width = max(16, int(bg_corr_thumb_width))
        self._start_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._loop_ready = threading.Event()
        self._closed = False

        self._engine: Any = None
        self._engine_initialized = False
        self._buffer_fast_path_ok = True
        # 后台识字和临时识字共用一个引擎，WinRT 不许同时跑两个 RecognizeAsync：在 worker 循环里排队
        self._engine_lock: asyncio.Lock | None = None
        self._engine_lock_loop: asyncio.AbstractEventLoop | None = None

        self._bg_lock = threading.Lock()
        self._pending_bg: tuple[np.ndarray | None, np.ndarray | None] | None = None
        self._bg_scheduled = False
        self._seq = 0
        self._latest = OcrSnapshot()

        # Background per-side frame-correlation cache (only used by submit/_drain_bg_async)
        self._bg_prev_left_thumb: np.ndarray | None = None
        self._bg_prev_left_lines: list[str] = []
        self._bg_prev_right_thumb: np.ndarray | None = None
        self._bg_prev_right_lines: list[str] = []

    # ---- Worker Thread & Event Loop Lifecycle ----
    def _ensure_worker(self) -> asyncio.AbstractEventLoop:
        if self._closed:
            raise RuntimeError("OcrService is closed")
        if self._loop is not None and self._thread is not None and self._thread.is_alive():
            return self._loop
        with self._start_lock:
            if self._closed:
                raise RuntimeError("OcrService is closed")
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            self._loop_ready.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="waa-ocr-worker",
                daemon=True,
            )
            self._thread.start()
        if not self._loop_ready.wait(timeout=3.0) or self._loop is None:
            raise RuntimeError("Failed to start OCR worker event loop")
        return self._loop

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()

    def close(self) -> None:
        """Stop the persistent OCR worker thread cleanly."""
        with self._start_lock:
            self._closed = True
            loop = self._loop
            thread = self._thread
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._loop = None
        self._thread = None
        self._engine = None
        self._engine_initialized = False
        self._bg_prev_left_thumb = None
        self._bg_prev_left_lines = []
        self._bg_prev_right_thumb = None
        self._bg_prev_right_lines = []

    # ---- WinRT Engine & Bitmap Helpers (called only inside worker loop) ----
    def _get_engine(self) -> Any:
        if self._engine_initialized:
            return self._engine
        self._engine_initialized = True
        try:
            from winrt.windows.globalization import Language
            from winrt.windows.media.ocr import OcrEngine

            self._engine = (
                OcrEngine.try_create_from_language(Language(self._language_tag))
                or OcrEngine.try_create_from_user_profile_languages()
            )
            if self._engine is None:
                logger.warning("Windows OcrEngine unavailable for language %s", self._language_tag)
        except Exception as exc:
            logger.warning("Failed to initialize Windows OcrEngine: %r", exc)
            self._engine = None
        return self._engine

    async def _bgr_to_bitmap(self, bgr: np.ndarray) -> Any:
        """Convert BGR/BGRA/gray ndarray to WinRT SoftwareBitmap.

        Uses zero-PNG `SoftwareBitmap.create_copy_from_buffer` first, and falls back
        to PNG `BitmapDecoder` if the fast path is unsupported in the environment.
        """
        if self._buffer_fast_path_ok:
            try:
                from winrt.windows.graphics.imaging import (
                    BitmapAlphaMode,
                    BitmapPixelFormat,
                    SoftwareBitmap,
                )
                from winrt.windows.storage.streams import DataWriter

                bgra = _to_bgra(bgr)
                h, w = bgra.shape[:2]
                writer = DataWriter()
                writer.write_bytes(bgra.tobytes())
                ibuf = writer.detach_buffer()
                try:
                    return SoftwareBitmap.create_copy_from_buffer(
                        ibuf, BitmapPixelFormat.BGRA8, w, h, BitmapAlphaMode.IGNORE
                    )
                except TypeError:
                    return SoftwareBitmap.create_copy_from_buffer(
                        ibuf, BitmapPixelFormat.BGRA8, w, h
                    )
            except Exception as exc:
                logger.info("SoftwareBitmap fast path unavailable, falling back to PNG decoder: %r", exc)
                self._buffer_fast_path_ok = False

        # Fallback: PNG encoding + BitmapDecoder
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

        ok, encoded = cv2.imencode(".png", bgr)
        if not ok:
            raise RuntimeError("cv2.imencode('.png') failed")
        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(encoded.tobytes())
        await writer.store_async()
        await writer.flush_async()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        return await decoder.get_software_bitmap_async()

    async def _engine_recognize(self, engine: Any, bitmap: Any) -> Any:
        loop = asyncio.get_running_loop()
        if self._engine_lock is None or self._engine_lock_loop is not loop:
            # 锁只能在建它的循环里用；万一起了第二个 worker 循环，就给它自己一把
            self._engine_lock, self._engine_lock_loop = asyncio.Lock(), loop
        async with self._engine_lock:
            return await engine.recognize_async(bitmap)

    async def _recognize_lines_async(self, bgr: np.ndarray | None) -> list[str]:
        if bgr is None or getattr(bgr, "size", 0) == 0:
            return []
        engine = self._get_engine()
        if engine is None:
            return []
        bitmap = await self._bgr_to_bitmap(bgr)
        try:
            result = await self._engine_recognize(engine, bitmap)
            return [line.text or "" for line in result.lines]
        finally:
            try:
                bitmap.close()
            except Exception:
                pass

    async def _recognize_boxes_async(
        self,
        bgr: np.ndarray,
        offset_x: int,
        offset_y: int,
    ) -> list[dict[str, Any]]:
        if bgr is None or getattr(bgr, "size", 0) == 0:
            return []
        engine = self._get_engine()
        if engine is None:
            return []
        bitmap = await self._bgr_to_bitmap(bgr)
        try:
            result = await self._engine_recognize(engine, bitmap)
            out: list[dict[str, Any]] = []
            for line in result.lines:
                words: list[dict[str, Any]] = []
                boxes: list[tuple[float, float, float, float]] = []
                for word in line.words:
                    r = word.bounding_rect
                    boxes.append((r.x, r.y, r.width, r.height))
                    words.append(
                        {
                            "text": word.text or "",
                            "x": int(r.x) + offset_x,
                            "y": int(r.y) + offset_y,
                            "w": int(r.width),
                            "h": int(r.height),
                        }
                    )
                if not boxes:
                    continue
                left = min(b[0] for b in boxes)
                top = min(b[1] for b in boxes)
                right = max(b[0] + b[2] for b in boxes)
                bottom = max(b[1] + b[3] for b in boxes)
                out.append(
                    {
                        "text": line.text or "",
                        "x": int(left) + offset_x,
                        "y": int(top) + offset_y,
                        "w": int(right - left),
                        "h": int(bottom - top),
                        "words": words,
                    }
                )
            return out
        finally:
            try:
                bitmap.close()
            except Exception:
                pass

    # ---- Mode 1: Background Latest-Frame Refresh ----
    def submit(
        self,
        frame_bgr: np.ndarray,
        geom: ViewportGeometry | None = None,
    ) -> None:
        """Non-blocking background OCR submission (coalesces to latest frame)."""
        if self._closed or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return
        try:
            left_crop = crop_hud_left(frame_bgr, geom=geom)
            right_crop = crop_hud_right(frame_bgr, geom=geom)
            loop = self._ensure_worker()
            schedule = False
            with self._bg_lock:
                self._pending_bg = (left_crop, right_crop)
                if not self._bg_scheduled:
                    self._bg_scheduled = True
                    schedule = True
            if schedule:
                loop.call_soon_threadsafe(self._start_bg_drain)
        except Exception as exc:
            logger.debug("OCR submit failed (ignored): %r", exc)

    def _start_bg_drain(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.create_task(self._drain_bg_async())

    async def _drain_bg_async(self) -> None:
        while not self._closed:
            with self._bg_lock:
                item = self._pending_bg
                self._pending_bg = None
                if item is None:
                    self._bg_scheduled = False
                    return
            left_crop, right_crop = item
            try:
                if left_crop is None:
                    left_lines: list[str] = []
                    self._bg_prev_left_thumb = None
                    self._bg_prev_left_lines = []
                else:
                    left_thumb = _make_corr_thumb(left_crop, width=self._bg_corr_thumb_width)
                    if _roi_is_similar(
                        self._bg_prev_left_thumb,
                        left_thumb,
                        threshold=self._bg_corr_threshold,
                    ):
                        left_lines = list(self._bg_prev_left_lines)
                    else:
                        left_lines = await self._recognize_lines_async(left_crop)
                        self._bg_prev_left_thumb = left_thumb
                        self._bg_prev_left_lines = list(left_lines)

                if right_crop is None:
                    right_lines: list[str] = []
                    self._bg_prev_right_thumb = None
                    self._bg_prev_right_lines = []
                else:
                    right_thumb = _make_corr_thumb(right_crop, width=self._bg_corr_thumb_width)
                    if _roi_is_similar(
                        self._bg_prev_right_thumb,
                        right_thumb,
                        threshold=self._bg_corr_threshold,
                    ):
                        right_lines = list(self._bg_prev_right_lines)
                    else:
                        right_lines = await self._recognize_lines_async(right_crop)
                        self._bg_prev_right_thumb = right_thumb
                        self._bg_prev_right_lines = list(right_lines)

                with self._bg_lock:
                    self._seq += 1
                    seq = self._seq
                snap = parse_hud_lines(left_lines, right_lines, seq=seq, ts=time.monotonic())
                with self._bg_lock:
                    self._latest = snap
            except Exception as exc:
                logger.debug("Background HUD OCR failed: %r", exc)

    def latest(self) -> OcrSnapshot:
        """Return the most recent immutable `OcrSnapshot`."""
        with self._bg_lock:
            return self._latest

    # ---- Mode 2: On-Demand Synchronous Recognition ----
    def recognize_sync(
        self,
        frame_bgr: np.ndarray,
        region: str = "both",
        geom: ViewportGeometry | None = None,
        timeout: float = 1.0,
    ) -> OcrSnapshot:
        """Synchronously OCR left panel, right cost area, or both within `timeout` seconds.

        Always bypasses the background frame-correlation cache to guarantee fresh ground
        truth for Unit-panel conditions (e.g. `hp_cur < 100`) and retreat verification.
        """
        if self._closed or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return OcrSnapshot(ts=time.monotonic())
        reg = (region or "both").strip().lower()
        if reg not in ("left", "right", "both"):
            raise ValueError(f"Invalid OCR region: {region!r} (expected 'left', 'right', or 'both')")

        left_crop = crop_hud_left(frame_bgr, geom=geom) if reg in ("left", "both") else None
        right_crop = crop_hud_right(frame_bgr, geom=geom) if reg in ("right", "both") else None

        async def _task() -> OcrSnapshot:
            left_lines = await self._recognize_lines_async(left_crop) if left_crop is not None else []
            right_lines = await self._recognize_lines_async(right_crop) if right_crop is not None else []
            with self._bg_lock:
                self._seq += 1
                seq = self._seq
            snap = parse_hud_lines(left_lines, right_lines, seq=seq, ts=time.monotonic())
            if reg == "both":
                with self._bg_lock:
                    self._latest = snap
            return snap

        try:
            loop = self._ensure_worker()
            fut = asyncio.run_coroutine_threadsafe(_task(), loop)
            return fut.result(timeout=max(0.05, float(timeout)))
        except concurrent.futures.TimeoutError:
            logger.warning("recognize_sync(region=%s) timed out after %.2fs", reg, timeout)
            return OcrSnapshot(ts=time.monotonic())
        except Exception as exc:
            logger.warning("recognize_sync(region=%s) failed: %r", reg, exc)
            return OcrSnapshot(ts=time.monotonic())

    # ---- Mode 3: Text Boxes (Start Operation button fallback) ----
    def ocr_text_boxes(
        self,
        frame_bgr: np.ndarray,
        roi: tuple[int, int, int, int] | None = None,
        *,
        timeout: float = 2.0,
    ) -> list[dict[str, Any]]:
        """OCR `frame_bgr` (or `(x0, y0, rw, rh)` ROI) and return lines with pixel bounding boxes."""
        if self._closed or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return []
        x0 = y0 = 0
        patch = frame_bgr
        if roi is not None:
            rx0, ry0, rw, rh = (int(v) for v in roi)
            fh, fw = frame_bgr.shape[:2]
            x0 = max(0, min(fw - 1, rx0))
            y0 = max(0, min(fh - 1, ry0))
            x1 = max(x0 + 1, min(fw, x0 + max(1, rw)))
            y1 = max(y0 + 1, min(fh, y0 + max(1, rh)))
            patch = np.ascontiguousarray(frame_bgr[y0:y1, x0:x1])
        else:
            patch = np.ascontiguousarray(frame_bgr)
        if patch.size == 0:
            return []

        try:
            loop = self._ensure_worker()
            fut = asyncio.run_coroutine_threadsafe(
                self._recognize_boxes_async(patch, x0, y0), loop
            )
            return fut.result(timeout=max(0.05, float(timeout)))
        except Exception as exc:
            logger.debug("ocr_text_boxes failed: %r", exc)
            return []


_default_ocr_lock = threading.Lock()
_default_ocr_service: OcrService | None = None


def ocr_text_boxes(
    frame_bgr: np.ndarray,
    roi: tuple[int, int, int, int] | None = None,
    *,
    timeout: float = 2.0,
) -> list[dict[str, Any]]:
    """Module-level convenience wrapper backed by a lazily created singleton `OcrService`."""
    global _default_ocr_service
    with _default_ocr_lock:
        if _default_ocr_service is None or _default_ocr_service._closed:
            _default_ocr_service = OcrService()
        svc = _default_ocr_service
    return svc.ocr_text_boxes(frame_bgr, roi=roi, timeout=timeout)
