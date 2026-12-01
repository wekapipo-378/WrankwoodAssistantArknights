"""Unit tests for waa.clock cost math, rate calibration, and negative-cost sign detection."""

from __future__ import annotations

import numpy as np
import pytest

from waa.clock import cost_calib, cost_model, cost_sign

# 真实 1920x1080 截图实测的 100% 回费 2/30..29/30 宽度序列
EMPIRICAL_FILL_WIDTHS_100 = [
    5, 12, 18, 24, 30, 37, 43, 49, 55, 62,
    68, 74, 80, 86, 93, 99, 105, 111, 118, 124,
    130, 136, 143, 149, 155, 161, 168, 174,
]


# ---------------------------------------------------------------------------
# 1. cost_model (fp24 accumulator + phase -> width curve)
# ---------------------------------------------------------------------------


def test_cost_model_constants_and_conversions():
    assert cost_model.LOGICAL_FPS == 30
    assert cost_model.SCALE == 1 << 24
    assert cost_model.SPEED == 559240
    assert cost_model.NEG_SPEED == 279620
    assert cost_model.EPS == 167
    assert cost_model.epsilon_for(cost_model.SCALE) == 167
    assert cost_model.epsilon_for(0) == 0

    # 80% 战前回费 -> 37.5 帧/费 -> required=2^24/0.8 -> eps=209
    req_80 = cost_model.required_from_frames(cost_model.rate_to_frames(80.0))
    assert cost_model.epsilon_for(req_80) == 209

    assert cost_model.rate_to_frames(100.0) == pytest.approx(30.0)
    assert cost_model.rate_to_frames(50.0) == pytest.approx(60.0)
    assert cost_model.rate_to_frames(75.0) == pytest.approx(40.0)
    assert cost_model.rate_to_frames(0.0) == float("inf")

    assert cost_model.rate_from_frames(30.0) == pytest.approx(100.0)
    assert cost_model.rate_from_frames(60.0) == pytest.approx(50.0)
    assert cost_model.rate_from_frames(None) == 0.0
    assert cost_model.rate_from_frames(0.0) == 0.0


def test_parse_declared_speeds():
    assert cost_model.parse_declared_speeds(None) == []
    assert cost_model.parse_declared_speeds([1, 0.5, "75%", "115", "", "bad", -1, 2000]) == [
        100.0,
        50.0,
        75.0,
        115.0,
    ]
    assert cost_model.parse_declared_speeds("1.15") == [115.0]
    assert cost_model.parse_declared_speeds((2.0, 2.5)) == [200.0, 2.5]


def test_raw_and_measured_width_boundaries():
    assert cost_model.raw_width(-0.5) == 0
    assert cost_model.raw_width(0.0) == 0
    assert cost_model.raw_width(1.0) == cost_model.BAR_W
    assert cost_model.raw_width(1.5) == cost_model.BAR_W

    assert cost_model.measured_width(0) == 0
    assert cost_model.measured_width(6) == 5
    assert cost_model.measured_width(175) == 174
    assert cost_model.measured_width(180) == 180
    assert cost_model.measured_width(200) == 180


