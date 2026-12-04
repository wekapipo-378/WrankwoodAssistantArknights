"""空跑：一直看游戏画面，打印「会点哪里、为什么」。只看，不点、不按键、不抢前台。

用法：``nav_dry_run.py 1-7``，开着它自己手动玩，按 F8 停。
日志和变化时的截图存到 ``out/nav_runs/<时间>/``（不进 git）。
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
from typing import Any, TextIO

import numpy as np

# 必须放在最前：借用别处的 Python 时，它可能装着另一份 waa，不能导到那一份去。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(ROOT))

from tools.nav_look import BLOCKER_TEXT, HUD_TEXT, KIND_TEXT  # noqa: E402
from tools.nav_snap import SnapError, save_png, shot_name  # noqa: E402
from waa.engine.nav_policy import (  # noqa: E402
    Confirmer,
    Decision,
    RoundTracker,
    Target,
    TargetError,
    agrees,
    decide,
    missing_glyph_text,
    resolve_target,
)
from waa.perception import OcrService  # noqa: E402
from waa.perception.nav_detector import NavDetector, NavPage, OcrLines  # noqa: E402
from waa.platform import (  # noqa: E402
    CaptureBus,
    GlobalHotkeyManager,
    client_rect,
    ensure_dpi_awareness,
    find_game_window,
    is_foreground,
)
from waa.resources.manager import LEVELS_PATH  # noqa: E402

STOP_HOTKEY = "F8"
RUNS_DIR = ROOT / "out" / "nav_runs"
PERIOD_S = 0.3
UNKNOWN_HINT_S = 20.0
VERDICT_TEXT = {"click": "会点", "wait": "等", "stop": "停", "done": "成功"}


def page_text(page: NavPage) -> str:
    if page.blocker is not None:
        return BLOCKER_TEXT[page.blocker]
    return KIND_TEXT[page.kind]


def line_text(page: NavPage, decision: Decision) -> str:
    head = f"{page_text(page)} → {VERDICT_TEXT[decision.verdict]}"
    if decision.point is not None:
        head += f"：{decision.action} {decision.point}"
    if decision.verdict == "wait" and page.blocker is not None:
        return head
    return f"{head}（{'；'.join(decision.reasons)}）"


class DryRun:
    """一帧一帧喂进来；判断连续两次一致、并且和上次打印的不同才打印和记录。"""

    def __init__(
        self,
        target: Target,
        detector: NavDetector,
        ocr: OcrLines,
        run_dir: Path,
        *,
        out: Callable[[str], None] = print,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.target = target
        self.detector = detector
        self.ocr = ocr
        self.run_dir = run_dir
        self.clicks: list[tuple[str, str]] = []  # 打印过的「会点」：(画面, 动作)
        self._out = out
        self._now = now
        self._confirmer = Confirmer()
        self._round = RoundTracker()
        self._seen_hud: str | None = None
        self._shown: tuple[str, Decision] | None = None
        self._unknown_since: float | None = None
        self._hinted = False
        self._log: TextIO | None = None

    def open(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._log = (self.run_dir / "log.jsonl").open("a", encoding="utf-8")
        self._write({"type": "start", "code": self.target.code, "name": self.target.name})

    def close(self) -> None:
        if self._log is not None:
            self._log.close()
            self._log = None

    def _write(self, data: dict[str, Any]) -> None:
        if self._log is None:
            return
        row = {"time": self._now().isoformat(timespec="milliseconds"), **data}
        self._log.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._log.flush()

    def feed(self, bgr: np.ndarray, t: float, extra: dict[str, Any] | None = None) -> None:
        page = self.detector.detect(bgr, ocr=self.ocr)
        self._round.feed(page, t)
        self._watch_hud(page, bgr)
        outcome = self._round.outcome()
        decision = decide(page, self.target, outcome)
        self._watch_unknown(page, t)
        done = self._confirmer.feed(page.kind, decision, t)
        if done is None:
            return
        if self._shown is not None:
            kind, last = self._shown
            if kind == page.kind and agrees(last, done):
                return
        self._shown = (page.kind, done)
        if done.verdict == "click":
            self.clicks.append((page.kind, done.action))
        when = self._now()
        self._out(f"[{when:%H:%M:%S}] {line_text(page, done)}")
        h, w = bgr.shape[:2]
        shot: str | None = shot_name(page.kind, w, h, when)
        try:
            save_png(bgr, self.run_dir / str(shot))
        except SnapError as exc:
            shot = None
            self._out(f"  存图失败：{exc}")
        self._write(
            {
                "type": "decision",
                "page": page.kind,
                "blocker": page.blocker,
                "verdict": done.verdict,
                "action": done.action,
                "point": done.point,
                "reasons": done.reasons,
                "nodes": [(n.code, n.x, n.y, n.glyph_score) for n in page.nodes],
                "outcome": outcome if page.kind == "settle" else None,
                "scores": page.scores,
                "shot": shot,
                **(extra or {}),
            }
        )

    def _watch_hud(self, page: NavPage, bgr: np.ndarray) -> None:
        """战斗里看到的变化：看清没扣血、看到扣血，各打印一次。"""
        if page.kind in ("map", "detail", "squad"):
            self._seen_hud = None
            return
        if page.hud is None:
            return
        state = "leak" if self._round.leaked else page.hud
        if state == self._seen_hud or (state == "leak" and not self._round.leaked):
            return
        self._seen_hud = state
        when = self._now()
        self._out(f"[{when:%H:%M:%S}] {HUD_TEXT[state]}")
        h, w = bgr.shape[:2]
        shot: str | None = shot_name(f"hud_{state}", w, h, when)
        try:
            save_png(bgr, self.run_dir / str(shot))
        except SnapError as exc:
            shot = None
            self._out(f"  存图失败：{exc}")
        self._write({"type": "hud", "state": state, "scores": page.scores, "shot": shot})

    def _watch_unknown(self, page: NavPage, t: float) -> None:
        if page.kind != "unknown" or page.hud is not None:  # 战斗中不算
            self._unknown_since, self._hinted = None, False
            return
        if self._unknown_since is None:
            self._unknown_since = t
        elif not self._hinted and t - self._unknown_since >= UNKNOWN_HINT_S:
            self._hinted = True
            self._out(f"  提示：已经连续 {UNKNOWN_HINT_S:.0f} 秒认不出画面")
            self._write({"type": "unknown_hint"})


def mouse_in_client(rect: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """鼠标在游戏画面里的位置（只读）；在外面返回 None。"""
    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return None
    x, y = pt.x - rect[0], pt.y - rect[1]
    return (x, y) if 0 <= x < rect[2] and 0 <= y < rect[3] else None


def load_levels(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TargetError(f"读不到关卡资料 {path}：{exc}") from exc
    return [lv for lv in data if isinstance(lv, dict)]


def capture_problem(bus: CaptureBus) -> str | None:
    """抓屏断了就说原因：不能拿着最后一张旧图继续判断。"""
    if bus.error is not None:
        return f"抓屏出错：{bus.error}"
    if bus.closed or not bus.running:
        return "抓屏断了（游戏关了？）"
    return None


def run_live(dry: DryRun, stop: threading.Event) -> int:
    hwnd = find_game_window()
    if not hwnd:
        print("没找到明日方舟窗口，先打开游戏")
        return 1
    bus = CaptureBus(hwnd)
    try:
        bus.start()
    except (OSError, RuntimeError, TimeoutError) as exc:
        print(f"抓屏失败：{exc}")
        return 1
    focused: bool | None = None
    try:
        while not stop.is_set():
            problem = capture_problem(bus)
            if problem is not None:
                print(problem)
                return 1
            now_focused = is_foreground(hwnd)
            if now_focused != focused:
                focused = now_focused
                print("  游戏在前台" if focused else "  游戏不在前台")
            packet = bus.latest()
            if packet is not None:
                try:
                    mouse = mouse_in_client(client_rect(hwnd))
                except OSError:
                    mouse = None
                dry.feed(
                    packet.bgr, time.perf_counter(), {"foreground": focused, "mouse": mouse}
                )
            stop.wait(PERIOD_S)
    finally:
        bus.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="自动重进空跑：只看不点")
    parser.add_argument("code", nargs="?", default="1-7", help="目标关，如 1-7")
    parser.add_argument("--formal", action="store_true", help="正式作战（现在不允许）")
    parser.add_argument("--levels", type=Path, default=Path(LEVELS_PATH), help="levels.json 位置")
    args = parser.parse_args(argv)
    if args.formal:
        print("不允许：首版只支持演习")
        return 1
    try:
        target = resolve_target(load_levels(args.levels), args.code)
    except TargetError as exc:
        print(f"目标关不能用：{exc}")
        return 1
    detector = NavDetector()
    missing = missing_glyph_text(detector, target.code)
    if missing is not None:
        print(f"{target.code} 还缺字模，认不全：{missing}")
        return 1

    ensure_dpi_awareness()
    stop = threading.Event()
    manager = GlobalHotkeyManager()
    hotkey_id = manager.register(STOP_HOTKEY, stop.set)
    if not manager.start().get(hotkey_id or 0, False):
        manager.stop()
        print(f"{STOP_HOTKEY} 被占用了，无法启动")
        return 1
    service = OcrService()
    dry = DryRun(
        target,
        detector,
        lambda img: [str(line.get("text") or "") for line in service.ocr_text_boxes(img)],
        RUNS_DIR / f"{datetime.now():%Y%m%d_%H%M%S}",
    )
    try:
        dry.open()
        print(f"空跑：目标 {target.code} {target.name}，演习。只看，不会点游戏。按 {STOP_HOTKEY} 停")
        print(f"日志：{dry.run_dir}")
        return run_live(dry, stop)
    except KeyboardInterrupt:
        return 0
    finally:
        dry.close()
        service.close()
        manager.stop()
        print("空跑结束")


if __name__ == "__main__":
    raise SystemExit(main())
