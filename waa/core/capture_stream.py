"""持续 WGC 抓屏，保留最新一帧客户区画面。

逐帧推进时需要频繁读费用条，单次 WGC 启动/停止太慢（约 0.2s），
这里用常驻抓屏线程，读的时候直接拿最新帧。
"""

from __future__ import annotations

import queue
import threading
import time

import numpy as np

from windows_capture import WindowsCapture

from .capture import client_offset, client_rect, detect_content_rect


class CaptureStream:
    def __init__(self, hwnd: int, min_interval_ms: int | None = 1):
        self.hwnd = hwnd
        # WGC 默认更新间隔会合并约 5% 的 60fps 帧（54.9fps），对"看清楚某
        # 一帧发生了什么"是纯损失：请求 1ms 后实测 59.1fps。要省 CPU 可以
        # 显式传更大的值；传 None 用 WGC 默认。
        self.min_interval_ms = min_interval_ms
        self.ox, self.oy = client_offset(hwnd)
        _, _, self.cw, self.ch = client_rect(hwnd)
        # 客户区几何不能在启动时算一次就固定：用户中途把游戏从最大化/全屏
        # 改成窗口、或拖动窗口，裁切区就永久错位（表现为费用条读不到、
        # 暂停键/倍速 ROI 全错、点哪都不中）。窗口尺寸一变就重新对齐。
        self._geom_lock = threading.Lock()
        self._buf_size: tuple[int, int] | None = None
        self._frames = 0
        # 真正的 16:9 游戏内容区（客户区坐标系）。16:10 全屏时上下有黑边，
        # 识别和点击都得按这块区域算，不能用整个客户区。
        self.content_rect = (0, 0, self.cw, self.ch)
        self._detect_content = True
        self._frame: np.ndarray | None = None
        self._seq = 0
        # 最新一帧的"呈现时刻"（WGC timespan，100ns 单位换算成秒）。这是
        # 画面真正被提交的时刻，比"Python 处理到这一帧"早一个回调延迟
        # （进图期 10~100ms 且抖动）。需要精确对齐时间轴的地方（例如
        # 开局暂停的 A 时刻）必须用它，不能用 perf_counter。
        self._ts = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # 按到达顺序排队，计数线程逐帧消费；不能只取 latest，否则会丢帧。
        self._queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=120)

    def _refresh_geometry(self, force: bool = False) -> None:
        """重新读客户区几何；变了就打印一行，方便下次看日志定位。"""
        try:
            ox, oy = client_offset(self.hwnd)
            _, _, cw, ch = client_rect(self.hwnd)
        except Exception:
            return
        with self._geom_lock:
            old = (self.ox, self.oy, self.cw, self.ch)
            new = (ox, oy, cw, ch)
            if new == old:
                return
            self.ox, self.oy, self.cw, self.ch = new
            # 尺寸变了：内容区先退回整幅，下一帧重新检测黑边。
            self.content_rect = (0, 0, cw, ch)
            self._detect_content = True
        if not force:
            print(f"[capture] 客户区变化：{old[2]}x{old[3]} @({old[0]},{old[1]})"
                  f" -> {cw}x{ch} @({ox},{oy})，已重新对齐抓帧")

    def start(self, timeout: float = 3.0) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.latest() is not None:
                return
            time.sleep(0.02)
        raise TimeoutError("WGC 持续抓屏没有拿到第一帧")

    def _run(self) -> None:
        capture = WindowsCapture(window_hwnd=self.hwnd, cursor_capture=False,
                                 draw_border=False,
                                 minimum_update_interval=self.min_interval_ms)

        @capture.event
        def on_frame_arrived(frame, capture_control):
            if self._stop.is_set():
                capture_control.stop()
                return
            try:
                buf = frame.frame_buffer
                size = (int(buf.shape[1]), int(buf.shape[0]))
                self._frames += 1
                # 缓冲区尺寸变了 = 窗口被缩放 / 换了全屏模式，客户区偏移和
                # 尺寸必须重取；只是移动窗口时缓冲区尺寸不变、offset 也不变。
                if size != self._buf_size:
                    self._buf_size = size
                    self._refresh_geometry()
                elif self._frames % 60 == 0:
                    self._refresh_geometry()   # 兜住边框/DPI 变化
                ox, oy, cw, ch = self.ox, self.oy, self.cw, self.ch
                x0 = max(0, min(ox, buf.shape[1] - 1))
                y0 = max(0, min(oy, buf.shape[0] - 1))
                x1 = min(buf.shape[1], x0 + cw)
                y1 = min(buf.shape[0], y0 + ch)
                client = buf[y0:y1, x0:x1, :3]
                # 16:10 全屏：找 16:9 内容区（黑边），只在几何变化或每秒
                # 一次时检测；其余帧沿用上次结果，避免每帧都做。
                if self._detect_content or self._frames % 60 == 0:
                    rect = detect_content_rect(np.ascontiguousarray(client))
                    self.content_rect = rect
                    self._detect_content = False
                cx, cy, cw2, ch2 = self.content_rect
                cx = max(0, min(cx, client.shape[1] - 1))
                cy = max(0, min(cy, client.shape[0] - 1))
                cw2 = max(1, min(cw2, client.shape[1] - cx))
                ch2 = max(1, min(ch2, client.shape[0] - cy))
                cropped = client[cy:cy + ch2, cx:cx + cw2].copy()
            except Exception:
                return
            try:
                ts = float(frame.timespan) * 1e-7
            except Exception:
                ts = 0.0
            with self._lock:
                self._frame = cropped
                self._ts = ts
                self._seq += 1
            try:
                self._queue.put_nowait(cropped)
            except queue.Full:
                # 消费端跟不上时丢最旧的，别阻塞 WGC 回调
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._queue.put_nowait(cropped)
                except queue.Full:
                    pass

        @capture.event
        def on_closed():
            self._stop.set()

        capture.start()

    def latest(self) -> np.ndarray | None:
        with self._lock:
            return self._frame

    def latest_ts(self) -> float:
        """最新一帧的呈现时刻（秒）。frame.timespan 不可用时返回 0。"""
        with self._lock:
            return self._ts

    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def get_frame(self, timeout: float = 0.02) -> np.ndarray | None:
        """按到达顺序取一帧；超时返回 None。"""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self) -> None:
        self._stop.set()
        # WGC 在下一帧到来时会自己停；这里不强制 join，避免阻塞退出
