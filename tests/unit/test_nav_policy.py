"""自动重进判断规则的测试：只有该点的时候才有落点。"""

from __future__ import annotations

from pathlib import Path

import pytest

import waa.engine.nav_policy as np_
from waa.engine.nav_policy import (
    Confirmer,
    Decision,
    RoundTracker,
    Target,
    TargetError,
    decide,
)
from waa.perception.nav_detector import DetailInfo, MapNode, NavDetector, NavPage

T = Target("1-7", "暴君")


def _node(code: str, x: int = 959, y: int = 338) -> MapNode:
    return MapNode(code, x, y, 0.95, 0.98)


def _detail(**kw) -> NavPage:
    base = dict(
        code="1-7",
        glyph_score=0.99,
        name="暴君",
        difficulty="normal",
        practice_enabled=True,
        proxy_on=False,
    )
    return NavPage("detail", detail=DetailInfo(**{**base, **kw}))


# ---- 会点的 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "action", "point"),
    [
        (NavPage("failed"), "失败页点空白", np_.BLANK_POINT),
        (NavPage("map", nodes=(_node("1-6", 245, 518), _node("1-7"))), "点目标关", (959, 338)),
        (_detail(), "点演习", (1340, 985)),
        (NavPage("squad", squad_mode="practice"), "编队点开始行动", np_.SQUAD_START_POINT),
    ],
)
def test_click_rules(page, action, point):
    d = decide(page, T)
    assert (d.verdict, d.action, d.point) == ("click", action, point)


# ---- 不该点的 -------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "verdict", "word"),
    [
        (NavPage("map", nodes=(_node("1-6"), _node("1-?"))), "stop", "找不到"),
        (NavPage("map", nodes=(_node("1-70"), _node("11-7"))), "stop", "找不到"),
        (NavPage("map", nodes=(_node("1-7"), _node("1-7", 300, 300))), "stop", "不唯一"),
        (NavPage("map"), "stop", "找不到"),
        (_detail(code="1-1"), "stop", "代号不符"),
        (_detail(code=""), "stop", "代号不符"),
        (_detail(name=None), "stop", "关卡名不符"),
        (_detail(name="孤岛"), "stop", "关卡名不符"),
        (_detail(difficulty="raid", proxy_on=None), "stop", "不是普通难度"),
        (_detail(difficulty=None), "stop", "认不出难度"),
        (_detail(proxy_on=True, practice_enabled=False), "stop", "代理指挥勾着"),
        (_detail(proxy_on=None), "stop", "认不出代理"),
        (_detail(practice_enabled=False), "stop", "演习按钮不可点"),
        (NavPage("squad", squad_mode="normal"), "stop", "普通"),
        (NavPage("squad", squad_mode="raid"), "stop", "突袭"),
        (NavPage("squad", squad_mode=None), "stop", "认不出"),
        (NavPage("unknown"), "wait", "认不出"),
        (NavPage("unknown", blocker="save_proxy"), "wait", "save_proxy"),
        (NavPage("unsupported"), "wait", "16:9"),
        (NavPage("detail"), "wait", "认不出"),
    ],
)
def test_no_point_unless_everything_fits(page, verdict, word):
    d = decide(page, T)
    assert d.verdict == verdict and d.point is None and d.action == ""
    assert any(word in r for r in d.reasons)


def test_detail_lists_every_problem():
    d = decide(_detail(code="1-1", name="x", difficulty="raid", proxy_on=True), T)
    assert len(d.reasons) == 4


@pytest.mark.parametrize(
    ("kind", "point", "zone"),
    [
        ("detail", (1100, 985), "突袭模式按钮"),
        ("detail", (1700, 985), "开始行动按钮"),
        ("detail", (1750, 890), "代理指挥"),
        ("squad", (1655, 320), "助战位"),
        ("squad", (1864, 60), "垃圾桶"),
        ("squad", (1830, 525), "右箭头"),
        ("squad", (1655, 1040), "底部编队页签"),
        ("settle", (1466, 392), "保存代理阵容弹窗"),
        ("settle", (300, 900), "下半边掉落物"),
        ("map", (405, 58), "左上返回一带"),
        ("map", (1700, 1020), "右下章节切换"),
        ("map", (-1, 500), "画面外"),
        ("map", (1920, 500), "画面外"),
        ("unknown", (960, 540), "没有登记过的画面"),
    ],
)
def test_forbidden_zones(kind, point, zone):
    assert np_.forbidden_zone(kind, point) == zone


@pytest.mark.parametrize("at", [(1700, 1020), (300, 60)])
def test_node_inside_forbidden_zone_is_refused(at):
    d = decide(NavPage("map", nodes=(_node("1-7", *at),)), T)
    assert d.verdict == "stop" and d.point is None and "禁区" in d.reasons[0]


def test_practice_point_is_far_from_neighbours():
    x, _y = np_.PRACTICE_POINT
    assert x - 1246 >= 90 and 1556 - x >= 90


# ---- 这一把算什么 ---------------------------------------------------------


def test_settle_depends_on_outcome():
    page = NavPage("settle")
    d = decide(page, T, "failed")
    assert (d.verdict, d.action, d.point) == ("click", "结算页点空白", np_.BLANK_POINT)
    for outcome, verdict in (("success", "done"), ("unreadable", "stop")):
        d = decide(page, T, outcome)
        assert (d.verdict, d.point, d.action) == (verdict, None, "")
    assert decide(page, T).verdict == "stop"  # 没说结果就不许点


