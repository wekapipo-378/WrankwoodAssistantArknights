"""Unit tests for the WAA v2 perception layer (`waa/perception/`)."""

from __future__ import annotations

import ast
import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest

from waa.domain.geometry import ViewportGeometry
from waa.domain.state import HudSnapshot, OcrSnapshot, RoiTick
from waa.paths import bundle_root
from waa.perception.card_detector import (
    FLAG_TEMPLATE_PATH,
    OPER_AVATAR_MOVE,
    OPER_CLICK_MOVE,
    STRIP_H,
    STRIP_Y0,
    CardDetector,
    _crop_bottom_strip_standard,
    _to_standard,
    find_operator_flags,
    operator_cards,
    to_frame_ratio,
)
from waa.perception.hud_detector import (
    PAUSE_ROI_H,
    PAUSE_ROI_W,
    SPEED_ROI_H,
    SPEED_ROI_W,
    HudDetector,
    default_pause_template_dir,
    default_speed_template_dir,
)
from waa.perception.map_projector import (
    CALIBRATED_ASPECT,
    MapProjector,
    clear_map_cache,
    convert_position,
    load_map_by_code,
    transform_map_to_view,
)
from waa.perception.ocr_service import (
    OcrService,
    crop_hud_right,
    fix_ocr_digits,
    parse_hud_lines,
)
from waa.perception.stage_detector import (
    find_start_button,
    hud_begin_score,
    is_start_screen,
    start_screen_score,
)


def _stamp_centered(canvas_h: int, canvas_w: int, tpl: np.ndarray, cx: int, cy: int) -> np.ndarray:
    canvas = np.full((canvas_h, canvas_w), 25, dtype=np.uint8)
    th, tw = tpl.shape[:2]
    x0 = cx - tw // 2
    y0 = cy - th // 2
    canvas[y0 : y0 + th, x0 : x0 + tw] = tpl
    return canvas


