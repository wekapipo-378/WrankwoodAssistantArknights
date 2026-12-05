"""Single-instance WGC capture bus with two-tier distribution channels.

Channel A (`RoiTick` bounded ordered queues per subscriber):
    Tiny read-only uint8 ROI patches (<40KB total) extracted per arriving frame and
    fanned out in arrival order to clocks and HUD consumers without ever blocking WGC.

Channel B (`FramePacket` atomic single-slot `latest()`):
    Full cropped BGR content frame published with `bgr.setflags(write=False)` so no
    downstream consumer can mutate shared image memory in-place.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from types import TracebackType

import cv2
import numpy as np

from waa.domain.geometry import ViewportGeometry
from waa.domain.state import FramePacket, RoiTick

from .window import (
    client_offset,
    client_rect,
    detect_content_rect,
    refresh_client_origin,
)

logger = logging.getLogger(__name__)

# WGC timespan unit: 100 nanoseconds -> seconds
TIMESPAN_UNIT_S = 1e-7

# 1920x1080 reference ROI boxes (x0, y0, x1, y1)
PAUSE_ROI_REF: tuple[int, int, int, int] = (1770, 40, 1860, 120)
SPEED_ROI_REF: tuple[int, int, int, int] = (1600, 20, 1700, 125)
SPEED_WHITE_ROI_REF: tuple[int, int, int, int] = (1622, 77, 1691, 94)
BAR_STRIP_ROI_REF: tuple[int, int, int, int] = (1725, 809, 1920, 819)
SIGN_ROI_REF: tuple[int, int, int, int] = (1790, 768, 1875, 779)
COST_ICON_ROI_REF: tuple[int, int, int, int] = (1745, 750, 1795, 800)  # 费用图标「C」菱形

# Target (width, height) in OpenCV convention; numpy shapes are (height, width)
PAUSE_ROI_SIZE: tuple[int, int] = (
    PAUSE_ROI_REF[2] - PAUSE_ROI_REF[0],
    PAUSE_ROI_REF[3] - PAUSE_ROI_REF[1],
)  # (90, 80) -> ndarray (80, 90)
SPEED_ROI_SIZE: tuple[int, int] = (
    SPEED_ROI_REF[2] - SPEED_ROI_REF[0],
    SPEED_ROI_REF[3] - SPEED_ROI_REF[1],
)  # (100, 105) -> ndarray (105, 100)
BAR_STRIP_SIZE: tuple[int, int] = (
    BAR_STRIP_ROI_REF[2] - BAR_STRIP_ROI_REF[0],
    BAR_STRIP_ROI_REF[3] - BAR_STRIP_ROI_REF[1],
)  # (195, 10) -> ndarray (10, 195)
SIGN_ROI_SIZE: tuple[int, int] = (
    SIGN_ROI_REF[2] - SIGN_ROI_REF[0],
    SIGN_ROI_REF[3] - SIGN_ROI_REF[1],
)  # (85, 11) -> ndarray (11, 85)

SPEED_WHITE_MIN = 245

# Enforce Red Line 2: at most one active WindowsCapture session per window handle.
_active_wgc_lock = threading.Lock()
_active_wgc_hwnds: set[int] = set()


def _to_gray(patch: np.ndarray) -> np.ndarray:
    if patch.ndim == 2:
        return patch
    if patch.shape[2] == 4:
        return cv2.cvtColor(patch, cv2.COLOR_BGRA2GRAY)
    return cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)


def _clamp_box(
    box: tuple[int, int, int, int],
    img_w: int,
    img_h: int,
) -> tuple[int, int, int, int]:
    if img_w <= 0 or img_h <= 0:
        return (0, 0, 0, 0)
    x0, y0, x1, y1 = box
    x0 = max(0, min(img_w - 1, int(x0)))
    y0 = max(0, min(img_h - 1, int(y0)))
    x1 = max(x0 + 1, min(img_w, int(x1)))
    y1 = max(y0 + 1, min(img_h, int(y1)))
    return x0, y0, x1, y1


def _extract_gray_roi(
    img: np.ndarray,
    box: tuple[int, int, int, int],
    target_wh: tuple[int, int],
) -> np.ndarray:
    """Slice ``box`` from ``img``, convert to uint8 grayscale, normalize to ``target_wh``.

    The returned array always owns its own small contiguous buffer (never holds a view
    into the full-frame buffer) and is marked read-only.
    """
    tw, th = target_wh
    if img.size == 0 or img.shape[0] <= 0 or img.shape[1] <= 0:
        out = np.zeros((th, tw), dtype=np.uint8)
        out.setflags(write=False)
        return out

    h, w = int(img.shape[0]), int(img.shape[1])
    x0, y0, x1, y1 = _clamp_box(box, w, h)
    patch = img[y0:y1, x0:x1]
    if patch.size == 0:
        out = np.zeros((th, tw), dtype=np.uint8)
        out.setflags(write=False)
        return out

    gray = _to_gray(patch)
    if gray.shape[1] != tw or gray.shape[0] != th:
        interp = (
            cv2.INTER_AREA
            if gray.shape[1] >= tw and gray.shape[0] >= th
            else cv2.INTER_LINEAR
        )
        out = cv2.resize(gray, (tw, th), interpolation=interp)
    elif gray.base is not None or not gray.flags.c_contiguous:
        out = np.ascontiguousarray(gray).copy()
    else:
        out = gray

    if out.dtype != np.uint8:
        out = out.astype(np.uint8, copy=False)
    if out.base is not None:
        out = out.copy()
    out.setflags(write=False)
    return out


def cost_icon_white(gray: np.ndarray | None) -> int | None:
    """费用图标区的白度：90 分位灰度（菱形白色约占三成）。平常 255，选方向调暗时约 155。"""
    if gray is None or getattr(gray, "size", 0) == 0:
        return None
    return int(np.percentile(gray, 90))


def extract_roi_tick(
    bgr: np.ndarray,
    seq: int,
    timespan_s: float,
    mono_s: float,
    geom: ViewportGeometry,
) -> RoiTick:
    """Extract all compact read-only HUD/clock ROIs from a content BGR frame.

    Pure function suitable for both the live WGC hot path and offline unit tests/replay.
    Top-anchored controls (`pause_roi`, `speed_roi`, `speed_white`) map via
    ``geom.ui_top_box_ref_to_content``; bottom-anchored cost elements (`bar_strip`,
    `sign_roi`) map via ``geom.ui_bottom_box_ref_to_content``.
    """
    pause_box = geom.ui_top_box_ref_to_content(*PAUSE_ROI_REF)
    speed_box = geom.ui_top_box_ref_to_content(*SPEED_ROI_REF)
    white_box = geom.ui_top_box_ref_to_content(*SPEED_WHITE_ROI_REF)
    bar_box = geom.ui_bottom_box_ref_to_content(*BAR_STRIP_ROI_REF)
    sign_box = geom.ui_bottom_box_ref_to_content(*SIGN_ROI_REF)
    icon_box = geom.ui_bottom_box_ref_to_content(*COST_ICON_ROI_REF)

    pause_roi = _extract_gray_roi(bgr, pause_box, PAUSE_ROI_SIZE)
    speed_roi = _extract_gray_roi(bgr, speed_box, SPEED_ROI_SIZE)
    bar_strip = _extract_gray_roi(bgr, bar_box, BAR_STRIP_SIZE)
    sign_roi = _extract_gray_roi(bgr, sign_box, SIGN_ROI_SIZE)

    speed_white = False
    speed_peak: int | None = None
    icon_white: int | None = None
    if bgr.size > 0 and bgr.shape[0] > 0 and bgr.shape[1] > 0:
        ix0, iy0, ix1, iy1 = _clamp_box(icon_box, int(bgr.shape[1]), int(bgr.shape[0]))
        ipatch = bgr[iy0:iy1, ix0:ix1]
        if ipatch.size > 0:
            icon_white = cost_icon_white(_to_gray(ipatch))
        wx0, wy0, wx1, wy1 = _clamp_box(white_box, int(bgr.shape[1]), int(bgr.shape[0]))
        wpatch = bgr[wy0:wy1, wx0:wx1]
        if wpatch.size > 0:
            wgray = _to_gray(wpatch)
            speed_white = bool(np.any(wgray >= SPEED_WHITE_MIN))
            speed_peak = int(wgray.max())

    return RoiTick(
        seq=int(seq),
        timespan_s=float(timespan_s),
        mono_s=float(mono_s),
        geom=geom,
        pause_roi=pause_roi,
        speed_roi=speed_roi,
        bar_strip=bar_strip,
        sign_roi=sign_roi,
        speed_white=speed_white,
        speed_peak=speed_peak,
        cost_icon_white=icon_white,
    )


def _enqueue_drop_oldest(q: queue.Queue[RoiTick], tick: RoiTick) -> None:
    """Non-blocking bounded enqueue: if full, evict oldest item and insert ``tick``."""
    try:
        q.put_nowait(tick)
        return
    except queue.Full:
        pass
    try:
        q.get_nowait()
    except queue.Empty:
        pass
    try:
        q.put_nowait(tick)
    except queue.Full:
        pass


class CaptureBus:
    """Global single-source WGC capture bus with two-tier distribution channels.

    Can operate either live against a Windows ``hwnd`` (via ``start()`` / ``stop()``)
    or offline via ``feed_frame()`` for deterministic tests and recorded playback.
    """

    def __init__(
        self,
        hwnd: int = 0,
        *,
        min_interval_ms: int | None = 1,
    ) -> None:
        self.hwnd = int(hwnd)
        self.min_interval_ms = min_interval_ms

        self._lock = threading.Lock()
        self._sub_lock = threading.Lock()
        self._subscribers: list[queue.Queue[RoiTick]] = []

        self._latest: FramePacket | None = None
        self._seq: int = 0
        self._geom: ViewportGeometry | None = None

        self._in_battle: bool = False
        self._buf_size: tuple[int, int] | None = None
        self._client_offset: tuple[int, int] = (0, 0)
        self._client_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._content_rect: tuple[int, int, int, int] | None = None
        self._detect_content_needed: bool = True
        self._wgc_frames: int = 0
        self._use_perf_clock: bool = False

        self._stop = threading.Event()
        self._first_frame = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: str | None = None
        self._closed: bool = False

    @property
    def running(self) -> bool:
        return (
            not self._stop.is_set()
            and self._thread is not None
            and self._thread.is_alive()
        )

    @property
    def in_battle(self) -> bool:
        return self._in_battle

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def closed(self) -> bool:
        return self._closed

    def set_in_battle(self, in_battle: bool) -> None:
        """Toggle battle-mode hot-path optimization.

        During active battle (`True`), periodic black-bar scanning is suppressed and
        `detect_content_rect` only runs if the WGC buffer dimensions actually change.
        Leaving battle (`False`) re-arms black-bar detection for lobby/mode changes.
        """
        flag = bool(in_battle)
        with self._lock:
            was_in_battle = self._in_battle
            self._in_battle = flag
            if not flag and was_in_battle:
                self._detect_content_needed = True

    def subscribe_ticks(self, maxsize: int = 256) -> queue.Queue[RoiTick]:
        """Register an independent bounded FIFO queue for Channel A ``RoiTick`` events."""
        cap = max(1, int(maxsize))
        q: queue.Queue[RoiTick] = queue.Queue(maxsize=cap)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe_ticks(self, q: queue.Queue[RoiTick]) -> None:
        """Remove a previously subscribed Channel A queue (idempotent)."""
        with self._sub_lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def latest(self) -> FramePacket | None:
        """Return the most recent immutable ``FramePacket`` (Channel B), or ``None``."""
        with self._lock:
            return self._latest

    def latest_seq(self) -> int:
        """Return the monotonically increasing sequence number of the latest frame."""
        with self._lock:
            return self._seq

    def geometry(self) -> ViewportGeometry | None:
        """Return the latest ``ViewportGeometry`` snapshot, or ``None`` before first frame."""
        with self._lock:
            return self._geom

    def refresh_geometry(self) -> ViewportGeometry | None:
        """Refresh client screen origin for the bound window after dragging."""
        if self.hwnd <= 0:
            return self.geometry()
        with self._lock:
            geom = self._geom
        if geom is None:
            return None
        try:
            updated = refresh_client_origin(self.hwnd, geom)
        except Exception:
            logger.debug("refresh_client_origin failed for hwnd=%s", self.hwnd, exc_info=True)
            return geom
        with self._lock:
            self._geom = updated
            if self._latest is not None and self._latest.geom == geom:
                self._latest = FramePacket(
                    seq=self._latest.seq,
                    timespan_s=self._latest.timespan_s,
                    mono_s=self._latest.mono_s,
                    bgr=self._latest.bgr,
                    geom=updated,
                )
        return updated

    def _publish_readonly_frame(
        self,
        cropped_ro: np.ndarray,
        timespan_s: float,
        mono_s: float,
        geom: ViewportGeometry,
    ) -> FramePacket:
        """Publish a read-only content BGR frame to both Channel B and Channel A."""
        with self._lock:
            self._seq += 1
            seq = self._seq

        tick = extract_roi_tick(
            cropped_ro,
            seq=seq,
            timespan_s=timespan_s,
            mono_s=mono_s,
            geom=geom,
        )
        packet = FramePacket(
            seq=seq,
            timespan_s=timespan_s,
            mono_s=mono_s,
            bgr=cropped_ro,
            geom=geom,
        )

        with self._lock:
            self._latest = packet
            self._geom = geom

        with self._sub_lock:
            subs = tuple(self._subscribers)
        for q in subs:
            _enqueue_drop_oldest(q, tick)

        self._first_frame.set()
        return packet

    def feed_frame(
        self,
        bgr: np.ndarray,
        timespan_s: float = 0.0,
        geom: ViewportGeometry | None = None,
        *,
        mono_s: float | None = None,
        detect_letterbox: bool = False,
    ) -> FramePacket:
        """Inject a BGR frame offline through the exact same two-tier pipeline as live WGC.

        - When ``timespan_s <= 0``, falls back to ``mono_s`` (`time.perf_counter()`).
        - Copies and freezes the frame with ``setflags(write=False)`` before publishing.
        """
        if bgr is None or bgr.size == 0:
            raise ValueError("feed_frame requires a non-empty image array")

        raw = bgr[:, :, :3] if (bgr.ndim == 3 and bgr.shape[2] == 4) else bgr
        h, w = int(raw.shape[0]), int(raw.shape[1])

        if geom is None:
            if detect_letterbox:
                cx, cy, cw, ch = detect_content_rect(raw)
                content = raw[cy : cy + ch, cx : cx + cw]
                resolved_geom = ViewportGeometry(
                    client_left=0,
                    client_top=0,
                    client_w=w,
                    client_h=h,
                    content_x=cx,
                    content_y=cy,
                    content_w=cw,
                    content_h=ch,
                )
            else:
                content = raw
                resolved_geom = ViewportGeometry(
                    client_left=0,
                    client_top=0,
                    client_w=w,
                    client_h=h,
                    content_x=0,
                    content_y=0,
                    content_w=w,
                    content_h=h,
                )
        else:
            resolved_geom = geom
            if (
                w == geom.client_w
                and h == geom.client_h
                and (geom.content_w != geom.client_w or geom.content_h != geom.client_h)
            ):
                cx = max(0, min(geom.content_x, w - 1))
                cy = max(0, min(geom.content_y, h - 1))
                cw = max(1, min(geom.content_w, w - cx))
                ch = max(1, min(geom.content_h, h - cy))
                content = raw[cy : cy + ch, cx : cx + cw]
            else:
                content = raw

        frozen = np.ascontiguousarray(content).copy()
        frozen.setflags(write=False)

        now_mono = time.perf_counter() if mono_s is None else float(mono_s)
        ts = float(timespan_s) if timespan_s > 0.0 else now_mono
        return self._publish_readonly_frame(frozen, ts, now_mono, resolved_geom)

    def start(self, timeout: float = 3.0) -> None:
        """Start the single WGC capture thread and wait for the first frame."""
        if self.hwnd <= 0:
            raise ValueError("CaptureBus.start() requires a valid positive hwnd")

        with _active_wgc_lock:
            if self.hwnd in _active_wgc_hwnds:
                raise RuntimeError(
                    f"Another CaptureBus is already capturing hwnd={self.hwnd} "
                    "(only one WindowsCapture instance per window is permitted)"
                )
            _active_wgc_hwnds.add(self.hwnd)

        try:
            self._stop.clear()
            self._first_frame.clear()
            self._error = None
            self._closed = False
            self._buf_size = None
            self._detect_content_needed = True
            self._wgc_frames = 0
            self._use_perf_clock = False

            self._refresh_wgc_client_metrics()

            t = threading.Thread(
                target=self._run,
                name="waa-capture-bus",
                daemon=True,
            )
            self._thread = t
            t.start()
        except Exception:
            with _active_wgc_lock:
                _active_wgc_hwnds.discard(self.hwnd)
            raise

        self._first_frame.wait(timeout=max(0.0, float(timeout)))
        if self._error is not None:
            self.stop(timeout=0.5)
            raise RuntimeError(f"WGC capture failed: {self._error}")
        if self.latest() is None:
            self.stop(timeout=0.5)
            raise TimeoutError(f"WGC capture did not produce a first frame within {timeout:.2f}s")

    def stop(self, timeout: float = 1.0) -> None:
        """Signal the WGC capture thread to stop."""
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=max(0.0, float(timeout)))
        self._thread = None

    def __enter__(self) -> CaptureBus:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()

    def _refresh_wgc_client_metrics(self) -> bool:
        """Query client offset and rect from Win32. Returns True if geometry changed."""
        try:
            ox, oy = client_offset(self.hwnd)
            cl, ct, cw, ch = client_rect(self.hwnd)
        except Exception:
            logger.debug("Failed to query Win32 geometry for hwnd=%s", self.hwnd, exc_info=True)
            return False

        old_size = (self._client_rect[2], self._client_rect[3])
        changed = (ox, oy) != self._client_offset or (cl, ct, cw, ch) != self._client_rect
        self._client_offset = (ox, oy)
        self._client_rect = (cl, ct, cw, ch)
        if (cw, ch) != old_size or self._content_rect is None:
            self._content_rect = (0, 0, cw, ch)
            self._detect_content_needed = True
        return changed

    def _handle_wgc_frame(self, buf: np.ndarray, raw_timespan: object) -> None:
        """Process a single BGRA WGC buffer into Channel A and Channel B."""
        if buf is None or buf.size == 0 or buf.ndim < 3:
            return

        buf_h, buf_w = int(buf.shape[0]), int(buf.shape[1])
        if buf_w <= 0 or buf_h <= 0:
            return

        self._wgc_frames += 1
        size = (buf_w, buf_h)
        if size != self._buf_size:
            self._buf_size = size
            self._refresh_wgc_client_metrics()
            self._detect_content_needed = True
        elif not self._in_battle and self._wgc_frames % 60 == 0:
            self._refresh_wgc_client_metrics()
            self._detect_content_needed = True

        ox, oy = self._client_offset
        cl, ct, cw, ch = self._client_rect
        if cw <= 0 or ch <= 0:
            cw, ch = buf_w, buf_h
            ox, oy = 0, 0

        x0 = max(0, min(ox, buf_w - 1))
        y0 = max(0, min(oy, buf_h - 1))
        x1 = min(buf_w, x0 + cw)
        y1 = min(buf_h, y0 + ch)
        if x1 <= x0 or y1 <= y0:
            return

        client_bgr = buf[y0:y1, x0:x1, :3]
        actual_ch, actual_cw = int(client_bgr.shape[0]), int(client_bgr.shape[1])

        if self._detect_content_needed or self._content_rect is None:
            self._content_rect = detect_content_rect(np.ascontiguousarray(client_bgr))
            self._detect_content_needed = False

        cx, cy, rw, rh = self._content_rect
        cx = max(0, min(cx, actual_cw - 1))
        cy = max(0, min(cy, actual_ch - 1))
        rw = max(1, min(rw, actual_cw - cx))
        rh = max(1, min(rh, actual_ch - cy))

        cropped = np.ascontiguousarray(client_bgr[cy : cy + rh, cx : cx + rw]).copy()
        cropped.setflags(write=False)

        mono_s = time.perf_counter()
        try:
            ts = float(raw_timespan) * TIMESPAN_UNIT_S
        except Exception:
            ts = 0.0
        if ts <= 0.0:
            if not self._use_perf_clock:
                self._use_perf_clock = True
                logger.warning("WGC frame timespan <= 0; degrading to perf_counter()")
            ts = mono_s
        elif self._use_perf_clock:
            ts = mono_s

        geom = ViewportGeometry(
            client_left=cl,
            client_top=ct,
            client_w=actual_cw,
            client_h=actual_ch,
            content_x=cx,
            content_y=cy,
            content_w=rw,
            content_h=rh,
        )
        self._publish_readonly_frame(cropped, ts, mono_s, geom)

    def _run(self) -> None:
        try:
            from windows_capture import WindowsCapture

            capture = WindowsCapture(
                window_hwnd=self.hwnd,
                cursor_capture=False,
                draw_border=False,
                minimum_update_interval=self.min_interval_ms,
            )

            @capture.event
            def on_frame_arrived(frame, capture_control):
                try:
                    if self._stop.is_set():
                        try:
                            capture_control.stop()
                        except Exception:
                            pass
                        return
                    self._handle_wgc_frame(frame.frame_buffer, getattr(frame, "timespan", 0))
                except Exception as exc:
                    # Strictly isolate exceptions: never let Python throw across the Rust FFI boundary.
                    logger.exception("Unhandled error in WGC on_frame_arrived: %r", exc)

            @capture.event
            def on_closed():
                try:
                    self._closed = True
                    self._stop.set()
                    self._first_frame.set()
                except Exception:
                    pass

            capture.start()
        except Exception as exc:
            self._error = repr(exc)
            logger.exception("CaptureBus WGC loop terminated with error: %r", exc)
            self._first_frame.set()
        finally:
            self._closed = True
            self._first_frame.set()
            with _active_wgc_lock:
                _active_wgc_hwnds.discard(self.hwnd)
