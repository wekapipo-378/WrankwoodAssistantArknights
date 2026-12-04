"""空跑工具的测试：只打印、写日志、存图，从不点击。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import pytest

import tools.nav_dry_run as dr
from waa.engine.nav_policy import Target
from waa.perception import OcrService
from waa.perception.nav_detector import DetailInfo, MapNode, NavDetector, NavPage

SHOTS = Path(__file__).resolve().parents[2] / "out" / "nav_shots"
T = Target("1-7", "暴君")
FRAME = np.zeros((1080, 1920, 3), np.uint8)


class _FakeDetector:
    def __init__(self, page: NavPage) -> None:
        self.page = page

    def detect(self, _bgr, *, ocr=None) -> NavPage:
        return self.page


def _dry(tmp_path: Path, page: NavPage) -> tuple[dr.DryRun, _FakeDetector, list[str]]:
    det, lines = _FakeDetector(page), []
    ticks = iter(range(10_000))
    dry = dr.DryRun(
        T,
        det,  # type: ignore[arg-type]
        lambda _img: [],
        tmp_path / "跑",
        out=lines.append,
        now=lambda: datetime(2026, 12, 3, 12, 0, 0, next(ticks) * 1000 % 1_000_000),
    )
    dry.open()
    return dry, det, lines


def _rows(dry: dr.DryRun) -> list[dict]:
    text = (dry.run_dir / "log.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_prints_only_after_two_reads_and_only_on_change(tmp_path):
    dry, det, lines = _dry(tmp_path, NavPage("failed"))
    dry.feed(FRAME, 0.0)
    assert lines == []
    for i in range(1, 6):
        dry.feed(FRAME, i * 0.3, {"foreground": True, "mouse": (3, 4)})
    assert len(lines) == 1 and "会点：失败页点空白" in lines[0]
    det.page = NavPage("map", nodes=(MapNode("1-7", 959, 338, 0.9, 0.9),))
    dry.feed(FRAME, 2.0)
    dry.feed(FRAME, 2.3)
    assert len(lines) == 2 and "(959, 338)" in lines[1]
    dry.close()

    rows = [r for r in _rows(dry) if r["type"] == "decision"]
    assert [r["page"] for r in rows] == ["failed", "map"]
    assert rows[0]["foreground"] is True and rows[0]["mouse"] == [3, 4]
    for r in rows:
        assert (dry.run_dir / r["shot"]).is_file()
    assert dry.clicks == [("failed", "失败页点空白"), ("map", "点目标关")]


def test_flicker_between_pages_prints_nothing(tmp_path):
    dry, det, lines = _dry(tmp_path, NavPage("settle"))
    for i in range(6):
        det.page = NavPage("settle") if i % 2 else NavPage("failed")
        dry.feed(FRAME, i * 0.3)
    assert lines == [] and dry.clicks == []


def test_same_text_on_other_page_is_still_a_change(tmp_path):
    dry, det, lines = _dry(tmp_path, NavPage("unknown"))
    for i, page in enumerate(
        [NavPage("unknown"), NavPage("unknown", blocker="quick_menu"), NavPage("unknown")]
    ):
        det.page = page
        dry.feed(FRAME, i * 1.0)
        dry.feed(FRAME, i * 1.0 + 0.3)
    assert len(lines) == 3 and "快捷菜单" in lines[1]


def test_unknown_hint_once_and_rearmed(tmp_path):
    dry, det, lines = _dry(tmp_path, NavPage("unknown"))
    for i in range(100):
        dry.feed(FRAME, i * 0.3)
    assert sum("20 秒" in x for x in lines) == 1
    det.page = NavPage("settle")
    dry.feed(FRAME, 31.0)
    det.page = NavPage("unknown")
    for i in range(100):
        dry.feed(FRAME, 32 + i * 0.3)
    assert sum("20 秒" in x for x in lines) == 2


def test_stop_lists_all_reasons_and_keeps_going(tmp_path):
    bad = DetailInfo("1-1", 0.99, "孤岛", "normal", False, True)
    dry, det, lines = _dry(tmp_path, NavPage("detail", detail=bad))
    dry.feed(FRAME, 0.0)
    dry.feed(FRAME, 0.3)
    for word in ("停", "代号不符", "关卡名不符", "代理指挥勾着", "演习按钮不可点"):
        assert word in lines[0]
    det.page = NavPage("squad", squad_mode="practice")
    dry.feed(FRAME, 0.6)
    dry.feed(FRAME, 0.9)
    assert "编队点开始行动" in lines[1]


def test_save_failure_does_not_stop_the_run(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise dr.SnapError("磁盘满")

    monkeypatch.setattr(dr, "save_png", boom)
    dry, _det, lines = _dry(tmp_path, NavPage("failed"))
    dry.feed(FRAME, 0.0)
    dry.feed(FRAME, 0.3)
    dry.close()
    assert "会点" in lines[0] and "磁盘满" in lines[1]
    assert _rows(dry)[-1]["shot"] is None


def test_battle_result_is_printed_and_logged(tmp_path):
    dry, det, lines = _dry(tmp_path, NavPage("unknown", hud="clean"))
    t = 0.0

    def play(page: NavPage, n: int = 3) -> None:
        nonlocal t
        det.page = page
        for _ in range(n):
            dry.feed(FRAME, t)
            t += 0.3

    play(NavPage("unknown", hud="clean"), 80)
    assert sum("没扣血" in x for x in lines) == 1
    assert not any("认不出画面" in x and "提示" in x for x in lines)  # 战斗中不提示
    play(NavPage("settle"))
    assert "成功" in lines[-1] and dry.clicks == []
    play(NavPage("map", nodes=(MapNode("1-7", 959, 338, 0.9, 0.9),)))
    play(NavPage("unknown", hud="clean"))
    play(NavPage("unknown", hud="leak"), 1)
    assert "扣过血" not in lines[-1]  # 只看到一次不算
    play(NavPage("unknown", hud="leak"))
    assert sum("扣过血" in x for x in lines) == 1
    play(NavPage("settle"))
    assert "会点：结算页点空白" in lines[-1]
    dry.close()
    rows = _rows(dry)
    assert [r["state"] for r in rows if r["type"] == "hud"] == ["clean", "clean", "leak"]
    settles = [r["outcome"] for r in rows if r.get("page") == "settle"]
    assert settles == ["success", "failed"]


class _Bus:
    def __init__(self, running=True, closed=False, error=None) -> None:
        self.running, self.closed, self.error = running, closed, error


def test_dead_capture_is_reported():
    assert dr.capture_problem(_Bus()) is None  # type: ignore[arg-type]
    for bus in (_Bus(running=False), _Bus(closed=True), _Bus(error="x")):
        assert dr.capture_problem(bus)  # type: ignore[arg-type]


# ---- 启动前就拒绝 ---------------------------------------------------------


@pytest.fixture
def levels(tmp_path) -> Path:
    path = tmp_path / "levels.json"
    data = [{"code": c, "name": "名", "stageId": f"main_{c}"} for c in ("1-7", "1-4")]
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("argv", "word"),
    [
        (["1-7", "--formal"], "不允许"),
        (["9-9"], "没有 9-9"),
        (["1-4"], "缺字模"),
    ],
)
def test_main_refuses_before_touching_the_game(levels, monkeypatch, capsys, argv, word):
    monkeypatch.setattr(dr, "run_live", lambda *_a: pytest.fail("不该启动"))
    assert dr.main([*argv, "--levels", str(levels)]) == 1
    assert word in capsys.readouterr().out


def test_main_reports_missing_levels(tmp_path, capsys):
    assert dr.main(["1-7", "--levels", str(tmp_path / "没有.json")]) == 1
    assert "读不到关卡资料" in capsys.readouterr().out


def test_tool_has_no_input_code():
    src = Path(dr.__file__).read_text(encoding="utf-8")
    for word in (
        "input_win32",
        "touch",
        "Touch",
        "SendInput",
        "SetCursorPos",
        "mouse_event",
        "mouse_click",
        "press_key",
        "focus_window",
        "8765",
    ):
        assert word not in src


# ---- 需要素材：录像和截图走一遍 -------------------------------------------


@pytest.fixture(scope="module")
def real():
    service = OcrService()
    detector = NavDetector()
    yield (
        detector,
        lambda img: [str(line.get("text") or "") for line in service.ocr_text_boxes(img)],
    )
    service.close()


def _run_frames(real, tmp_path, frames, target: Target = T) -> dr.DryRun:
    detector, ocr = real
    dry = dr.DryRun(target, detector, ocr, tmp_path, out=lambda _s: None)
    for i, frame in enumerate(frames):
        dry.feed(frame, i * 0.3)
    return dry


@pytest.mark.parametrize(
    ("prefix", "action"),
    [
        ("A1_20261202_1456", "点演习"),
        ("A2_20261202_1456", None),  # 代理勾着
        ("A4_20261202_150207", None),  # 1-1 详情
        ("A5_20261202_150229", None),  # 1-10 详情
        ("A4_20261202_150259", None),  # 地图上没有 1-7
        ("A5_20261202_150307", None),
        ("A8_", None),  # 只有结算页，没看过战斗
        ("A9_", "失败页点空白"),
        ("A10_20261202_150402", None),  # 突袭详情
        ("A10-普通", None),
        ("A12-普通", None),  # 正式编队
        ("A12-演习", "编队点开始行动"),
        ("look/map_20261203_161830", "点目标关"),
    ],
)
def test_shots(real, tmp_path, prefix, action):
    found = sorted(SHOTS.glob(f"{prefix}*.png"))
    if not found:
        pytest.skip(f"没有素材 {prefix}")
    img = cv2.imdecode(np.fromfile(found[0], dtype=np.uint8), cv2.IMREAD_COLOR)
    dry = _run_frames(real, tmp_path, [img, img])
    assert [a for _k, a in dry.clicks] == ([] if action is None else [action])


def _video_frames(name: str, seconds: list[float]):
    path = SHOTS / name
    if not path.is_file():
        pytest.skip(f"没有录像 {name}")
    cap = cv2.VideoCapture(str(path))
    for sec in seconds:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(sec * 60))
        ok, frame = cap.read()
        assert ok
        yield frame
    cap.release()


def test_v1_whole_loop(real, tmp_path):
    """V1：打完 → 结算 → 地图 → 1-7 → 演习编队 → 放弃 → 失败 → 结算 → 地图。"""
    secs = [i * 0.3 for i in range(int(44.4 / 0.3))]
    dry = _run_frames(real, tmp_path, _video_frames("V1.mp4", secs))
    kinds = [k for i, (k, _a) in enumerate(dry.clicks) if i == 0 or dry.clicks[i - 1][0] != k]
    assert kinds == ["settle", "map", "detail", "squad", "failed", "settle", "map"]


@pytest.mark.parametrize(
    ("video", "start", "end", "outcome"),
    [
        ("V1.mp4", 6.0, 16.0, "failed"),  # 漏怪打赢，两星
        ("R5_DS-6.mp4", 44.0, 60.0, "success"),  # 正式三星，中间有保存代理弹窗
        ("R6_DS-6.mp4", 22.0, 33.0, "failed"),  # 没扣血但放弃了
    ],
)
def test_round_outcome_in_recordings(real, tmp_path, video, start, end, outcome):
    secs = [start + i * 0.3 for i in range(int((end - start) / 0.3))]
    dry = _run_frames(real, tmp_path, _video_frames(video, secs))
    assert dry._round.outcome() == outcome


@pytest.mark.parametrize("phase", [0.0, 0.05, 0.1, 0.15, 0.2, 0.25])
def test_quickly_skipped_failed_page_is_never_success(real, tmp_path, phase):
    """R6：放弃后失败页很快被点掉，不管从哪一刻开始采样，都不能判成功。"""
    secs = [22.0 + phase + i * 0.3 for i in range(37)]
    dry = _run_frames(real, tmp_path, _video_frames("R6_DS-6.mp4", secs))
    assert dry._round.outcome() != "success"


@pytest.mark.parametrize(
    ("video", "seconds"),
    [
        ("R1.mp4", [8.0, 15.0, 35.0]),  # 理智加号、礼包页
        ("R2.mp4", [15.5, 16.5, 17.2]),  # 剧情抽屉
        ("R3.mp4", [51.0, 52.0]),  # 干员培养
        ("R4.mp4", [8.3, 19.5, 34.0, 59.0]),  # 理智弹窗、代理编队
        ("R5_DS-6.mp4", [51.0, 53.5, 55.0]),  # 保存代理
        ("R6_DS-6.mp4", [6.5, 7.2]),  # 正在提交
        ("R7.mp4", [5.0, 20.0, 25.0]),  # 助战列表
    ],
)
def test_dangerous_moments_have_no_point(real, tmp_path, video, seconds):
    frames = [f for f in _video_frames(video, seconds) for _ in range(2)]
    assert _run_frames(real, tmp_path, frames).clicks == []
