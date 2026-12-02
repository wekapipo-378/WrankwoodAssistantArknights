"""Unit tests for waa.platform.window and waa.platform.capture_bus."""

from __future__ import annotations

import queue
import uuid
from unittest.mock import patch

import cv2
import numpy as np
import pytest

from waa.domain.geometry import ViewportGeometry
from waa.platform import (
    BAR_STRIP_ROI_REF,
    PAUSE_ROI_REF,
    SIGN_ROI_REF,
    SPEED_ROI_REF,
    SPEED_WHITE_ROI_REF,
    CaptureBus,
    SingleInstanceMutex,
    detect_content_rect,
    extract_roi_tick,
)
from waa.platform import window as window_mod


class TestDetectContentRect:
    def test_16_9_passthrough(self) -> None:
        # Even with dark borders, exact 16:9 skips scanning and returns full dimensions.
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        img[100:980, :, :] = 180
        assert detect_content_rect(img) == (0, 0, 1920, 1080)

        img_720 = np.full((720, 1280, 3), 120, dtype=np.uint8)
        assert detect_content_rect(img_720) == (0, 0, 1280, 720)

    @pytest.mark.parametrize(
        ("w", "h", "bar", "expected"),
        [
            (2560, 1600, 80, (0, 80, 2560, 1440)),
            (1920, 1200, 60, (0, 60, 1920, 1080)),
        ],
    )
    def test_16_10_letterbox_snaps_to_exact_16_9(
        self,
        w: int,
        h: int,
        bar: int,
        expected: tuple[int, int, int, int],
    ) -> None:
        img = np.zeros((h, w, 3), dtype=np.uint8)
        img[bar : h - bar, :, :] = 160
        rect = detect_content_rect(img)
        assert rect == expected
        assert abs(rect[2] / rect[3] - 16.0 / 9.0) < 1e-6

    @pytest.mark.parametrize(("w", "h"), [(2560, 1600), (1920, 1200)])
    def test_16_10_stretched_without_black_bars_passthrough(self, w: int, h: int) -> None:
        img = np.full((h, w, 3), 110, dtype=np.uint8)
        assert detect_content_rect(img) == (0, 0, w, h)

    def test_all_black_16_10_frame_returns_full_frame(self) -> None:
        img = np.zeros((1200, 1920, 3), dtype=np.uint8)
        assert detect_content_rect(img) == (0, 0, 1920, 1200)


