"""自动重进关卡的判断规则：看到什么画面，会点哪里。

只算不做：输入是 ``NavPage``（画面识别结果）和目标关，输出是「会点 / 等 / 停 / 成功」。
规则见 ``docs/stage_nav_plan.md`` 第 3~5 节。坐标都是 1920x1080。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from waa.perception.nav_detector import HudRead, NavDetector, NavPage, detail_problems

Verdict = Literal["click", "wait", "stop", "done"]
Outcome = Literal["success", "failed", "unreadable"]
Point = tuple[int, int]
Box = tuple[int, int, int, int]

REF_W, REF_H = 1920, 1080
CONFIRM_GAP_S = 0.25  # 两次识别至少隔这么久才算「连续两次」
HUD_FRESH_S = 3.0  # 结算前这么久之内看清过战斗画面才算数；打赢的录像都在 2 秒内
CONFIRM_MOVE_PX = 4  # 两次落点相差超过这么多就不算一致

BLANK_POINT: Point = (1702, 68)  # 失败页、结算页的右上空白
PRACTICE_POINT: Point = (1340, 985)
SQUAD_START_POINT: Point = (1655, 765)

NAV_BAR: Box = (0, 0, 670, 110)  # 左上返回、首页、ⓘ

# 每个画面上不许点的区域；落点进去就拒绝
FORBIDDEN: dict[str, tuple[tuple[str, Box], ...]] = {
    "failed": (("左上返回一带", NAV_BAR),),
    "settle": (
        ("保存代理阵容弹窗", (1320, 234, 1920, 420)),
        ("下半边掉落物", (0, 420, 1920, 1080)),
    ),
    "map": (
        ("左上返回一带", NAV_BAR),
        ("右上角", (1400, 0, 1920, 110)),
        ("右下章节切换", (1400, 990, 1920, 1080)),
    ),
    "detail": (
        ("左上返回一带", NAV_BAR),
        ("突袭模式按钮", (930, 930, 1246, 1044)),
        ("开始行动按钮", (1556, 930, 1920, 1044)),
        ("代理指挥", (1480, 850, 1920, 930)),
    ),
    "squad": (
        ("左上返回一带", NAV_BAR),
        ("快捷编队", (1290, 15, 1765, 105)),
        ("垃圾桶", (1795, 15, 1920, 105)),
        ("助战位", (1535, 105, 1775, 548)),
        ("右箭头", (1778, 430, 1920, 630)),
        ("左箭头", (0, 430, 130, 630)),
        ("底部编队页签", (0, 980, 1920, 1080)),
    ),
}


class TargetError(Exception):
    """目标关不能用；消息直接给用户看。"""


@dataclass(frozen=True)
class Target:
    code: str
    name: str


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    action: str  # 起好名字的动作，verdict 不是 click 时为空
    point: Point | None
    reasons: tuple[str, ...]


def _wait(*reasons: str) -> Decision:
    return Decision("wait", "", None, reasons)


def _stop(*reasons: str) -> Decision:
    return Decision("stop", "", None, reasons)


def forbidden_zone(page_kind: str, point: Point) -> str | None:
    """落点在哪个禁区里；不在任何禁区返回 None。没有登记过的画面一律不许点。"""
    x, y = point
    if not (0 <= x < REF_W and 0 <= y < REF_H):
        return "画面外"
    if page_kind not in FORBIDDEN:
        return "没有登记过的画面"
    for label, (x0, y0, x1, y1) in FORBIDDEN[page_kind]:
        if x0 <= x < x1 and y0 <= y < y1:
            return label
    return None


def _click(page_kind: str, action: str, point: Point, *reasons: str) -> Decision:
    zone = forbidden_zone(page_kind, point)
    if zone is not None:
        return _stop(f"禁区，拒绝：{action} 的落点 {point} 在「{zone}」里")
    return Decision("click", action, point, reasons)


def decide(page: NavPage, target: Target, outcome: Outcome = "unreadable") -> Decision:
    """只看这一帧的判断（``outcome`` 是这一把的结果，只在结算页用）；还要经过 ``Confirmer`` 连续两次一致才算数。"""
    if page.kind == "unsupported":
        return _wait("画面不是 16:9")
    if page.kind == "failed":
        return _click("failed", "失败页点空白", BLANK_POINT, "认出任务失败页")
    if page.kind == "settle":
        if outcome == "success":
            return Decision("done", "", None, ("没扣血打赢，停在结算页",))
        if outcome == "failed":
            return _click("settle", "结算页点空白", BLANK_POINT, "这一把失败，继续下一把")
        return _stop("这一把结果读不准（没看清战斗结尾的血量）")
    if page.kind == "map":
        hits = [n for n in page.nodes if n.code == target.code]
        if len(hits) == 1:
            return _click("map", "点目标关", (hits[0].x, hits[0].y), f"地图上恰好一个 {target.code}")
        seen = "、".join(n.code for n in page.nodes) or "无"
        why = "找不到" if not hits else f"不唯一（{len(hits)} 个）"
        return _stop(f"地图上目标 {target.code} {why}，认出的有：{seen}")
    if page.kind == "detail" and page.detail is not None:
        problems = detail_problems(page.detail, code=target.code, name=target.name)
        if not page.detail.practice_enabled:
            problems.append("演习按钮不可点")
        if problems:
            return _stop(*problems)
        return _click("detail", "点演习", PRACTICE_POINT, "代号、名字、难度、代理都核对通过")
    if page.kind == "squad":
        if page.squad_mode == "practice":
            return _click("squad", "编队点开始行动", SQUAD_START_POINT, "蓝色演习编队")
        mode = {"normal": "普通（正式）", "raid": "突袭", None: "认不出"}[page.squad_mode]
        return _stop(f"编队打法是{mode}，不是演习")
    return _wait("认不出的画面" if page.blocker is None else f"盖着东西：{page.blocker}")


def agrees(a: Decision, b: Decision) -> bool:
    if (a.verdict, a.action, a.reasons) != (b.verdict, b.action, b.reasons):
        return False
    if a.point is None or b.point is None:
        return a.point == b.point
    return all(abs(p - q) <= CONFIRM_MOVE_PX for p, q in zip(a.point, b.point, strict=True))


class RoundTracker:
    """记住这一把：战斗里扣没扣血、有没有失败页。每种都要连续两次才算数。"""

    def __init__(self) -> None:
        self.leaked = False
        self.leak_count: int | None = None  # 连续两次读到同一个 N 才算；只增不减
        self.failed = False
        self._last_leak: int | None = None
        self._failed_glimpse = False  # 失败页只闪过一次：不敢说失败，更不能说成功
        self._reset_hits = 0
        self._failed_hits = 0
        self._reads: list[tuple[float, HudRead]] = []  # 最近两次看清的
        self._settle_at: float | None = None

    def _reset(self) -> None:
        self.leaked = self.failed = False
        self.leak_count = self._last_leak = None
        self._failed_hits = 0
        self._failed_glimpse = False
        self._reads = []
        self._settle_at = None

    def feed(self, page: NavPage, t: float) -> None:
        # 回到地图、详情、编队 = 上一把翻篇
        self._reset_hits = self._reset_hits + 1 if page.kind in ("map", "detail", "squad") else 0
        if self._reset_hits >= 2:
            self._reset()
            return
        self._failed_hits = self._failed_hits + 1 if page.kind == "failed" else 0
        self._failed_glimpse = self._failed_glimpse or page.kind == "failed"
        if self._failed_hits >= 2:
            self.failed = True
        if self._settle_at is None and (page.kind == "settle" or page.blocker == "save_proxy"):
            self._settle_at = t
        if page.hud is not None:
            self._settle_at = None  # 还在打，刚才的「结算」是看错了
            self._reads = [*self._reads[-1:], (t, page.hud)]
            if [r for _t, r in self._reads] == ["leak", "leak"]:
                self.leaked = True
            if page.leak is not None and page.leak == self._last_leak:
                self.leak_count = max(self.leak_count or 0, page.leak)
            self._last_leak = page.leak

    def over_limit(self, limit: int) -> bool:
        """扣的血到没到「扣多少血就重开」：1 = 看到扣血标记就算；更大要读出 N。"""
        if limit <= 1:
            return self.leaked
        return self.leak_count is not None and self.leak_count >= limit

    @property
    def settle_since(self) -> float | None:
        """认出结算（或保存代理弹窗）的时刻；之后又看到战斗画面会清空。"""
        return self._settle_at

    def outcome(self) -> Outcome:
        """结算页上问：这一把算什么。"""
        if self.failed:
            return "failed"
        if self._settle_at is None or len(self._reads) < 2 or self._failed_glimpse:
            return "unreadable"
        if self._settle_at - self._reads[-1][0] > HUD_FRESH_S:
            return "unreadable"
        last = {r for _t, r in self._reads}
        if last == {"leak"}:
            return "failed"
        # 扣血标记会一直留着：以前见过、最后却没有，说明哪次看错了
        return "success" if last == {"clean"} and not self.leaked else "unreadable"


class Confirmer:
    """连续两次识别一致才放行；中间只要变过就重新数。"""

    def __init__(self) -> None:
        self._kind = ""
        self._last: Decision | None = None
        self._at = 0.0

    def feed(self, page_kind: str, decision: Decision, now: float) -> Decision | None:
        """一致就返回这次的判断，否则返回 None。"""
        same = (
            self._last is not None and self._kind == page_kind and agrees(self._last, decision)
        )
        if same and now - self._at < CONFIRM_GAP_S:
            return None  # 隔得太近，不算第二次，也不重新计时
        self._kind, self._last, self._at = page_kind, decision, now
        return decision if same else None


def resolve_target(levels: Iterable[Mapping[str, Any]], code: str) -> Target:
    """按代号查目标关；首版只支持没有多种难度版本的主线关。"""
    code = code.strip()
    same = [lv for lv in levels if str(lv.get("code") or "").strip() == code]
    if not same:
        raise TargetError(f"levels.json 里没有 {code}")
    ids = [str(lv.get("stageId") or "") for lv in same]
    if any(i.startswith(("easy_", "tough_")) for i in ids):
        raise TargetError(f"{code} 有多种难度版本，首版不支持")
    if not all(i.startswith("main_") for i in ids):
        raise TargetError(f"{code} 不是主线普通关，首版不支持")
    names = {str(lv.get("name") or "").strip() for lv in same}
    if len(names) != 1 or "" in names:
        raise TargetError(f"{code} 在 levels.json 里的名字不唯一或是空的")
    return Target(code, names.pop())


def missing_glyph_text(detector: NavDetector, code: str) -> str | None:
    """缺字模时的说明；不缺返回 None。"""
    parts = []
    for glyph_set, label in (("map", "地图"), ("detail", "详情页")):
        missing = detector.missing_glyphs(code, glyph_set)  # type: ignore[arg-type]
        if missing:
            parts.append(f"{label}缺 {' '.join(missing)}")
    return "；".join(parts) or None
