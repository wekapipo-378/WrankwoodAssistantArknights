"""暂停按钮图标识别：逻辑帧计时的状态源。

只做一件事：给定一帧游戏客户区画面，判断右上角暂停键现在画的是哪种图标。

    两根竖条 = 战斗运行中（按钮提示“点我暂停”）
    单个三角 = 已暂停（按钮提示“点我继续”）

**这个映射不要按字面理解**：游戏画的是“点下去会发生什么”，不是当前状态。
实机证据：`archive/bar_shots/_startup_check.png`（画面中央写着 PAUSE）右上角
画的是三角；`executor.is_running_icon()` 也一直按「双竖条=运行，单三角=暂停」
在跑。把三角当运行会让整个计时反过来。

识别策略（两层）：

1. 模板匹配：拿上一次学到的字形做 `cv2.matchTemplate`（TM_CCOEFF_NORMED，
   对整体变暗不敏感）。实测同一个字形得分 ≥0.99（亮度降到 35% 仍是 0.99），
   竖条对三角模板只有 0.41。阈值 0.82：正常画面同一字形 ≥0.93，
   最差的“亮背景+高噪声”模拟仍有 0.88；灰色渐变亮斑只有 0.76，会被拒绝。
2. 几何兜底：还没有模板、或分数不够时，按连通块结构判断（阈值和
   `buttons.py` 的 `_read_pause` 同源），判出结果后顺手把这次的紧致字形
   存成模板。模板全部来自真实游戏画面，不预置任何手画素材。

ROI 按 1920×1080 定义，其他 16:9 分辨率按比例缩放后归一化到同一尺寸再匹配，
所以 UI 缩放 100% 以外的窗口尺寸也能用。
"""

from __future__ import annotations

import json
from enum import IntEnum

import os

import cv2
import numpy as np

# 1920×1080 下的暂停键 ROI。比 buttons.PAUSE_ROI 高一点：
# 实机三角实际占 y59..102，旧 ROI 的 y1=95 会把底部裁掉 7px。
PAUSE_ICON_ROI_REF = (1770, 40, 1860, 120)
REF_W, REF_H = 1920, 1080
ROI_W = PAUSE_ICON_ROI_REF[2] - PAUSE_ICON_ROI_REF[0]
ROI_H = PAUSE_ICON_ROI_REF[3] - PAUSE_ICON_ROI_REF[1]

TPL_MIN_SCORE = 0.82     # 模板匹配置信阈值（实测字形 >=0.93）
MIN_AREA = 90            # 连通块噪声下限（与 buttons.py 一致）
REL_THR = 0.35           # 相对阈值系数（与 buttons.py 一致）
# 二值形状重合度门槛。白色字形是不透明的、黑底是半透明的，背景会透过黑底
# 干扰灰度相关性，但字形形状不变，所以用掩码 IoU 判。实测：
#   图标出现前 0.00，运行态 0.85+，暗淡入期 0.55，三角对竖条模板 0.40。
MASK_IOU_MIN = 0.45
MASK_K = 0.5            # 掩码阈值：中位数 + 0.5*(最大值-中位数)
ANCHOR_PAD = 2          # 按钮位置固定，只在锚点 ±2px 内搜
ANCHOR_FILE = "anchors.json"
NO_ANCHOR_PAD = 8       # 没有 anchors.json 时的兜底窗口（只用在旧模板上）
# 暂停键字形是纯白（255）。加一个绝对亮度下限，避免把背景里柔和的亮斑
# 当成图标——实测“行动结束”界面右上角有一段灰色渐变，相对阈值会切出
# 一个 60×45 的块，几何规则会误判成三角。模板匹配不受影响；只有冷启动
# 的几何兜底需要这条。子弹时间里 HUD 变暗后几何可能读不到，等模板学会
# 之后由模板匹配接管。
ABS_MIN_LUMA = 140


class IconState(IntEnum):
    UNKNOWN = -1
    PAUSED = 0
    RUNNING = 1


