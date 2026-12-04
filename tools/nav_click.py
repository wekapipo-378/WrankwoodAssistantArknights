"""自动重进的验收工具，会真的点游戏，最多 2 下（`--start` 1 下）。要管理员，启动时输入 yes。按 F8 立刻停。

``nav_click.py 1-7``（步骤 3）：自己打一把演习，打完它点掉失败页和失败的结算页，认到地图就停；
成功（没扣血打赢）一下都不点。
``nav_click.py 1-7 --enter``（步骤 4）：停在地图上，它点目标关、核对详情、点演习，到编队就停。
``nav_click.py 1-7 --start``（步骤 5）：停在蓝色演习编队，它点 1 下开始行动，认到战斗就停。
日志和截图存到 ``out/nav_runs/click_<时间>/``（不进 git）。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

# 必须放在最前：借用别处的 Python 时，它可能装着另一份 waa，不能导到那一份去。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(ROOT))

from tools.nav_dry_run import RUNS_DIR, STOP_HOTKEY, load_levels  # noqa: E402
from tools.nav_look import HUD_TEXT  # noqa: E402
from tools.nav_snap import SnapError, save_png, shot_name  # noqa: E402
from waa.engine.nav_loop import capture_problem  # noqa: E402
from waa.engine.nav_policy import (  # noqa: E402
    REF_H,
    REF_W,
    Point,
    TargetError,
    missing_glyph_text,
    resolve_target,
)
from waa.engine.stage_nav import EnterStage, LeaveBattle, NavResult, StartBattle  # noqa: E402
from waa.perception import OcrService  # noqa: E402
from waa.perception.nav_detector import NavDetector, OcrLines  # noqa: E402
from waa.platform import (  # noqa: E402
    CaptureBus,
    GlobalHotkeyManager,
    client_rect,
    ensure_dpi_awareness,
    find_game_window,
    is_admin,
    is_foreground,
    mouse_click,
    set_cursor,
)
from waa.resources.manager import LEVELS_PATH  # noqa: E402

PERIOD_S = 0.3
AFTER_SHOT_S = 1.0
SETTLE_S = 0.15  # 松开后等游戏收到，再移开鼠标


def cursor_pos() -> Point:
    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        raise OSError("读不到鼠标位置")
    return pt.x, pt.y


def ocr_lines(service: OcrService) -> OcrLines:
    return lambda img: [str(line.get("text") or "") for line in service.ocr_text_boxes(img)]


class WinHands:
    """真鼠标。只在 1920x1080 的游戏画面里点。"""

    def __init__(
        self,
        hwnd: int,
        stop: threading.Event,
        *,
        rect: Callable[[int], tuple[int, int, int, int]] = client_rect,
        foreground: Callable[[int], bool] = is_foreground,
        click: Callable[[int, int], None] = mouse_click,
        move: Callable[[int, int], None] = set_cursor,
        cursor: Callable[[], Point] = cursor_pos,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._hwnd, self._stop = hwnd, stop
        self._rect, self._foreground = rect, foreground
        self._click, self._move, self._cursor, self._sleep = click, move, cursor, sleep

    def problem(self) -> str | None:
        if self._stop.is_set():
            return f"按了 {STOP_HOTKEY}"
        if not self._foreground(self._hwnd):
            return "游戏不在前台"
        _x, _y, w, h = self._rect(self._hwnd)
        if (w, h) != (REF_W, REF_H):
            return f"游戏画面是 {w}x{h}，不是 {REF_W}x{REF_H}"
        return None

    def mouse(self) -> Point:
        return self._cursor()

    def click(self, point: Point) -> Point:
        x, y, _w, _h = self._rect(self._hwnd)
        at = (x + point[0], y + point[1])
        self._click(*at)
        self._sleep(SETTLE_S)
        return at

    def park(self) -> Point:
        x, y, _w, h = self._rect(self._hwnd)
        at = (x + 20, y + h - 20)  # 左下角，和打轴时停鼠标的位置一样
        self._move(*at)
        return at


class Recorder:
    """把事件写进 log.jsonl，点之前、点之后各存一张图。"""

    def __init__(
        self,
        run_dir: Path,
        *,
        out: Callable[[str], None] = print,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.run_dir = run_dir
        self.frame: np.ndarray | None = None
        self._out, self._now = out, now
        self._after: list[float] = []
        run_dir.mkdir(parents=True, exist_ok=True)
        self._log = (run_dir / "log.jsonl").open("a", encoding="utf-8")

    def close(self) -> None:
        self._log.close()

    def write(self, name: str, data: dict[str, Any], *, shot: bool = False) -> None:
        when = self._now()
        row: dict[str, Any] = {
            "time": when.isoformat(timespec="milliseconds"),
            "type": name,
            **data,
        }
        if shot:
            row["shot"] = self._save(name, when)
        self._log.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._log.flush()

    def _save(self, name: str, when: datetime) -> str | None:
        if self.frame is None:
            return None
        h, w = self.frame.shape[:2]
        file = shot_name(name, w, h, when)
        try:
            save_png(self.frame, self.run_dir / file)
        except SnapError as exc:
            self._out(f"  存图失败：{exc}")
            return None
        return file

    def event(self, name: str, data: dict[str, Any]) -> None:
        text = {
            "in_round": "看到战斗了，打完后由程序接手",
            "click": f"点：{data.get('action')} {data.get('point')}",
            "left_page": "画面变了",
            "mouse_wait": "鼠标在动，先不点",
            "page": f"{data.get('page')} {data.get('verdict')}（{'；'.join(data.get('reasons', []))}）",
        }.get(name, name)
        self._out(f"[{self._now():%H:%M:%S}] {text}")
        self.write(name, data, shot=name == "click")
        if name == "click":
            self._after.append(time.perf_counter() + AFTER_SHOT_S)

    def tick(self, t: float) -> None:
        while self._after and t >= self._after[0]:
            self._after.pop(0)
            self.write("after_click", {}, shot=True)


def run_live(
    nav: LeaveBattle | EnterStage | StartBattle,
    detector: NavDetector,
    rec: Recorder,
    bus: CaptureBus,
    stop: threading.Event,
    ocr: OcrLines | None = None,
) -> NavResult:
    hud: str | None = None
    while not stop.is_set():
        problem = capture_problem(bus)
        if problem is not None:
            return NavResult(False, "capture", problem)
        packet = bus.latest()
        if packet is not None:
            rec.frame = packet.bgr
            page = detector.detect(packet.bgr, ocr=ocr)
            if page.hud is not None and page.hud != hud:
                hud = page.hud
                rec.write("hud", {"state": hud, "text": HUD_TEXT[hud]})
            t = time.perf_counter()
            rec.tick(t)
            result = nav.feed(page, t)
            if result is not None:
                return result
        stop.wait(PERIOD_S)
    return NavResult(False, "stopped", f"按了 {STOP_HOTKEY}，已停止")


def main(
    argv: list[str] | None = None,
    *,
    ask: Callable[[str], str] = input,
    admin: Callable[[], bool] = is_admin,
) -> int:
    parser = argparse.ArgumentParser(description="自动重进验收工具（会真的点游戏）")
    parser.add_argument("code", nargs="?", default="1-7", help="目标关，如 1-7")
    parser.add_argument("--levels", type=Path, default=Path(LEVELS_PATH), help="levels.json 位置")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--enter", action="store_true", help="步骤 4：从地图走到编队页")
    which.add_argument("--start", action="store_true", help="步骤 5：编队页点开始行动")
    args = parser.parse_args(argv)
    try:
        target = resolve_target(load_levels(args.levels), args.code)
    except TargetError as exc:
        print(f"目标关不能用：{exc}")
        return 1
    detector = NavDetector()
    missing = missing_glyph_text(detector, target.code) if args.enter else None
    if missing is not None:
        print(f"{target.code} 还缺字模，认不全：{missing}")
        return 1
    if not admin():
        print("没有管理员权限，点了游戏也不会有反应，已退出")
        return 1
    if args.enter:
        flow: type[LeaveBattle] | type[EnterStage] | type[StartBattle] = EnterStage
        what = f"点地图上的 {target.code} 1 下、演习 1 下，到编队就停，不会点开始行动"
        todo = f"停在能看到 {target.code} 的地图上"
    elif args.start:
        flow = StartBattle
        what = "点蓝色演习编队的开始行动 1 下，认到战斗就停（不核对是哪一关）"
        todo = f"停在 {target.code} 的蓝色演习编队页"
    else:
        flow = LeaveBattle
        what = "失败页 1 下、失败的结算页 1 下，认到地图就停"
        todo = f"打一把 {target.code} 演习"
    print(f"这个工具会真的点游戏：{what}。")
    if ask("确定就输入 yes 回车：").strip().lower() != "yes":
        print("没有输入 yes，已退出，什么都没点")
        return 1

    ensure_dpi_awareness()
    hwnd = find_game_window()
    if not hwnd:
        print("没找到明日方舟窗口，先打开游戏")
        return 1
    stop = threading.Event()
    manager = GlobalHotkeyManager()
    hotkey_id = manager.register(STOP_HOTKEY, stop.set)
    if not manager.start().get(hotkey_id or 0, False):
        manager.stop()
        print(f"{STOP_HOTKEY} 被占用了（空跑是不是还开着？），无法启动")
        return 1
    rec = Recorder(RUNS_DIR / f"click_{datetime.now():%Y%m%d_%H%M%S}")
    bus = CaptureBus(hwnd)
    service = OcrService() if args.enter else None
    try:
        bus.start()
        rec.write("start", {"code": target.code, "flow": flow.__name__})
        print(f"开始：{todo}，之后别碰鼠标。按 {STOP_HOTKEY} 立刻停")
        print(f"日志：{rec.run_dir}")
        nav = flow(target, WinHands(hwnd, stop), on_event=rec.event)
        ocr = None if service is None else ocr_lines(service)
        result = run_live(nav, detector, rec, bus, stop, ocr)
        rec.write(
            "result",
            {"ok": result.ok, "code": result.code, "message": result.message, "clicked": nav.clicked},
            shot=True,
        )
        print(f"结束：{result.message}（一共点了 {len(nav.clicked)} 下）")
        return 0 if result.ok else 1
    except (OSError, RuntimeError, TimeoutError) as exc:
        rec.write("error", {"message": str(exc)})
        print(f"出错停止：{exc}")
        return 1
    except KeyboardInterrupt:
        return 1
    finally:
        stop.set()
        bus.stop()
        if service is not None:
            service.close()
        rec.close()
        manager.stop()


if __name__ == "__main__":
    raise SystemExit(main())
