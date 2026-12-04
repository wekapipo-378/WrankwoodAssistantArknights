"""自动重进的循环外壳（5-5b：只打一把，打完判结果，不重进）。

循环有自己的停止标志：调度器正常离开战斗时也会置 ``stop_event``，不能拿它判断用户停止。
"""

from __future__ import annotations

import logging
import threading

from .scheduler import EXIT_REASON_TEXT

logger = logging.getLogger(__name__)


def judge_round(exit_reason: str | None, *, stop_requested: bool) -> tuple[bool, str]:
    """只有「离开战斗」且循环没被停才算正常打完；其它值和 None 一律停下。"""
    if stop_requested:
        return False, "用户停止"
    if exit_reason == "out_of_battle":
        return True, "正常打完一把（离开战斗）"
    if exit_reason is None:
        return False, "这一把没打起来（进图失败或没看到开局帧）"
    return False, f"这一把没正常打完：{EXIT_REASON_TEXT.get(exit_reason, exit_reason)}"


class NavLoop:
    """循环外壳：自己的停止标志 + 每把收尾后判结果。"""

    def __init__(self) -> None:
        self.stop_event = threading.Event()

    @property
    def stopped(self) -> bool:
        return self.stop_event.is_set()

    def request_stop(self) -> None:
        self.stop_event.set()

    def finish_round(self, exit_reason: str | None) -> bool:
        """调度器真正退出、收尾做完之后调用；返回 True 表示正常打完。"""
        ok, text = judge_round(exit_reason, stop_requested=self.stopped)
        if ok:
            logger.info("自动重进：%s（5-5b 只打一把，不重进）", text)
        else:
            logger.info("自动重进停下：%s", text)
        return ok
