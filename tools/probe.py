"""实机探针：调试时点游戏、截图、连拍、认卡、读面板、开跑、回编队，一条命令一件事。

游戏是管理员运行，普通程序点不动：点击走管理员点击助手（计划任务 ``\\WAA\\WAA_Click``，
文件在 ``C:\\Tools\\WAA-admin``，可用环境变量 ``WAA_ADMIN_DIR`` 改）。每一下都先把游戏切到前台、
确认落点在游戏窗口里才点，点完鼠标停到左下角。坐标是游戏画面坐标（1920x1080）。
禁区（购买、源石、理智药、寻访、公开招募、账号）这里不判断，用的人自己守 docs/game_ui_guide.md。

用法（PYTHONPATH=工作树）::

    probe.py click X Y [X Y ...]      依次点几下
    probe.py snap [名字]              存 out/probe/<名字>.png 和缩小图 <名字>_s.jpg（960 宽，看图用这张）
    probe.py burst 秒 [名字]          连拍存 out/probe/<名字>/序号_秒.jpg（约 5 张/秒）
    probe.py cards 图 [干员,干员]     每张卡认成谁、分数、亮不亮（给了干员就只在这些人里认）
    probe.py panel 图 [图 ...]        左侧面板读出的文字和解析出的名字
    probe.py run 轴.json [秒]         网页接口加载轴、开跑，跑的时候保持游戏在前台，停下后打印结果
    probe.py stop                     网页接口停止运行（不碰游戏）
    probe.py back [关卡代号]          战斗 / 确认框 / 失败页 / 结算 / 地图 / 详情一步步点回蓝色演习编队
    probe.py test 轴.json [--restart] 实机测一把（以后只用这条）：停跑 →（重启 WAA）→ 回 1-7 编队 → 开跑 →
                                      跑完停下，打印每个动作结果 + 每一步耗时 + 晚帧和警告，20 行以内

停在某一帧看画面：轴里只放一个 kind=pause 的动作、settings.end_pause=true，
先把 out/nav_dev.json 的 auto_restart 改成 false（看完改回）。同一局接着跑：stop 再 run，帧号接着走。
暂停中直接点场上干员打不开面板；要看面板，用 retreat + when "hp_cur < 0"（不成立）让 WAA 自己选中，同时 burst。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(ROOT))

from tools.nav_look import one_line  # noqa: E402
from tools.nav_snap import grab_frame  # noqa: E402

ADMIN_DIR = Path(os.environ.get("WAA_ADMIN_DIR", r"C:\Tools\WAA-admin"))
API = "http://127.0.0.1:8765"
OUT = ROOT / "out" / "probe"
PARK = (20, 1060)  # 点完鼠标停的位置（左下角，和打轴时一样）

Point = tuple[int, int]

# 回编队：每种画面点哪里（游戏画面坐标）。地图上的关卡按认出来的位置点。
BACK_POINTS: dict[str, tuple[Point, str]] = {
    "battle": ((118, 30), "战斗中：点左上齿轮"),
    "quit": ((1440, 862), "放弃行动确认框：点放弃行动"),
    "failed": ((960, 900), "任务失败页：点空白"),
    "settle": ((1700, 300), "结算页：点右上空白"),
    "detail": ((1340, 985), "详情页：点演习"),
}


# ---- 纯逻辑（有测试） ----


def back_step(page: Any, code: str) -> tuple[str, Point | None, str]:
    """回编队这一步做什么：返回 ``(动作, 点, 说明)``，动作是 click / done / wait / stop。"""
    kind = page.kind if page is not None else "unknown"
    if kind == "squad":
        if page.squad_mode == "practice":
            return "done", None, "已到蓝色演习编队"
        return "stop", None, f"编队页不是演习（{page.squad_mode}），不点"
    if kind == "unknown" and page is not None and page.hud is not None:
        kind = "battle"
    if kind == "map":
        hits = [n for n in page.nodes if n.code == code]
        if len(hits) != 1:
            return "stop", None, f"地图上 {code} 有 {len(hits)} 个，不点"
        return "click", (hits[0].x, hits[0].y), f"地图：点 {code}"
    if kind == "detail":
        d = page.detail
        if d is None or d.code != code:
            return "stop", None, f"详情页不是 {code}（{getattr(d, 'code', None)}），不点"
        if d.difficulty != "normal" or not d.practice_enabled or d.proxy_on:
            return "stop", None, "详情页难度不是普通 / 演习不能点 / 代理勾着，不点"
    if kind in BACK_POINTS:
        point, why = BACK_POINTS[kind]
        return "click", point, why
    return "wait", None, "认不出的画面，等一下"


def run_finished(state: dict[str, Any]) -> bool:
    """网页状态里这一次运行停下了没有（跑完、停在轴尾暂停、出错都算）。"""
    phase = str(state.get("phase") or "")
    return not state.get("running") or "等待手动恢复" in phase or phase in ("轴完成", "已停止")


def result_lines(state: dict[str, Any]) -> list[str]:
    clock = state.get("clock") or {}
    lines = [f"阶段：{state.get('phase')}  帧：{clock.get('frame')}  错误：{state.get('error') or '无'}"]
    for aid, r in (state.get("results") or {}).items():
        lines.append(f"  {aid} {r.get('status')} 实际帧 {r.get('actual_frame')} {r.get('note') or ''}")
    deployed = [u.get("unit") for u in state.get("deployed") or []]
    lines.append(f"  场上：{'、'.join(map(str, deployed)) or '无'}")
    return lines


KIND_CN = {"deploy": "部署", "skill": "技能", "retreat": "撤退", "noop": "空操作", "pause": "暂停"}
_SKIP_PHASES = ("等待目标帧", "步进中")


def axis_labels(axis: dict[str, Any]) -> dict[str, str]:
    """轴里每个动作的短名字：干员 + 格子。"""
    return {
        str(a.get("id")): " ".join(str(v) for v in (a.get("unit"), a.get("pos")) if v)
        for a in axis.get("actions") or []
    }


def step_lines(events: list[dict[str, Any]], labels: dict[str, str]) -> list[str]:
    """每个动作一行：结果 + 每一步耗时（相邻 phase 事件的时间差，跳过等目标帧和步进）。"""
    lines: list[str] = []
    cur: dict[str, Any] | None = None
    open_phase: tuple[str, float] | None = None

    def close(ts: float) -> None:
        nonlocal open_phase
        if cur is not None and open_phase is not None:
            name, start = open_phase
            if not name.startswith(_SKIP_PHASES):
                name = name.split("：", 1)[-1]
                cur["steps"][name] = cur["steps"].get(name, 0.0) + ts - start
        open_phase = None

    for ev in events:
        kind, ts, data = ev.get("kind"), float(ev.get("ts") or 0.0), ev.get("data") or {}
        if kind == "action_start":
            close(ts)
            aid = str(data.get("action_id"))
            if cur is not None and cur["aid"] == aid:  # 没成的技能下一帧再试，同一个动作接着算
                cur["tries"] += 1
                continue
            if cur is not None:
                lines.append(f"{cur['head']} 没做完")
            head = " ".join(x for x in (aid, KIND_CN.get(str(data.get("action_kind")), str(data.get("action_kind"))), labels.get(aid, "")) if x)
            cur = {"head": head, "aid": aid, "tries": 1, "steps": {}}
        elif kind == "phase":
            close(ts)
            open_phase = (str(data.get("phase") or ""), ts)
        elif kind == "action_retry" and cur is not None:
            cur["why"] = str(data.get("message") or data.get("reason") or "")
        elif kind == "action_done" and cur is not None:
            close(ts)
            steps = {k: v for k, v in cur["steps"].items() if v >= 0.01}
            frame = data.get("actual_frame")
            status = str(data.get("status"))
            tries = f" 试{cur['tries']}次" if cur["tries"] > 1 else ""
            line = f"{cur['head']} {status} 帧{frame if frame is not None else '-'}{tries} 共{sum(steps.values()):.2f}s"
            if status != "ok":
                line += f"（{cur.get('why') or data.get('note') or ''}）"
            if steps:
                line += " | " + " ".join(f"{k}{v:.2f}" for k, v in steps.items())
            lines.append(line)
            cur = None
    if cur is not None:
        lines.append(f"{cur['head']} 没做完")
    return lines


def phase_slips(rows: Iterable[dict[str, str]]) -> list[tuple[int, int]]:
    """clock.csv 里帧号和费用条相位对不上的地方：[(帧号, 这次差几帧)]。

    每圈起点 = 帧号 - 相位；同一圈起点不变，下一圈起点 = 上一圈起点 + 一圈帧数（30 或 31，模型给）。
    对不上时按一圈取余算差：正 = 帧号比游戏快，负 = 帧号比游戏慢。条宽 0 的行不算。
    """
    slips: list[tuple[int, int]] = []
    start = length = None
    for row in rows:
        try:
            frame, phase, cyc, width = (int(float(row[k])) for k in ("frame", "phase", "cycle_len", "bar_width"))
        except (KeyError, TypeError, ValueError):
            continue
        if width <= 0:
            continue
        s = frame - phase
        if start is None or length is None or s == start:
            start, length = s, cyc
            continue
        k = (s - start + length // 2) % length - length // 2  # 按一圈取余，挑最近的那圈比
        if k:
            slips.append((frame, k))
        start, length = s, cyc
    return slips


def slip_lines(slips: list[tuple[int, int]]) -> list[str]:
    lines: list[str] = []
    total = 0
    for frame, k in slips:
        total += k
        if total == 0:
            lines.append(f"从第 {frame} 帧起帧号和游戏对上了")
        elif total < 0:
            lines.append(f"从第 {frame} 帧起帧号比游戏慢 {-total} 帧（动作可能晚）")
        else:
            lines.append(f"从第 {frame} 帧起帧号比游戏快 {total} 帧（动作可能早）")
    return lines


def _clock_slip_lines(path: Path) -> list[str]:
    import csv

    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        lines = slip_lines(phase_slips(csv.DictReader(f)))
    return lines[:3] + ([f"……还有 {len(lines) - 3} 处"] if len(lines) > 3 else [])


def fit_lines(lines: list[str], limit: int) -> list[str]:
    """最多打印 limit 行，多的截掉并说明。"""
    if len(lines) <= limit:
        return lines
    return lines[: limit - 1] + [f"……还有 {len(lines) - limit + 1} 行没打印"]


# ---- 游戏窗口和点击 ----


def _window() -> int:
    from waa.platform import ensure_dpi_awareness, find_game_window

    ensure_dpi_awareness()
    hwnd = find_game_window()
    if not hwnd:
        raise SystemExit("没找到游戏窗口")
    return int(hwnd)


def _focus(hwnd: int) -> bool:
    from waa.platform import focus_window, is_foreground

    return is_foreground(hwnd) or bool(focus_window(hwnd))


def _screen_point(hwnd: int, point: Point) -> Point | None:
    """游戏画面坐标 → 屏幕坐标；落点不在游戏窗口上返回 None。"""
    import ctypes
    from ctypes import wintypes

    from waa.platform import client_rect

    x, y, w, h = client_rect(hwnd)
    if not (0 <= point[0] < w and 0 <= point[1] < h):
        return None
    at = (x + point[0], y + point[1])
    user32 = ctypes.windll.user32
    hit = user32.WindowFromPoint(wintypes.POINT(*at))
    return at if hit and (hit == hwnd or user32.GetAncestor(hit, 2) == hwnd) else None


def _send(cmd: str, timeout_s: float = 5.0) -> str:
    """往点击助手写一条命令，等它做完；助手没在跑就用计划任务叫起来。"""
    seq = str(time.time_ns() // 1000)
    (ADMIN_DIR / "cmd.txt").write_text(f"{seq} {cmd}", encoding="utf-8")
    done = ADMIN_DIR / "done.txt"
    started = False
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(0.05)
        text = done.read_text(encoding="utf-8-sig") if done.is_file() else ""
        if text.startswith(seq):
            return text[len(seq) :].strip()
        if not started and time.time() > deadline - timeout_s + 1.0:
            subprocess.run(["schtasks", "/run", "/tn", r"\WAA\WAA_Click"], capture_output=True)
            started = True
    return "超时：点击助手没回应"


def click(points: list[Point]) -> int:
    hwnd = _window()
    for point in points:
        if not _focus(hwnd):
            print("没有点：游戏切不到前台")
            return 1
        time.sleep(0.1)
        at = _screen_point(hwnd, point)
        if at is None:
            print(f"没有点：{point} 不在游戏窗口上（可能被别的窗口挡着）")
            return 1
        print(f"点 {point}：{_send(f'click {at[0]} {at[1]}')}")
    park = _screen_point(hwnd, PARK)
    if park is not None:
        _send(f"move {park[0]} {park[1]}")
    return 0


# ---- 截图 ----


def _frame() -> np.ndarray:
    from waa.platform import ensure_dpi_awareness

    ensure_dpi_awareness()
    frame = grab_frame()
    return getattr(frame, "bgr", frame)


def _save(img: np.ndarray, path: Path, ext: str = ".png", params: list[int] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(ext, img, params or [])
    if not ok:
        raise OSError(f"存不了 {path}")
    buf.tofile(str(path))  # 中文路径用 imwrite 会静默失败


def snap(name: str | None) -> int:
    name = name or datetime.now().strftime("snap_%H%M%S")
    img = _frame()
    _save(img, OUT / f"{name}.png")
    small = cv2.resize(img, (960, int(round(img.shape[0] * 960 / img.shape[1]))), interpolation=cv2.INTER_AREA)
    _save(small, OUT / f"{name}_s.jpg", ".jpg", [cv2.IMWRITE_JPEG_QUALITY, 85])
    print(f"{OUT / name}.png（看图用 {name}_s.jpg）")
    return 0


def burst(seconds: float, name: str | None) -> int:
    folder = OUT / (name or datetime.now().strftime("burst_%H%M%S"))
    t0, n = time.time(), 0
    while time.time() - t0 < seconds:
        img = _frame()
        _save(img, folder / f"{n:03d}_{time.time() - t0:05.2f}.jpg", ".jpg", [cv2.IMWRITE_JPEG_QUALITY, 92])
        n += 1
        time.sleep(0.05)
    print(f"{n} 张 → {folder}")
    return 0


def _read(path: str) -> np.ndarray:
    img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"读不了图：{path}")
    return img


def cards(path: str, scope: list[str] | None) -> int:
    from waa.perception.card_detector import CardDetector

    for i, card in enumerate(CardDetector().identify_cards(_read(path), scope_units=scope)):
        bright = "亮" if card.get("available") else "灰"
        cool = " 冷却" if card.get("cooling") else ""
        print(f"{i + 1:2d}. {card.get('candidate')} {card.get('identify_score', 0):.3f} {bright}{cool}"
              f" → {card.get('oper') or '不认'}")
    return 0


def panel(paths: list[str]) -> int:
    from waa.perception.ocr_service import OcrService, crop_hud_left, parse_hud_lines

    service = OcrService()
    try:
        for path in paths:
            crop = crop_hud_left(_read(path))
            lines = [str(b.get("text") or "") for b in service.ocr_text_boxes(crop)] if crop is not None else []
            print(f"{Path(path).name}：名字 {parse_hud_lines(lines, []).name} | {' / '.join(lines)}")
    finally:
        service.close()
    return 0


# ---- 网页接口 ----


def _api(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(API + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"error": exc.read().decode("utf-8", "replace")[:300]}
    except OSError as exc:
        raise SystemExit(f"连不上 WAA（{API}）：{exc}") from exc


def run(axis: str, max_s: float) -> int:
    state = _run_state(axis, max_s)
    if state is None:
        return 1
    print("\n".join(result_lines(state)))
    return 0


def _run_state(axis: str, max_s: float) -> dict[str, Any] | None:
    """加载轴、开跑、保持游戏在前台，等停下返回网页状态；没开跑返回 None。"""
    loaded = _api("POST", "/api/axes/load", {"path": str(Path(axis).resolve())})
    if "error" in loaded or "detail" in loaded:
        print(f"加载失败：{loaded}")
        return None
    hwnd = _window()
    if not _focus(hwnd):
        print("没开跑：游戏切不到前台")
        return None
    started = _api("POST", "/api/run/start", {})
    if not started.get("ok"):
        print(f"没开跑：{started}")
        return None
    from waa.platform import is_foreground

    deadline = time.time() + max_s
    state: dict[str, Any] = {}
    time.sleep(1.0)
    while time.time() < deadline:
        if not is_foreground(hwnd):  # 开跑后 Claude 窗口会抢前台，游戏不在前台就点不了
            _focus(hwnd)
        state = _api("GET", "/api/state")
        if run_finished(state):
            break
        time.sleep(0.5)
    else:
        print(f"{max_s:.0f} 秒还没跑完（没停）")
    return state


def stop() -> int:
    print(_api("POST", "/api/run/stop"))
    return 0


def back(code: str, *, max_clicks: int = 8, timeout_s: float = 40.0) -> int:
    """同一种画面连续认出两次才点 1 下；点完等画面变；认不出就等，超时停。"""
    from waa.perception import OcrService
    from waa.perception.nav_detector import NavDetector

    service = OcrService()
    detector = NavDetector()

    def look() -> Any:
        return detector.detect(_frame(), ocr=lambda img: [str(b.get("text") or "") for b in service.ocr_text_boxes(img)])

    try:
        clicks, last = 0, None
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            page = look()
            action, point, why = back_step(page, code)
            if action == "done":
                print(why)
                return 0
            if action == "stop":
                print(f"停下：{why}（{one_line(page)}）")
                return 1
            if action == "click" and last == (page.kind, point):
                if clicks >= max_clicks:
                    print(f"停下：点了 {clicks} 下还没到编队")
                    return 1
                print(why)
                if click([point]) != 0:
                    return 1
                clicks, last = clicks + 1, None
                time.sleep(1.5)
                continue
            last = (page.kind, point) if action == "click" else None
            time.sleep(0.4)
        print(f"停下：{timeout_s:.0f} 秒没走到编队（{one_line(look())}）")
        return 1
    finally:
        service.close()


def _alive() -> bool:
    try:
        with urllib.request.urlopen(API + "/api/state", timeout=2):
            return True
    except OSError:
        return False


def _restart_waa(timeout_s: float = 90.0) -> bool:
    """计划任务停 WAA 再开（管理员），等 8765 先断开再起来。直接调 schtasks，不经 Git Bash。"""
    subprocess.run(["schtasks", "/run", "/tn", r"\WAA\WAA_Stop"], capture_output=True, check=False)
    deadline = time.time() + 20
    while _alive() and time.time() < deadline:
        time.sleep(0.5)
    subprocess.run(["schtasks", "/run", "/tn", r"\WAA\WAA_Start"], capture_output=True, check=False)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _alive():
            time.sleep(2.0)  # 网页起来后再等一下抓屏和识别准备好
            return True
        time.sleep(1.0)
    return False


def _summary_lines(run_dir: Path, since: float) -> list[str]:
    """run_summary 的这一把那行 + 日志里（since 之后）最多的 3 条警告。"""
    from tools import run_summary as rs

    events = rs._read_events(run_dir / "events.jsonl")
    r = rs.summarize_round(run_dir.name, events, rs._read_pauses(run_dir / "pause_log.csv"))
    late = f"晚 {len(r.late)} 次（最多 {max(r.late)} 帧）" if r.late else "没有晚帧"
    lines = [f"{r.name}：成功 {len(r.ok)} 失败 {len(r.failed)}；暂停 {r.pauses} 次正好 {r.exact}，{late}；结束 {r.end}"]
    logs = sorted(rs.LOG_DIR.glob("run_*.log"))
    if logs:
        hms = datetime.fromtimestamp(since).strftime("%H:%M:%S")
        text = logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()
        log = rs.summarize_log(ln for ln in text if ln[:8] >= hms)
        lines += [f"  {lv} ×{n}：{t[:80]}" for (lv, t), n in log.problems.most_common(3)]
    return lines


def real_test(axis: str, *, restart: bool, max_s: float = 150.0) -> int:
    """实机测一把：停跑 →（重启 WAA）→ 回编队 → 开跑 → 每个动作结果 + 每一步耗时，20 行以内。"""
    import contextlib
    import io

    out: list[str] = []
    if restart:
        if not _restart_waa():
            print("WAA 重启后 90 秒网页没起来")
            return 1
        out.append("已重启 WAA")
    elif _alive():
        _api("POST", "/api/run/stop")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = back("1-7")
    if code != 0:
        print(f"回编队失败：{buf.getvalue().strip().splitlines()[-1:]}")
        return 1
    started = time.time()
    with contextlib.redirect_stdout(buf):
        state = _run_state(axis, max_s)
    if state is None:
        print(buf.getvalue().strip().splitlines()[-1:])
        return 1
    _api("POST", "/api/run/stop")  # 不让自动重进接着开下一把，游戏留在战斗里，下次 back 会退出
    out.append(f"阶段 {state.get('phase')} 帧 {(state.get('clock') or {}).get('frame')} 错误 {state.get('error') or '无'}")
    runs = [d for d in sorted((ROOT / "out" / "runs").iterdir()) if d.is_dir() and d.stat().st_mtime >= started - 5]
    if not runs:
        out.append("out/runs 里没有这一把的记录")
    else:
        labels = axis_labels(json.loads(Path(axis).read_text(encoding="utf-8")))
        from tools import run_summary as rs

        out += _clock_slip_lines(runs[-1] / "clock.csv")  # 放在前面，免得被每一步耗时挤掉
        out += step_lines(rs._read_events(runs[-1] / "events.jsonl"), labels)
        out += _summary_lines(runs[-1], started)
    print("\n".join(fit_lines(out, 20)))
    return 0


# ---- 入口 ----


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if not args:
        print(__doc__)
        return 2
    cmd, rest = args[0], args[1:]
    commands: dict[str, Callable[[], int]] = {
        "click": lambda: click([(int(rest[i]), int(rest[i + 1])) for i in range(0, len(rest) - 1, 2)]),
        "snap": lambda: snap(rest[0] if rest else None),
        "burst": lambda: burst(float(rest[0]), rest[1] if len(rest) > 1 else None),
        "cards": lambda: cards(rest[0], rest[1].split(",") if len(rest) > 1 else None),
        "panel": lambda: panel(rest),
        "run": lambda: run(rest[0], float(rest[1]) if len(rest) > 1 else 120.0),
        "stop": stop,
        "back": lambda: back(rest[0] if rest else "1-7"),
        "test": lambda: real_test(next(a for a in rest if not a.startswith("--")), restart="--restart" in rest),
    }
    if cmd == "test" and not any(not a.startswith("--") for a in rest):
        print(__doc__)
        return 2
    if cmd not in commands or (cmd in ("click",) and (len(rest) < 2 or len(rest) % 2)):
        print(__doc__)
        return 2
    return commands[cmd]()


if __name__ == "__main__":
    raise SystemExit(main())
