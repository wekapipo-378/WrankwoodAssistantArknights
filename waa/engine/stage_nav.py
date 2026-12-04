"""自动重进关卡的点击流程（步骤 3：只点失败页、失败的结算页，认到地图就停）。

画面、鼠标、时间都从外面传进来，离线能测。规矩见 ``docs/stage_nav_plan.md`` 第 3 节：
认出才点、连续两次一致才点、每步只点 1 次不补点，任何一条不满足就停。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from waa.perception.nav_detector import NavPage

from .nav_policy import Confirmer, Decision, Point, RoundTracker, Target, decide

ALLOWED_ACTIONS = ("失败页点空白", "结算页点空白")
DWELL_S = 2.0  # 同一画面稳定这么久才点（结算页有动画）
MOUSE_STILL_S = 1.0  # 点之前鼠标要静止这么久
NO_REACTION_S = 8.0  # 点完还是同一画面
NEXT_PAGE_S = 20.0  # 点完离开了，但没等到下一个画面
MOUSE_TOLERANCE_PX = 3


class NavHands(Protocol):
    """真正碰鼠标的部分；坐标：``click`` 用 1920x1080 画面坐标，其余是屏幕坐标。"""

    def problem(self) -> str | None:
        """现在不能点的原因（不在前台、分辨率不对、用户按了停）；能点返回 None。"""
        ...

    def mouse(self) -> Point: ...

    def click(self, point: Point) -> Point:
        """移过去点一下，返回点完时鼠标应该在的屏幕位置。"""
        ...

    def park(self) -> Point:
        """把鼠标移开，返回它应该在的屏幕位置。"""
        ...


@dataclass(frozen=True)
class NavResult:
    ok: bool
    code: str
    message: str


def _near(a: Point, b: Point) -> bool:
    return all(abs(p - q) <= MOUSE_TOLERANCE_PX for p, q in zip(a, b, strict=True))


class LeaveBattle:
    """从战斗里开始看，一直到离开结算、认到地图。每帧 ``feed`` 一次，返回结果就结束。"""

    def __init__(
        self,
        target: Target,
        hands: NavHands,
        *,
        on_event: Callable[[str, dict[str, Any]], None] = lambda _name, _data: None,
    ) -> None:
        self.target = target
        self.clicked: list[str] = []
        self._hands = hands
        self._event = on_event
        self._round = RoundTracker()
        self._confirmer = Confirmer()
        self._in_round = False
        self._hud_hits = 0
        self._steady: tuple[str, str] | None = None  # 正在稳定的 (画面, 动作)
        self._steady_since = 0.0
        self._mouse_at: Point | None = None
        self._mouse_since = 0.0
        self._parked: Point | None = None
        self._pending: str | None = None  # 点过之后还没离开的画面
        self._left_hits = 0
        self._click_at = 0.0

    @property
    def in_round(self) -> bool:
        return self._in_round

    def feed(self, page: NavPage, t: float) -> NavResult | None:
        self._round.feed(page, t)
        mouse = self._hands.mouse()
        if self._parked is not None and not _near(mouse, self._parked):
            return self._fail("user_mouse", "鼠标动了，已停止")
        if self._mouse_at is None or not _near(mouse, self._mouse_at):
            self._mouse_at, self._mouse_since = mouse, t

        if not self._in_round:  # 还没看到战斗：什么都不做
            self._hud_hits = self._hud_hits + 1 if page.hud is not None else 0
            if self._hud_hits >= 2:
                self._in_round = True
                self._event("in_round", {})
            return None

        outcome = self._round.outcome()
        decision = decide(page, self.target, outcome)
        done = self._confirmer.feed(page.kind, decision, t)

        waiting = self._after_click(page, t)
        if isinstance(waiting, NavResult):
            return waiting
        if waiting or done is None:
            if done is None and self._steady is not None and self._steady != _key(page, decision):
                self._steady = None
            return None
        return self._act(page, done, t)

    def _after_click(self, page: NavPage, t: float) -> NavResult | bool:
        """点过之后：还在原画面返回 True（继续等），超时返回结果，离开了返回 False。"""
        if self._pending is not None:
            self._left_hits = self._left_hits + 1 if page.kind != self._pending else 0
            if self._left_hits < 2:
                if t - self._click_at > NO_REACTION_S:
                    return self._fail("no_reaction", "点完画面没有变化，已停止（没有补点）")
                return True
            self._event("left_page", {"page": self._pending})
            self._pending = None
        if self.clicked and t - self._click_at > NEXT_PAGE_S:
            return self._fail("next_page_timeout", "点完一直没认出下一个画面，已停止")
        return False

    def _act(self, page: NavPage, done: Decision, t: float) -> NavResult | None:
        if page.kind in ("unknown", "unsupported"):
            self._steady = None
            return None
        if page.kind == "map":
            if "结算页点空白" in self.clicked:
                return NavResult(True, "on_map", "离开结算，已认到地图")
            return self._fail("left_by_user", "没经过程序点结算就到了地图，已停止")
        if page.kind in ("detail", "squad"):
            return self._fail("unexpected_page", f"没想到会到这个画面：{page.kind}，已停止")
        if done.verdict == "done":
            return NavResult(True, "success", "成功：没扣血打赢，停在结算页")
        if done.verdict != "click" or done.point is None:
            return self._fail("refused", "；".join(done.reasons))
        if done.action not in ALLOWED_ACTIONS:
            return self._fail("not_allowed", f"这一步不许做：{done.action}")
        if done.action in self.clicked:
            return self._fail("again", f"已经点过一次「{done.action}」又回到这个画面，已停止")

        key = (page.kind, done.action)
        if self._steady != key:
            self._steady, self._steady_since = key, t
        if t - self._steady_since < DWELL_S or t - self._mouse_since < MOUSE_STILL_S:
            return None
        return self._click(page, done, t)

    def _click(self, page: NavPage, done: Decision, t: float) -> NavResult | None:
        problem = self._hands.problem()
        if problem is not None:
            return self._fail("not_ready", f"没有点：{problem}")
        if self._mouse_at is None or not _near(self._hands.mouse(), self._mouse_at):
            return None  # 刚动了一下，重新等它静止
        assert done.point is not None
        self.clicked.append(done.action)
        self._pending, self._left_hits, self._click_at = page.kind, 0, t
        self._steady = None
        at = self._hands.click(done.point)
        moved = not _near(self._hands.mouse(), at)
        if not moved:
            self._parked = self._hands.park()
        # 记录要存图，比较慢，放在点完之后，免得检查完鼠标又隔一会儿才点
        self._event("click", {"action": done.action, "point": done.point, "page": page.kind})
        return self._fail("user_mouse", "点的时候鼠标被动了，已停止") if moved else None

    def _fail(self, code: str, message: str) -> NavResult:
        return NavResult(False, code, message)


def _key(page: NavPage, decision: Decision) -> tuple[str, str]:
    return (page.kind, decision.action)
