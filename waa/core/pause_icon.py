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

from enum import IntEnum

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

    def __init__(self, threshold: float = TPL_MIN_SCORE):
        self.threshold = float(threshold)
        self._templates: dict[IconState, np.ndarray] = {}
        self._anchors: dict[IconState, tuple[int, int]] = {}
        self.last_score = 0.0
        self.last_source = "none"      # tpl / geom / none
        self.learned = {IconState.PAUSED: 0, IconState.RUNNING: 0}

    @property
    def has_templates(self) -> bool:
        return bool(self._templates)

    def reset_templates(self) -> None:
        self._templates.clear()
        self._anchors.clear()
        self.last_score = 0.0
        self.last_source = "none"
        self.learned = {IconState.PAUSED: 0, IconState.RUNNING: 0}

    # ---- 主入口 ----
    def classify(self, gray_roi: np.ndarray) -> IconState:
        tpl_state, tpl_score = self._match_templates(gray_roi)
        if tpl_state != IconState.UNKNOWN and tpl_score >= self.threshold:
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

    # ---- 模板 ----
    def _match_templates(self, roi: np.ndarray):
        best_state = IconState.UNKNOWN
        best = -1.0
        rh, rw = roi.shape[:2]
        for state, tpl in self._templates.items():
            th, tw = tpl.shape[:2]
            if th > rh or tw > rw:
                continue
            # 只在上次字形位置附近搜（±3px）；图标不会满屏跑
            search = roi
            anchor = self._anchors.get(state)
            if anchor is not None:
                pad = 3
                cx, cy = anchor
                x0 = max(0, min(rw - tw, cx - tw // 2 - pad))
                y0 = max(0, min(rh - th, cy - th // 2 - pad))
                x1 = min(rw, x0 + tw + 2 * pad)
                y1 = min(rh, y0 + th + 2 * pad)
                if x1 - x0 >= tw and y1 - y0 >= th:
                    search = roi[y0:y1, x0:x1]
            try:
                res = cv2.matchTemplate(search, tpl, cv2.TM_CCOEFF_NORMED)
            except cv2.error:
                continue
            score = float(res.max())
            if score > best:
                best = score
                best_state = state
        return best_state, best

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
