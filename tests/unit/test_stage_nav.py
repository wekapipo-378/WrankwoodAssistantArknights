"""点击流程的测试：该点才点、最多点一次、出事就停。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import cv2
import numpy as np
import pytest

import tools.nav_click as nc
import waa.engine.nav_hands as nh
import waa.engine.stage_nav as sn
from waa.engine.nav_policy import BLANK_POINT, SQUAD_START_POINT, RoundTracker, Target
from waa.engine.stage_nav import EnterStage, LeaveBattle, NavResult, StartBattle
from waa.perception import OcrService
from waa.perception.nav_detector import DetailInfo, MapNode, NavDetector, NavPage

SHOTS = Path(__file__).resolve().parents[2] / "out" / "nav_shots"
T = Target("1-7", "暴君")
PARK = (20, 1060)

CLEAN = NavPage("unknown", hud="clean")
LEAK = NavPage("unknown", hud="leak")
BLIND = NavPage("unknown")
FAILED = NavPage("failed")
SETTLE = NavPage("settle")
MAP = NavPage("map", nodes=(MapNode("1-7", 959, 338, 0.9, 0.9),))
DETAIL = NavPage("detail", detail=DetailInfo("1-7", 0.9, "暴君", "normal", True, False))
SQUAD = NavPage("squad", squad_mode="practice")


class _Hands:
    def __init__(self) -> None:
        self.pos = (700, 500)
        self.clicks: list[tuple[int, int]] = []
        self.blocked: str | None = None
        self.jerk_on_click = False

    def problem(self) -> str | None:
        return self.blocked

    def mouse(self) -> tuple[int, int]:
        return self.pos

    def click(self, point: tuple[int, int]) -> tuple[int, int]:
        self.clicks.append(point)
        self.pos = (point[0] + 50, point[1]) if self.jerk_on_click else point
        return point

    def park(self) -> tuple[int, int]:
        self.pos = PARK
        return PARK


class _Run:
    def __init__(
        self, flow: type[LeaveBattle] | type[EnterStage] | type[StartBattle] = LeaveBattle
    ) -> None:
        self.hands = _Hands()
        self.events: list[str] = []
        self.nav = flow(T, self.hands, on_event=lambda n, _d: self.events.append(n))
        self.t = 0.0
        self.result: NavResult | None = None

    def play(self, page: NavPage, secs: float) -> _Run:
        for _ in range(round(secs / 0.3)):
            if self.result is not None:
                break
            self.result = self.nav.feed(page, self.t)
            self.t += 0.3
        return self

    def code(self) -> str | None:
        return None if self.result is None else self.result.code


def _leaked() -> _Run:
    return _Run().play(CLEAN, 3).play(LEAK, 3).play(BLIND, 0.9)


# ---- 正常流程 -------------------------------------------------------------


def test_leaked_win_clicks_settle_once_then_stops_on_map():
    r = _leaked().play(SETTLE, 3).play(BLIND, 2).play(MAP, 2)
    assert r.hands.clicks == [BLANK_POINT]
    assert r.result is not None and r.result.ok and r.code() == "on_map"
    assert [e for e in r.events if e != "page"] == ["in_round", "click", "left_page"]


def test_failed_clicks_failed_then_settle():
    r = _Run().play(CLEAN, 3).play(FAILED, 3).play(BLIND, 1.5)
    r.play(SETTLE, 3).play(BLIND, 2).play(MAP, 2)
    assert r.nav.clicked == ["失败页点空白", "结算页点空白"]
    assert r.code() == "on_map"


def test_success_never_clicks():
    r = _Run().play(CLEAN, 3).play(BLIND, 1).play(SETTLE, 10)
    assert r.hands.clicks == [] and r.code() == "success" and r.result.ok


def test_battle_can_last_forever():
    r = _Run().play(CLEAN, 600).play(BLIND, 120)
    assert r.result is None and r.hands.clicks == []


# ---- 不点 -----------------------------------------------------------------


@pytest.mark.parametrize("page", [FAILED, SETTLE, MAP, DETAIL, SQUAD, BLIND])
def test_nothing_happens_before_a_battle_is_seen(page):
    r = _Run().play(page, 60)
    assert r.result is None and r.hands.clicks == []


def test_unreadable_result_stops_without_click():
    r = _Run().play(CLEAN, 3).play(BLIND, 10).play(SETTLE, 10)
    assert r.hands.clicks == [] and r.code() == "refused"


@pytest.mark.parametrize(
    ("page", "code"), [(MAP, "left_by_user"), (DETAIL, "unexpected_page"), (SQUAD, "unexpected_page")]
)
def test_menu_pages_right_after_battle_stop(page, code):
    r = _leaked().play(page, 3)
    assert r.hands.clicks == [] and r.code() == code


def test_page_must_be_steady_before_click():
    r = _leaked()
    for _ in range(10):
        r.play(SETTLE, 1.2).play(BLIND, 0.3)
    assert r.hands.clicks == [] and r.result is None


def test_moving_mouse_holds_the_click_until_it_rests():
    r = _leaked()
    for i in range(20):
        r.hands.pos = (700 + 10 * i, 500)
        r.play(SETTLE, 0.3)
    assert r.hands.clicks == [] and r.result is None
    r.play(SETTLE, 1.5)
    assert r.hands.clicks == [BLANK_POINT]


def test_blocked_hands_stop_without_click():
    r = _leaked()
    r.hands.blocked = "游戏不在前台"
    r.play(SETTLE, 5)
    assert r.hands.clicks == [] and r.code() == "not_ready" and "前台" in r.result.message


# ---- 点完之后 -------------------------------------------------------------


def test_no_reaction_is_not_clicked_again():
    r = _leaked().play(SETTLE, 30)
    assert r.hands.clicks == [BLANK_POINT] and r.code() == "no_reaction"


def test_flicker_is_not_leaving():
    r = _leaked().play(SETTLE, 3)
    for _ in range(40):
        r.play(BLIND, 0.3).play(SETTLE, 0.3)
    assert len(r.hands.clicks) == 1 and r.code() == "no_reaction"


def test_next_page_never_comes():
    r = _leaked().play(SETTLE, 3).play(BLIND, 60)
    assert len(r.hands.clicks) == 1 and r.code() == "next_page_timeout"


def test_same_page_again_is_not_clicked_again():
    r = _leaked().play(SETTLE, 3).play(BLIND, 2).play(SETTLE, 5)
    assert len(r.hands.clicks) == 1 and r.code() == "again"


def test_detail_after_settle_stops():
    r = _leaked().play(SETTLE, 3).play(BLIND, 2).play(DETAIL, 2)
    assert r.code() == "unexpected_page" and not r.result.ok


def test_user_mouse_after_click_stops():
    r = _leaked().play(SETTLE, 3)
    assert r.hands.clicks and r.result is None
    r.hands.pos = (400, 400)
    r.play(BLIND, 0.3)
    assert r.code() == "user_mouse"


def test_user_mouse_during_click_stops():
    r = _leaked()
    r.hands.jerk_on_click = True
    r.play(SETTLE, 5)
    assert len(r.hands.clicks) == 1 and r.code() == "user_mouse"


def test_mouse_parked_by_program_does_not_count_as_user():
    r = _Run().play(CLEAN, 3).play(FAILED, 3).play(BLIND, 1.5).play(SETTLE, 4)
    assert r.result is None and len(r.hands.clicks) == 2


def test_only_the_two_blank_clicks_are_allowed():
    assert LeaveBattle.allowed == ("失败页点空白", "结算页点空白")
    assert EnterStage.allowed == ("点目标关", "点演习")
    assert StartBattle.allowed == ("编队点开始行动",)


def test_flow_has_no_real_input():
    src = Path(sn.__file__).read_text(encoding="utf-8")
    for word in ("input_win32", "touch", "SendInput", "SetCursorPos", "mouse_click", "press_key"):
        assert word not in src


# ---- 进关：地图 → 详情 → 编队 ---------------------------------------------

NO_NODE = NavPage("map")
TWO = NavPage("map", nodes=(MapNode("1-7", 959, 338, 0.9, 0.9), MapNode("1-7", 300, 338, 0.9, 0.9)))
PROXY = NavPage("detail", detail=DetailInfo("1-7", 0.9, "暴君", "normal", True, True))
NO_NAME = NavPage("detail", detail=DetailInfo("1-7", 0.9, None, "normal", True, False))
WRONG = NavPage("detail", detail=DetailInfo("1-1", 0.9, "孤岛", "normal", True, False))
GREY = NavPage("detail", detail=DetailInfo("1-7", 0.9, "暴君", "normal", False, False))
NODE, PRACTICE = (959, 338), (1340, 985)


def _enter() -> _Run:
    return _Run(EnterStage)


def _at_detail() -> _Run:
    return _enter().play(MAP, 2.4).play(BLIND, 0.9)


def test_enter_clicks_node_then_practice_and_stops_at_squad():
    r = _at_detail().play(DETAIL, 2.4).play(BLIND, 1.5).play(SQUAD, 3)
    assert r.hands.clicks == [NODE, PRACTICE]
    assert r.result is not None and r.result.ok and r.code() == "on_squad"


def test_enter_waits_for_the_map():
    r = _enter().play(BLIND, 600)
    assert r.result is None
    assert r.play(MAP, 2.4).hands.clicks == [NODE]


def test_enter_uses_latest_node_position():
    r = _enter()
    for i in range(8):
        r.play(NavPage("map", nodes=(MapNode("1-7", 959 - i, 338, 0.9, 0.9),)), 0.3)
    (x, _y), *rest = r.hands.clicks
    assert not rest and x <= 959 - 4


@pytest.mark.parametrize(("page", "word"), [(NO_NODE, "找不到"), (TWO, "不唯一")])
def test_enter_bad_map_stops_without_click(page, word):
    r = _enter().play(page, 4)
    assert r.result is None  # 还没到 5 秒
    r.play(page, 4)
    assert r.hands.clicks == [] and r.code() == "refused" and word in r.result.message


@pytest.mark.parametrize(
    ("page", "word"),
    [(PROXY, "代理"), (NO_NAME, "关卡名"), (WRONG, "代号"), (GREY, "演习按钮不可点")],
)
def test_enter_bad_detail_never_clicks_practice(page, word):
    r = _at_detail().play(page, 10)
    assert r.hands.clicks == [NODE] and r.code() == "refused" and word in r.result.message


def test_enter_short_bad_reading_is_tolerated():
    r = _at_detail().play(NO_NAME, 2).play(DETAIL, 2.4)
    assert r.hands.clicks == [NODE, PRACTICE]


def test_enter_bad_reading_restarts_the_dwell():
    r = _at_detail()
    for _ in range(3):
        r.play(DETAIL, 0.9).play(NO_NAME, 0.6)
    assert r.hands.clicks == [NODE]


@pytest.mark.parametrize("mode", ["normal", "raid", None])
def test_enter_wrong_squad_is_not_success(mode):
    r = _at_detail().play(DETAIL, 2.4).play(BLIND, 0.9).play(NavPage("squad", squad_mode=mode), 10)
    assert len(r.hands.clicks) == 2 and r.code() == "refused" and not r.result.ok


@pytest.mark.parametrize(
    ("page", "code"),
    [
        (DETAIL, "left_by_user"),
        (SQUAD, "left_by_user"),
        (FAILED, "unexpected_page"),
        (SETTLE, "unexpected_page"),
        (CLEAN, "unexpected_battle"),
    ],
)
def test_enter_stops_on_pages_it_did_not_open(page, code):
    r = _enter().play(page, 8)
    assert r.hands.clicks == [] and r.code() == code


def test_enter_squad_without_practice_click_stops():
    r = _at_detail().play(SQUAD, 3)
    assert r.hands.clicks == [NODE] and r.code() == "left_by_user"


def test_enter_no_reaction_and_timeouts():
    assert _enter().play(MAP, 30).code() == "no_reaction"
    assert _at_detail().play(BLIND, 30).code() == "next_page_timeout"
    assert _at_detail().play(DETAIL, 30).code() == "no_reaction"
    assert _at_detail().play(DETAIL, 2.4).play(BLIND, 30).code() == "next_page_timeout"


def test_enter_back_on_map_is_not_clicked_again():
    r = _at_detail().play(MAP, 3)
    assert r.hands.clicks == [NODE] and r.code() == "again"


def test_enter_user_mouse_after_click_stops():
    r = _at_detail()
    r.hands.pos = (400, 400)
    r.play(DETAIL, 3)
    assert r.hands.clicks == [NODE] and r.code() == "user_mouse"


def test_moving_mouse_is_logged_before_the_click():
    r = _enter()
    for i in range(10):
        r.hands.pos = (700 + 10 * i, 500)
        r.play(MAP, 0.3)
    assert r.hands.clicks == [] and r.events.count("mouse_wait") == 1
    r.play(MAP, 1.8)
    assert r.hands.clicks == [NODE] and r.events[-1] != "mouse_wait"


# ---- 开始：编队 → 战斗 -----------------------------------------------------

FIXED = NavPage("unknown", blocker="fixed_squad")  # 代理编队，或者正在提交


def _start() -> _Run:
    return _Run(StartBattle)


def _started() -> _Run:
    return _start().play(SQUAD, 2.4)


def test_start_clicks_once_and_stops_in_battle():
    r = _started().play(FIXED, 1.5).play(BLIND, 3).play(CLEAN, 0.9)
    assert r.hands.clicks == [SQUAD_START_POINT]
    assert r.result is not None and r.result.ok and r.code() == "in_battle"


def test_start_one_glimpse_of_battle_is_not_enough():
    r = _started().play(BLIND, 1.5).play(CLEAN, 0.3).play(BLIND, 0.3).play(CLEAN, 0.3)
    assert r.result is None


@pytest.mark.parametrize("mode", ["normal", "raid", None])
def test_start_never_clicks_wrong_squad(mode):
    r = _start().play(NavPage("squad", squad_mode=mode), 4)
    assert r.result is None  # 还没到 5 秒
    r.play(NavPage("squad", squad_mode=mode), 4)
    assert r.hands.clicks == [] and r.code() == "refused" and "不是演习" in r.result.message


@pytest.mark.parametrize("page", [BLIND, FIXED])
def test_start_waits_on_unknown_pages(page):
    r = _start().play(page, 60)
    assert r.result is None and r.hands.clicks == []


@pytest.mark.parametrize(
    ("page", "code"),
    [
        (MAP, "unexpected_page"),
        (DETAIL, "unexpected_page"),
        (FAILED, "unexpected_page"),
        (SETTLE, "unexpected_page"),
        (CLEAN, "unexpected_battle"),
    ],
)
def test_start_stops_on_other_pages(page, code):
    r = _start().play(page, 8)
    assert r.hands.clicks == [] and r.code() == code
    r = _started().play(BLIND, 1.5).play(page, 8)
    assert r.hands.clicks == [SQUAD_START_POINT]
    assert r.code() == ("in_battle" if page is CLEAN else code)


def test_start_short_wrong_color_restarts_the_dwell():
    r = _start()
    for _ in range(5):
        r.play(SQUAD, 0.9).play(NavPage("squad", squad_mode=None), 0.6)
    assert r.hands.clicks == [] and r.result is None


def test_start_no_reaction_and_timeout_do_not_click_again():
    r = _started().play(SQUAD, 7)
    assert r.result is None  # 没到 8 秒
    r.play(SQUAD, 30)
    assert r.hands.clicks == [SQUAD_START_POINT] and r.code() == "no_reaction"
    r = _started().play(BLIND, 60)
    assert r.hands.clicks == [SQUAD_START_POINT] and r.code() == "next_page_timeout"


def test_start_back_on_squad_is_not_clicked_again():
    r = _started().play(FIXED, 1.5).play(SQUAD, 3)
    assert r.hands.clicks == [SQUAD_START_POINT] and r.code() == "again"


def test_start_moving_mouse_holds_the_click_then_stops_after_it():
    r = _start()
    for i in range(20):
        r.hands.pos = (700 + 10 * i, 500)
        r.play(SQUAD, 0.3)
    assert r.hands.clicks == [] and r.result is None
    r.play(SQUAD, 1.5)
    assert r.hands.clicks == [SQUAD_START_POINT]
    r.hands.pos = (400, 400)
    r.play(BLIND, 0.3)
    assert r.code() == "user_mouse"


def test_start_losing_foreground_stops_before_and_after_the_click():
    r = _start()
    r.hands.blocked = "游戏不在前台"
    r.play(SQUAD, 5)
    assert r.hands.clicks == [] and r.code() == "not_ready"
    r = _started()
    r.hands.blocked = "游戏不在前台"
    r.play(BLIND, 0.3)
    assert r.hands.clicks == [SQUAD_START_POINT] and r.code() == "not_ready"
    assert "已经点了" in r.result.message


def test_start_before_click_runs_once_right_before_the_click():
    hands, seen = _Hands(), []
    r = _start()
    r.hands = hands
    r.nav = StartBattle(T, hands, before_click=lambda: seen.append(list(hands.clicks)))
    r.play(SQUAD, 0.9)
    assert seen == []
    r.play(SQUAD, 3)
    assert seen == [[]] and hands.clicks == [SQUAD_START_POINT]


def test_start_before_click_can_refuse():
    r = _start()
    r.nav = StartBattle(T, r.hands, before_click=lambda: "开局暂停没挂上")
    r.play(SQUAD, 5)
    assert r.hands.clicks == [] and r.nav.clicked == [] and r.code() == "not_ready"
    assert "开局暂停没挂上" in r.result.message


# ---- 录像：假鼠标走一遍 ---------------------------------------------------


# 录像里失败页不到 2 秒就被人点掉了，所以程序只来得及点结算页
@pytest.mark.parametrize(
    ("video", "start", "end", "clicked", "code"),
    [
        ("V1.mp4", 6.0, 17.3, ["结算页点空白"], None),
        ("V1.mp4", 28.0, 44.4, ["结算页点空白"], "on_map"),
        ("R5_DS-6.mp4", 44.0, 62.0, [], "success"),
        ("R6_DS-6.mp4", 13.0, 33.0, ["结算页点空白"], None),
    ],
)
def test_recordings(video, start, end, clicked, code):
    path = SHOTS / video
    if not path.is_file():
        pytest.skip(f"没有录像 {video}")
    det, r = NavDetector(), _Run()
    cap = cv2.VideoCapture(str(path))
    sec = start
    while sec < end and r.result is None:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(sec * 60))
        ok, frame = cap.read()
        assert ok
        r.play(det.detect(frame), 0.3)
        sec += 0.3
    cap.release()
    assert len(r.nav.clicked) == len(r.hands.clicks)
    assert (r.nav.clicked, r.code()) == (clicked, code)


def test_enter_on_recording():
    # 录像不会响应点击：V1 里用户自己走了一遍地图 → 详情 → 编队。
    # 用户走得快（每个画面 1 秒多），所以每 0.1 秒一帧当 0.3 秒喂，等于放慢 3 倍。
    path = SHOTS / "V1.mp4"
    if not path.is_file():
        pytest.skip("没有录像 V1.mp4")
    service = OcrService()
    det, r = NavDetector(), _enter()
    cap = cv2.VideoCapture(str(path))
    sec = 19.0
    ocr = nc.ocr_lines(service)
    while sec < 24.0 and r.result is None:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(sec * 60))
        ok, frame = cap.read()
        assert ok
        r.play(det.detect(frame, ocr=ocr), 0.3)
        sec += 0.1
    cap.release()
    service.close()
    assert (r.nav.clicked, r.code()) == (["点目标关", "点演习"], "on_squad")


# V1 23.6 秒用户自己点了开始，28 秒进战斗
@pytest.mark.parametrize(
    ("video", "start", "end", "clicked", "code"),
    [
        ("V1.mp4", 22.0, 32.0, ["编队点开始行动"], "in_battle"),
        ("V1.mp4", 20.6, 22.0, [], "unexpected_page"),
        ("V1.mp4", 23.7, 27.5, [], None),
        ("R4.mp4", 25.0, 40.0, [], None),
    ],
)
def test_start_on_recording(video, start, end, clicked, code):
    # 点之前每 0.1 秒一帧当 0.3 秒喂（用户走得快），点之后按原速
    path = SHOTS / video
    if not path.is_file():
        pytest.skip(f"没有录像 {video}")
    det, r = NavDetector(), _start()
    cap = cv2.VideoCapture(str(path))
    sec = start
    while sec < end and r.result is None:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(sec * 60))
        ok, frame = cap.read()
        assert ok
        r.play(det.detect(frame), 0.3)
        sec += 0.3 if r.nav.clicked else 0.1
    cap.release()
    assert len(r.nav.clicked) == len(r.hands.clicks)
    assert (r.nav.clicked, r.code()) == (clicked, code)


# ---- 验收工具 -------------------------------------------------------------


def _win_hands(*, fg=True, size=(1920, 1080), stop=False, stop_text="按了 F8"):
    log: list[tuple[str, int, int]] = []
    event = threading.Event()
    if stop:
        event.set()
    hands = nh.WinHands(
        1,
        event,
        stop_text=stop_text,
        rect=lambda _h: (100, 50, *size),
        foreground=lambda _h: fg,
        click=lambda x, y: log.append(("click", x, y)),
        move=lambda x, y: log.append(("move", x, y)),
        cursor=lambda: (0, 0),
        sleep=lambda s: log.append(("sleep", 0, int(s * 100))),
    )
    return hands, log


def test_win_hands_maps_to_screen_and_parks_bottom_left():
    hands, log = _win_hands()
    assert hands.problem() is None
    assert hands.click((1702, 68)) == (1802, 118)
    assert hands.park() == (120, 1110)
    assert log == [("click", 1802, 118), ("sleep", 0, 15), ("move", 120, 1110)]


@pytest.mark.parametrize(
    ("kw", "word"), [({"fg": False}, "前台"), ({"size": (1280, 720)}, "1280x720"), ({"stop": True}, "F8")]
)
def test_win_hands_refuses(kw, word):
    hands, _log = _win_hands(**kw)
    assert word in (hands.problem() or "")


def test_win_hands_stop_text_is_given_by_caller():
    hands, log = _win_hands(stop=True, stop_text="点了网页停止")
    assert hands.problem() == "点了网页停止"
    assert log == []


def test_win_hands_stop_text_is_required():
    with pytest.raises(TypeError):
        nh.WinHands(1, threading.Event())  # type: ignore[call-arg]


def test_tool_uses_moved_hands_and_says_f8():
    assert nc.WinHands is nh.WinHands
    src = Path(nc.__file__).read_text(encoding="utf-8")
    assert 'stop_text=f"按了 {STOP_HOTKEY}"' in src
    assert "class WinHands" not in src and "def cursor_pos" not in src


@pytest.fixture
def levels(tmp_path) -> Path:
    path = tmp_path / "levels.json"
    data = [{"code": "1-7", "name": "暴君", "stageId": "main_01-07"}]
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("code", "admin", "answer", "word"),
    [
        ("9-9", True, "yes", "目标关不能用"),
        ("1-7", False, "yes", "管理员"),
        ("1-7", True, "", "没有输入 yes"),
        ("1-7", True, "y", "没有输入 yes"),
    ],
)
def test_main_refuses_before_looking_for_the_game(
    levels, monkeypatch, capsys, code, admin, answer, word
):
    monkeypatch.setattr(nc, "find_game_window", lambda: pytest.fail("不该找游戏"))
    argv = [code, "--levels", str(levels)]
    assert nc.main(argv, ask=lambda _p: answer, admin=lambda: admin) == 1
    assert word in capsys.readouterr().out


def test_main_enter_refuses_missing_glyphs(tmp_path, monkeypatch, capsys):
    path = tmp_path / "levels.json"
    data = [{"code": "4-8", "name": "某关", "stageId": "main_04-08"}]
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(nc, "find_game_window", lambda: pytest.fail("不该找游戏"))
    argv = ["4-8", "--enter", "--levels", str(path)]
    assert nc.main(argv, ask=lambda _p: "yes", admin=lambda: True) == 1
    assert "缺字模" in capsys.readouterr().out


def test_main_enter_and_start_cannot_be_combined(levels, monkeypatch):
    monkeypatch.setattr(nc, "find_game_window", lambda: pytest.fail("不该找游戏"))
    argv = ["1-7", "--enter", "--start", "--levels", str(levels)]
    with pytest.raises(SystemExit):
        nc.main(argv, ask=lambda _p: "yes", admin=lambda: True)


def test_main_start_says_what_it_will_click(levels, monkeypatch, capsys):
    monkeypatch.setattr(nc, "find_game_window", lambda: pytest.fail("不该找游戏"))
    argv = ["1-7", "--start", "--levels", str(levels)]
    assert nc.main(argv, ask=lambda _p: "", admin=lambda: True) == 1
    assert "开始行动 1 下" in capsys.readouterr().out


def test_recorder_saves_before_and_after_click(tmp_path, monkeypatch):
    lines: list[str] = []
    rec = nc.Recorder(tmp_path / "点", out=lines.append)
    rec.frame = np.zeros((1080, 1920, 3), np.uint8)
    monkeypatch.setattr(nc.time, "perf_counter", lambda: 10.0)
    rec.event("click", {"action": "结算页点空白", "point": (1702, 68), "page": "settle"})
    rec.tick(10.5)
    rec.tick(11.1)
    rec.tick(20.0)
    rec.close()
    text = (rec.run_dir / "log.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(x) for x in text.splitlines()]
    assert [r["type"] for r in rows] == ["click", "after_click"]
    assert all((rec.run_dir / r["shot"]).is_file() for r in rows)
    assert "结算页点空白" in lines[0]


class _Bus:
    running, closed, error = True, False, None

    def latest(self):
        return None


def test_run_live_stops_on_f8_and_dead_capture(tmp_path):
    rec = nc.Recorder(tmp_path, out=lambda _s: None)
    stop = threading.Event()
    stop.set()
    nav = LeaveBattle(T, _Hands())
    assert nc.run_live(nav, NavDetector(), rec, _Bus(), stop).code == "stopped"
    dead = _Bus()
    dead.running = False
    assert nc.run_live(nav, NavDetector(), rec, dead, threading.Event()).code == "capture"
    rec.close()


def test_tool_only_uses_mouse_click_and_set_cursor():
    tool = Path(nc.__file__).read_text(encoding="utf-8")
    hands = Path(nh.__file__).read_text(encoding="utf-8")
    for src in (tool, hands):
        for word in ("touch", "Touch", "press_key", "key_down", "SendInput", "focus_window", "8765"):
            assert word not in src
    assert hands.count("self._click(") == 1 and hands.count("self._move(") == 1
    assert "self._click(" not in tool and "self._move(" not in tool


# ---- 5-6：接着用打的时候那份血量记录、接着看鼠标 ----------------------------


def _failed_tracker() -> RoundTracker:
    tracker = RoundTracker()
    for i, page in enumerate([CLEAN, CLEAN, FAILED, FAILED]):
        tracker.feed(page, i * 0.3)
    return tracker


def test_leave_with_tracker_skips_battle_wait():
    r = _Run()
    r.nav = LeaveBattle(T, r.hands, tracker=_failed_tracker())
    r.play(FAILED, 3).play(BLIND, 1.5).play(SETTLE, 3).play(BLIND, 2).play(MAP, 2)
    assert r.nav.clicked == ["失败页点空白", "结算页点空白"]
    assert r.code() == "on_map"


def test_leave_with_clean_tracker_is_success_no_click():
    tracker = RoundTracker()
    for i in range(3):
        tracker.feed(CLEAN, i * 0.3)
    r = _Run()
    r.t = 1.0
    r.nav = LeaveBattle(T, r.hands, tracker=tracker)
    r.play(SETTLE, 10)
    assert r.hands.clicks == [] and r.code() == "success"


def test_enter_keeps_watching_parked_mouse():
    r = _Run(EnterStage)
    r.nav = EnterStage(T, r.hands, parked=PARK)
    r.hands.pos = (PARK[0] + 40, PARK[1])  # 两段之间用户动了鼠标
    r.play(MAP, 3)
    assert r.hands.clicks == [] and r.code() == "user_mouse"


def test_enter_parked_mouse_still_clicks():
    r = _Run(EnterStage)
    r.nav = EnterStage(T, r.hands, parked=PARK)
    r.hands.pos = PARK
    r.play(MAP, 3)
    assert r.nav.clicked == ["点目标关"]
