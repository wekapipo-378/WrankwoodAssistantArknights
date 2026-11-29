"""WGC 抓屏，并裁到游戏客户区。

WGC 抓的是整个窗口（含标题栏、边框），而 UI 坐标都是相对客户区的，所以这里
按 ClientToScreen 与 GetWindowRect 的差值裁掉非客户区。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

import numpy as np
import win32gui

from windows_capture import WindowsCapture


def _enable_dpi_awareness() -> None:
    """让 GetClientRect 返回物理像素，和 WGC 抓到的画面尺寸一致。

    Windows 125% 缩放时，未声明 DPI 感知的进程会拿到 1536x864 的逻辑尺寸，
    而游戏实际画面是 1920x1080；不处理会把右边/下边裁掉（暂停键就在右边）。
    """
    try:
        # SetProcessDPIAware 返回 0 表示失败；必须检查返回值，
        # 否则会误以为已经设置成功（之前就是这个坑）。
        if ctypes.windll.user32.SetProcessDPIAware():
            return
    except Exception:
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(1) == 0:
            return
    except Exception:
        pass


_enable_dpi_awareness()


def visible_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """DWM 可见窗口边界（不含 Win10/11 的透明外扩边框），单位是屏幕坐标。"""
    rect = wintypes.RECT()
    hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)  # DWMWA_EXTENDED_FRAME_BOUNDS
    )
    if hr != 0:
        return win32gui.GetWindowRect(hwnd)
    return rect.left, rect.top, rect.right, rect.bottom


def client_rect(hwnd: int) -> tuple[int, int, int, int]:
    """返回客户区在屏幕上的 (left, top, width, height)。"""
    left, top = win32gui.ClientToScreen(hwnd, (0, 0))
    l, t, r, b = win32gui.GetClientRect(hwnd)
    return left, top, r - l, b - t


def client_offset(hwnd: int) -> tuple[int, int]:
    """客户区左上角相对于 WGC 画面（= DWM 可见边界）左上角的偏移。"""
    wl, wt, _, _ = visible_window_rect(hwnd)
    cl, ct = win32gui.ClientToScreen(hwnd, (0, 0))
    return cl - wl, ct - wt


def detect_content_rect(img: np.ndarray) -> tuple[int, int, int, int]:
    """在一张窗口画面里找真正的 16:9 游戏内容区，去掉上下/左右黑边。

    16:10（2560x1600 之类）全屏时，游戏通常是 16:9 居中 + 上下黑边；
    也可能直接拉满（那就是 16:10 的“拉伸画面”）。这里只处理前者：
    找到黑边就裁掉；找不到就原样返回，让 normalize_frame 把画面缩回
    1920x1080（拉伸画面被等比还原，固定 ROI 仍然成立）。

    返回 (x, y, w, h)，坐标相对传入的图像。
    """
    h, w = img.shape[:2]
    if w <= 0 or h <= 0:
        return 0, 0, max(w, 0), max(h, 0)
    if abs(w / h - 16 / 9) <= 0.012:
        return 0, 0, w, h          # 本来就是 16:9，不用找黑边

    import cv2
    sw = 192
    sh = max(1, int(round(h * sw / w)))
    small = cv2.resize(img, (sw, sh), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    thr = 14                        # 黑边 max≈0；正常画面很少整行全黑
    rows = np.flatnonzero(gray.max(axis=1) >= thr)
    cols = np.flatnonzero(gray.max(axis=0) >= thr)
    if rows.size == 0 or cols.size == 0:
        return 0, 0, w, h

    sx, sy = w / sw, h / sh
    x0 = int(round(int(cols[0]) * sx))
    y0 = int(round(int(rows[0]) * sy))
    x1 = int(round((int(cols[-1]) + 1) * sx))
    y1 = int(round((int(rows[-1]) + 1) * sy))
    min_bar = max(4, int(0.004 * max(w, h)))
    top, bottom = y0, h - y1
    left, right = x0, w - x1
    if max(top, bottom, left, right) < min_bar:
        return 0, 0, w, h          # 没有黑边：拉伸画面，交给 normalize_frame

    # 小图扫描只能给出“大概”的边界（1600 高差 1 行就是 13 像素），所以
    # 用检测到的中心 + 另一个方向的实际尺寸，吸附成精确的 16:9。
    if (top + bottom) >= (left + right):
        ch = int(round(w * 9 / 16))       # 上下黑边：宽度是全宽
        if 0 < ch <= h:
            cy = (y0 + y1) // 2
            y0 = max(0, min(h - ch, cy - ch // 2))
            return 0, y0, w, ch
    else:
        cw = int(round(h * 16 / 9))       # 左右黑边：高度是全高
        if 0 < cw <= w:
            cx = (x0 + x1) // 2
            x0 = max(0, min(w - cw, cx - cw // 2))
            return x0, 0, cw, h
    return 0, 0, w, h


def grab_client(hwnd: int) -> np.ndarray:
    """抓一帧客户区（自动去掉 16:10 的黑边），返回 BGR numpy 数组。"""
    result: dict[str, np.ndarray] = {}

    capture = WindowsCapture(window_hwnd=hwnd, cursor_capture=False, draw_border=False)

    @capture.event
    def on_frame_arrived(frame, capture_control):
        try:
            # frame_buffer 是 BGRA；取前三个通道就是 BGR
            result["img"] = frame.frame_buffer[:, :, :3].copy()
        finally:
            capture_control.stop()

    @capture.event
    def on_closed():
        pass

    capture.start()
    if "img" not in result:
        raise RuntimeError("WGC 抓帧失败")

    img = result["img"]
    ox, oy = client_offset(hwnd)
    _, _, cw, ch = client_rect(hwnd)
    # 防御：窗口边框变化时不要把数组切越界
    x0 = max(0, min(ox, img.shape[1] - 1))
    y0 = max(0, min(oy, img.shape[0] - 1))
    x1 = min(img.shape[1], x0 + cw)
    y1 = min(img.shape[0], y0 + ch)
    client = img[y0:y1, x0:x1].copy()
    cx, cy, w, h = detect_content_rect(client)
    return client[cy:cy + h, cx:cx + w].copy()