STATE_TEXT = {
    IconState.UNKNOWN: "未知",
    IconState.PAUSED: "暂停",
    IconState.RUNNING: "运行",
}


def crop_pause_roi_color(frame: np.ndarray) -> np.ndarray:
    """右上角暂停键 ROI，保持原分辨率、BGR 三通道（不做缩放）。"""
    if frame is None or frame.size == 0:
        raise ValueError("空帧")
    h, w = frame.shape[:2]
    x0 = int(round(PAUSE_ICON_ROI_REF[0] * w / REF_W))
    y0 = int(round(PAUSE_ICON_ROI_REF[1] * h / REF_H))
    x1 = int(round(PAUSE_ICON_ROI_REF[2] * w / REF_W))
    y1 = int(round(PAUSE_ICON_ROI_REF[3] * h / REF_H))
    x0 = max(0, min(x0, w - 1))
    y0 = max(0, min(y0, h - 1))
    x1 = max(x0 + 1, min(x1, w))
    y1 = max(y0 + 1, min(y1, h))
    return frame[y0:y1, x0:x1, :3]


def white_ratio(frame: np.ndarray, min_luma: int = 60,
                max_sat: float = 0.25) -> float:
    """ROI 里"白色像素"占多少（0~1）。

    暂停键是纯白：三个通道都亮、彼此接近；地图背景通常带色偏。半透明后
    仍然是"偏白"，只是变暗，所以用亮度下限而不是绝对 255。

    实测同一关卡：图标出现前 0.000，出现的第一个可读帧 0.045，
    HUD 稳定后 0.47。
    """
    try:
        roi = crop_pause_roi_color(frame).astype(np.int16)
    except ValueError:
        return 0.0
    if roi.size == 0:
        return 0.0
    mn = roi.min(axis=2)
    mx = roi.max(axis=2)
    mask = (mn >= min_luma) & ((mx - mn) <= max_sat * np.maximum(mx, 1))
    return float(mask.mean())