@pytest.mark.parametrize("rate,expected_first_cycle", [(100.0, 30), (50.0, 60), (75.0, 40), (115.0, 27)])
def test_build_sequence_deterministic_and_neg_halving(rate: float, expected_first_cycle: int):
    seq = cost_model.build_sequence(rate, max_frames=3000)
    assert seq is not None
    widths, counts, caps, cycle_start, cycle_len = seq
    assert int(cycle_len[0]) == expected_first_cycle
    assert len(widths) == 3000

    # 局内负费（normal_speed // 2）周期应翻倍（允许 ±1 帧定点舍入）
    neg_speed = max(1, int(round(cost_model.SPEED * rate / 100.0)) // 2)
    seq_neg = cost_model.build_sequence(rate, max_frames=3000, speed=neg_speed)
    assert seq_neg is not None
    assert abs(int(seq_neg[4][0]) - expected_first_cycle * 2) <= 2


def test_build_sequence_rates_properties():
    assert cost_model.build_sequence(0.0) is None
    assert cost_model.build_sequence(-10.0) is None

    # 100%: 第一个周期 30 帧，严格匹配实测 28 帧填充宽度，且条帽在 1/30 亮起
    widths, counts, caps, cycle_start, cycle_len = cost_model.build_sequence(100.0, max_frames=5000)
    assert int(cycle_len[0]) == 30
    assert widths[:30].tolist() == [0, 0] + EMPIRICAL_FILL_WIDTHS_100
    assert counts[0] == cost_model.ZERO and counts[1] == cost_model.ZERO
    assert caps[0] == 0 and caps[1] == 1
    assert all(counts[2:30] == cost_model.FILL)
    assert cycle_start[0] == 0 and cycle_start[30] == 30
    # 5000 帧内 fp24 累加误差会产生 31 帧周期（末尾满条 180）
    assert int(cycle_len.max()) == 31
    assert np.any(counts == cost_model.FULL)

    # 50%: 一费 60 帧
    w50, _, _, _, cl50 = cost_model.build_sequence(50.0, max_frames=1000)
    assert int(cl50[0]) == 60
    assert w50[0] == 0 and w50[59] > 170

    # 75%: 一费 40 帧
    _, _, _, _, cl75 = cost_model.build_sequence(75.0, max_frames=1000)
    assert int(cl75[0]) == 40

    # 115%: 3000 / 115 ≈ 26.087 帧，前几个周期应落在 {26, 27}
    _, _, _, _, cl115 = cost_model.build_sequence(115.0, max_frames=1000)
    assert set(int(x) for x in np.unique(cl115[:500])) == {26, 27}


# ---------------------------------------------------------------------------
# 2. cost_calib (infer_rate / split_cycles / LiveCalibrator)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rate", "negative"),
    [
        (100.0, False),
        (50.0, False),
        (75.0, False),
        (115.0, False),
        (100.0, True),
        (50.0, True),
    ],
)
def test_infer_rate_identifies_exact_rate(rate: float, negative: bool):
    widths = cost_calib.model_cycle_widths(rate, negative)
    assert len(widths) >= 20
    cands = cost_calib.infer_rate(widths, negative=negative, observed_frames=len(widths))
    assert cands and cands[0].ok
    assert cands[0].rate == pytest.approx(rate)
    assert cands[0].cycle_frames == len(widths)

    # 即使每 3 帧漏采 1 帧，集合匹配 + 周期帧数依然能精确命中
    sparse = [w for idx, w in enumerate(widths) if idx % 3 != 0]
    cands_sparse = cost_calib.infer_rate(sparse, negative=negative, observed_frames=len(widths))
    assert cands_sparse and cands_sparse[0].ok
    assert cands_sparse[0].rate == pytest.approx(rate)


def test_infer_rate_empty_returns_empty():
    assert cost_calib.infer_rate([], negative=False) == []
    assert cost_calib.infer_rate([0, 0, 180], negative=False) == []


def test_split_cycles_and_negative_flag_stability():
    widths, _, caps, _, cycle_len = cost_model.build_sequence(100.0, max_frames=120)
    w_list = [int(x) for x in widths[:95]]
    c_list = [bool(x) for x in caps[:95]]
    # 第一周期稳定 False（夹带 None 观测）；第二周期中途翻转 -> None；第三周期稳定 True
    negs: list[bool | None] = [False] * 30 + [False] * 15 + [True] * 15 + [True] * 35
    negs[5] = None

    cycles = cost_calib.split_cycles(w_list, c_list, negs)
    assert len(cycles) == 3
    assert cycles[0][1] is False
    assert cycles[1][1] is None
    assert cycles[2][1] is True
    assert cycles[0][3] == 0 and cycles[0][4] == int(cycle_len[0])


