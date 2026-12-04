"""自动重进关卡的点击流程。

``LeaveBattle``（步骤 3）：只点失败页、失败的结算页，认到地图就停。
``EnterStage``（步骤 4）：地图点目标关、详情点演习，认到编队就停。
``StartBattle``（步骤 5）：蓝色演习编队点开始行动，认到战斗就停。

画面、鼠标、时间都从外面传进来，离线能测。规矩见 ``docs/stage_nav_plan.md`` 第 3 节：
认出才点、连续两次一致才点、每步只点 1 次不补点，任何一条不满足就停。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from waa.perception.nav_detector import NavPage

from .nav_policy import Confirmer, Decision, Point, RoundTracker, Target, decide

LEAVE_ACTIONS = ("失败页点空白", "结算页点空白")
ENTER_ACTIONS = ("点目标关", "点演习")
START_ACTIONS = ("编队点开始行动",)
DWELL_S = 2.0  # 同一画面稳定这么久才点（结算页有动画）
MOUSE_STILL_S = 1.0  # 点之前鼠标要静止这么久
NO_REACTION_S = 8.0  # 点完还是同一画面
NEXT_PAGE_S = 20.0  # 点完离开了，但没等到下一个画面
MOUSE_TOLERANCE_PX = 3
REFUSE_S = 5.0  # 进关、开始时同一画面连着这么久都不对才停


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


class _ClickFlow:
    """两个流程共用：看鼠标、等画面离开、点一下、记日志。"""

    allowed: tuple[str, ...] = ()
    dwell_s = DWELL_S
    no_reaction_s = NO_REACTION_S
    next_page_s = NEXT_PAGE_S

    def __init__(
        self,
        target: Target,
        hands: NavHands,
        *,
        on_event: Callable[[str, dict[str, Any]], None] = lambda _name, _data: None,
        parked: Point | None = None,
    ) -> None:
        """``parked``：上一段流程把鼠标停在哪；给了就从一开始盯着它，动了就停。"""
        self.target = target
        self.clicked: list[str] = []
        self._hands = hands
        self._event = on_event
        self._confirmer = Confirmer()
        self._shown: tuple[str, str, tuple[str, ...]] | None = None
        self._hud_hits = 0
        self._steady: tuple[str, str] | None = None  # 正在稳定的 (画面, 动作)
        self._steady_since = 0.0
        self._held_since: float | None = None  # 只差鼠标静止，从什么时候开始等的
        self._mouse_at: Point | None = None
        self._mouse_since = 0.0
        self._parked = parked
        self._pending: str | None = None  # 点过之后还没离开的画面
        self._left_hits = 0
        self._click_at = 0.0
        self._bad_kind: str | None = None  # 连着不对的画面
        self._bad_since = 0.0

    @property
    def parked(self) -> Point | None:
        """点完后鼠标停的位置；还没点过是 None（或上一段交过来的位置）。"""
        return self._parked

    def feed(self, page: NavPage, t: float) -> NavResult | None:
        raise NotImplementedError

    def _before_click(self) -> str | None:
        """鼠标点下去之前最后一步；返回原因就不点。"""
        return None

    def _watch_mouse(self, t: float) -> NavResult | None:
        mouse = self._hands.mouse()
        if self._parked is not None and not _near(mouse, self._parked):
            return self._fail("user_mouse", "鼠标动了，已停止")
        if self._mouse_at is None or not _near(mouse, self._mouse_at):
            self._mouse_at, self._mouse_since = mouse, t
        return None

    def _watch_hud(self, page: NavPage) -> bool:
        """连续两次看清战斗 HUD。"""
        self._hud_hits = self._hud_hits + 1 if page.hud is not None else 0
        return self._hud_hits >= 2

    def _confirm(self, page: NavPage, decision: Decision, t: float) -> Decision | NavResult | None:
        """确认过、也不在等旧画面离开，才返回判断。"""
        done = self._confirmer.feed(page.kind, decision, t)
        if done is not None:
            self._log_page(page, done)
        waiting = self._after_click(page, t)
        if isinstance(waiting, NavResult):
            return waiting
        if waiting or done is None:
            if done is None and self._steady is not None and self._steady != _key(page, decision):
                self._steady = None
            return None
        return done

    def _log_page(self, page: NavPage, done: Decision) -> None:
        shown = (page.kind, done.verdict, done.reasons)
        if shown != self._shown:
            self._shown = shown
            data = {"page": page.kind, "verdict": done.verdict, "reasons": list(done.reasons)}
            self._event("page", data)

    def _after_click(self, page: NavPage, t: float) -> NavResult | bool:
        """点过之后：还在原画面返回 True（继续等），超时返回结果，离开了返回 False。"""
        if self._pending is not None:
            self._left_hits = self._left_hits + 1 if page.kind != self._pending else 0
            if self._left_hits < 2:
                if t - self._click_at > self.no_reaction_s:
                    return self._fail("no_reaction", "点完画面没有变化，已停止（没有补点）")
                return True
            self._event("left_page", {"page": self._pending})
            self._pending = None
        if self.clicked and t - self._click_at > self.next_page_s:
            return self._fail("next_page_timeout", "点完一直没走到下一步，已停止")
        return False

    def _click_when_steady(self, page: NavPage, done: Decision, t: float) -> NavResult | None:
        if done.action not in self.allowed:
            return self._fail("not_allowed", f"这一步不许做：{done.action}")
        if done.action in self.clicked:
            return self._fail("again", f"已经点过一次「{done.action}」又回到这个画面，已停止")
        key = (page.kind, done.action)
        if self._steady != key:
            self._steady, self._steady_since, self._held_since = key, t, None
        if t - self._steady_since < self.dwell_s:
            return None
        if t - self._mouse_since < MOUSE_STILL_S:
            if self._held_since is None:
                self._held_since = t
                self._event("mouse_wait", {"action": done.action})
            return None
        return self._click(page, done, t)

    def _click(self, page: NavPage, done: Decision, t: float) -> NavResult | None:
        problem = self._hands.problem()
        if problem is not None:
            return self._fail("not_ready", f"没有点：{problem}")
        if self._mouse_at is None or not _near(self._hands.mouse(), self._mouse_at):
            return None  # 刚动了一下，重新等它静止
        problem = self._before_click()
        if problem is not None:
            return self._fail("not_ready", f"没有点：{problem}")
        assert done.point is not None
        self.clicked.append(done.action)
        self._pending, self._left_hits, self._click_at = page.kind, 0, t
        self._steady = None
        at = self._hands.click(done.point)
        moved = not _near(self._hands.mouse(), at)
        if not moved:
            self._parked = self._hands.park()
        # 记录要存图，比较慢，放在点完之后，免得检查完鼠标又隔一会儿才点
        held = None if self._held_since is None else round(t - self._held_since, 2)
        data = {"action": done.action, "point": done.point, "page": page.kind}
        self._event("click", data | {"mouse_held_s": held})
        return self._fail("user_mouse", "点的时候鼠标被动了，已停止") if moved else None

    def _refuse_if_lasting(self, page: NavPage, done: Decision, t: float) -> NavResult | None:
        """切换画面时会短暂认成「不对」，连着 ``REFUSE_S`` 都不对才停。"""
        self._steady = None
        if self._bad_kind != page.kind:
            self._bad_kind, self._bad_since = page.kind, t
        if t - self._bad_since >= REFUSE_S:
            return self._fail("refused", "；".join(done.reasons))
        return None

    def _fail(self, code: str, message: str) -> NavResult:
        return NavResult(False, code, message)


class LeaveBattle(_ClickFlow):
    """从战斗里开始看，一直到离开结算、认到地图。每帧 ``feed`` 一次，返回结果就结束。

    ``tracker``：打的时候看血线程那份记录（5-6）。给了就算已经在这一把里，不再等战斗画面；
    看血线程要先停掉，之后只有这里喂它。
    """

    allowed = LEAVE_ACTIONS

    def __init__(
        self,
        target: Target,
        hands: NavHands,
        *,
        tracker: RoundTracker | None = None,
        on_event: Callable[[str, dict[str, Any]], None] = lambda _name, _data: None,
    ) -> None:
        super().__init__(target, hands, on_event=on_event)
        self._round = tracker if tracker is not None else RoundTracker()
        self._in_round = tracker is not None

    @property
    def in_round(self) -> bool:
        return self._in_round

    def feed(self, page: NavPage, t: float) -> NavResult | None:
        self._round.feed(page, t)
        stopped = self._watch_mouse(t)
        if stopped is not None:
            return stopped
        seen_battle = self._watch_hud(page)
        if not self._in_round:  # 还没看到战斗：什么都不做
            if seen_battle:
                self._in_round = True
                self._event("in_round", {})
            return None
        got = self._confirm(page, decide(page, self.target, self._round.outcome()), t)
        return self._act(page, got, t) if isinstance(got, Decision) else got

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
        return self._click_when_steady(page, done, t)


class EnterStage(_ClickFlow):
    """从地图走到编队页：点目标关 → 核对详情 → 点演习 → 认到蓝色编队就停。"""

    allowed = ENTER_ACTIONS
    dwell_s = 1.0
    no_reaction_s = 5.0
    next_page_s = 12.0  # 等下一个画面，加上核对不过的 REFUSE_S

    # 到这个画面之前，程序必须点过什么
    _needs = {"map": (), "detail": ENTER_ACTIONS[:1], "squad": ENTER_ACTIONS}

    def feed(self, page: NavPage, t: float) -> NavResult | None:
        stopped = self._watch_mouse(t)
        if stopped is not None:
            return stopped
        if self._watch_hud(page):
            return self._fail("unexpected_battle", "正在战斗中，已停止")
        got = self._confirm(page, decide(page, self.target), t)
        return self._act(page, got, t) if isinstance(got, Decision) else got

    def _act(self, page: NavPage, done: Decision, t: float) -> NavResult | None:
        if page.kind in ("unknown", "unsupported"):
            self._steady = self._bad_kind = None
            return None
        if page.kind not in self._needs:
            return self._fail("unexpected_page", f"没想到会到这个画面：{page.kind}，已停止")
        if any(action not in self.clicked for action in self._needs[page.kind]):
            return self._fail("left_by_user", f"不是程序点进来的：{page.kind}，已停止")
        if done.verdict != "click" or done.point is None:
            return self._refuse_if_lasting(page, done, t)
        self._bad_kind = None
        if page.kind == "squad":
            return NavResult(True, "on_squad", "已到蓝色演习编队，没有点开始行动")
        return self._click_when_steady(page, done, t)


class StartBattle(_ClickFlow):
    """蓝色演习编队点 1 下开始行动，看清战斗 HUD 就停。

    ``before_click`` 在鼠标点下去之前叫一次，返回原因就不点。
    """

    allowed = START_ACTIONS
    dwell_s = 1.0
    next_page_s = 15.0  # 点完到看清战斗

    def __init__(
        self,
        target: Target,
        hands: NavHands,
        *,
        before_click: Callable[[], str | None] = lambda: None,
        on_event: Callable[[str, dict[str, Any]], None] = lambda _name, _data: None,
    ) -> None:
        super().__init__(target, hands, on_event=on_event)
        self._hook = before_click

    def _before_click(self) -> str | None:
        return self._hook()

    def feed(self, page: NavPage, t: float) -> NavResult | None:
        if self.clicked:  # 进图这段不能丢前台，否则后面的按键会落到别的窗口
            problem = self._hands.problem()
            if problem is not None:
                return self._fail("not_ready", f"已经点了开始行动，之后停止：{problem}")
        stopped = self._watch_mouse(t)
        if stopped is not None:
            return stopped
        if self._watch_hud(page):
            if self.clicked:
                return NavResult(True, "in_battle", "已进战斗")
            return self._fail("unexpected_battle", "正在战斗中，已停止")
        got = self._confirm(page, decide(page, self.target), t)
        return self._act(page, got, t) if isinstance(got, Decision) else got

    def _act(self, page: NavPage, done: Decision, t: float) -> NavResult | None:
        if page.kind in ("unknown", "unsupported"):
            self._steady = self._bad_kind = None
            return None
        if page.kind != "squad":
            return self._fail("unexpected_page", f"没想到会到这个画面：{page.kind}，已停止")
        if done.verdict != "click" or done.point is None:
            return self._refuse_if_lasting(page, done, t)
        self._bad_kind = None
        return self._click_when_steady(page, done, t)


def _key(page: NavPage, decision: Decision) -> tuple[str, str]:
    return (page.kind, decision.action)
