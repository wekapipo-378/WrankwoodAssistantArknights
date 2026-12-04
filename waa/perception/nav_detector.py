"""自动重进关卡的只读画面识别：认出当前是哪个画面、上面写了什么。

纯函数式，不点游戏、不依赖 Win32。画面统一到 1920x1080 后识别；拿不准一律「未知」。
代号靠逐字比对（Windows OCR 读不出代号字体），关卡名靠 OCR，按钮靠小模板。
模板由 ``tools/nav_build_templates.py`` 从用户自己的截图裁出。
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

import cv2
import numpy as np

from ..paths import asset_path
from .stage_detector import START_DEFAULT_THRESHOLD, start_screen_score

if TYPE_CHECKING:
    from .ocr_service import OcrService

PageKind = Literal[
    "settle", "failed", "map", "detail", "squad", "quit", "unknown", "unsupported"
]
Difficulty = Literal["normal", "raid"]
SquadMode = Literal["normal", "practice", "raid"]
Blocker = Literal["quick_menu", "story_drawer", "save_proxy", "fixed_squad"]
GlyphSet = Literal["map", "detail"]
HudRead = Literal["clean", "leak"]  # 战斗中：没扣血 / 扣过血
Box = tuple[int, int, int, int]
OcrLines = Callable[[np.ndarray], list[str]]


def ocr_lines(service: OcrService) -> OcrLines:
    """把 WAA 的文字识别包成详情页读关卡名要的样子：小图进，文字行出。"""
    return lambda img: [str(line.get("text") or "") for line in service.ocr_text_boxes(img)]

REF_W, REF_H = 1920, 1080
ASPECT_TOLERANCE = 0.012
TEMPLATE_DIR = ("waa", "templates", "stage_nav")

# 固定位置的小模板：名字 -> 1920x1080 下的 (x0, y0, x1, y1)
PATCH_BOXES: dict[str, Box] = {
    "settle": (88, 268, 526, 424),  # 行动结束 / MISSION RESULTS
    "failed": (190, 470, 625, 625),  # 任务失败 / MISSION FAILED
    "chapter_bar": (1585, 980, 1672, 1004),  # 地图右下章节条中间的 EPISODE
    "btn_start": (1690, 955, 1860, 1005),  # 开始行动
    "btn_raid_start": (1690, 955, 1860, 1005),  # 开始突袭
    "btn_practice": (1440, 955, 1545, 1015),  # 演习
    "btn_normal_difficulty": (1010, 955, 1180, 1025),  # 普通难度（只有突袭页有）
    "proxy_off": (1640, 865, 1780, 915),  # 代理指挥（没勾 / 锁着）
    "btn_info": (590, 26, 660, 92),  # 左上 ⓘ，快捷菜单拉下时被盖住
    "hud_enemy": (722, 8, 800, 76),  # 战斗上方的 ENEMY 图标
    "hud_leak": (1240, 16, 1300, 50),  # 扣血后血量右边的「盾牌 ×」
    # 放弃行动确认框（战斗里按 V 或点齿轮）：门图标、「是否放弃行动？」、右半边「放弃行动」
    "quit_door": (905, 110, 1065, 320),
    "quit_ask": (864, 708, 1116, 756),
    "quit_btn": (1355, 838, 1525, 883),
}
PATCH_PAD = 8
PATCH_MIN = 0.90
# 同一块按钮的两种文字（开始行动 / 开始突袭）互认分是 0.67，要拉开差距才算
PATCH_MARGIN = 0.15
# 章节条是半透明的，底色随背景变，只比文字轮廓：地图最低 0.91，其它画面最高 0.32
# HUD 背景是地图、低血量时整条变红，也只比轮廓
EDGE_PATCHES = frozenset({"chapter_bar", "hud_enemy", "hud_leak", "quit_door"})
CHAPTER_BAR_MIN = 0.80
HUD_MIN = 0.80  # 清楚的 HUD 0.85 以上，淡入淡出 0.57~0.69，其它画面不到 0.45
LEAK_MIN = 0.80  # 扣过血最低 0.95
CLEAN_MAX = 0.55  # 没扣血最高 0.40；夹在中间算看不清
QUIT_PATCHES = ("quit_door", "quit_ask", "quit_btn")  # 三块都像才算放弃行动确认框

# 扣血标记「盾牌 × −N」：N = 这一把一共扣了几点血，白字红底
LEAK_MARK_BOX: Box = (1240, 14, 1340, 52)
LEAK_WHITE = 170  # 三个通道都比这亮才算白字
LEAK_DIGIT_H = 16  # 数字归一后的高度
LEAK_DIGIT_CANVAS = 20
LEAK_DIGIT_MIN = 0.80
LEAK_DIGIT_MARGIN = 0.10

# 底下的画面认得出，但上面盖着东西，一律算「未知」：
BTN_INFO_MIN = 0.80  # 地图上没盖快捷菜单 0.94 以上，盖着最高 0.49
NAV_BAR_BOX: Box = (110, 40, 220, 84)
NAV_BAR_MAX = 90.0  # 详情页返回条平均亮度 43~49，剧情抽屉拉出时 205
SQUAD_TAB_BOX: Box = (160, 1010, 1780, 1070)
SQUAD_TAB_MIN = 0.15  # 选中的编队页签是蓝的，占 0.20；代理编队、正在提交时 0
# 结算页右侧「是否将此阵容保存为代理指挥阵容」：左黑右红，各一个白圆
SAVE_RED_BOX: Box = (1640, 372, 1740, 416)
SAVE_DARK_BOX: Box = (1340, 372, 1440, 416)
SAVE_CIRCLE_BOXES: tuple[Box, Box] = ((1454, 380, 1478, 404), (1756, 380, 1780, 404))
SAVE_RED_MIN = 0.6  # 有弹窗 0.91 以上，没有最高 0.38
SAVE_DARK_MAX = 60.0
SAVE_CIRCLE_MIN = 0.4

PRACTICE_BTN_BOX: Box = (1260, 950, 1420, 1020)
PRACTICE_ENABLED_MIN = 130.0  # 可点 173~180，代理勾着被禁用 77
PROXY_BOX: Box = (1660, 872, 1700, 908)
PROXY_ON_MIN = 100.0

SQUAD_BTN_BOX: Box = (1554, 550, 1758, 970)
SQUAD_BTN_SCALE = 0.25
SQUAD_MIN = 0.85
SQUAD_MARGIN = 0.10

# 地图节点：黑条里的 OPERATION 定位，代号在它正下方
NODE_MIN = 0.65
NODE_CODE_DX = (-12, 103)
NODE_CODE_DY = (19, 62)
NODE_GLYPH_H = (26, 36)

# 详情页：小字 OPERATION 定位，代号在它右边，关卡名在它下边
DETAIL_LABEL_SEARCH: Box = (1080, 120, 1480, 180)
DETAIL_LABEL_MIN = 0.80
DETAIL_CODE_Y = (118, 172)
DETAIL_CODE_W = 300
DETAIL_GLYPH_H = (30, 42)
HEADER_WHITE = 200
DETAIL_NAME_Y = (165, 225)
DETAIL_NAME_W = 260

GLYPH_H = 40
GLYPH_CANVAS = 56
GLYPH_MIN = 0.90
GLYPH_MARGIN = 0.10
UNKNOWN_GLYPH = "?"


@dataclass(frozen=True)
class MapNode:
    code: str  # 认不出的字写成 "?"
    x: int  # 代号中心，1920x1080 坐标
    y: int
    score: float  # OPERATION 定位分
    glyph_score: float  # 最差那个字的分


@dataclass(frozen=True)
class DetailInfo:
    code: str
    glyph_score: float
    name: str | None  # 没给 OCR 时是 None
    difficulty: Difficulty | None
    practice_enabled: bool
    proxy_on: bool | None  # 突袭页没有这个框


@dataclass(frozen=True)
class NavPage:
    kind: PageKind
    nodes: tuple[MapNode, ...] = ()
    detail: DetailInfo | None = None
    squad_mode: SquadMode | None = None
    blocker: Blocker | None = None  # 因为盖着什么才算「未知」
    hud: HudRead | None = None  # 战斗画面看得清时才有；战斗中 kind 是「未知」
    leak: int | None = None  # 扣过血时读出的一共扣了几点血；读不出是 None
    scores: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Glyphs:
    """一串代号切出来的字：``hyphen_at`` = 短横线前面有几个字。"""

    boxes: tuple[Box, ...]  # 相对传入图的 (x, y, w, h)
    images: tuple[np.ndarray, ...]
    hyphen_at: int


# ---- 基础 -----------------------------------------------------------------


def normalize_frame(bgr: np.ndarray) -> np.ndarray | None:
    """统一到 1920x1080；不是 16:9 返回 None。"""
    if bgr is None or getattr(bgr, "size", 0) == 0 or bgr.ndim != 3:
        return None
    h, w = bgr.shape[:2]
    if abs(w / h - REF_W / REF_H) > ASPECT_TOLERANCE:
        return None
    img = bgr[:, :, :3]
    if (w, h) == (REF_W, REF_H):
        return img
    interp = cv2.INTER_AREA if w > REF_W else cv2.INTER_CUBIC
    return cv2.resize(img, (REF_W, REF_H), interpolation=interp)


def _crop(img: np.ndarray, box: Box) -> np.ndarray:
    x0, y0, x1, y1 = box
    return img[max(0, y0) : min(img.shape[0], y1), max(0, x0) : min(img.shape[1], x1)]


def _match_max(img: np.ndarray, tpl: np.ndarray) -> float:
    if img.shape[0] < tpl.shape[0] or img.shape[1] < tpl.shape[1]:
        return -1.0
    score = float(cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED).max())
    return score if np.isfinite(score) else -1.0


def edges(gray: np.ndarray) -> np.ndarray:
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
    return cv2.convertScaleAbs(cv2.magnitude(gx, gy))


# ---- 代号切字 -------------------------------------------------------------


def _components(binary: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    n, _lab, stats, _c = cv2.connectedComponentsWithStats(binary, connectivity=8)
    return sorted(tuple(int(v) for v in stats[i]) for i in range(1, n))


def normalize_glyph(gray_bright_text: np.ndarray, box: Box) -> np.ndarray:
    x, y, w, h = box
    patch = gray_bright_text[y : y + h, x : x + w]
    gw = min(GLYPH_CANVAS, max(4, int(round(w * GLYPH_H / h))))
    patch = cv2.resize(patch, (gw, GLYPH_H), interpolation=cv2.INTER_LINEAR)
    canvas = np.full(
        (GLYPH_CANVAS, GLYPH_CANVAS), int(np.percentile(gray_bright_text, 20)), np.uint8
    )
    ox, oy = (GLYPH_CANVAS - gw) // 2, (GLYPH_CANVAS - GLYPH_H) // 2
    canvas[oy : oy + GLYPH_H, ox : ox + gw] = patch
    return cv2.normalize(canvas, None, 0, 255, cv2.NORM_MINMAX)


def split_code(
    gray: np.ndarray,
    *,
    dark_text: bool,
    glyph_h: tuple[int, int],
    header: bool = False,
) -> Glyphs | None:
    """把「数字-数字」切成单字；不是这个样子就返回 None。

    ``header``：详情页标题那一行，白字固定阈值，从左往右遇到小方点（后面是六边形）就停。
    """
    if gray.size == 0:
        return None
    bright = 255 - gray if dark_text else gray
    if header:
        _t, binary = cv2.threshold(bright, HEADER_WHITE, 255, cv2.THRESH_BINARY)
    else:
        _t, binary = cv2.threshold(bright, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    glyphs: list[Box] = []
    hyphens: list[Box] = []
    for x, y, w, h, area in _components(np.ascontiguousarray(binary)):
        if header and ((w <= 6 and h <= 6 and area >= 8) or h > glyph_h[1]):
            break
        if glyph_h[0] <= h <= glyph_h[1] and 4 <= w <= glyph_h[1]:
            glyphs.append((x, y, w, h))
        elif 2 <= h <= 8 and 7 <= w <= 26 and w >= 2 * h and area >= 0.7 * w * h:
            hyphens.append((x, y, w, h))
    if not 2 <= len(glyphs) <= 5:
        return None

    top = min(b[1] for b in glyphs)
    bottom = max(b[1] + b[3] for b in glyphs)
    if bottom - top > glyph_h[1] + 4:  # 不在同一行
        return None
    left, right = glyphs[0][0], glyphs[-1][0] + glyphs[-1][2]
    inside = [
        b
        for b in hyphens
        if left < b[0]
        and b[0] + b[2] < right
        and top + (bottom - top) * 0.35 < b[1] + b[3] / 2 < top + (bottom - top) * 0.8
    ]
    if len(inside) != 1:
        return None
    hx = inside[0][0] + inside[0][2] / 2
    hyphen_at = sum(1 for b in glyphs if b[0] + b[2] / 2 < hx)
    if not 1 <= hyphen_at < len(glyphs):
        return None
    # 字之间隔太远说明混进了别的东西
    row = sorted([*glyphs, inside[0]])
    gap = max(b[0] - (a[0] + a[2]) for a, b in zip(row, row[1:], strict=False))
    if gap > glyph_h[1]:
        return None
    return Glyphs(
        boxes=tuple(glyphs),
        images=tuple(normalize_glyph(bright, b) for b in glyphs),
        hyphen_at=hyphen_at,
    )


def split_leak_digits(frame: np.ndarray) -> tuple[np.ndarray, ...] | None:
    """切出扣血标记「−N」里的数字（1~2 个）；标记还在滑进来、或不是这个样子就返回 None。"""
    crop = _crop(frame, LEAK_MARK_BOX)
    if crop.size == 0:
        return None
    white = np.ascontiguousarray((crop.min(axis=2) > LEAK_WHITE).astype(np.uint8))
    comps = _components(white)
    minus = [c for c in comps if c[3] <= 3 and 7 <= c[2] <= 14]
    if len(minus) != 1:
        return None
    right_of = minus[0][0] + minus[0][2]
    boxes: list[list[int]] = []
    for x, y, w, h, area in comps:
        if x < right_of or area < 8 or not 6 <= h <= 20:
            continue
        if boxes and x < boxes[-1][0] + boxes[-1][2]:  # 「4」会断成两块，横向重叠就并起来
            bx, by, bw, bh = boxes[-1]
            x0, y0 = min(bx, x), min(by, y)
            boxes[-1] = [x0, y0, max(bx + bw, x + w) - x0, max(by + bh, y + h) - y0]
        else:
            boxes.append([x, y, w, h])
    if not 1 <= len(boxes) <= 2 or any(b[3] < 12 for b in boxes):
        return None
    out = []
    for x, y, w, h in boxes:
        gw = min(LEAK_DIGIT_CANVAS, max(2, round(w * LEAK_DIGIT_H / h)))
        patch = cv2.resize(white[y : y + h, x : x + w] * 255, (gw, LEAK_DIGIT_H))
        canvas = np.zeros((LEAK_DIGIT_CANVAS, LEAK_DIGIT_CANVAS), np.uint8)
        ox, oy = (LEAK_DIGIT_CANVAS - gw) // 2, (LEAK_DIGIT_CANVAS - LEAK_DIGIT_H) // 2
        canvas[oy : oy + LEAK_DIGIT_H, ox : ox + gw] = patch
        out.append(canvas)
    return tuple(out)


def digit_similarity(a: np.ndarray, b: np.ndarray) -> float:
    score = float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0])
    return score if np.isfinite(score) else -1.0


def glyph_similarity(image: np.ndarray, template: np.ndarray) -> float:
    return _match_max(image, template[5:-5, 5:-5])


# ---- 名字 / 代号比对 ------------------------------------------------------


def name_matches(read: str | None, expected: str) -> bool:
    """关卡名比对：去空格；不足 3 个字必须全对，3 个字以上最多错 1 个字。"""
    a = "".join((read or "").split())
    b = "".join(expected.split())
    if not a or not b:
        return False
    if len(b) < 3:
        return a == b
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b, strict=True)) <= 1


def detail_problems(detail: DetailInfo, *, code: str, name: str) -> list[str]:
    """详情页和目标关对不上的地方；空列表 = 全部符合（普通难度、代理没勾）。"""
    problems = []
    if detail.code != code:
        problems.append(f"代号不符：读到 {detail.code or '空'}，要 {code}")
    if not name_matches(detail.name, name):
        problems.append(f"关卡名不符：读到 {detail.name or '空'}，要 {name}")
    if detail.difficulty != "normal":
        problems.append("不是普通难度" if detail.difficulty else "认不出难度")
    if detail.proxy_on is not False:
        problems.append("代理指挥勾着" if detail.proxy_on else "认不出代理指挥")
    return problems


# ---- 识别 -----------------------------------------------------------------


class NavDetector:
    """读模板一次，之后每次 ``detect`` 互不影响（不记上一帧）。"""

    def __init__(self, template_dir: str | None = None) -> None:
        self._dir = template_dir or asset_path(*TEMPLATE_DIR)
        self._patches = {name: self._load(f"{name}.png") for name in PATCH_BOXES}
        self._op_map = self._load("op_map.png")
        self._op_detail = self._load("op_detail.png")
        self._squad = {
            mode: self._load(f"squad_{mode}.png") for mode in ("normal", "practice", "raid")
        }
        self._glyphs: dict[str, dict[str, np.ndarray]] = {
            s: self._load_glyphs(s) for s in ("map", "detail", "leak")
        }

    def _load(self, name: str) -> np.ndarray:
        path = os.path.join(self._dir, name)
        img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if img is None:
            raise RuntimeError(f"模板读不出来：{path}")
        return img

    def _load_glyphs(self, glyph_set: str) -> dict[str, np.ndarray]:
        folder = os.path.join(self._dir, f"glyph_{glyph_set}")
        return {
            os.path.splitext(fn)[0]: self._load(os.path.join(f"glyph_{glyph_set}", fn))
            for fn in sorted(os.listdir(folder))
            if fn.endswith(".png")
        }

    def missing_glyphs(self, code: str, glyph_set: GlyphSet) -> list[str]:
        """这个代号还缺哪些字模；空列表 = 能认。"""
        known = self._glyphs[glyph_set]
        return sorted({c for c in code if c != "-" and c not in known})

    def _read_glyphs(self, glyphs: Glyphs, glyph_set: GlyphSet) -> tuple[str, float]:
        chars: list[str] = []
        worst = 1.0
        for img in glyphs.images:
            ranked = sorted(
                ((glyph_similarity(img, t), c) for c, t in self._glyphs[glyph_set].items()),
                reverse=True,
            )
            best, char = ranked[0]
            second = ranked[1][0] if len(ranked) > 1 else -1.0
            ok = best >= GLYPH_MIN and best - second >= GLYPH_MARGIN
            chars.append(char if ok else UNKNOWN_GLYPH)
            worst = min(worst, best)
        text = "".join(chars)
        return f"{text[: glyphs.hyphen_at]}-{text[glyphs.hyphen_at :]}", round(worst, 3)

    def read_leak(self, frame: np.ndarray) -> int | None:
        """扣血标记上的 N（一共扣了几点血）；有一个数字认不准就返回 None。"""
        digits = split_leak_digits(frame)
        if digits is None or not self._glyphs["leak"]:
            return None
        text = ""
        for img in digits:
            ranked = sorted(
                ((digit_similarity(img, t), c) for c, t in self._glyphs["leak"].items()),
                reverse=True,
            )
            best, char = ranked[0]
            second = ranked[1][0] if len(ranked) > 1 else -1.0
            if best < LEAK_DIGIT_MIN or best - second < LEAK_DIGIT_MARGIN:
                return None
            text += char
        return int(text)

    def _patch_score(self, gray: np.ndarray, name: str) -> float:
        x0, y0, x1, y1 = PATCH_BOXES[name]
        p = PATCH_PAD
        area, tpl = _crop(gray, (x0 - p, y0 - p, x1 + p, y1 + p)), self._patches[name]
        if name in EDGE_PATCHES:
            area, tpl = edges(area), edges(tpl)
        return _match_max(area, tpl)

    def detect(self, bgr: np.ndarray, *, ocr: OcrLines | None = None) -> NavPage:
        """``ocr`` 只在详情页读关卡名时用：传入 BGR 小图，返回文字行。"""
        frame = normalize_frame(bgr)
        if frame is None:
            return NavPage("unsupported")
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        scores = {name: round(self._patch_score(gray, name), 3) for name in PATCH_BOXES}
        scores["squad"] = round(start_screen_score(frame), 3)

        hits: list[PageKind] = []
        if scores["settle"] >= PATCH_MIN:
            hits.append("settle")
        if scores["failed"] >= PATCH_MIN:
            hits.append("failed")
        if scores["chapter_bar"] >= CHAPTER_BAR_MIN:
            hits.append("map")
        if max(scores["btn_start"], scores["btn_raid_start"]) >= PATCH_MIN:
            hits.append("detail")
        if scores["squad"] >= START_DEFAULT_THRESHOLD:
            hits.append("squad")
        if all(scores[name] >= PATCH_MIN for name in QUIT_PATCHES):
            hits.append("quit")
        if not hits:
            hud = read_hud(scores)
            leak = self.read_leak(frame) if hud == "leak" else None
            return NavPage("unknown", hud=hud, leak=leak, scores=scores)
        if len(hits) != 1:  # 同时像两个
            return NavPage("unknown", scores=scores)

        kind = hits[0]
        blocker = find_blocker(kind, frame, gray, scores)
        if blocker is not None:
            return NavPage("unknown", blocker=blocker, scores=scores)
        if kind == "map":
            nodes = self.find_nodes(gray)
            if not nodes:
                return NavPage("unknown", scores=scores)
            return NavPage("map", nodes=nodes, scores=scores)
        if kind == "detail":
            detail = self._read_detail(frame, gray, scores, ocr)
            if detail is None:
                return NavPage("unknown", scores=scores)
            return NavPage("detail", detail=detail, scores=scores)
        if kind == "squad":
            mode = self._squad_mode(frame, scores)
            return NavPage("squad", squad_mode=mode, scores=scores)
        return NavPage(kind, scores=scores)

    def find_nodes(self, gray: np.ndarray) -> tuple[MapNode, ...]:
        tpl = self._op_map
        res = cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED)
        nodes: list[MapNode] = []
        while True:
            _mn, score, _ml, (x, y) = cv2.minMaxLoc(res)
            if not np.isfinite(score) or score < NODE_MIN:
                break
            res[max(0, y - 20) : y + 20, max(0, x - 60) : x + 60] = -1.0
            x0, x1 = x + NODE_CODE_DX[0], x + NODE_CODE_DX[1]
            y0, y1 = y + NODE_CODE_DY[0], y + NODE_CODE_DY[1]
            if x0 < 0 or y0 < 0 or x1 > REF_W or y1 > REF_H:
                continue
            roi = gray[y0:y1, x0:x1]
            found = [
                g
                for dark in (True, False)
                if (g := split_code(roi, dark_text=dark, glyph_h=NODE_GLYPH_H)) is not None
            ]
            if len(found) != 1:
                continue
            code, worst = self._read_glyphs(found[0], "map")
            boxes = found[0].boxes
            cx = x0 + (boxes[0][0] + boxes[-1][0] + boxes[-1][2]) // 2
            cy = y0 + boxes[0][1] + boxes[0][3] // 2
            nodes.append(MapNode(code, cx, cy, round(float(score), 3), worst))
        return tuple(sorted(nodes, key=lambda n: (n.x, n.y)))

    def _read_detail(
        self,
        frame: np.ndarray,
        gray: np.ndarray,
        scores: dict[str, float],
        ocr: OcrLines | None,
    ) -> DetailInfo | None:
        sx0, sy0, _sx1, _sy1 = DETAIL_LABEL_SEARCH
        res = cv2.matchTemplate(
            _crop(gray, DETAIL_LABEL_SEARCH), self._op_detail, cv2.TM_CCOEFF_NORMED
        )
        _mn, label_score, _ml, (lx, _ly) = cv2.minMaxLoc(res)
        scores["detail_label"] = round(float(label_score), 3)
        if label_score < DETAIL_LABEL_MIN:
            return None
        label_x = sx0 + lx
        code_x = label_x + self._op_detail.shape[1]

        code, worst = "", 0.0
        glyphs = split_code(
            gray[DETAIL_CODE_Y[0] : DETAIL_CODE_Y[1], code_x : code_x + DETAIL_CODE_W],
            dark_text=False,
            glyph_h=DETAIL_GLYPH_H,
            header=True,
        )
        if glyphs is not None:
            code, worst = self._read_glyphs(glyphs, "detail")

        start, raid = scores["btn_start"], scores["btn_raid_start"]
        normal_btn = scores["btn_normal_difficulty"]
        difficulty: Difficulty | None = None
        if start >= PATCH_MIN and start - raid >= PATCH_MARGIN and normal_btn < PATCH_MIN:
            difficulty = "normal"
        elif raid >= PATCH_MIN and raid - start >= PATCH_MARGIN and normal_btn >= PATCH_MIN:
            difficulty = "raid"

        practice_enabled = (
            scores["btn_practice"] >= PATCH_MIN
            and float(_crop(gray, PRACTICE_BTN_BOX).mean()) >= PRACTICE_ENABLED_MIN
        )
        proxy_on: bool | None = None
        if scores["proxy_off"] >= PATCH_MIN:
            proxy_on = False
        elif difficulty == "normal" and float(_crop(gray, PROXY_BOX).mean()) >= PROXY_ON_MIN:
            proxy_on = True

        name: str | None = None
        if ocr is not None:
            name = read_name(frame, label_x, ocr)
        return DetailInfo(code, worst, name, difficulty, practice_enabled, proxy_on)

    def _squad_mode(self, frame: np.ndarray, scores: dict[str, float]) -> SquadMode | None:
        small, hue = squad_features(frame)
        ranked = sorted(((_match_max(small, t), m) for m, t in self._squad.items()), reverse=True)
        for s, m in ranked:
            scores[f"squad_{m}"] = round(s, 3)
        scores["squad_hue"] = hue
        best, mode = ranked[0]
        if best < SQUAD_MIN or best - ranked[1][0] < SQUAD_MARGIN:
            return None
        is_blue = 85 <= hue <= 115
        if is_blue != (mode == "practice"):  # 图案和颜色对不上
            return None
        return mode


def read_hud(scores: dict[str, float]) -> HudRead | None:
    """战斗上方有没有扣血标记；HUD 不清楚、或标记像又不像，返回 None。"""
    if scores["hud_enemy"] < HUD_MIN:
        return None
    if scores["hud_leak"] >= LEAK_MIN:
        return "leak"
    return "clean" if scores["hud_leak"] <= CLEAN_MAX else None


def find_blocker(
    kind: PageKind, frame: np.ndarray, gray: np.ndarray, scores: dict[str, float]
) -> Blocker | None:
    """画面上盖着菜单、抽屉、弹窗，或是不能改的代理编队。"""
    if kind == "map":
        return None if scores["btn_info"] >= BTN_INFO_MIN else "quick_menu"
    if kind == "detail":
        return None if float(_crop(gray, NAV_BAR_BOX).mean()) <= NAV_BAR_MAX else "story_drawer"
    if kind == "squad":
        hsv = cv2.cvtColor(_crop(frame, SQUAD_TAB_BOX), cv2.COLOR_BGR2HSV)
        blue = cv2.inRange(hsv, (91, 151, 111), (111, 255, 255)) > 0
        return None if float(blue.mean()) >= SQUAD_TAB_MIN else "fixed_squad"
    if kind == "settle":
        hsv = cv2.cvtColor(_crop(frame, SAVE_RED_BOX), cv2.COLOR_BGR2HSV)
        hue, sat = hsv[:, :, 0], hsv[:, :, 1]
        red = (sat > 120) & ((hue < 8) | (hue > 172))
        circles = [float((_crop(gray, b) > 180).mean()) for b in SAVE_CIRCLE_BOXES]
        if (
            float(red.mean()) >= SAVE_RED_MIN
            and float(_crop(gray, SAVE_DARK_BOX).mean()) <= SAVE_DARK_MAX
            and min(circles) >= SAVE_CIRCLE_MIN
        ):
            return "save_proxy"
    return None


def squad_features(frame: np.ndarray) -> tuple[np.ndarray, float]:
    """编队按钮的灰度小图和主色相。"""
    btn = _crop(frame, SQUAD_BTN_BOX)
    small = cv2.resize(
        cv2.cvtColor(btn, cv2.COLOR_BGR2GRAY),
        None,
        fx=SQUAD_BTN_SCALE,
        fy=SQUAD_BTN_SCALE,
        interpolation=cv2.INTER_AREA,
    )
    hsv = cv2.cvtColor(btn, cv2.COLOR_BGR2HSV)
    mask = hsv[:, :, 1] > 120
    hue = float(np.median(hsv[:, :, 0][mask])) if mask.any() else -1.0
    return small, hue


def read_name(frame: np.ndarray, label_x: int, ocr: OcrLines) -> str:
    """详情页关卡名：原尺寸直接 OCR（放大反而会读空），右边遇到六边形就截断。"""
    y0, y1 = DETAIL_NAME_Y
    x0 = label_x - 14
    strip = frame[y0:y1, x0 : x0 + DETAIL_NAME_W]
    _t, binary = cv2.threshold(
        cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY), 150, 255, cv2.THRESH_BINARY
    )
    right = strip.shape[1]
    for x, _y, _w, h, _a in _components(np.ascontiguousarray(binary)):
        if h > 52:  # 比名字的字高，是六边形
            right = max(1, x - 6)
            break
    img = cv2.copyMakeBorder(strip[:, :right], 30, 30, 30, 30, cv2.BORDER_REPLICATE)
    return "".join("".join(line.split()) for line in ocr(img))
