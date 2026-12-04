"""从 ``out/nav_shots`` 的截图和录像裁出识别模板，写到 ``waa/templates/stage_nav``。

补字模：把新截图放进 ``out/nav_shots``，在下面 ``MAP_GLYPHS`` / ``DETAIL_GLYPHS``
里加一行，再运行本工具。只裁按钮、单字这类小块，不含账号信息。
"""

from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(ROOT))

from waa.perception import nav_detector as nd  # noqa: E402

SHOTS = ROOT / "out" / "nav_shots"
OUT = ROOT.joinpath(*nd.TEMPLATE_DIR)

DETAIL_1_7 = "A1_20261202_145640_208_1920x1080.png"
DETAIL_1_1 = "A4_20261202_150207_621_1920x1080.png"
DETAIL_1_10 = "A5_20261202_150229_393_1920x1080.png"
DETAIL_RAID = "A10_20261202_150402_985_1920x1080.png"
MAP_1_1 = "A4_20261202_150259_900_1920x1080.png"
MAP_1_12 = "A5_20261202_150307_898_1920x1080.png"
SETTLE = "A8_20261202_150018_966_1920x1080.png"
FAILED = "A9_20261202_150116_605_1920x1080.png"
QUIT = "quit_20261204_150448_779_1920x1080.png"  # 1-7 战斗里点齿轮弹出的放弃行动确认框
SQUADS = {
    "normal": "A12-普通_20261202_145846_175_1920x1080.png",
    "practice": "A12-演习_20261202_145811_742_1920x1080.png",
    "raid": "A10-普通_20261202_150423_557_1920x1080.png",
}

PATCH_SOURCES = {
    "settle": SETTLE,
    "failed": FAILED,
    "chapter_bar": MAP_1_1,
    "btn_start": DETAIL_1_7,
    "btn_raid_start": DETAIL_RAID,
    "btn_practice": DETAIL_1_7,
    "btn_normal_difficulty": DETAIL_RAID,
    "proxy_off": DETAIL_1_7,
    "btn_info": MAP_1_1,
    "quit_door": QUIT,
    "quit_ask": QUIT,
    "quit_btn": QUIT,
}
# 战斗画面没有截图，从录像取：名字 -> (录像, 第几秒)
VIDEO_PATCHES = {"hud_enemy": ("V1.mp4", 30.0), "hud_leak": ("V1.mp4", 6.0)}
OP_MAP = (MAP_1_1, (918, 478, 1002, 495))
OP_DETAIL = (DETAIL_1_7, (1284, 150, 1385, 164))

# 地图字模：(截图, OPERATION 左上角 x, y, 代号, 是否深色字)
MAP_GLYPHS = [
    (MAP_1_1, 918, 478, "1-1", True),
    (MAP_1_1, 1347, 478, "1-2", False),
    (MAP_1_1, 1619, 636, "1-3", True),
    (MAP_1_12, 117, 646, "1-10", True),
    (DETAIL_1_7, 79, 478, "1-6", True),
    (DETAIL_1_7, 793, 298, "1-7", True),
    (DETAIL_1_10, 447, 478, "1-9", True),
]
# 扣血标记「−N」的数字：(截图, N)。1-7 不放人漏怪时连拍的；还缺 6、0
LEAK_DIGITS = [
    ("leak_20261204_150533_344_1920x1080.png", "1"),
    ("leakseq_03.png", "2"),
    ("leak_20261204_150537_707_1920x1080.png", "3"),
    ("leak_20261204_150542_112_1920x1080.png", "4"),
    ("leak_20261204_150546_554_1920x1080.png", "5"),
    ("leak_20261204_150551_031_1920x1080.png", "7"),
    ("leak_20261204_150555_487_1920x1080.png", "8"),
    ("leak_20261204_150559_946_1920x1080.png", "9"),
]
# 详情页字模：(截图, 代号左边界 x, 代号)
DETAIL_GLYPHS = [
    (DETAIL_1_7, 1384, "1-7"),
    (DETAIL_1_1, 1384, "1-1"),
    (DETAIL_1_10, 1384, "1-10"),
]


