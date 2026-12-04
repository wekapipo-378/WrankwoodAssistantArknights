"""自动重进的循环外壳：打完看结算判成败；判出失败就离开结算、进关，停在蓝色编队（5-6）。

循环有自己的停止标志：调度器正常离开战斗时也会置 ``stop_event``，不能拿它判断用户停止。
看血线程只看不点、不 OCR；判结果要等调度器真正退出、收尾做完，再等结算稳定。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .nav_policy import Outcome, RoundTracker, Target
from .scheduler import EXIT_REASON_TEXT
from .stage_nav import (
    MOUSE_TOLERANCE_PX,
    EnterStage,
    LeaveBattle,
    NavHands,
    NavResult,
    StartBattle,
)

if TYPE_CHECKING:
    from waa.perception.nav_detector import NavDetector, NavPage
    from waa.platform import CaptureBus

logger = logging.getLogger(__name__)

WATCH_PERIOD_S = 0.3  # 看血线程多久看一次
SETTLE_STABLE_S = 2.0  # 结算页出现后这么久没再闪回战斗画面才判
SETTLE_TIMEOUT_S = 20.0  # 收尾做完后这么久等不到稳定的结算 = 读不准
ICON_WAIT_S = 0.5  # 开局暂停从 IDLE 变成 ICON 最多等这么久
START_FRAME_WAIT_S = 15.0  # 点完开始行动最多等这么久看到开局帧
LOOK_PERIOD_S = 0.1  # 编队页多久看一次
START_POLL_S = 0.005  # 点完多久查一次开局帧：和老进图一样快，晚了轴的第一个动作会晚帧
TRIP_LOOK_S = 0.3  # 离开结算、进关时多久看一次画面（和验收工具一样）
GEAR_POINT = (118, 30)  # 齿轮露出的上沿：WAA 的帧窗盖着齿轮中间
QUIT_CONFIRM_POINT = (1440, 862)  # 放弃行动确认框右半边「放弃行动」
QUIT_WAIT_S = 3.0  # 按 V / 点齿轮之后最多等这么久认出确认框
QUIT_GONE_S = 8.0  # 点了「放弃行动」之后最多等这么久确认框消失
OUTCOME_TEXT: dict[str, str] = {
    "success": "成功（没扣血）",
    "failed": "失败",
    "unreadable": "读不准（没看清战斗结尾的血量）",
}


def capture_problem(bus: CaptureBus) -> str | None:
    """抓屏断了就说原因：不能拿着最后一张旧图继续判断。"""
    if bus.error is not None:
        return f"抓屏出错：{bus.error}"
    if bus.closed or not bus.running:
        return "抓屏断了（游戏关了？）"
    return None


def judge_round(
    exit_reason: str | None, *, stop_requested: bool, stop_reason: str | None = None
) -> tuple[bool, str]:
    """只有「离开战斗」且循环没被停才算正常打完；其它值和 None 一律停下。"""
    if stop_requested:
        return False, stop_reason or "用户停止"
    if exit_reason == "out_of_battle":
        return True, "正常打完一把（离开战斗）"
    if exit_reason == "abandon":
        return True, "扣血到了设定值，已放弃这一把"
    if exit_reason == "end_pause":
        return False, "开了「结束后暂停」：轴打完已暂停游戏，交给你手动打"
    if exit_reason is None:
        return False, "这一把没打起来（进图失败或没看到开局帧）"
    return False, f"这一把没正常打完：{EXIT_REASON_TEXT.get(exit_reason, exit_reason)}"


class RoundWatcher:
    """看血线程：每 0.3 秒看一张最新截图交给 ``RoundTracker``；只看不点、不 OCR。

    抓屏断了或自己出错就记下 ``error`` 并退出线程，不打断正在执行的轴。
    """

    def __init__(
        self,
        detector: NavDetector,
        bus: CaptureBus,
        *,
        period_s: float = WATCH_PERIOD_S,
        clock: Callable[[], float] = time.perf_counter,
        leak_limit: int = 1,
        on_over_limit: Callable[[int | None], None] | None = None,
    ) -> None:
        self._detector = detector
        self.leak_limit = leak_limit
        self.on_over_limit = on_over_limit  # 扣血到了设定值时叫一次，参数是读到的 N
        self._bus = bus
        self._period_s = period_s
        self._clock = clock
        self._tracker = RoundTracker()
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None
        self._fired = False
        self.error: str | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="waa-nav-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._halt.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)

    def _loop(self) -> None:
        while not self._halt.is_set():
            try:
                self._look_once()
            except Exception as exc:
                logger.exception("看血线程出错")
                self.error = f"看血线程出错：{exc!r}"
            if self.error is not None:
                return
            self._halt.wait(self._period_s)

    def _look_once(self) -> None:
        problem = capture_problem(self._bus)
        if problem is not None:
            self.error = problem
            return
        packet = self._bus.latest()
        if packet is None:
            return
        self.feed(self._detector.detect(packet.bgr), self._clock())

    def feed(self, page: NavPage, t: float) -> None:
        with self._lock:
            self._tracker.feed(page, t)
            fire = not self._fired and self._tracker.over_limit(self.leak_limit)
            self._fired = self._fired or fire
            count = self._tracker.leak_count
        if fire and self.on_over_limit is not None:
            self.on_over_limit(count)

    @property
    def tracker(self) -> RoundTracker:
        return self._tracker

    def ready(self, now: float) -> Outcome | None:
        """结果定下来了就返回；还要等就返回 None。"""
        with self._lock:
            if self._tracker.failed:
                return "failed"
            since = self._tracker.settle_since
            if since is None or now - since < SETTLE_STABLE_S:
                return None
            return self._tracker.outcome()


class NavLoop:
    """循环外壳：自己的停止标志 + 看血线程 + 每把收尾后判结果。"""

    def __init__(
        self,
        watcher: RoundWatcher,
        *,
        stage_code: str,
        target: Target | None = None,
        clock: Callable[[], float] = time.perf_counter,
        poll_s: float = 0.1,
        timeout_s: float = SETTLE_TIMEOUT_S,
        leak_limit: int = 1,
    ) -> None:
        self.stop_event = threading.Event()
        self.leak_limit = leak_limit  # 扣多少点血就放弃重开，每把新的看血线程都用它
        self.stop_reason: str | None = None  # 第一次停的原因；网页停止 = 「用户停止」
        self.stage_code = stage_code.strip()  # 启动时的关卡，中途换了就停
        self.target = target  # 配置检查认出的目标关，编队页点开始行动时用
        self._battle = threading.Event()  # 战斗中：进到战斗画面起，到调度器退出
        self.watcher = watcher
        self.outcome: Outcome | None = None
        self.error: str | None = None
        self._clock = clock
        self._poll_s = poll_s
        self._timeout_s = timeout_s

    @property
    def stopped(self) -> bool:
        return self.stop_event.is_set()

    def request_stop(self, reason: str = "用户停止") -> None:
        if self.stop_reason is None:
            self.stop_reason = reason
        self.stop_event.set()

    def round_problem(self, doc: Any) -> str | None:
        """当前的轴还能不能接着自动重进：开了「结束后暂停」或换了关卡就不行。"""
        new = str(doc.meta.stage_code or "").strip()
        if new != self.stage_code:
            return f"关卡从 {self.stage_code} 换成了 {new or '（空）'}"
        if doc.settings.end_pause:
            return "开了「结束后暂停」"
        return None

    @property
    def in_battle(self) -> bool:
        """战斗中 F5 / F6 照旧；其它时候（编队页、进图途中、等结算）算导航期。"""
        return self._battle.is_set()

    def set_in_battle(self, on: bool) -> None:
        (self._battle.set if on else self._battle.clear)()

    def start_watch(self) -> None:
        self.watcher.start()

    def next_round(self, watcher: RoundWatcher) -> None:
        """下一把开打前：换上新的看血线程（旧的停了不能再开），清掉上一把的结果。"""
        self.watcher = watcher
        self.outcome = None
        self.error = None

    @property
    def tracker(self) -> RoundTracker:
        """看血线程那份记录；看血线程停了之后才能交给 ``LeaveBattle`` 接着喂。"""
        return self.watcher.tracker

    def finish_round(self, exit_reason: str | None) -> bool:
        """调度器真正退出、收尾做完之后调用；返回 True 表示正常打完并判出了结果。"""
        try:
            ok, text = judge_round(
                exit_reason, stop_requested=self.stopped, stop_reason=self.stop_reason
            )
            if not ok:
                logger.info("自动重进停下：%s", text)
                if self.watcher.error is not None:
                    logger.error("看血线程也出了问题：%s", self.watcher.error)
                return False
            logger.info("自动重进：%s，等结算画面判结果", text)
            return self._wait_outcome()
        finally:
            self.watcher.stop()

    def _wait_outcome(self) -> bool:
        deadline = self._clock() + self._timeout_s
        while True:
            if self.stopped:
                logger.info("自动重进停下：%s（等结算时）", self.stop_reason or "用户停止")
                return False
            if self.watcher.error is not None:
                self.error = self.watcher.error
                self.request_stop()
                logger.error("自动重进停下：%s", self.error)
                return False
            now = self._clock()
            got = self.watcher.ready(now)
            if got is not None:
                self.outcome = got
                logger.info("自动重进：这一把结果：%s", OUTCOME_TEXT[got])
                return True
            if now >= deadline:
                self.outcome = "unreadable"
                logger.info(
                    "自动重进：这一把结果：读不准（%.0f 秒等不到稳定的结算画面）",
                    self._timeout_s,
                )
                return True
            self.stop_event.wait(self._poll_s)


def start_from_squad(
    target: Target,
    hands: NavHands,
    *,
    focus: Callable[[], str | None],
    look: Callable[[], NavPage | None],
    capture: Callable[[], str | None],
    stopped: Callable[[], bool],
    entry_pause_wanted: bool,
    entry_pause_state: Callable[[], str | None],
    in_battle: Callable[[], bool],
    arm: Callable[[], None],
    start_state: Callable[[], str],
    disarm: Callable[[], None],
    on_event: Callable[[str, dict[str, Any]], None] = lambda _name, _data: None,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> NavResult:
    """自动重进从蓝色演习编队进图：只点 1 下，看到开局帧才算进图成功。

    进来之前调度器、开局暂停已经准备好（``_prepare_round``）。顺序见
    ``docs/stage_nav_plan.md`` 第 7 节：先把游戏切到前台一次（和老进图一样）→ 等开局暂停变成 ICON → 点前再认编队、归零、
    清部署 → 点 1 下 → 最多 15 秒等开局帧。不用战斗识别 ``in_battle`` 判断进没进图。
    点完出问题先撤开局暂停（免得 Esc 按到别的窗口）再停。

    ``focus``：把游戏切到前台，切不过去返回原因。``look``：最新画面认出来的结果，还没有画面返回 None；``capture``：抓屏断了的原因。
    ``entry_pause_state``：开局暂停的状态，没挂上返回 None。
    ``arm``：帧号归零、清部署列表；``start_state``：``ClockPump.battle_start_state``。
    """

    def fail(code: str, message: str) -> NavResult:
        return NavResult(False, code, message)

    problem = focus()  # 网页点「开始运行」时前台是浏览器
    if problem is not None:
        return fail("focus_failed", f"{problem}，没有点开始行动")
    if entry_pause_wanted:
        if entry_pause_state() is None:
            return fail("entry_pause_not_armed", "勾了开局暂停却没挂上，没有点开始行动")
        deadline = clock() + ICON_WAIT_S
        while entry_pause_state() != "ICON":
            if stopped():
                return fail("stopped", "自动重进已停，没有点开始行动")
            if clock() >= deadline:
                return fail(
                    "entry_pause_no_icon",
                    f"开局暂停 {ICON_WAIT_S} 秒内没进入等开局的状态，没有点开始行动",
                )
            sleep(0.02)

    def before_click() -> str | None:
        if stopped():
            return "自动重进已停"
        if entry_pause_wanted and entry_pause_state() != "ICON":
            return "开局暂停不在等开局的状态"
        if in_battle():
            return "战斗识别认为已经在战斗中"
        arm()
        return None

    flow = StartBattle(target, hands, before_click=before_click, on_event=on_event)
    while not flow.clicked:
        if stopped():
            return fail("stopped", "自动重进已停，没有点开始行动")
        problem = capture()
        if problem is not None:
            return fail("capture", problem)
        page = look()
        if page is not None:
            result = flow.feed(page, clock())
            if result is not None:
                if flow.clicked:
                    disarm()
                return result
        if not flow.clicked:
            sleep(LOOK_PERIOD_S)

    rest = hands.mouse()
    deadline = clock() + START_FRAME_WAIT_S
    while True:
        state = start_state()
        if state == "started":
            return NavResult(True, "battle_start", "看到开局帧，进图成功")
        problem = hands.problem()
        mouse = hands.mouse()
        if stopped():
            result = fail("stopped", "点了开始行动之后自动重进停下")
        elif problem is not None:
            result = fail("not_ready", f"点了开始行动之后停止：{problem}")
        elif any(abs(a - b) > MOUSE_TOLERANCE_PX for a, b in zip(mouse, rest, strict=True)):
            result = fail("user_mouse", "点了开始行动之后鼠标被动了，已停止")
        elif (problem := capture()) is not None:
            result = fail("capture", problem)
        elif state == "missed":
            result = fail(
                "battle_start_missed",
                "没看到开局帧（倍速键跳亮），帧号不可信，已停止，没有执行任何动作",
            )
        elif clock() >= deadline:
            result = fail(
                "start_timeout",
                f"点了开始行动 {START_FRAME_WAIT_S:.0f} 秒没看到开局帧，已停止",
            )
        else:
            sleep(START_POLL_S)
            continue
        disarm()
        return result


def back_to_squad(
    target: Target,
    hands: NavHands,
    *,
    tracker: RoundTracker,
    look: Callable[[], NavPage | None],
    capture: Callable[[], str | None],
    stopped: Callable[[], bool],
    on_event: Callable[[str, dict[str, Any]], None] = lambda _name, _data: None,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> NavResult:
    """判出失败之后：离开结算（失败页、结算页各 1 下）→ 进关（目标关、演习各 1 下），
    认到蓝色演习编队就停，不点开始行动。最多 4 下，不补点。

    调度器退出、收尾做完、看血线程停了之后才能叫。``tracker`` 是这一把看血的记录，
    ``LeaveBattle`` 接着用它判成败、决定点不点。进关时接着盯离开结算时鼠标停的位置。
    """
    leave = LeaveBattle(target, hands, tracker=tracker, on_event=on_event)
    result = _drive(leave, look=look, capture=capture, stopped=stopped, clock=clock, sleep=sleep)
    if not result.ok or result.code != "on_map":
        return result
    enter = EnterStage(target, hands, on_event=on_event, parked=leave.parked)
    return _drive(enter, look=look, capture=capture, stopped=stopped, clock=clock, sleep=sleep)


def _drive(
    flow: LeaveBattle | EnterStage,
    *,
    look: Callable[[], NavPage | None],
    capture: Callable[[], str | None],
    stopped: Callable[[], bool],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> NavResult:
    while True:
        if stopped():
            return NavResult(False, "stopped", "自动重进已停")
        problem = capture()
        if problem is not None:
            return NavResult(False, "capture", problem)
        page = look()
        if page is not None:
            result = flow.feed(page, clock())
            if result is not None:
                return result
        sleep(TRIP_LOOK_S)


def abandon_battle(
    hands: NavHands,
    *,
    press_v: Callable[[], None],
    look: Callable[[], NavPage | None],
    capture: Callable[[], str | None],
    stopped: Callable[[], bool],
    on_event: Callable[[str, dict[str, Any]], None] = lambda _name, _data: None,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> NavResult:
    """扣血到了设定值、调度器已退出之后：放弃这一把（决定 10）。

    按 1 次 V 调出放弃行动确认框；3 秒认不出就点 1 下齿轮上沿再等 3 秒。连续两次认出确认框
    （门图标、「是否放弃行动」、右半边「放弃行动」三块都对）才点 1 下右半边，确认框消失就返回。
    这是「不点确认框」的唯一例外。不补点：点完确认框还在就停。之后的失败页交给 ``back_to_squad``。
    """

    def fail(code: str, message: str) -> NavResult:
        return NavResult(False, code, message)

    def wait(want_quit: bool, timeout_s: float) -> NavResult | None:
        """等到连续两次「是 / 不是确认框」；到了返回 None，停了或超时返回结果。"""
        hits = 0
        deadline = clock() + timeout_s
        while True:
            if stopped():
                return fail("stopped", "自动重进已停")
            problem = capture()
            if problem is not None:
                return fail("capture", problem)
            page = look()
            hits = hits + 1 if page is not None and (page.kind == "quit") == want_quit else 0
            if hits >= 2:
                return None
            if clock() >= deadline:
                return fail("timeout", "")
            sleep(TRIP_LOOK_S)

    def click(point: tuple[int, int], what: str) -> NavResult | None:
        problem = hands.problem()
        if problem is not None:
            return fail("not_ready", f"{problem}，没有{what}")
        at = hands.click(point)
        on_event("click", {"action": what, "point": point, "screen": at})
        hands.park()
        return None

    if stopped():
        return fail("stopped", "自动重进已停，没有放弃")
    press_v()
    on_event("key", {"action": "按 V 调出放弃行动确认框"})
    got = wait(True, QUIT_WAIT_S)
    if got is not None and got.code == "timeout":
        clicked = click(GEAR_POINT, "点齿轮")
        if clicked is not None:
            return clicked
        got = wait(True, QUIT_WAIT_S)
        if got is not None and got.code == "timeout":
            return fail("quit_not_seen", "按了 V、点了齿轮都没认出放弃行动确认框，已停止")
    if got is not None:
        return got
    clicked = click(QUIT_CONFIRM_POINT, "点放弃行动")
    if clicked is not None:
        return clicked
    got = wait(False, QUIT_GONE_S)
    if got is not None and got.code == "timeout":
        return fail("quit_still_open", f"点了放弃行动 {QUIT_GONE_S:.0f} 秒确认框还在，已停止")
    if got is not None:
        return got
    return NavResult(True, "abandoned", "已放弃这一把")