def _make_distinct_pattern(seed: int, size: int = 60) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(30, 220, size=(size, size, 3), dtype=np.uint8)
    # Add strong geometric features so normalized cross-correlation is sharp
    cv2.circle(base, (size // 3, size // 3), size // 5, (240, 240, 240), -1)
    cv2.rectangle(base, (size // 2, size // 2), (size - 4, size - 4), (20, 20, 20), -1)
    return base


def _cooling_tint(pat: np.ndarray) -> np.ndarray:
    """Real redeploy-cooldown card: the whole avatar turns dark red (art only shows as brightness)."""
    gray = cv2.cvtColor(pat, cv2.COLOR_BGR2GRAY).astype(np.float32)
    hsv = np.zeros_like(pat)
    hsv[..., 0] = 2
    hsv[..., 1] = 210
    hsv[..., 2] = (40 + gray * 0.6).astype(np.uint8)
    return cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)


def _make_sample_level() -> dict:
    width, height = 10, 7
    tiles = []
    for i in range(height):
        row = []
        for j in range(width):
            if i == 0 or i == height - 1:
                tile = {"tileKey": "tile_wall", "heightType": 1, "buildableType": 2}
            elif i == 3 and j == 1:
                tile = {"tileKey": "tile_road", "heightType": 0, "buildableType": 1}
            else:
                tile = {"tileKey": "tile_floor", "heightType": 0, "buildableType": 0}
            row.append(tile)
        tiles.append(row)
    return {
        "code": "1-7",
        "name": "暴君",
        "width": width,
        "height": height,
        "view": [
            [0.0, -5.0, -10.5],
            [1.0, -5.0, -10.5],
        ],
        "tiles": tiles,
    }


# ---------------------------------------------------------------------------
# 1. HudDetector tests
# ---------------------------------------------------------------------------
class TestHudDetector:
    def test_loads_bundled_templates_and_detects_states(self) -> None:
        det = HudDetector()
        assert det.pause_detector.has_templates
        assert det.speed_detector.has_templates

        p_dir = default_pause_template_dir()
        s_dir = default_speed_template_dir()
        with open(os.path.join(p_dir, "anchors.json"), encoding="utf-8") as fh:
            p_anchors = json.load(fh)
        with open(os.path.join(s_dir, "anchors.json"), encoding="utf-8") as fh:
            s_anchors = json.load(fh)

        running_tpl = cv2.imread(os.path.join(p_dir, "running.png"), cv2.IMREAD_GRAYSCALE)
        paused_tpl = cv2.imread(os.path.join(p_dir, "paused.png"), cv2.IMREAD_GRAYSCALE)
        s1_tpl = cv2.imread(os.path.join(s_dir, "speed_1x.png"), cv2.IMREAD_GRAYSCALE)
        s2_tpl = cv2.imread(os.path.join(s_dir, "speed_2x.png"), cv2.IMREAD_GRAYSCALE)
        assert running_tpl is not None and paused_tpl is not None
        assert s1_tpl is not None and s2_tpl is not None

        roi_running = _stamp_centered(PAUSE_ROI_H, PAUSE_ROI_W, running_tpl, *p_anchors["RUNNING"])
        roi_paused = _stamp_centered(PAUSE_ROI_H, PAUSE_ROI_W, paused_tpl, *p_anchors["PAUSED"])
        roi_blank_p = np.zeros((PAUSE_ROI_H, PAUSE_ROI_W), dtype=np.uint8)

        # Verify read-only input safety
        roi_running.setflags(write=False)
        roi_paused.setflags(write=False)

        running, drawn, score = det.detect_pause_roi(roi_running)
        assert running is True and drawn is True and score >= 0.90

        running, drawn, score = det.detect_pause_roi(roi_paused)
        assert running is False and drawn is True and score >= 0.90

        running, drawn, _ = det.detect_pause_roi(roi_blank_p)
        assert running is None and drawn is False

        # Dimmed fade-in frame should still classify via boosted path
        dim_running = (roi_running.astype(np.float32) * 0.35).astype(np.uint8)
        running, drawn, _ = det.detect_pause_roi(dim_running, boosted=True)
        assert running is True and drawn is True

        # Speed 1X / 2X / blank
        roi_1x = _stamp_centered(SPEED_ROI_H, SPEED_ROI_W, s1_tpl, *s_anchors["1"])
        roi_2x = _stamp_centered(SPEED_ROI_H, SPEED_ROI_W, s2_tpl, *s_anchors["2"])
        roi_blank_s = np.zeros((SPEED_ROI_H, SPEED_ROI_W), dtype=np.uint8)
        roi_1x.setflags(write=False)
        roi_2x.setflags(write=False)

        assert det.detect_speed_roi(roi_1x) == (1.0, False, True)
        assert det.detect_speed_roi(roi_2x) == (2.0, False, True)
        assert det.detect_speed_roi(roi_blank_s) == (1.0, False, False)

    def test_detect_tick_uses_speed_hash_cache(self) -> None:
        det = HudDetector()
        p_dir = default_pause_template_dir()
        s_dir = default_speed_template_dir()
        with open(os.path.join(p_dir, "anchors.json"), encoding="utf-8") as fh:
            p_anchors = json.load(fh)
        with open(os.path.join(s_dir, "anchors.json"), encoding="utf-8") as fh:
            s_anchors = json.load(fh)

        running_tpl = cv2.imread(os.path.join(p_dir, "running.png"), cv2.IMREAD_GRAYSCALE)
        s2_tpl = cv2.imread(os.path.join(s_dir, "speed_2x.png"), cv2.IMREAD_GRAYSCALE)
        roi_running = _stamp_centered(PAUSE_ROI_H, PAUSE_ROI_W, running_tpl, *p_anchors["RUNNING"])
        roi_2x = _stamp_centered(SPEED_ROI_H, SPEED_ROI_W, s2_tpl, *s_anchors["2"])

        geom = ViewportGeometry.from_16_9(1920, 1080)
        tick1 = RoiTick(
            seq=1,
            timespan_s=10.5,
            mono_s=1.0,
            geom=geom,
            pause_roi=roi_running,
            speed_roi=roi_2x,
            bar_strip=None,
            sign_roi=None,
        )
        tick2 = RoiTick(
            seq=2,
            timespan_s=10.533,
            mono_s=1.033,
            geom=geom,
            pause_roi=roi_running.copy(),
            speed_roi=roi_2x.copy(),
            bar_strip=None,
            sign_roi=None,
        )

        with patch.object(det, "detect_speed_roi", wraps=det.detect_speed_roi) as spy_speed:
            snap1 = det.detect_tick(tick1)
            snap2 = det.detect_tick(tick2)
            assert spy_speed.call_count == 1

        assert isinstance(snap1, HudSnapshot)
        assert snap1.pkt_seq == 1
        assert snap1.running is True and snap1.pause_drawn is True
        assert snap1.speed_m == 2.0 and snap1.bullet is False and snap1.speed_drawn is True
        assert snap2.pkt_seq == 2 and snap2.speed_m == 2.0


# ---------------------------------------------------------------------------
# 2. CardDetector tests
# ---------------------------------------------------------------------------
class TestCardDetector:
    def test_custom_template_binding_on_synthetic_card_row(self) -> None:
        flag_tpl = cv2.imread(FLAG_TEMPLATE_PATH, cv2.IMREAD_GRAYSCALE)
        assert flag_tpl is not None
        fh, fw = flag_tpl.shape[:2]

        # Build a 1280x720 frame with two MAA-flagged cards in the bottom row
        frame = np.full((720, 1280, 3), 20, dtype=np.uint8)
        flag_positions = [(900, 592), (1019, 592)]  # pitch = 119 (~STANDARD_FLAG_PITCH=118.5)
        patterns = [_make_distinct_pattern(101, 60), _make_distinct_pattern(202, 60)]

        expected_clicks: list[tuple[float, float]] = []
        for (fx, fy), pat in zip(flag_positions, patterns):
            frame[fy : fy + fh, fx : fx + fw] = cv2.cvtColor(flag_tpl, cv2.COLOR_GRAY2BGR)
            cx0 = fx + OPER_CLICK_MOVE[0]
            cy0 = fy + OPER_CLICK_MOVE[1]
            cw = OPER_CLICK_MOVE[2]
            ch = OPER_CLICK_MOVE[3]
            ax = int(round(cx0 + OPER_AVATAR_MOVE[0]))
            ay = int(round(cy0 + OPER_AVATAR_MOVE[1]))
            frame[ay : ay + 60, ax : ax + 60] = pat
            expected_clicks.append(((cx0 + cw / 2.0) / 1280.0, (cy0 + ch / 2.0) / 720.0))

        frame.setflags(write=False)

        det = CardDetector(mapping={"银灰": "char_172_svrash", "召唤物": "token_10001_test"})
        det.bind_custom_template("自定义干员A", patterns[0])
        det.bind_custom_template("自定义干员B", patterns[1])
        assert det.list_custom_bindings() == ["自定义干员A", "自定义干员B"]

        det.set_scope(["自定义干员A", "自定义干员B"])
        flags = det.find_operator_flags(frame)
        assert len(flags) == 2

        rightmost = det.rightmost_card_info(frame)
        assert rightmost is not None
        assert rightmost["click"][0] > 950.0

        rx_a, ry_a, score_a = det.locate_operator(frame, "自定义干员A")
        assert score_a >= 0.95
        assert abs(rx_a - expected_clicks[0][0]) < 0.015
        assert abs(ry_a - expected_clicks[0][1]) < 0.02

        rx_b, ry_b, score_b = det.locate_operator(frame, "自定义干员B")
        assert score_b >= 0.95
        assert abs(rx_b - expected_clicks[1][0]) < 0.015
        assert abs(ry_b - expected_clicks[1][1]) < 0.02

        assert det.clear_custom_template("自定义干员A") is True
        assert det.clear_custom_template("自定义干员A") is False
        assert det.list_custom_bindings() == ["自定义干员B"]

    def test_to_frame_ratio_16_9_and_16_10(self) -> None:
        frame_16_9 = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rx9, ry9 = to_frame_ratio(640.0, 660.0, frame_16_9)
        assert rx9 == pytest.approx(0.5)
        assert ry9 == pytest.approx(660.0 / 720.0)

        frame_16_10 = np.zeros((1600, 2560, 3), dtype=np.uint8)
        rx10, ry10 = to_frame_ratio(640.0, 660.0, frame_16_10)
        assert rx10 == pytest.approx(0.5)
        # On 16:10, scaled_h = 800, top offset = 80 -> (660 + 80) / 800 = 0.925
        assert ry10 == pytest.approx(740.0 / 800.0)
        # Matches ViewportGeometry.vscale bottom-anchor formula exactly
        geom = ViewportGeometry.from_16_9(2560, 1600)
        assert ry10 == pytest.approx(1.0 - (1.0 - 660.0 / 720.0) * geom.vscale)

    def test_is_token_and_sha256_cache_invalidation(self, tmp_path: Path) -> None:
        avatar_dir = tmp_path / "avatar"
        avatar_dir.mkdir()
        mapping_path = tmp_path / "operator_mapping.json"
        cache_path = tmp_path / "card_templates_v2.npz"

        mapping = {
            "银灰": "char_172_svrash",
            "召唤物": "token_10012_rosmon_shield",
        }
        mapping_path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")

        # Create dummy 120x120 grayscale avatars
        av1 = _make_distinct_pattern(11, 120)
        av2 = _make_distinct_pattern(22, 120)
        cv2.imwrite(str(avatar_dir / "char_172_svrash.png"), av1)
        cv2.imwrite(str(avatar_dir / "token_10012_rosmon_shield.png"), av2)

        det = CardDetector(
            avatar_root=str(avatar_dir),
            mapping_path=str(mapping_path),
            cache_path=str(cache_path),
        )
        assert det.is_token("召唤物") is True
        assert det.is_token("银灰") is False
        assert det.is_operator("银灰") is True
        assert det.is_operator("召唤物") is False
        assert det.is_token("token_custom_01") is True

        # Build and persist SHA-256 disk cache
        assert det.preload(force=True) is True
        assert cache_path.is_file()

        # Fresh detector loads from valid SHA-256 cache
        det2 = CardDetector(
            avatar_root=str(avatar_dir),
            mapping_path=str(mapping_path),
            cache_path=str(cache_path),
        )
        assert det2.preload(force=False) is True

        # Adding a new avatar changes SHA-256 fingerprint -> cache must invalidate
        cv2.imwrite(str(avatar_dir / "char_999_new.png"), av1)
        det3 = CardDetector(
            avatar_root=str(avatar_dir),
            mapping_path=str(mapping_path),
            cache_path=str(cache_path),
        )
        assert det3.preload(force=False) is False

    @pytest.mark.parametrize(("width", "height"), [(1920, 1080), (2560, 1600)])
    def test_bottom_strip_crop_flag_accuracy_16_9_and_16_10(
        self, width: int, height: int
    ) -> None:
        flag_tpl = cv2.imread(FLAG_TEMPLATE_PATH, cv2.IMREAD_GRAYSCALE)
        assert flag_tpl is not None
        fh, fw = flag_tpl.shape[:2]

        scaled_h = int(round(height * 1280.0 / float(width)))
        off_y = max(0, scaled_h - 720)
        canvas = np.full((max(720, scaled_h), 1280, 3), 25, dtype=np.uint8)
        expected_flags = [(880, 592), (999, 592)]
        mask = flag_tpl > 0
        for fx, fy_std in expected_flags:
            fy = fy_std + off_y
            patch = canvas[fy : fy + fh, fx : fx + fw]
            patch[mask] = cv2.cvtColor(flag_tpl, cv2.COLOR_GRAY2BGR)[mask]

        frame = cv2.resize(canvas, (width, height), interpolation=cv2.INTER_CUBIC)
        frame.setflags(write=False)

        strip, y_off = _crop_bottom_strip_standard(frame)
        assert strip.shape == (STRIP_H, 1280, 3)
        assert y_off == STRIP_Y0

        # Bottom strip must match full-frame `_to_standard` slice cleanly
        full_std = _to_standard(frame)[STRIP_Y0:, :]
        assert float(np.abs(strip.astype(np.int16) - full_std.astype(np.int16)).mean()) < 1.0

        flags = find_operator_flags(frame)
        assert len(flags) == 2
        for (fx, fy, score), (exp_x, exp_y) in zip(flags, expected_flags):
            assert score >= 0.85
            assert abs(fx - exp_x) <= 1.0
            assert abs(fy - exp_y) <= 1.0
            rx, ry = to_frame_ratio(fx, fy, frame)
            exp_rx = exp_x / 1280.0
            exp_ry = (exp_y + off_y) / float(scaled_h)
            assert abs(rx - exp_rx) <= 1.0 / 1280.0 + 1e-6
            assert abs(ry - exp_ry) <= 1.0 / float(scaled_h) + 1e-6

        # Solid flat background must not trigger NaN/Inf false positives
        flat = np.full((height, width, 3), 80, dtype=np.uint8)
        flat.setflags(write=False)
        assert find_operator_flags(flat) == []

    def test_operator_cards_available_and_cooling_detection(self) -> None:
        flag_tpl = cv2.imread(FLAG_TEMPLATE_PATH, cv2.IMREAD_GRAYSCALE)
        assert flag_tpl is not None
        fh, fw = flag_tpl.shape[:2]
        flag_mask = flag_tpl > 0

        frame = np.full((720, 1280, 3), 20, dtype=np.uint8)
        # 3 cards spaced by ~STANDARD_FLAG_PITCH=118.5
        positions = [(760, 592), (879, 592), (998, 592)]

        # Card 0: bright affordable card (HSV-V mean >= 100), no red cooldown bar
        fx0, fy0 = positions[0]
        frame[fy0 : fy0 + 12, fx0 : fx0 + 12] = (150, 150, 150)
        p0 = frame[fy0 : fy0 + fh, fx0 : fx0 + fw]
        p0[flag_mask] = cv2.cvtColor(flag_tpl, cv2.COLOR_GRAY2BGR)[flag_mask]
        # Red/orange art along the card's bottom edge (伊内丝、克洛丝) is NOT a cooldown
        frame[712:720, fx0 - 68 : fx0 - 68 + 114] = (10, 20, 150)

        # Card 1: dimmed grey insufficient-cost card (HSV-V mean < 100), no red bar
        fx1, fy1 = positions[1]
        dim_flag = (flag_tpl.astype(np.float32) * 0.40).astype(np.uint8)
        p1 = frame[fy1 : fy1 + fh, fx1 : fx1 + fw]
        p1[flag_mask] = cv2.cvtColor(dim_flag, cv2.COLOR_GRAY2BGR)[flag_mask]

        # Card 2: redeploy cooldown card: the whole avatar is covered dark red
        fx2, fy2 = positions[2]
        frame[fy2 : fy2 + 12, fx2 : fx2 + 12] = (140, 140, 140)
        p2 = frame[fy2 : fy2 + fh, fx2 : fx2 + fw]
        p2[flag_mask] = cv2.cvtColor(flag_tpl, cv2.COLOR_GRAY2BGR)[flag_mask]
        ax2 = int(round(fx2 + OPER_CLICK_MOVE[0] + OPER_AVATAR_MOVE[0]))
        ay2 = int(round(fy2 + OPER_CLICK_MOVE[1] + OPER_AVATAR_MOVE[1]))
        frame[ay2 : ay2 + 60, ax2 : ax2 + 60] = _cooling_tint(_make_distinct_pattern(7, 60))

        frame.setflags(write=False)

        cards = operator_cards(frame)
        assert len(cards) == 3
        assert cards[0]["available"] is True
        assert cards[0]["cooling"] is False
        assert cards[1]["available"] is False
        assert cards[1]["cooling"] is False
        assert cards[2]["available"] is True
        assert cards[2]["cooling"] is True

    def test_locate_operator_detail_and_live_avatar_cache(self, tmp_path: Path) -> None:
        flag_tpl = cv2.imread(FLAG_TEMPLATE_PATH, cv2.IMREAD_GRAYSCALE)
        assert flag_tpl is not None
        fh, fw = flag_tpl.shape[:2]
        flag_mask = flag_tpl > 0

        pat_official = _make_distinct_pattern(301, 60)
        pat_live = _make_distinct_pattern(302, 60)
        pat_custom = _make_distinct_pattern(303, 60)

        # Build a 1280x720 frame with 3 cards: card0=official, card1=live(dim+cooling), card2=custom
        frame = np.full((720, 1280, 3), 20, dtype=np.uint8)
        specs = [
            (760, 592, pat_official, True, False),
            (879, 592, pat_live, False, True),
            (998, 592, pat_custom, True, False),
        ]
        for fx, fy, pat, bright, cooling in specs:
            if bright:
                frame[fy : fy + 12, fx : fx + 12] = (150, 150, 150)
                tpl_used = flag_tpl
            else:
                tpl_used = (flag_tpl.astype(np.float32) * 0.40).astype(np.uint8)
            p = frame[fy : fy + fh, fx : fx + fw]
            p[flag_mask] = cv2.cvtColor(tpl_used, cv2.COLOR_GRAY2BGR)[flag_mask]
            cx0 = fx + OPER_CLICK_MOVE[0]
            cy0 = fy + OPER_CLICK_MOVE[1]
            ax = int(round(cx0 + OPER_AVATAR_MOVE[0]))
            ay = int(round(cy0 + OPER_AVATAR_MOVE[1]))
            frame[ay : ay + 60, ax : ax + 60] = _cooling_tint(pat) if cooling else pat
        frame.setflags(write=False)

        # Prepare an official avatar file for "官方干员" (120x120 where center 60x60 == pat_official)
        avatar_dir = tmp_path / "avatar"
        avatar_dir.mkdir()
        mapping_path = tmp_path / "operator_mapping.json"
        mapping_path.write_text(json.dumps({"官方干员": "char_001_off"}, ensure_ascii=False), encoding="utf-8")
        official_120 = np.full((120, 120, 3), 50, dtype=np.uint8)
        official_120[30:90, 30:90] = pat_official
        cv2.imwrite(str(avatar_dir / "char_001_off.png"), official_120)

        det = CardDetector(
            avatar_root=str(avatar_dir),
            mapping_path=str(mapping_path),
            cache_path=str(tmp_path / "cache.npz"),
        )
        det.set_scope(["官方干员", "实机干员"])

        # 1. Official match succeeds, returns detail dict, and auto-backfills L1 live cache (score >= 0.90)
        assert det.list_live_cache() == []
        d_off = det.locate_operator_detail(frame, "官方干员")
        assert d_off is not None
        assert d_off["available"] is True
        assert d_off["cooling"] is False
        assert d_off["score"] >= 0.90
        assert len(d_off["ratio"]) == 2
        assert "官方干员" in det.list_live_cache()

        # 2. Missing unit returns None from locate_operator_detail (does not raise)
        assert det.locate_operator_detail(frame, "不存在干员") is None

        # 3. cache_live_avatar enables locating a unit with no official art and reports available/cooling
        det.cache_live_avatar("实机干员", _cooling_tint(pat_live))
        d_live = det.locate_operator_detail(frame, "实机干员")
        assert d_live is not None
        assert d_live["available"] is False
        assert d_live["cooling"] is True
        assert d_live["score"] >= 0.95
        rx_live, ry_live, sc_live = det.locate_operator(frame, "实机干员")
        assert (rx_live, ry_live) == d_live["ratio"]
        assert sc_live == pytest.approx(d_live["score"])

        # 4. Priority check: custom_bindings overrides live_cache for the same unit
        det.bind_custom_template("实机干员", pat_custom)
        d_custom = det.locate_operator_detail(frame, "实机干员")
        assert d_custom is not None
        assert d_custom["ratio"][0] > d_live["ratio"][0]  # card2 is to the right of card1
        assert d_custom["available"] is True
        assert d_custom["cooling"] is False

        # 5. Clearing custom falls back to live_cache; clearing live_cache removes it
        det.clear_custom_template("实机干员")
        d_live_again = det.locate_operator_detail(frame, "实机干员")
        assert d_live_again is not None
        assert d_live_again["cooling"] is True

        det.clear_live_cache()
        assert det.list_live_cache() == []
        assert det.locate_operator_detail(frame, "实机干员") is None


# ---------------------------------------------------------------------------
# 3. OCR parsing & 16:10 bottom-anchor crop tests
# ---------------------------------------------------------------------------
class TestOcrParsing:
    def test_parse_hud_lines_full_stats_and_positive_cost(self) -> None:
        left = [
            "LV.90",
            "凯尔希",
            "生命 1450 / 2633",
            "充能 1/2",
            "攻击 490",
            "防御 215",
            "法抗 0",
            "阻挡 1",
        ]
        right = [
            "剩余可放置角色：6",
            "MAX",
            "24",
        ]
        snap = parse_hud_lines(left, right, seq=7, ts=12.5)
        assert isinstance(snap, OcrSnapshot)
        assert snap.seq == 7
        assert snap.ts == 12.5
        assert snap.name == "凯尔希"
        assert snap.hp_cur == 1450
        assert snap.hp_max == 2633
        assert snap.attack == 490
        assert snap.defense == 215
        assert snap.resist == 0
        assert snap.block == 1
        assert snap.deploy_left == 6
        assert snap.cost == 24

    def test_fix_ocr_digits_and_parse_hud_lines_correction(self) -> None:
        assert fix_ocr_digits("l2O0/24OO") == "1200/2400"
        assert fix_ocr_digits("-lB") == "-18"
        assert fix_ocr_digits("OoDIil|ZzSsB") == "000111122558"
        assert fix_ocr_digits("凯尔希") == "凯尔希"

        snap = parse_hud_lines(
            [
                "凯尔希",
                "生命 l2O0/24OO",
                "攻击 S4O",
                "防御 ZlB",
                "法抗 D",
                "阻挡 |",
            ],
            [
                "剩余可放置角色：S",
                "-lB",
            ],
        )
        assert snap.name == "凯尔希"
        assert snap.hp_cur == 1200
        assert snap.hp_max == 2400
        assert snap.attack == 540
        assert snap.defense == 218
        assert snap.resist == 0
        assert snap.block == 1
        assert snap.deploy_left == 5
        assert snap.cost == -18

        # English operator names must not be mangled by digit replacement
        snap_en = parse_hud_lines(["Blaze", "生命 l2O0/24OO"], ["2O"])
        assert snap_en.name == "Blaze"
        assert snap_en.hp_cur == 1200
        assert snap_en.hp_max == 2400
        assert snap_en.cost == 20

    @pytest.mark.parametrize(
        ("right_lines", "expected_cost"),
        [
            (["-12"], -12),
            (["−8"], -8),        # Unicode minus U+2212
            (["－15"], -15),     # Fullwidth minus U+FF0D
            (["–4"], -4),        # En-dash
            (["-", "9"], -9),    # Standalone ASCII minus line
            (["−", "17"], -17),  # Standalone Unicode minus line
            (["剩余可放置角色: 3", "−", "5"], -5),
        ],
    )
    def test_parse_hud_lines_negative_cost_variants(
        self, right_lines: list[str], expected_cost: int
    ) -> None:
        snap = parse_hud_lines([], right_lines)
        assert snap.cost == expected_cost

    def test_crop_hud_right_bottom_anchored_16_10(self) -> None:
        # Mark a bright horizontal band at 16:10 bottom-anchored y range [1081..1341]
        frame = np.zeros((1600, 2560, 3), dtype=np.uint8)
        geom = ViewportGeometry.from_16_9(2560, 1600)
        x0, y0, x1, y1 = geom.ui_bottom_box_ref_to_content(1536, 691, 1920, 886)
        frame[y0:y1, x0:x1] = 200
        crop = crop_hud_right(frame, geom=geom, upscale=1.0)
        assert crop is not None
        assert crop.shape[:2] == (y1 - y0, x1 - x0)
        assert float(crop.mean()) == pytest.approx(200.0)

    def test_ocr_service_bg_correlation_cache_and_sync_bypass(self) -> None:
        rng = np.random.default_rng(77)
        frame1 = rng.integers(20, 220, size=(720, 1280, 3), dtype=np.uint8)
        frame1.setflags(write=False)

        # frame2 changes ONLY the left HUD area (y=180..360, x=0..480); right HUD stays identical
        frame2 = frame1.copy()
        frame2[180:360, 0:480] = rng.integers(20, 220, size=(180, 480, 3), dtype=np.uint8)
        frame2.setflags(write=False)

        # Flat black frame to test zero-variance guard (flat -> textured must trigger fresh OCR)
        flat_frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        flat_frame.setflags(write=False)

        svc = OcrService()
        calls: list[tuple[int, int]] = []
        side_state = {"left": ["凯尔希", "生命 1500/2500"], "right": ["24"]}

        async def _fake_recognize(bgr: np.ndarray | None) -> list[str]:
            assert bgr is not None
            calls.append((bgr.shape[0], bgr.shape[1]))
            # Left crop (upscaled 2x from 180x480) is wider than right crop (upscaled 2x from ~130x256)
            if bgr.shape[1] > 700:
                return list(side_state["left"])
            return list(side_state["right"])

        def _wait_seq(target: int, timeout: float = 2.0) -> OcrSnapshot:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                snap = svc.latest()
                if snap.seq >= target:
                    return snap
                time.sleep(0.01)
            raise AssertionError(f"Timed out waiting for OCR seq >= {target}")

        try:
            svc._recognize_lines_async = _fake_recognize  # type: ignore[method-assign]

            # 1. First submit runs OCR on both sides (2 calls)
            svc.submit(frame1)
            snap1 = _wait_seq(1)
            assert len(calls) == 2
            assert snap1.name == "凯尔希"
            assert snap1.hp_cur == 1500
            assert snap1.cost == 24

            # 2. Second submit with identical frame skips both sides (0 additional calls)
            svc.submit(frame1)
            snap2 = _wait_seq(2)
            assert len(calls) == 2
            assert snap2.name == "凯尔希"
            assert snap2.cost == 24

            # 3. Third submit changes ONLY left ROI -> only left re-runs (+1 call), right reused
            side_state["left"] = ["凯尔希", "生命 900/2500"]
            svc.submit(frame2)
            snap3 = _wait_seq(3)
            assert len(calls) == 3
            assert snap3.hp_cur == 900
            assert snap3.cost == 24

            # 4. recognize_sync MUST bypass correlation cache and force fresh OCR on identical frame2
            side_state["left"] = ["凯尔希", "生命 80/2500"]
            side_state["right"] = ["31"]
            sync_snap = svc.recognize_sync(frame2, region="both")
            assert len(calls) == 5
            assert sync_snap.hp_cur == 80
            assert sync_snap.cost == 31

            # 5. Flat frame followed by textured frame must NOT be fooled by TM_CCOEFF_NORMED == 1.0
            base_seq = svc.latest().seq
            svc.submit(flat_frame)
            _wait_seq(base_seq + 1)
            calls_after_flat = len(calls)
            assert calls_after_flat == 7  # both left and right changed to flat
            svc.submit(frame1)
            _wait_seq(base_seq + 2)
            assert len(calls) == 9  # both sides must re-run when transitioning flat -> textured
        finally:
            svc.close()


# ---------------------------------------------------------------------------
# 4. StageDetector tests
# ---------------------------------------------------------------------------
class TestStageDetector:
    def test_start_screen_and_find_start_button(self) -> None:
        start_tpl = cv2.imread(
            os.path.join(bundle_root(), "waa", "resources", "StartOperation.png"),
            cv2.IMREAD_COLOR,
        )
        assert start_tpl is not None
        th, tw = start_tpl.shape[:2]

        # 1920x1080 synthetic squad screen
        frame = np.full((1080, 1920, 3), 30, dtype=np.uint8)
        frame[686 : 686 + th, 1570 : 1570 + tw] = start_tpl
        assert start_screen_score(frame) >= 0.90
        assert is_start_screen(frame) is True

        btn = find_start_button(frame, use_ocr_fallback=False)
        assert btn is not None
        assert abs(btn[0] - (1570 + tw / 2.0) / 1920.0) < 0.01
        assert abs(btn[1] - (686 + th / 2.0) / 1080.0) < 0.01

        # 1280x720 scaled frame still matches without global scaling state
        frame_720 = cv2.resize(frame, (1280, 720), interpolation=cv2.INTER_AREA)
        assert is_start_screen(frame_720) is True

        # Blank frame does not match template, falls back to mock OCR service
        blank = np.zeros((1080, 1920, 3), dtype=np.uint8)
        assert is_start_screen(blank) is False

        class _MockOcr:
            def ocr_text_boxes(self, _frame, roi=None):
                return [
                    {
                        "text": "开始行动",
                        "x": 1600,
                        "y": 720,
                        "w": 120,
                        "h": 60,
                        "words": [{"text": "开始行动", "x": 1600, "y": 720, "w": 120, "h": 60}],
                    }
                ]

        fallback_btn = find_start_button(blank, ocr_service=_MockOcr())
        assert fallback_btn is not None
        assert fallback_btn[0] == pytest.approx(1660.0 / 1920.0)
        assert fallback_btn[1] == pytest.approx(750.0 / 1080.0)

    def test_hud_begin_score(self) -> None:
        tpl = cv2.imread(
            os.path.join(bundle_root(), "waa", "resources", "BattleOfficiallyBegin.png"),
            cv2.IMREAD_COLOR,
        )
        assert tpl is not None
        th, tw = tpl.shape[:2]
        frame = np.full((720, 1280, 3), 25, dtype=np.uint8)
        frame[30 : 30 + th, 1180 : 1180 + tw] = tpl
        assert hud_begin_score(frame) >= 0.95


# ---------------------------------------------------------------------------
# 5. MapProjector tests
# ---------------------------------------------------------------------------
class TestMapProjector:
    def test_convert_position_projection_and_web_payload(self, tmp_path: Path) -> None:
        assert CALIBRATED_ASPECT == pytest.approx(16.0 / 9.0)
        assert convert_position("D2", height=7, width=10) == (1, 3)
        assert convert_position("a1", height=7, width=10) == (0, 6)

        with pytest.raises(ValueError):
            convert_position("Z99", height=7, width=10)

        level = _make_sample_level()
        levels_file = tmp_path / "levels.json"
        levels_file.write_text(json.dumps([level], ensure_ascii=False), encoding="utf-8")

        clear_map_cache()
        loaded = load_map_by_code("1-7", levels_path=str(levels_file))
        assert loaded["code"] == "1-7"

        projector = MapProjector.from_code("1-7", levels_path=str(levels_file))
        assert projector.width == 10 and projector.height == 7
        assert projector.tile_label(1, 3) == "D2"

        tile_pos, vf, vs = projector.query("D2")
        assert tile_pos == (1, 3)
        # Verify fixed 16:9 projection matches transform_map_to_view directly
        direct_front = transform_map_to_view(level, side=False)
        direct_side = transform_map_to_view(level, side=True)
        assert vf == direct_front[3][1]
        assert vs == direct_side[3][1]
        assert 0.0 < vf[0] < 1.0 and 0.0 < vf[1] < 1.0
        assert vf != vs

        payload = projector.to_web_payload()
        assert payload["code"] == "1-7"
        assert payload["width"] == 10
        assert payload["height"] == 7
        assert payload["aspect"] == pytest.approx(16.0 / 9.0)
        assert len(payload["tiles"]) == 7
        assert len(payload["tiles"][0]) == 10
        assert payload["tiles"][3][1]["pos"] == "D2"
        assert payload["tiles"][3][1]["tile_key"] == "tile_road"
        assert set(payload["tile_types"].keys()) == {"tile_wall", "tile_road", "tile_floor"}
        # Payload must be cleanly JSON-serializable for FastAPI/WebUI
        assert json.loads(json.dumps(payload))["width"] == 10


# ---------------------------------------------------------------------------
# 6. Architecture layering invariant check
# ---------------------------------------------------------------------------
def test_perception_layering_imports() -> None:
    forbidden = {"clock", "engine", "server", "core", "platform", "io"}
    perception_dir = Path(bundle_root()) / "waa" / "perception"
    for py_file in perception_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level == 2 and mod.split(".")[0] in forbidden:
                    raise AssertionError(f"Forbidden relative import in {py_file.name}: ..{mod}")
                if mod.startswith("waa.") and mod.split(".")[1] in forbidden:
                    raise AssertionError(f"Forbidden absolute import in {py_file.name}: {mod}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("waa.") and alias.name.split(".")[1] in forbidden:
                        raise AssertionError(f"Forbidden import in {py_file.name}: {alias.name}")