def load(name: str) -> np.ndarray:
    img = cv2.imdecode(np.fromfile(SHOTS / name, dtype=np.uint8), cv2.IMREAD_COLOR)
    frame = None if img is None else nd.normalize_frame(img)
    if frame is None:
        raise SystemExit(f"截图读不出来或不是 16:9：{name}")
    return frame


def gray(name: str) -> np.ndarray:
    return cv2.cvtColor(load(name), cv2.COLOR_BGR2GRAY)


def video_gray(name: str, sec: float) -> np.ndarray:
    cap = cv2.VideoCapture(str(SHOTS / name))
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(sec * 60))
    ok, img = cap.read()
    cap.release()
    frame = nd.normalize_frame(img) if ok else None
    if frame is None:
        raise SystemExit(f"录像读不出来或不是 16:9：{name} {sec}")
    return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)


def save(img: np.ndarray, *parts: str) -> None:
    path = OUT.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise SystemExit(f"编码失败：{path}")
    buf.tofile(path)
    print(path.relative_to(ROOT))


def collect(glyphs: nd.Glyphs | None, code: str, found: dict[str, np.ndarray], src: str) -> None:
    chars = code.replace("-", "")
    if glyphs is None or len(glyphs.images) != len(chars) or glyphs.hyphen_at != code.index("-"):
        raise SystemExit(f"切字失败：{src} 的 {code}")
    for c, img in zip(chars, glyphs.images, strict=True):
        found.setdefault(c, img)  # 同一个字用第一次出现的


def main() -> int:
    for name, src in PATCH_SOURCES.items():
        x0, y0, x1, y1 = nd.PATCH_BOXES[name]
        save(gray(src)[y0:y1, x0:x1], f"{name}.png")
    for name, (src, sec) in VIDEO_PATCHES.items():
        x0, y0, x1, y1 = nd.PATCH_BOXES[name]
        save(video_gray(src, sec)[y0:y1, x0:x1], f"{name}.png")
    for out_name, (src, (x0, y0, x1, y1)) in (("op_map", OP_MAP), ("op_detail", OP_DETAIL)):
        save(gray(src)[y0:y1, x0:x1], f"{out_name}.png")
    for mode, src in SQUADS.items():
        small, _hue = nd.squad_features(load(src))
        save(small[4:-4, 3:-3], f"squad_{mode}.png")  # 留一圈余量给匹配

    found: dict[str, np.ndarray] = {}
    for src, x, y, code, dark in MAP_GLYPHS:
        roi = gray(src)[
            y + nd.NODE_CODE_DY[0] : y + nd.NODE_CODE_DY[1],
            x + nd.NODE_CODE_DX[0] : x + nd.NODE_CODE_DX[1],
        ]
        collect(nd.split_code(roi, dark_text=dark, glyph_h=nd.NODE_GLYPH_H), code, found, src)
    for c, img in found.items():
        save(img, "glyph_map", f"{c}.png")

    found = {}
    for src, x, code in DETAIL_GLYPHS:
        roi = gray(src)[
            nd.DETAIL_CODE_Y[0] : nd.DETAIL_CODE_Y[1], x : x + nd.DETAIL_CODE_W
        ]
        collect(
            nd.split_code(
                roi, dark_text=False, glyph_h=nd.DETAIL_GLYPH_H, header=True
            ),
            code,
            found,
            src,
        )
    for c, img in found.items():
        save(img, "glyph_detail", f"{c}.png")

    for src, digit in LEAK_DIGITS:
        digits = nd.split_leak_digits(load(src))
        if digits is None or len(digits) != 1:
            raise SystemExit(f"切字失败：{src} 的 −{digit}")
        save(digits[0], "glyph_leak", f"{digit}.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
