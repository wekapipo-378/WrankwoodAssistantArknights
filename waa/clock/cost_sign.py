"""局内负费：费用数字左边的减号。

坐标（1920x1080 参考坐标系，UI 100%，真实截图实测）：
    减号框 SIGN_ROI_REF = (1790, 768, 1875, 779)（在费用条上方那一行，覆盖数字整行）
    正常 100% 数字的最长白横杠实测 15px（整体提亮 +120、低对比度下会涨到
    23px），减号 31px，阈值 27px 两边都留 4px 余量；框做宽是为了 -10 以上
    的多位数负费（减号会往左移）。

适配 16:9 / 16:10 与不同分辨率：
  - CaptureBus 通道 A 按 `ViewportGeometry.ui_bottom_box_ref_to_content(*SIGN_ROI_REF)`
    从客户区按底部锚点裁出小图直接喂给 `read_sign_roi` / `sign_detail_roi`，
    消除旧版在 16:10 下写死 y 坐标导致的错位问题。
  - `sign_detail_roi` 按 ROI 宽度与参考宽度 `SIGN_REF_W = 85` 的比例缩放
    `SIGN_MIN_RUN`，兼容 1280x720 / 1920x1080 / 2560x1440 / 2560x1600 / 4K。

判据：
  - 框内 99 分位 < 220：这一小块根本没白，判“未知”（加载/菜单/被遮住）
  - 否则白门限 = max(220, 99分位 * 0.95)；减号芯会被 h264/缩放压到 240 左右，
    用 250 会整段漏判（实测踩过），所以门限跟着框内白电平走
  - 任意一行里连续白横杠 >= min_run 判负费；1920x1080 下正常数字笔画实测最长
    23px，减号实测 31px，min_run = 27px
  - 计数器还会要求连续两帧都读到，单帧误判不会把回费速度砍半

不读数字、不做 OCR，只看这条横杠。严禁修改共享输入缓冲。
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np

SIGN_X0, SIGN_X1 = 1790, 1875
SIGN_Y0, SIGN_Y1 = 768, 779
SIGN_ROI_REF: tuple[int, int, int, int] = (SIGN_X0, SIGN_Y0, SIGN_X1, SIGN_Y1)
SIGN_REF_W = SIGN_X1 - SIGN_X0  # 85px @ 1920x1080

SIGN_MIN_RUN = 27
SIGN_WHITE_FLOOR = 220.0
SIGN_WHITE_FRAC = 0.95


def _longest_run(row: Iterable[bool]) -> int:
    best = cur = 0
    for v in row:
        if v:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


def _to_gray(roi: np.ndarray) -> np.ndarray:
    """无原地修改地将 BGR/BGRA 或灰度 ROI 规整为 2D 数值视图。"""
    if roi.ndim == 2:
        return roi
    # BGR(A) -> 灰度亮度（不依赖 cv2，且绝不修改原数组）
    return (
        0.114 * roi[:, :, 0]
        + 0.587 * roi[:, :, 1]
        + 0.299 * roi[:, :, 2]
    )


def sign_detail_roi(
    sign_roi_gray: np.ndarray,
    *,
    min_run: int | None = None,
) -> tuple[bool | None, int, float, float]:
    """对已裁好的负号 ROI 执行负费检测。

    返回 (negative, longest_run, p99, threshold)：
      - negative 为 True=负费，False=正常，None=读不到（加载/菜单/被遮挡）
      - min_run 未显式指定时，按 ROI 宽度相对 SIGN_REF_W(85px) 等比换算
    """
    if sign_roi_gray is None or sign_roi_gray.size == 0 or sign_roi_gray.ndim < 2:
        return None, 0, 0.0, 0.0
    roi = _to_gray(sign_roi_gray)
    roi_h, roi_w = roi.shape[:2]
    if roi_h <= 0 or roi_w <= 0:
        return None, 0, 0.0, 0.0

    p99 = float(np.percentile(roi, 99))
    if p99 < SIGN_WHITE_FLOOR:
        return None, 0, p99, 0.0
    threshold = max(SIGN_WHITE_FLOOR, p99 * SIGN_WHITE_FRAC)

    eff_min_run = (
        int(min_run)
        if min_run is not None
        else (
            SIGN_MIN_RUN
            if roi_w == SIGN_REF_W
            else max(1, int(round(SIGN_MIN_RUN * (roi_w / float(SIGN_REF_W)))))
        )
    )

    run = 0
    for row in (roi > threshold).tolist():
        r = _longest_run(row)
        if r > run:
            run = r
    return run >= eff_min_run, run, p99, threshold


def read_sign_roi(
    sign_roi_gray: np.ndarray,
    *,
    min_run: int | None = None,
) -> bool | None:
    """对已裁好的负号 ROI 判别负费：True=负费，False=正常，None=读不到。"""
    return sign_detail_roi(sign_roi_gray, min_run=min_run)[0]


def sign_detail(gray: np.ndarray) -> tuple[bool | None, int, float, float]:
    """1920x1080 灰度整帧兼容接口：返回 (negative, longest_run, p99, threshold)。

    negative 为 None 表示这一小块读不出来（不是“没有减号”）。
    """
    if gray is None or gray.size == 0 or gray.ndim < 2:
        return None, 0, 0.0, 0.0
    roi = gray[SIGN_Y0:SIGN_Y1, SIGN_X0:SIGN_X1]
    return sign_detail_roi(roi)


def read_sign(gray: np.ndarray) -> bool | None:
    """1920x1080 灰度整帧兼容接口：True=负费，False=正常，None=读不到。"""
    return sign_detail(gray)[0]
