#!/usr/bin/env python
"""倍速键识别的离线回归。

覆盖：
- 实机素材 1X / 2X 互认，交叉分必须明显低
- 空白/噪声/加载画面必须 UNKNOWN（不能报出根本不存在的 2X）
- HUD 淡入期（半透明）要能靠归一化认出 1X
- 模板存盘/加载往返一致
"""

from __future__ import annotations

import os
import sys

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from waa.core.speed_icon import (  # noqa: E402
    SpeedIconDetector, SpeedState, crop_speed_roi,
)

TPL_DIR = os.path.join(ROOT, "waa", "templates", "speed_icon")
CHECKS: list[bool] = []


def check(ok: bool, msg: str) -> None:
    CHECKS.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {msg}")


def fixture(name: str):
    for base in (os.path.join(ROOT, "out", "bar_shots"),
                 os.path.join(ROOT, "archive", "bar_shots")):
        path = os.path.join(base, name)
        if os.path.isfile(path):
            img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
            if img is not None:
                return img
    return None


def video_path(name: str):
    for base in (os.path.join(ROOT, "archive", "videos"),):
        path = os.path.join(base, name)
        if os.path.isfile(path):
            return path
    p = os.path.join(r"C:\Users", os.environ.get("USERNAME", ""), "Videos",
                     f"2026-11-29 {name}.mp4")
    return p if os.path.isfile(p) else None


def test_fixtures() -> None:
    print("实机素材：")
    det = SpeedIconDetector()
    loaded = det.load_templates(TPL_DIR)
    check(loaded == 2, f"加载预置模板 2 个（实际 {loaded}）")

    g1 = fixture("_speed_1x_roi.png")
    g2 = fixture("_speed_2x_roi.png")
    if g1 is None or g2 is None:
        raise SystemExit("缺少 _speed_1x_roi.png / _speed_2x_roi.png")

    st = det.classify(g1)
    check(st == SpeedState.SPEED_1X and det.last_score > 0.95,
          f"1X 素材 -> 1X（{det.last_source}, {det.last_score:.3f}）")
    st = det.classify(g2)
    check(st == SpeedState.SPEED_2X and det.last_score > 0.95,
          f"2X 素材 -> 2X（{det.last_source}, {det.last_score:.3f}）")

    # 交叉分必须明显低，否则阈值 0.85 没有意义
    sc_12 = cv2.matchTemplate(g1, det._templates[2], cv2.TM_CCOEFF_NORMED).max()
    sc_21 = cv2.matchTemplate(g2, det._templates[1], cv2.TM_CCOEFF_NORMED).max()
    check(sc_12 < 0.75 and sc_21 < 0.75,
          f"交叉分足够低（1X 对 2X 模板 {sc_12:.3f}，反向 {sc_21:.3f}）")


def test_negative() -> None:
    print("负样本（必须 UNKNOWN）：")
    det = SpeedIconDetector()
    det.load_templates(TPL_DIR)
    rng = np.random.default_rng(0)
    cases = {
        "纯色": np.full((105, 100), 45, np.uint8),
        "缓渐变": np.clip(40 + 0.8 * np.arange(100)[None, :].repeat(105, 0),
                          0, 255).astype(np.uint8),
        "噪声": rng.integers(20, 90, (105, 100)).astype(np.uint8),
        "亮噪声": rng.integers(120, 200, (105, 100)).astype(np.uint8),
    }
    for name, img in cases.items():
        st = det.classify_boosted(np.ascontiguousarray(img))
        check(st == SpeedState.UNKNOWN, f"{name} -> UNKNOWN（实际 {st.name}）")


def test_video() -> None:
    path = video_path("17-21-15")
    if path is None:
        print("跳过录像用例（找不到 17-21-15.mp4）")
        return
    print("录像用例：")
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS)
    det = SpeedIconDetector()
    det.load_templates(TPL_DIR)

    def at(t: float):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(round(t * fps)))
        ok, frame = cap.read()
        return crop_speed_roi(frame) if ok else None

    # 淡入第一帧：半透明，靠归一化认出
    roi = at(7.500)
    st = det.classify_boosted(roi)
    check(st == SpeedState.SPEED_1X,
          f"淡入期 7.500s -> 1X（{det.last_source}, {det.last_score:.2f}）")

    # 战斗中
    roi = at(20.0)
    st = det.classify_boosted(roi)
    check(st == SpeedState.SPEED_1X and det.last_score > 0.95,
          f"战斗中 20.0s -> 1X（{det.last_score:.2f}）")

    # 黑屏 / 未进关：不能报 2X
    roi = at(0.0)
    st = det.classify_boosted(roi)
    check(st != SpeedState.SPEED_2X,
          f"黑屏 0.0s 不报 2X（实际 {st.name}）")
    cap.release()


def test_roundtrip() -> None:
    print("模板存盘往返：")
    out = os.path.join(ROOT, "out", "_speed_tpl_test")
    det = SpeedIconDetector()
    for key in (1, 2):
        img = fixture("_speed_1x_roi.png" if key == 1 else "_speed_2x_roi.png")
        ys, xs = ((22, 66), (10, 80)) if key == 1 else ((20, 66), (6, 86))
        det._templates[key] = np.ascontiguousarray(
            crop_speed_roi(img)[ys[0]:ys[1], xs[0]:xs[1]])
    saved = det.save_templates(out)
    det2 = SpeedIconDetector()
    loaded = det2.load_templates(out)
    check(saved == 2 and loaded == 2, f"存 {saved} / 载 {loaded}")
    g1 = fixture("_speed_1x_roi.png")
    check(det2.classify(g1) == SpeedState.SPEED_1X,
          "重新加载后仍认得 1X")


def main() -> int:
    test_fixtures()
    test_negative()
    test_video()
    test_roundtrip()
    bad = len([x for x in CHECKS if not x])
    print(f"\nRESULT: {'ALL PASS' if bad == 0 else f'{bad} FAILED'}"
          f"（{len(CHECKS)} 项）")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
