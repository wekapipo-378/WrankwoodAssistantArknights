"""自动重进关卡的素材截图工具：只截图，不点击、不按键、不连本地服务。

用法：输入素材编号（如 A1）回车，切到游戏按 F9 存一张；输入 q 退出。
抓屏直接用 ``CaptureBus``，存下的图和识别程序看到的画面一致（无标题栏、不缩放）。
只在按 F9 的瞬间抓一帧，抓完就关。图片存到 ``out/nav_shots/``（不进 git）。
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

# 必须放在最前：借用别处的 Python 时，它可能装着另一份 waa，不能导到那一份去。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(ROOT))

from waa.platform import (  # noqa: E402
    CaptureBus,
    GlobalHotkeyManager,
    client_rect,
    ensure_dpi_awareness,
    find_game_window,
)

HOTKEY = "F9"
OUT_DIR = ROOT / "out" / "nav_shots"
MIN_W, MIN_H = 1280, 720
ASPECT_TOLERANCE = 0.012  # 和 detect_content_rect 判 16:9 的容差一致

# 字母、数字、汉字、下划线、短横线；其它字符可能做不了文件名
_TAG_RE = re.compile(r"[\w\-]{1,40}")


class SnapError(Exception):
    """没存成图；消息直接给用户看。"""


def check_tag(tag: str) -> str:
    tag = tag.strip()
    if not tag:
        raise SnapError("还没填素材编号，先输入编号（如 A1）再回车")
    if not _TAG_RE.fullmatch(tag):
        raise SnapError("编号只能用字母、数字、汉字、下划线和短横线，最长 40 个字")
    return tag


def size_notes(w: int, h: int) -> list[str]:
    """照样存，但要提醒用户的尺寸问题。"""
    notes = []
    if abs(w / h - 16 / 9) > ASPECT_TOLERANCE:
        notes.append("画面不是 16:9，首版自动重进用不了这张")
    if w < MIN_W or h < MIN_H:
        notes.append(f"画面小于 {MIN_W}x{MIN_H}，文字可能认不清")
    return notes


def grab_frame(
    *,
    find_window: Callable[[], int | None] = find_game_window,
    get_client_rect: Callable[[int], tuple[int, int, int, int]] = client_rect,
    bus_factory: Callable[[int], CaptureBus] = CaptureBus,
) -> np.ndarray:
    """抓一帧游戏画面；抓不到就抛 ``SnapError``，不重试。"""
    hwnd = find_window()
    if not hwnd:
        raise SnapError("没找到明日方舟窗口")
    try:
        _, _, cw, ch = get_client_rect(hwnd)
    except OSError as exc:
        raise SnapError(f"读不到游戏窗口大小：{exc}") from exc
    if cw <= 0 or ch <= 0:
        raise SnapError("游戏窗口被最小化了，抓不到画面")

    bus = bus_factory(hwnd)
    try:
        bus.start()
        packet = bus.latest()
    except Exception as exc:
        raise SnapError(f"抓屏失败：{exc}") from exc
    finally:
        bus.stop()
    if packet is None:
        raise SnapError("抓屏失败：没有收到画面")
    return packet.bgr


def shot_name(tag: str, w: int, h: int, when: datetime) -> str:
    stamp = when.strftime("%Y%m%d_%H%M%S_") + f"{when.microsecond // 1000:03d}"
    return f"{tag}_{stamp}_{w}x{h}.png"


def save_png(img: np.ndarray, path: Path) -> None:
    """存 PNG；支持中文路径（不用 cv2.imwrite），不覆盖已有文件。"""
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise SnapError("图片编码失败")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as fh:
            fh.write(buf.tobytes())
    except FileExistsError as exc:
        raise SnapError(f"已有同名文件，没有覆盖：{path}") from exc
    except OSError as exc:
        raise SnapError(f"写文件失败：{exc}") from exc


def snap_once(
    tag: str,
    *,
    out_dir: Path = OUT_DIR,
    grab: Callable[[], np.ndarray] = grab_frame,
    now: Callable[[], datetime] = datetime.now,
) -> tuple[Path, list[str]]:
    """截一张，返回 ``(文件路径, 提醒)``。"""
    tag = check_tag(tag)
    img = grab()
    h, w = img.shape[:2]
    path = out_dir / shot_name(tag, w, h, now())
    save_png(img, path)
    return path, size_notes(w, h)


def main() -> int:
    ensure_dpi_awareness()
    current_tag = ""

    def on_hotkey() -> None:
        try:
            path, notes = snap_once(current_tag)
        except SnapError as exc:
            print(f"\n[没存] {exc}", flush=True)
            return
        print(f"\n[已存] {path}", flush=True)
        for note in notes:
            print(f"[注意] {note}", flush=True)

    manager = GlobalHotkeyManager()
    hotkey_id = manager.register(HOTKEY, on_hotkey)
    if not manager.start().get(hotkey_id or 0, False):
        manager.stop()
        print(f"{HOTKEY} 被别的软件占用了，截图工具无法启动")
        return 1

    print("素材截图工具：只截图，不会点游戏")
    print(f"1. 输入素材编号（如 A1）回车  2. 切到游戏按 {HOTKEY} 存一张  3. 输入 q 退出")
    print(f"图片存到：{OUT_DIR}")
    try:
        while True:
            text = input("素材编号> ").strip()
            if text.lower() == "q":
                break
            try:
                current_tag = check_tag(text)
            except SnapError as exc:
                print(f"[编号没改，当前是 {current_tag or '空'}] {exc}")
                continue
            print(f"当前编号 {current_tag}，切到游戏按 {HOTKEY}")
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        manager.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