CLEAN = NavPage("unknown", hud="clean")
LEAK = NavPage("unknown", hud="leak")
BLIND = NavPage("unknown")
FAILED = NavPage("failed")
SETTLE = NavPage("settle")
SAVE = NavPage("unknown", blocker="save_proxy")
MAP = NavPage("map", nodes=(_node("1-7"),))


def _outcome(*pages: NavPage, gap: float = 0.3) -> str:
    r = RoundTracker()
    for i, p in enumerate(pages):
        r.feed(p, i * gap)
    return r.outcome()


@pytest.mark.parametrize(
    ("pages", "want"),
    [
        ([CLEAN, CLEAN, BLIND, SETTLE], "success"),
        ([CLEAN, CLEAN, BLIND, SAVE, SAVE, SETTLE], "success"),
        ([CLEAN, LEAK, LEAK, BLIND, SETTLE], "failed"),
        ([CLEAN, CLEAN, FAILED, FAILED, BLIND, SETTLE], "failed"),
        ([FAILED, FAILED, BLIND, SETTLE], "failed"),  # 看到失败页就够了
        ([CLEAN, CLEAN, FAILED, BLIND, SETTLE], "unreadable"),  # 失败页只闪一次也不能算成功
        ([SETTLE, SETTLE], "unreadable"),  # 在结算页才启动
        ([BLIND, SETTLE], "unreadable"),
        ([CLEAN, SETTLE], "unreadable"),  # 只看清一次
        ([CLEAN, LEAK, BLIND, SETTLE], "unreadable"),  # 最后一刻才出现，只看到一次
        ([LEAK, LEAK, CLEAN, CLEAN, SETTLE], "unreadable"),  # 自相矛盾
        ([CLEAN, CLEAN, SETTLE, LEAK, LEAK, BLIND, SETTLE], "failed"),  # 中途误认结算
        ([LEAK, LEAK, SETTLE, MAP, MAP, CLEAN, CLEAN, SETTLE], "success"),  # 翻篇
        ([LEAK, LEAK, SETTLE, MAP, MAP, BLIND, SETTLE], "unreadable"),
        ([CLEAN, CLEAN], "unreadable"),  # 还没到结算
    ],
)
def test_round_outcome(pages, want):
    assert _outcome(*pages) == want


def test_stale_hud_is_unreadable():
    r = RoundTracker()
    for t, p in ((0.0, CLEAN), (0.3, CLEAN), (3.2, SETTLE), (30.0, SETTLE)):
        r.feed(p, t)
    assert r.outcome() == "success"  # 在结算页停多久都不影响
    r = RoundTracker()
    for t, p in ((0.0, CLEAN), (0.3, CLEAN), (3.4, SETTLE)):
        r.feed(p, t)
    assert r.outcome() == "unreadable"


# ---- 连续两次一致 ---------------------------------------------------------


def _click(x: int = 100, reason: str = "r") -> Decision:
    return Decision("click", "点目标关", (x, 100), (reason,))


def test_confirmer_needs_two_agreeing_reads():
    c = Confirmer()
    assert c.feed("map", _click(), 0.0) is None
    assert c.feed("map", _click(102), 0.3) == _click(102)
    assert c.feed("map", _click(102), 0.6) is not None  # 一直一致就一直成立


def test_confirmer_resets_on_any_change():
    c = Confirmer()
    c.feed("map", _click(), 0.0)
    assert c.feed("map", _click(120), 0.3) is None  # 位置变了
    assert c.feed("map", _click(120, "别的"), 0.6) is None  # 原因变了
    assert c.feed("detail", _click(120, "别的"), 0.9) is None  # 画面变了
    assert c.feed("detail", Decision("stop", "", None, ("别的",)), 1.2) is None
    assert c.feed("detail", _click(120, "别的"), 1.5) is None  # 变回来也要重新数


def test_confirmer_too_close_does_not_count():
    c = Confirmer()
    c.feed("map", _click(), 0.0)
    assert c.feed("map", _click(), 0.1) is None
    assert c.feed("map", _click(), 0.2) is None
    assert c.feed("map", _click(), 0.3) is not None


# ---- 目标关 ---------------------------------------------------------------

LEVELS = [
    {"code": "1-7", "name": "暴君", "stageId": "main_01-07"},
    {"code": "1-7", "name": "暴君", "stageId": "main_01-07#f#"},
    {"code": "10-7", "name": "使命召唤", "stageId": "easy_10-06"},
    {"code": "10-7", "name": "使命召唤", "stageId": "main_10-06"},
    {"code": "TR-1", "name": "教学", "stageId": "tr_01"},
    {"code": "2-1", "name": "甲", "stageId": "main_02-01"},
    {"code": "2-1", "name": "乙", "stageId": "main_02-01#f#"},
]


def test_resolve_target_ok():
    assert np_.resolve_target(LEVELS, " 1-7 ") == T


@pytest.mark.parametrize("code", ["9-9", "10-7", "TR-1", "2-1", "暴君", ""])
def test_resolve_target_rejects(code):
    with pytest.raises(TargetError):
        np_.resolve_target(LEVELS, code)


def test_missing_glyph_text():
    det = NavDetector()
    assert np_.missing_glyph_text(det, "1-7") is None
    text = np_.missing_glyph_text(det, "1-4")
    assert text is not None and "地图缺 4" in text and "详情页缺 4" in text


def test_policy_has_no_input_code():
    src = Path(np_.__file__).read_text(encoding="utf-8")
    for word in ("input_win32", "touch", "SendInput", "SetCursorPos", "mouse_", "press_key"):
        assert word not in src
