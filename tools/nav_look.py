"""验收「看画面」：按 F9 打印当前是哪个画面、上面写了什么。只看，不点游戏。

用法：运行后切到游戏按 F9；回黑窗输入 q 退出。每次看的那张图会存到
``out/nav_shots/look/``（不进 git），认错时方便查。
也可以直接看截图文件：``nav_look.py 图1.png 图2.png``
``nav_look.py --now``：马上抓一帧，打成一行字（给 Claude 省看图的 token），
顺手存一张缩小图 ``out/nav_shots/look/last_small.jpg``（每次覆盖），要看再看。
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import cv2
import numpy as np

# 必须放在最前：借用别处的 Python 时，它可能装着另一份 waa，不能导到那一份去。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(ROOT))

from tools.nav_snap import HOTKEY, OUT_DIR, SnapError, grab_frame, snap_once  # noqa: E402
from waa.perception import OcrService  # noqa: E402
from waa.perception.nav_detector import NavDetector, NavPage, OcrLines  # noqa: E402
from waa.platform import GlobalHotkeyManager, ensure_dpi_awareness  # noqa: E402

LOOK_DIR = OUT_DIR / "look"

KIND_TEXT = {
    "settle": "结算页（行动结束）",
    "failed": "任务失败页",
    "map": "关卡地图",
    "detail": "关卡详情页",
    "squad": "编队页",
    "quit": "放弃行动确认框",
    "unknown": "未知",
    "unsupported": "不支持（画面不是 16:9）",
}
BLOCKER_TEXT = {
    "quick_menu": "地图上盖着快捷菜单",
    "story_drawer": "详情页拉出了剧情抽屉",
    "save_proxy": "结算页在问要不要保存代理阵容",
    "fixed_squad": "没有编队页签（代理编队，或正在提交）",
}
MODE_TEXT = {"normal": "普通", "practice": "演习", "raid": "突袭", None: "认不出"}


HUD_TEXT = {"clean": "战斗中，没扣血", "leak": "战斗中，扣过血"}


def _yes_no(value: bool | None, yes: str, no: str) -> str:
    return "认不出/没有" if value is None else (yes if value else no)


def describe(page: NavPage) -> list[str]:
    lines = [f"画面：{KIND_TEXT[page.kind]}"]
    if page.blocker is not None:
        lines.append(f"  原因：{BLOCKER_TEXT[page.blocker]}")
    if page.hud is not None:
        lines.append(f"  {HUD_TEXT[page.hud]}")
    if page.hud == "leak":
        lines.append(f"  一共扣了 {page.leak if page.leak is not None else '?'} 点血")
    if page.kind == "map":
        for n in page.nodes:
            lines.append(
                f"  关卡 {n.code}  位置({n.x},{n.y})  定位分 {n.score:.2f}  字分 {n.glyph_score:.2f}"
            )
    if page.detail is not None:
        d = page.detail
        lines.append(f"  代号：{d.code or '读不出'}  字分 {d.glyph_score:.2f}")
        lines.append(f"  关卡名：{d.name or '读不出'}")
        lines.append(f"  难度：{MODE_TEXT[d.difficulty]}")
        lines.append(f"  演习按钮：{_yes_no(d.practice_enabled, '可点', '不可点')}")
        lines.append(f"  代理指挥：{_yes_no(d.proxy_on, '勾着', '没勾')}")
    if page.kind == "squad":
        lines.append(f"  打法：{MODE_TEXT[page.squad_mode]}")
    if page.scores:
        lines.append("  各项分数：" + "  ".join(f"{k}={v:.2f}" for k, v in page.scores.items()))
    return lines


def look_files(paths: list[str], detector: NavDetector, ocr: OcrLines) -> int:
    for path in paths:
        img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        print(f"\n{path}")
        if img is None:
            print("  图片读不出来")
            continue
        print("\n".join(describe(detector.detect(img, ocr=ocr))))
    return 0


def look_once(
    detector: NavDetector,
    ocr: OcrLines,
    *,
    grab: Callable[[], np.ndarray] = grab_frame,
    out_dir: Path = LOOK_DIR,
) -> list[str]:
    """抓一帧、识别、存图；抓不到就抛 ``SnapError``，存图失败不影响识别结果。"""
    frame = grab()
    page = detector.detect(frame, ocr=ocr)
    lines = describe(page)
    try:
        path, _notes = snap_once(page.kind, out_dir=out_dir, grab=lambda: frame)
        lines.append(f"  存图：{path.name}")
    except SnapError as exc:
        lines.append(f"  存图失败：{exc}")
    return lines


def one_line(page: NavPage) -> str:
    """``describe`` 压成一行，不带各项分数。"""
    parts = [ln.strip() for ln in describe(page) if not ln.strip().startswith("各项分数")]
    return " | ".join(parts)


SMALL_PATH = LOOK_DIR / "last_small.jpg"
SMALL_WIDTH = 640


def save_small(frame: np.ndarray, path: Path = SMALL_PATH) -> None:
    h, w = frame.shape[:2]
    scale = SMALL_WIDTH / w if w > SMALL_WIDTH else 1.0
    small = cv2.resize(frame, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if ok:
        path.parent.mkdir(parents=True, exist_ok=True)
        buf.tofile(str(path))


def look_now(
    detector: NavDetector,
    ocr: OcrLines,
    *,
    grab: Callable[[], np.ndarray] = grab_frame,
    small_path: Path = SMALL_PATH,
) -> str:
    try:
        frame = grab()
    except SnapError as exc:
        return f"没看成：{exc}"
    save_small(frame, small_path)
    return one_line(detector.detect(frame, ocr=ocr))


def look_live(detector: NavDetector, ocr: OcrLines) -> int:
    ensure_dpi_awareness()

    def on_hotkey() -> None:
        try:
            lines = look_once(detector, ocr)
        except SnapError as exc:
            print(f"\n[没看成] {exc}", flush=True)
            return
        print("\n" + "\n".join(lines), flush=True)

    manager = GlobalHotkeyManager()
    hotkey_id = manager.register(HOTKEY, on_hotkey)
    if not manager.start().get(hotkey_id or 0, False):
        manager.stop()
        print(f"{HOTKEY} 被占用了（截图工具是不是还开着？），无法启动")
        return 1
    print(f"看画面工具：只看，不会点游戏。切到游戏按 {HOTKEY}，输入 q 退出")
    print(f"看过的图存到：{LOOK_DIR}")
    try:
        while input().strip().lower() != "q":
            pass
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        manager.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    service = OcrService()

    def ocr(img: np.ndarray) -> list[str]:
        return [str(line.get("text") or "") for line in service.ocr_text_boxes(img)]

    try:
        detector = NavDetector()
        if args == ["--now"]:
            ensure_dpi_awareness()
            print(look_now(detector, ocr))
            return 0
        return look_files(args, detector, ocr) if args else look_live(detector, ocr)
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