class TestCaptureBusTwoTier:
    def test_latest_frame_is_readonly_and_isolated(self) -> None:
        bus = CaptureBus()
        src = np.full((1080, 1920, 3), 42, dtype=np.uint8)

        pkt = bus.feed_frame(src, timespan_s=12.5)
        latest = bus.latest()
        assert latest is pkt
        assert latest is not None
        assert latest.seq == 1
        assert bus.latest_seq() == 1
        assert latest.timespan_s == pytest.approx(12.5)
        assert latest.bgr.flags.writeable is False

        with pytest.raises(ValueError):
            latest.bgr[0, 0, 0] = 99

        # Mutating caller buffer must not affect published FramePacket.
        src[0, 0, 0] = 200
        assert int(latest.bgr[0, 0, 0]) == 42

    def test_multiple_subscribers_receive_independent_ordered_ticks(self) -> None:
        bus = CaptureBus()
        q1 = bus.subscribe_ticks(maxsize=16)
        q2 = bus.subscribe_ticks(maxsize=16)

        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        for i in range(1, 5):
            bus.feed_frame(frame, timespan_s=float(i))

        seqs1 = [q1.get_nowait().seq for _ in range(4)]
        seqs2 = [q2.get_nowait().seq for _ in range(4)]
        assert seqs1 == [1, 2, 3, 4]
        assert seqs2 == [1, 2, 3, 4]
        assert q1.empty() and q2.empty()

        bus.unsubscribe_ticks(q2)
        bus.feed_frame(frame, timespan_s=5.0)
        assert q1.get_nowait().seq == 5
        assert q2.empty()

    def test_full_subscriber_queue_drops_oldest_without_blocking(self) -> None:
        bus = CaptureBus()
        q = bus.subscribe_ticks(maxsize=3)
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)

        for i in range(1, 7):
            bus.feed_frame(frame, timespan_s=float(i))

        received = []
        while True:
            try:
                received.append(q.get_nowait().seq)
            except queue.Empty:
                break
        assert received == [4, 5, 6]

    @pytest.mark.parametrize(
        ("w", "h"),
        [
            (1920, 1080),
            (1280, 720),
            (2560, 1600),
            (1920, 1200),
        ],
    )
    def test_roi_tick_shapes_readonly_budget_and_anchors(self, w: int, h: int) -> None:
        bus = CaptureBus()
        q = bus.subscribe_ticks(maxsize=8)
        geom = ViewportGeometry(
            client_left=0,
            client_top=0,
            client_w=w,
            client_h=h,
            content_x=0,
            content_y=0,
            content_w=w,
            content_h=h,
        )

        frame = np.full((h, w, 3), 20, dtype=np.uint8)
        # Paint distinct markers at exact top-anchored & bottom-anchored ROI locations.
        px0, py0, px1, py1 = geom.ui_top_box_ref_to_content(*PAUSE_ROI_REF)
        frame[py0:py1, px0:px1] = 100

        sx0, sy0, sx1, sy1 = geom.ui_top_box_ref_to_content(*SPEED_ROI_REF)
        frame[sy0:sy1, sx0:sx1] = 140

        bx0, by0, bx1, by1 = geom.ui_bottom_box_ref_to_content(*BAR_STRIP_ROI_REF)
        frame[by0:by1, bx0:bx1] = 180

        nx0, ny0, nx1, ny1 = geom.ui_bottom_box_ref_to_content(*SIGN_ROI_REF)
        frame[ny0:ny1, nx0:nx1] = 210

        bus.feed_frame(frame, timespan_s=1.0, geom=geom)
        tick = q.get_nowait()

        assert tick.pause_roi.shape == (80, 90)
        assert tick.speed_roi.shape == (105, 100)
        assert tick.bar_strip.shape == (10, 195)
        assert tick.sign_roi.shape == (11, 85)
        assert tick.speed_white is False

        total_bytes = 0
        for arr in (tick.pause_roi, tick.speed_roi, tick.bar_strip, tick.sign_roi):
            assert arr.dtype == np.uint8
            assert arr.flags.c_contiguous
            assert arr.flags.writeable is False
            assert arr.base is None  # Must not pin full-frame memory
            total_bytes += arr.nbytes
            with pytest.raises(ValueError):
                arr[0, 0] = 1
        assert total_bytes < 40 * 1024

        # Verify anchors hit the painted regions accurately on both 16:9 and 16:10.
        assert float(tick.pause_roi.mean()) == pytest.approx(100.0, abs=2.0)
        assert float(tick.speed_roi.mean()) == pytest.approx(140.0, abs=2.0)
        assert float(tick.bar_strip.mean()) == pytest.approx(180.0, abs=2.0)
        assert float(tick.sign_roi.mean()) == pytest.approx(210.0, abs=2.0)

        # Verify OpenCV operations accept read-only ROI arrays without issues.
        _, _, stats, _ = cv2.connectedComponentsWithStats((tick.pause_roi > 50).astype(np.uint8), 8)
        assert stats.shape[0] >= 2

    @pytest.mark.parametrize(("w", "h"), [(1920, 1080), (2560, 1600), (1920, 1200)])
    def test_speed_white_detection(self, w: int, h: int) -> None:
        geom = ViewportGeometry(0, 0, w, h, 0, 0, w, h)
        frame = np.full((h, w, 3), 240, dtype=np.uint8)
        t_dark = extract_roi_tick(frame, seq=1, timespan_s=1.0, mono_s=1.0, geom=geom)
        assert t_dark.speed_white is False
        assert t_dark.speed_peak == 240

        wx0, wy0, wx1, wy1 = geom.ui_top_box_ref_to_content(*SPEED_WHITE_ROI_REF)
        frame[(wy0 + wy1) // 2, (wx0 + wx1) // 2] = (255, 255, 255)
        t_white = extract_roi_tick(frame, seq=2, timespan_s=2.0, mono_s=2.0, geom=geom)
        assert t_white.speed_white is True
        assert t_white.speed_peak == 255

    def test_nonpositive_timespan_degrades_to_mono_clock(self) -> None:
        bus = CaptureBus()
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        pkt = bus.feed_frame(frame, timespan_s=0.0, mono_s=123.456)
        assert pkt.timespan_s == pytest.approx(123.456)
        assert pkt.mono_s == pytest.approx(123.456)

    def test_wgc_battle_mode_skips_periodic_letterbox_scan(self) -> None:
        bus = CaptureBus(hwnd=12345)
        bgra = np.full((1200, 1920, 4), 120, dtype=np.uint8)

        with (
            patch("waa.platform.capture_bus.client_offset", return_value=(0, 0)),
            patch("waa.platform.capture_bus.client_rect", return_value=(0, 0, 1920, 1200)),
            patch(
                "waa.platform.capture_bus.detect_content_rect",
                wraps=detect_content_rect,
            ) as spy_detect,
        ):
            # Initial frame always detects content rect once.
            bus._handle_wgc_frame(bgra, raw_timespan=10_000_000)
            assert spy_detect.call_count == 1

            # Enter battle: 120 frames with constant buf_size must NOT re-run detect_content_rect.
            bus.set_in_battle(True)
            for i in range(2, 125):
                bus._handle_wgc_frame(bgra, raw_timespan=i * 10_000_000)
            assert spy_detect.call_count == 1

            # Buffer resize during battle DOES trigger re-detection.
            bgra_small = np.full((1080, 1920, 4), 120, dtype=np.uint8)
            with patch("waa.platform.capture_bus.client_rect", return_value=(0, 0, 1920, 1080)):
                bus._handle_wgc_frame(bgra_small, raw_timespan=200 * 10_000_000)
            assert spy_detect.call_count == 2

            # Leaving battle re-arms detection on next frame.
            bus.set_in_battle(False)
            with patch("waa.platform.capture_bus.client_rect", return_value=(0, 0, 1920, 1080)):
                bus._handle_wgc_frame(bgra_small, raw_timespan=201 * 10_000_000)
            assert spy_detect.call_count == 3


class TestSingleInstanceMutexAndWindowFilters:
    def test_single_instance_mutex_exclusivity_and_reacquire(self) -> None:
        mutex_name = f"Local\\WAA_V2_TEST_{uuid.uuid4().hex}"
        m1 = SingleInstanceMutex(mutex_name)
        m2 = SingleInstanceMutex(mutex_name)

        try:
            assert m1.acquire() is True
            assert m1.acquired is True
            # Re-acquiring on the same holder is idempotent.
            assert m1.acquire() is True

            # Second holder with the same name must fail.
            assert m2.acquire() is False
            assert m2.acquired is False

            # After releasing first holder, second holder can acquire.
            m1.release()
            assert m1.acquired is False
            assert m2.acquire() is True
            assert m2.acquired is True
        finally:
            m1.release()
            m2.release()

        # Context manager acquires and automatically releases on exit.
        with SingleInstanceMutex(mutex_name) as ctx:
            assert ctx.acquired is True
            with SingleInstanceMutex(mutex_name) as ctx_dup:
                assert ctx_dup.acquired is False
        with SingleInstanceMutex(mutex_name) as ctx2:
            assert ctx2.acquired is True

    def test_window_exclusion_rules(self) -> None:
        assert window_mod._is_excluded_window("明日方舟", "UnityWndClass") is False
        assert window_mod._is_excluded_window("Arknights", "UnityWndClass") is False
        assert window_mod._is_excluded_window("明日方舟 - Google Chrome", "Chrome_WidgetWin_1") is True
        assert window_mod._is_excluded_window("WAA 明日方舟控制台", "ConsoleWindowClass") is True
        assert window_mod._is_excluded_window("腾讯会议 - 明日方舟讨论", "TXGuiFoundation") is True