def crop_pause_roi(frame: np.ndarray) -> np.ndarray:
    """从整帧（BGR/BGRA）裁出暂停键 ROI，归一化到 90×80 灰度图。

    只做 ROI 的小图缩放，不复制/缩放整帧。
    """
    if frame is None or frame.size == 0:
        raise ValueError("空帧")
    h, w = frame.shape[:2]
    x0 = int(round(PAUSE_ICON_ROI_REF[0] * w / REF_W))
    y0 = int(round(PAUSE_ICON_ROI_REF[1] * h / REF_H))
    x1 = int(round(PAUSE_ICON_ROI_REF[2] * w / REF_W))
    y1 = int(round(PAUSE_ICON_ROI_REF[3] * h / REF_H))
    x0 = max(0, min(x0, w - 1))
    y0 = max(0, min(y0, h - 1))
    x1 = max(x0 + 1, min(x1, w))
    y1 = max(y0 + 1, min(y1, h))
    patch = frame[y0:y1, x0:x1]
    if patch.ndim == 3:
        if patch.shape[2] == 4:
            patch = cv2.cvtColor(patch, cv2.COLOR_BGRA2GRAY)
        else:
            patch = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    if patch.shape[1] != ROI_W or patch.shape[0] != ROI_H:
        patch = cv2.resize(patch, (ROI_W, ROI_H),
                           interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(patch)


def _components(roi: np.ndarray):
    """返回 (components, mask)；component = (x, y, w, h, area)，坐标相对 ROI。"""
    if roi.size == 0:
        return [], None
    med = float(np.median(roi))
    mx = float(roi.max())
    if mx < ABS_MIN_LUMA:
        return [], None
    thr = max(ABS_MIN_LUMA, med + REL_THR * (mx - med))
    mask = (roi > thr).astype(np.uint8)
    n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
    comps = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        if area >= MIN_AREA:
            comps.append((x, y, w, h, area))
    return comps, mask


def _mask_of(gray: np.ndarray):
    """把"比周围明显亮"的像素取出来，得到形状掩码。

    暂停键的白色字形是不透明的，黑底半透明；用相对亮度阈值二值化后，
    背景（地图网格等）不会改变形状，所以 IoU 比灰度相关稳。
    """
    if gray is None or gray.size == 0:
        return None
    med = float(np.median(gray))
    mx = float(gray.max())
    if mx - med < 20.0:
        return None
    return (gray > med + MASK_K * (mx - med)).astype(np.uint8)


def _glyph(roi: np.ndarray, boxes):
    """把若干连通块的外接框（外扩 1px）裁成模板。

    返回 (模板, 左上角 x, 左上角 y)；位置用来把下一帧的模板匹配限制在
    图标附近的小窗口里，240fps 下也不用全 ROI 搜索。
    """
    if not boxes:
        return None
    x0 = max(0, min(b[0] for b in boxes) - 1)
    y0 = max(0, min(b[1] for b in boxes) - 1)
    x1 = min(roi.shape[1], max(b[0] + b[2] for b in boxes) + 1)
    y1 = min(roi.shape[0], max(b[1] + b[3] for b in boxes) + 1)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    return roi[y0:y1, x0:x1].copy(), x0, y0


class PauseIconDetector:
    """逐帧识别暂停键状态；模板从实机画面自动学习。"""

    def __init__(self, threshold: float = TPL_MIN_SCORE,
                 low_score: float = 0.65):
        self.threshold = float(threshold)
        # 低分兜底的门槛：分数不够 0.82 时，还要 >= 这个值 + 形状是双竖条
        # 才认 RUNNING。实测真图标最低 0.74、暗噪声 0.29~0.34。
        self.low_score = float(low_score)
        self._templates: dict[IconState, np.ndarray] = {}
        self._anchors: dict[IconState, tuple[int, int]] = {}
        self._masks: dict[IconState, np.ndarray] = {}
        self.last_score = 0.0
        self.last_source = "none"      # tpl / geom / none
        self.learned = {IconState.PAUSED: 0, IconState.RUNNING: 0}

    @property
    def has_templates(self) -> bool:
        return bool(self._templates)

    def reset_templates(self) -> None:
        self._templates.clear()
        self._anchors.clear()
        self._masks.clear()
        self.last_score = 0.0
        self.last_source = "none"
        self.learned = {IconState.PAUSED: 0, IconState.RUNNING: 0}

    # ---- 模板持久化 ----
    def save_templates(self, folder: str) -> int:
        """把学到的字形模板存成 png，下次启动直接加载。

        模板是 ROI（90×80）里的字形，尺寸只跟图标样式有关、跟分辨率无关
        （ROI 已经归一化过），所以换分辨率也能用。返回存了几个。
        """
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            return 0
        n = 0
        for state, tpl in self._templates.items():
            path = os.path.join(folder, f"{state.name.lower()}.png")
            try:
                if cv2.imwrite(path, tpl):
                    n += 1
            except Exception:
                continue
        # 锚点一起存：按钮位置固定，运行时只搜锚点 ±ANCHOR_PAD
        if self._anchors:
            try:
                data = {st.name: [int(cx), int(cy)]
                        for st, (cx, cy) in self._anchors.items()}
                with open(os.path.join(folder, ANCHOR_FILE), "w",
                          encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
            except Exception:
                pass
        return n

    def load_templates(self, folder: str) -> int:
        """从文件夹加载模板和锚点，返回加载了几个。"""
        n = 0
        for state in (IconState.PAUSED, IconState.RUNNING):
            path = os.path.join(folder, f"{state.name.lower()}.png")
            if not os.path.isfile(path):
                continue
            try:
                img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
            except Exception:
                continue
            if img is None or img.size == 0 or min(img.shape[:2]) < 8:
                continue
            self._templates[state] = np.ascontiguousarray(img)
            self._masks[state] = _mask_of(img)
            n += 1
        # 锚点：按钮位置固定，构建模板时把字形中心一起存下来，运行时只搜
        # 这个位置 ±ANCHOR_PAD，不再全 ROI 扫描（换 UI 缩放就重新生成模板）。
        path = os.path.join(folder, ANCHOR_FILE)
        if os.path.isfile(path):
            try:
                raw = json.loads(open(path, encoding="utf-8").read())
                for key, val in raw.items():
                    try:
                        st = IconState[key]
                    except KeyError:
                        continue
                    if st in self._templates and len(val) == 2:
                        self._anchors[st] = (int(val[0]), int(val[1]))
            except Exception:
                pass
        return n

    # ---- 主入口 ----
    def classify(self, gray_roi: np.ndarray) -> IconState:
        tpl_state, tpl_score, loc = self._match_templates(gray_roi)
        if tpl_state != IconState.UNKNOWN and tpl_score >= self.threshold:
            self._lock_anchor(tpl_state, loc)
            self.last_score = tpl_score
            self.last_source = "tpl"
            return tpl_state

        state, boxes = self._geometry(gray_roi)
        self.last_score = max(0.0, tpl_score)
        self.last_source = "geom" if state != IconState.UNKNOWN else "none"
        if state != IconState.UNKNOWN:
            found = _glyph(gray_roi, boxes)
            if found is not None:
                glyph, gx, gy = found
                self._learn(state, glyph, gx, gy)
        return state

    def classify_boosted(self, gray_roi: np.ndarray) -> IconState:
        """HUD 淡入期专用：先做对比度归一化再匹配/几何。

        进图时暂停键是半透明的：绝对亮度到不了 255，几何里的 ABS_MIN_LUMA
        会直接拒绝；模板匹配虽然对线性缩放不敏感，但"图标 alpha 混在变化的
        背景上"不是线性缩放，分数会掉到 0.6 左右。把 ROI 拉到 p5~p95 满量程
        后形状就回来了（实测进图淡入期 0.04 -> 0.97，比正常路径早 1.7s）。

        只读不学：不在归一化图上更新模板，避免把拉伸后的残影记成字形。
        """
        st = self.classify(gray_roi)
        if st != IconState.UNKNOWN:
            return st
        lo = float(np.percentile(gray_roi, 5))
        hi = float(np.percentile(gray_roi, 95))
        # 纯色/缓渐变才拒绝。门槛原来是 40，但进图淡入期真实的暂停键
        # p95-p5 只有 38（7.5s 那一帧），被误判成"太暗"，白等一帧。
        # 纯色是 0、暗噪声 10 左右，25 足够挡。
        if hi - lo < 25.0:
            return IconState.UNKNOWN
        boosted = np.clip((gray_roi.astype(np.float32) - lo) * 255.0 / (hi - lo),
                          0, 255).astype(np.uint8)
        boosted = np.ascontiguousarray(boosted)

        tpl_state, tpl_score, loc = self._match_templates(boosted)
        if tpl_state != IconState.UNKNOWN and tpl_score >= self.threshold:
            self._lock_anchor(tpl_state, loc)
            self.last_score = tpl_score
            self.last_source = "tpl+"
            return tpl_state
        # 低分兜底：白色字形不透明、黑底半透明，背景（地图网格）会透过黑底
        # 把灰度相关拉低到 0.75 左右。但字形的"形状"不变，所以改用二值掩码
        # 的重合度判：实测图标出现前 IoU=0.00，出现后 0.55~0.86。
        # 只对 RUNNING 用掩码判据：双竖条中间有一道完整的凹槽，形状很硬；
        # 而"暂停"的三角和椭圆亮斑在几何上极像（实测椭圆亮斑对三角模板
        # IoU 0.64 > 门槛），所以 PAUSED 仍然只认模板 0.82，宁可不认。
        roi_mask = _mask_of(boosted)
        if roi_mask is not None:
            iou = self._mask_iou(roi_mask, IconState.RUNNING)
            if (iou >= MASK_IOU_MIN
                    and self._vbar_segments(boosted) >= 2):
                self.last_score = iou
                self.last_source = "mask"
                return IconState.RUNNING
        state, boxes = self._geometry(boosted)
        self.last_score = max(0.0, tpl_score)
        self.last_source = "geom+" if state != IconState.UNKNOWN else "none"
        if state != IconState.UNKNOWN and state not in self._templates:
            # 这个状态还没模板：就在归一化图上先学一个，下一帧起走 tpl+，
            # 不用每帧都跑几何。只在没有模板时学，避免被淡入残影反复覆盖。
            found = _glyph(boosted, boxes)
            if found is not None:
                self._learn(state, *found)
        return state

    def _lock_anchor(self, state: IconState, loc) -> None:
        """把命中位置记成锚点（中心），之后只在这个位置附近搜。"""
        tpl = self._templates.get(state)
        if tpl is None:
            return
        cx = int(loc[0] + tpl.shape[1] // 2)
        cy = int(loc[1] + tpl.shape[0] // 2)
        self._anchors[state] = (cx, cy)

    def _mask_iou(self, roi_mask: np.ndarray, state: IconState,
                  pad: int = 2) -> float:
        """ROI 掩码与模板掩码的重合度（IoU）。没有模板返回 0。"""
        tpl_mask = self._masks.get(state)
        if tpl_mask is None or roi_mask is None:
            return 0.0
        th, tw = tpl_mask.shape
        anchor = self._anchors.get(state)
        if anchor is None:
            cx, cy = ROI_W // 2, ROI_H // 2
        else:
            cx, cy = anchor
        best = 0.0
        for dy in range(-pad, pad + 1):
            for dx in range(-pad, pad + 1):
                x = int(round(cx - tw / 2.0)) + dx
                y = int(round(cy - th / 2.0)) + dy
                if x < 0 or y < 0 or y + th > roi_mask.shape[0] \
                        or x + tw > roi_mask.shape[1]:
                    continue
                sub = roi_mask[y:y + th, x:x + tw]
                inter = int(np.logical_and(sub, tpl_mask).sum())
                union = int(np.logical_or(sub, tpl_mask).sum())
                if union:
                    best = max(best, inter / union)
        return best

    @staticmethod
    def _vbar_segments(boosted: np.ndarray) -> int:
        """数列投影里"竖直亮柱"有几段。

        双竖条 >=2（中间必有低谷）；单三角、渐变亮斑、纯色都 <=1。
        只看形状不看绝对亮度，所以背景是地图还是纯色都不影响。
        """
        if boosted.size == 0:
            return 0
        thr = max(150.0, float(np.percentile(boosted, 60)))
        col = (boosted > thr).sum(axis=0).astype(np.float32)
        if col.size == 0 or col.max() < 6.0:
            return 0
        col /= col.max()
        segs = 0
        prev = False
        for v in col > 0.45:
            if v and not prev:
                segs += 1
            prev = bool(v)
        return segs

    # ---- 模板 ----
    def _match_templates(self, roi: np.ndarray):
        """返回 (状态, 分数, 位置)。位置是模板左上角在 ROI 里的坐标。

        按钮位置固定，所以只在锚点 ±ANCHOR_PAD 内搜，不全 ROI 扫描。
        锚点来自模板目录里的 anchors.json（构建时写入）；没有锚点时才用
        较宽的兜底窗口。换了 UI 缩放应该重新生成模板，不做运行时回退。
        """
        best_state = IconState.UNKNOWN
        best = -1.0
        best_loc = (0, 0)
        rh, rw = roi.shape[:2]
        for state, tpl in self._templates.items():
            th, tw = tpl.shape[:2]
            if th > rh or tw > rw:
                continue
            search, off = roi, (0, 0)
            anchor = self._anchors.get(state)
            if anchor is None:
                anchor = (ROI_W // 2, ROI_H // 2)
                pad = NO_ANCHOR_PAD
            else:
                pad = ANCHOR_PAD
            if True:
                cx, cy = anchor
                x0 = max(0, min(rw - tw, cx - tw // 2 - pad))
                y0 = max(0, min(rh - th, cy - th // 2 - pad))
                x1 = min(rw, x0 + tw + 2 * pad)
                y1 = min(rh, y0 + th + 2 * pad)
                if x1 - x0 >= tw and y1 - y0 >= th:
                    search, off = roi[y0:y1, x0:x1], (x0, y0)
            try:
                res = cv2.matchTemplate(search, tpl, cv2.TM_CCOEFF_NORMED)
            except cv2.error:
                continue
            score = float(res.max())
            if score > best:
                best = score
                best_state = state
                _, _, _, loc = cv2.minMaxLoc(res)
                best_loc = (off[0] + loc[0], off[1] + loc[1])
        return best_state, best, best_loc

    def _learn(self, state: IconState, glyph: np.ndarray, gx: int,
               gy: int) -> None:
        """记住这次的实机字形。

        字形尺寸变化超过 3px 视为 UI 缩放/图标换了，直接换新并重设锚点。
        尺寸没变但位置离旧锚点超过 8px 的，多半是背景里别的亮块被几何
        误判，拒绝更新，避免把模板带跑。
        """
        cx = gx + glyph.shape[1] // 2
        cy = gy + glyph.shape[0] // 2
        old = self._templates.get(state)
        anchor = self._anchors.get(state)
        if old is not None and anchor is not None:
            size_changed = (abs(old.shape[0] - glyph.shape[0]) > 3
                            or abs(old.shape[1] - glyph.shape[1]) > 3)
            far = (abs(cx - anchor[0]) > 8 or abs(cy - anchor[1]) > 8)
            if far and not size_changed:
                return
        self._templates[state] = glyph
        self._anchors[state] = (cx, cy)
        self._masks[state] = _mask_of(glyph)
        self.learned[state] = self.learned.get(state, 0) + 1

    # ---- 几何兜底 ----
    @staticmethod
    def _centered(c, tol: float = 18.0) -> bool:
        """字形中心必须贴着按钮中心；ROI 边缘的亮块是背景，不是图标。"""
        cx = c[0] + c[2] / 2.0
        cy = c[1] + c[3] / 2.0
        return (abs(cx - ROI_W / 2.0) <= tol
                and abs(cy - ROI_H / 2.0) <= tol)

    def _geometry(self, roi: np.ndarray):
        comps, _mask = _components(roi)
        if not comps:
            return IconState.UNKNOWN, None

        # 双竖条：两个高度/顶边接近的竖块
        bars = [c for c in comps if 20 <= c[2] <= 38 and 36 <= c[3] <= 55]
        if len(bars) >= 2:
            bars.sort(key=lambda c: c[0])
            pair = bars[:2]
            ys = [c[1] for c in pair]
            hs = [c[3] for c in pair]
            # 实机竖条是斜的平行四边形（不是矩形），填充率约 0.64；
            # 门槛放到 0.55，仍然能挡住圆形亮斑（约 0.78）。
            solid = all(c[4] / float(c[2] * c[3]) >= 0.55 for c in pair)
            union = (min(c[0] for c in pair),
                     min(c[1] for c in pair),
                     max(c[0] + c[2] for c in pair)
                     - min(c[0] for c in pair),
                     max(c[1] + c[3] for c in pair)
                     - min(c[1] for c in pair))
            if (solid and self._centered(union)
                    and max(ys) - min(ys) <= 8 and max(hs) - min(hs) <= 8):
                return IconState.RUNNING, pair

        # 单个三角：ROI 里只有一个足够大的连通块，且填充率像三角（约 0.5），
        # 不像圆形/椭圆亮斑（约 0.8）。
        tri = [c for c in comps if 42 <= c[2] <= 72 and 30 <= c[3] <= 50]
        if len(tri) == 1 and len(comps) == 1:
            c = tri[0]
            fill = c[4] / float(c[2] * c[3])
            if 0.40 <= fill <= 0.70 and self._centered(c):
                return IconState.PAUSED, tri

        return IconState.UNKNOWN, None