def _synthetic_stream(rate: float, negative: bool, n_frames: int = 420):
    normal = max(1, int(round(cost_model.SPEED * rate / 100.0)))
    speed = max(1, normal // 2) if negative else normal
    acc = 0
    out: list[tuple[int, bool, bool]] = []
    for _ in range(n_frames):
        w = cost_model.measured_width(cost_model.raw_width(acc / float(cost_model.SCALE)))
        nxt = acc + speed
        if nxt + cost_model.EPS >= cost_model.SCALE:
            nxt -= cost_model.SCALE
        nw = cost_model.measured_width(cost_model.raw_width(nxt / float(cost_model.SCALE)))
        cap = (w == 0) and (nw > 0)
        out.append((w, cap, negative))
        acc = nxt
    return out


@pytest.mark.parametrize(
    ("rate", "negative", "per_logic", "speed_m", "skip_every"),
    [
        (100.0, False, 2, 1.0, 0),
        (75.0, False, 1, 2.0, 0),
        (50.0, False, 2, 1.0, 0),
        (100.0, True, 2, 1.0, 0),
        (50.0, True, 2, 1.0, 0),
        (50.0, True, 1, 2.0, 0),
        (50.0, True, 2, 1.0, 7),
    ],
)
def test_live_calibrator_converges_under_various_capture_conditions(
    rate: float,
    negative: bool,
    per_logic: int,
    speed_m: float,
    skip_every: int,
):
    states = _synthetic_stream(rate, negative, n_frames=420)
    cal = cost_calib.LiveCalibrator(timeout_s=999.0, t0=0.0)
    t = 0.0
    dt = 1.0 / (30.0 * speed_m)
    for i, (w, cap, neg) in enumerate(states):
        if skip_every and i % skip_every == 0:
            t += dt
            continue
        for _ in range(per_logic):
            cal.feed(w, cap, neg, m=speed_m, bullet=False, running=True, t=t)
            t += dt / per_logic
        if cal.done:
            break

    assert cal.done and cal.ok and cal.result is not None
    assert cal.result.rate == pytest.approx(rate)
    assert cal.negative is negative


def test_live_calibrator_fractional_cycle_115_percent():
    # 115% 一费 26.087 帧（27/26 交替），单周期 ±1px 集合匹配下 114% 与 115% 同为 extra=0 顶候选
    states = _synthetic_stream(115.0, False, n_frames=200)
    cal = cost_calib.LiveCalibrator(timeout_s=999.0, t0=0.0)
    t = 0.0
    dt = 1.0 / 30.0
    for w, cap, neg in states:
        for _ in range(2):
            cal.feed(w, cap, neg, m=1.0, bullet=False, running=True, t=t)
            t += dt / 2.0
        if cal.done:
            break

    assert cal.done and cal.ok and cal.result is not None
    assert abs(cal.result.rate - 115.0) <= 1.0
    assert any(c.rate == pytest.approx(115.0) and c.ok and c.extra == 0 for c in cal.candidates)
    assert cal.negative is False


def test_live_calibrator_ignores_paused_time_and_handles_timeout():
    # 暂停期间墙钟前进，但不累计逻辑帧
    states = _synthetic_stream(100.0, False, n_frames=120)
    cal = cost_calib.LiveCalibrator(timeout_s=999.0, t0=0.0)
    t = 0.0
    dt = 1.0 / 30.0
    for idx, (w, cap, neg) in enumerate(states):
        if idx == 45:
            # 模拟暂停 1 秒（分成若干拍，每拍 0.1s）
            for _ in range(10):
                cal.feed(w, cap, neg, m=1.0, running=False, t=t)
                t += 0.1
        cal.feed(w, cap, neg, m=1.0, running=True, t=t)
        t += dt
        if cal.done:
            break
    assert cal.done and cal.ok and cal.result is not None
    assert cal.result.rate == pytest.approx(100.0)

    # 超时应结束并标记 ok=False
    cal_timeout = cost_calib.LiveCalibrator(timeout_s=5.0, t0=0.0)
    cal_timeout.feed(50, False, False, t=0.0)
    assert not cal_timeout.done
    cal_timeout.feed(50, False, False, t=6.0)
    assert cal_timeout.done and not cal_timeout.ok
    assert "超时" in cal_timeout.note


# ---------------------------------------------------------------------------
# 3. cost_sign (SIGN_ROI_REF / read_sign_roi / sign_detail_roi / legacy compat)
# ---------------------------------------------------------------------------


def _make_sign_roi(
    width: int = 85,
    height: int = 11,
    *,
    bg: int = 50,
    stroke_len: int = 0,
    stroke_val: int = 255,
    digit_len: int = 6,
    digit_val: int = 255,
) -> np.ndarray:
    """合成减号 ROI 灰度图：可选数字竖笔画 + 可选水平横杠。"""
    roi = np.full((height, width), bg, dtype=np.uint8)
    if digit_len > 0:
        x1 = width - 4
        x0 = max(0, x1 - digit_len)
        roi[:, x0:x1] = digit_val
    if stroke_len > 0:
        y0 = max(0, height // 2 - 2)
        y1 = min(height, y0 + 4)
        x0 = 4
        x1 = min(width, x0 + stroke_len)
        roi[y0:y1, x0:x1] = stroke_val
    return roi


def test_sign_roi_ref_coordinates():
    assert cost_sign.SIGN_ROI_REF == (1790, 768, 1875, 779)


def test_read_sign_roi_positive_negative_and_short_strokes():
    # 纯白 31px 减号 -> True
    neg_roi = _make_sign_roi(stroke_len=31, stroke_val=255, digit_len=6)
    neg, run, p99, thr = cost_sign.sign_detail_roi(neg_roi)
    assert neg is True
    assert run == 31
    assert p99 == pytest.approx(255.0)
    assert thr == pytest.approx(255.0 * 0.95)
    assert cost_sign.read_sign_roi(neg_roi) is True

    # h264 压缩白电平到 240 的 31px 减号 -> 依然检出 True
    compressed_roi = _make_sign_roi(stroke_len=31, stroke_val=240, digit_len=6, digit_val=240)
    assert cost_sign.read_sign_roi(compressed_roi) is True

    # 无减号，仅正常数字短笔画（6px / 15px / 23px / 临界 26px）-> False 防误判
    for stroke in (0, 6, 15, 23, 26):
        pos_roi = _make_sign_roi(stroke_len=stroke, digit_len=6, digit_val=255)
        assert cost_sign.read_sign_roi(pos_roi) is False, f"stroke={stroke} 不应误判负费"

    # 临界 27px -> True
    edge_roi = _make_sign_roi(stroke_len=27, digit_len=6, digit_val=255)
    assert cost_sign.read_sign_roi(edge_roi) is True

    # 两段断开的 15px 笔画（中间隔 1px 暗像素）-> 最长连续仅 15px，防误判
    split_roi = np.full((11, 85), 50, dtype=np.uint8)
    split_roi[4:8, 10:25] = 255
    split_roi[4:8, 26:41] = 255
    neg_split, run_split, _, _ = cost_sign.sign_detail_roi(split_roi)
    assert neg_split is False
    assert run_split == 15

    # 全暗画面（无白色数字，p99 < 220）-> None（未知，保持上一状态）
    dark_roi = np.full((11, 85), 80, dtype=np.uint8)
    assert cost_sign.read_sign_roi(dark_roi) is None
    assert cost_sign.sign_detail_roi(np.empty((0, 0), dtype=np.uint8)) == (None, 0, 0.0, 0.0)


def test_read_sign_roi_scales_across_resolutions_and_readonly_buffers():
    # 2560x1600 / 2560x1440: ROI 宽约 113px，减号约 41px，亮背景数字笔画可达 31px
    roi_1600_neg = _make_sign_roi(width=113, height=15, stroke_len=41, digit_len=8)
    roi_1600_neg.setflags(write=False)
    assert cost_sign.read_sign_roi(roi_1600_neg) is True

    roi_1600_digit = _make_sign_roi(width=113, height=15, stroke_len=31, digit_len=8)
    roi_1600_digit.setflags(write=False)
    assert cost_sign.read_sign_roi(roi_1600_digit) is False

    # 1280x720: ROI 宽约 57px，减号约 21px，数字笔画约 15px
    roi_720_neg = _make_sign_roi(width=57, height=7, stroke_len=21, digit_len=4)
    assert cost_sign.read_sign_roi(roi_720_neg) is True

    roi_720_digit = _make_sign_roi(width=57, height=7, stroke_len=15, digit_len=4)
    assert cost_sign.read_sign_roi(roi_720_digit) is False

    # BGR 3 通道只读 ROI 也能安全处理且不原地修改
    bgr_roi = np.stack([roi_1600_neg, roi_1600_neg, roi_1600_neg], axis=-1)
    bgr_roi.setflags(write=False)
    assert cost_sign.read_sign_roi(bgr_roi) is True


def test_read_sign_full_frame_compat():
    x0, y0, x1, y1 = cost_sign.SIGN_ROI_REF
    for has_minus in (False, True):
        frame = np.full((1080, 1920), 50, dtype=np.uint8)
        frame[760:790, 1845:1851] = 255
        if has_minus:
            frame[772:776, 1824:1855] = 255
        frame.setflags(write=False)

        assert cost_sign.read_sign(frame) is has_minus
        assert cost_sign.sign_detail(frame) == cost_sign.sign_detail_roi(frame[y0:y1, x0:x1])
