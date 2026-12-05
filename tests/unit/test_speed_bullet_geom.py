"""子弹时间图标「>>>」：下面站着敌人、和第三个箭头连成一块时也要认出来（步骤 6-⑤，1-7 第 1020 帧）。"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from waa.perception.hud_detector import read_speed_roi_geom

HUD = Path(__file__).resolve().parents[1] / "fixtures" / "hud"


def _gray(name: str) -> np.ndarray:
    return cv2.imdecode(np.fromfile(HUD / name, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)


def test_clean_bullet_icon() -> None:
    assert read_speed_roi_geom(_gray("speed_bullet_clean.png"))[1:] == (True, True)


def test_bullet_icon_with_enemy_hood_below() -> None:
    # 实机截图：敌人兜帽接在第三个箭头下面，整块高 40（以前上限 32，认成「不是子弹时间」）
    assert read_speed_roi_geom(_gray("speed_bullet_enemy_below.png"))[1:] == (True, True)


def _chevrons(img: np.ndarray, x0: int = 17, y0: int = 47) -> None:
    for i in range(3):
        x = x0 + i * 22
        pts = np.array([[x, y0], [x + 26, y0 + 13], [x, y0 + 26]], np.int32)
        cv2.fillPoly(img, [pts], 100)


def test_tall_blob_without_chevrons_is_not_bullet() -> None:
    img = np.full((105, 100), 23, np.uint8)
    cv2.rectangle(img, (17, 47), (83, 87), 100, -1)  # 一整块方的，左边不是箭头的高度
    assert read_speed_roi_geom(img)[1] is False


def test_synthetic_chevrons_with_blob_under_third() -> None:
    img = np.full((105, 100), 23, np.uint8)
    _chevrons(img)
    cv2.ellipse(img, (76, 82), (10, 10), 0, 0, 360, 80, -1)  # 接在第三个箭头下面
    assert read_speed_roi_geom(img)[1:] == (True, True)
