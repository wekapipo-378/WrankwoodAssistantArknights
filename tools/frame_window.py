"""三行半透明帧窗口（独立进程，纯 Python 标准库）。

轻量轮询 WAA v2 本地接口 `/api/frame`，显示当前帧号 / 当前时间 / 费用条。
右键或 Esc 关闭；父进程退出（含直接关窗口）时自动跟随退出。
服务离线时优雅显示 `—`，不报错不崩溃。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any

DEFAULT_URL = "http://127.0.0.1:8765/api/frame"
DEFAULT_ALPHA = 0.55
UI_REFRESH_MS = 50
PARENT_CHECK_EVERY = 10  # 10 * 50ms ≈ 0.5s
HTTP_TIMEOUT_S = 0.4

if sys.platform == "win32":
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.WaitForSingleObject.restype = wintypes.DWORD
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
else:
    _k32 = None

_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x102


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="WAA_frame",
        description="WAA v2 三行半透明悬浮帧窗（纯标准库轮询 /api/frame）",
    )
    parser.add_argument("--url", default=DEFAULT_URL, help=f"帧状态接口 URL（默认 {DEFAULT_URL}）")
    parser.add_argument("--parent-pid", type=int, default=0, help="父进程 PID（退出时自动跟随关闭）")
    parser.add_argument("--alpha", type=float, default=DEFAULT_ALPHA, help="窗口透明度 [0.10, 1.0]")
    parser.add_argument(
        "--interval-ms",
        type=int,
        default=UI_REFRESH_MS,
        help=f"轮询间隔毫秒数（默认 {UI_REFRESH_MS}）",
    )
    return parser


def clamp_alpha(value: float) -> float:
    return max(0.10, min(1.0, float(value)))


def parent_alive(parent_pid: int) -> bool:
    """父进程是否仍在运行。"""
    if parent_pid <= 0 or _k32 is None:
        return True
    handle = _k32.OpenProcess(_SYNCHRONIZE, False, int(parent_pid))
    if not handle:
        return False
    try:
        return _k32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT
    finally:
        _k32.CloseHandle(handle)


def _format_frame_time(frame: int) -> str:
    """Format logical frame (30 fps) as `mm:ss:ff`."""
    total_sec, ff = divmod(max(0, int(frame)), 30)
    mm, ss = divmod(total_sec, 60)
    return f"{mm:02d}:{ss:02d}:{ff:02d}"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _non_empty_text(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def parse_frame_payload(
    data: Any,
    *,
    default_alpha: float = DEFAULT_ALPHA,
) -> tuple[str, str, str, float | None]:
    """解析 `/api/frame` JSON 响应为 (frame_text, time_text, cost_text, alpha)。"""
    if not isinstance(data, dict):
        return "—", "—", "—", None

    raw_frame = data.get("frame")
    raw_unc = data.get("uncertainty")
    in_battle = data.get("in_battle")

    raw_time_text = _non_empty_text(data.get("time_text"))
    raw_time_legacy = _non_empty_text(data.get("time"))
    has_time = raw_time_text is not None or raw_time_legacy is not None

    if raw_frame is None or (in_battle is False and raw_frame == 0 and not has_time):
        frame_text = "—"
    elif _is_int(raw_frame) and _is_int(raw_unc) and raw_unc > 0:
        frame_text = f"{raw_frame}~{raw_frame + raw_unc}"
    else:
        frame_text = str(raw_frame)

    if raw_time_text is not None:
        time_text = raw_time_text
    elif raw_time_legacy is not None:
        time_text = raw_time_legacy
    elif _is_int(raw_frame) and in_battle is not False:
        time_text = _format_frame_time(raw_frame)
    else:
        time_text = "—"

    cost_phase = _non_empty_text(data.get("cost_phase"))
    cost_legacy = _non_empty_text(data.get("cost"))
    cost_text = cost_phase if cost_phase is not None else (cost_legacy if cost_legacy is not None else "—")

    raw_alpha = data.get("alpha")
    alpha: float | None
    if raw_alpha is not None:
        try:
            alpha = clamp_alpha(float(raw_alpha))
        except (TypeError, ValueError):
            alpha = clamp_alpha(default_alpha)
    else:
        alpha = None

    return frame_text, time_text, cost_text, alpha


def fetch_frame_state(
    url: str,
    *,
    timeout_s: float = HTTP_TIMEOUT_S,
    default_alpha: float = DEFAULT_ALPHA,
) -> tuple[str, str, str, float | None]:
    """向 `/api/frame` 发起轻量 GET 请求；服务离线或异常时返回全 `—`。"""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if getattr(resp, "status", 200) != 200:
                return "—", "—", "—", None
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        return parse_frame_payload(data, default_alpha=default_alpha)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return "—", "—", "—", None


class _FramePoller:
    """后台守护线程定时拉取 `/api/frame`，避免网络超时卡顿 Tkinter 拖动与关闭。"""

    def __init__(self, url: str, interval_s: float, default_alpha: float) -> None:
        self._url = url
        self._interval_s = max(0.02, float(interval_s))
        self._default_alpha = clamp_alpha(default_alpha)
        self._lock = threading.Lock()
        self._state: tuple[str, str, str, float | None] = ("—", "—", "—", None)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._loop,
            daemon=True,
            name="waa-frame-poller",
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def latest(self) -> tuple[str, str, str, float | None]:
        with self._lock:
            return self._state

    def _loop(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            state = fetch_frame_state(self._url, default_alpha=self._default_alpha)
            with self._lock:
                self._state = state
            elapsed = time.monotonic() - started
            wait_s = max(0.01, self._interval_s - elapsed)
            self._stop.wait(wait_s)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base_alpha = clamp_alpha(args.alpha)
    refresh_ms = max(20, int(args.interval_ms))

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", base_alpha)
    root.configure(bg="#101010")
    root.geometry("+40+40")

    labels: list[tk.Label] = []
    rows: list[tk.Frame] = []
    for text in ("当前帧号", "当前时间", "费用条"):
        row = tk.Frame(root, bg="#101010")
        row.pack(fill="x", padx=10, pady=1)
        tk.Label(
            row,
            text=text,
            fg="#B8B8B8",
            bg="#101010",
            font=("Microsoft YaHei", 10),
        ).pack(side="left")
        val = tk.Label(
            row,
            text="—",
            fg="#FFFFFF",
            bg="#101010",
            font=("Consolas", 14, "bold"),
        )
        val.pack(side="right")
        labels.append(val)
        rows.append(row)

    drag = {"x": 0, "y": 0}

    def press(event: tk.Event[Any]) -> None:
        drag["x"], drag["y"] = event.x_root, event.y_root

    def move(event: tk.Event[Any]) -> None:
        dx = event.x_root - drag["x"]
        dy = event.y_root - drag["y"]
        drag["x"], drag["y"] = event.x_root, event.y_root
        root.geometry(f"+{root.winfo_x() + dx}+{root.winfo_y() + dy}")

    poller = _FramePoller(args.url, refresh_ms / 1000.0, base_alpha)

    def close(_event: tk.Event[Any] | None = None) -> None:
        poller.stop()
        try:
            root.destroy()
        except tk.TclError:
            pass

    for widget in [root, *rows, *labels]:
        widget.bind("<Button-1>", press)
        widget.bind("<B1-Motion>", move)
        widget.bind("<Button-3>", close)
    root.bind("<Escape>", close)

    applied_alpha: dict[str, float | None] = {"value": base_alpha}
    shown: dict[str, str | None] = {"frame": None, "time": None, "cost": None}
    ticks = {"n": 0}

    poller.start()

    def refresh() -> None:
        try:
            ticks["n"] += 1
            if ticks["n"] % PARENT_CHECK_EVERY == 0 and not parent_alive(args.parent_pid):
                close()
                return
            frame, time_text, cost, alpha = poller.latest()
            if frame != shown["frame"]:
                labels[0].config(text=frame)
                shown["frame"] = frame
            if time_text != shown["time"]:
                labels[1].config(text=time_text)
                shown["time"] = time_text
            if cost != shown["cost"]:
                labels[2].config(text=cost)
                shown["cost"] = cost
            target_alpha = alpha if alpha is not None else base_alpha
            if target_alpha != applied_alpha["value"]:
                root.attributes("-alpha", target_alpha)
                applied_alpha["value"] = target_alpha
            root.after(refresh_ms, refresh)
        except tk.TclError:
            poller.stop()
            return

    refresh()
    try:
        root.mainloop()
    finally:
        poller.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
