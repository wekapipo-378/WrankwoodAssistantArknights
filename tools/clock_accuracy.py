"""记帧准确度：拿费用条每秒 +1 当标尺，量「费用条记帧」「暂停键记帧」各差几帧。

标尺（docs/stage_nav_plan.md 决定 17）：100% 回费，逻辑时间为整数时费用 +1，
第 11 次回费是 31 帧。每一帧费用条该多宽由 ``cost_model.build_sequence`` 从开局帧算出。

每张图（``clock.csv`` 一行）：条看得见（0 < 宽度 < 180、没报警）时，在记下的帧号
±10 帧内找宽度对得上的帧，唯一的那个就是真实帧；对不上或不唯一的图不算。

- 费用条记帧：``clock.csv`` 的 frame 直接和真实帧比。
- 暂停键记帧：从开局帧起，按每张图的 运行/暂停、倍速、子弹时间 重算一遍
  （和 ``LogicIconClock`` 一样：运行时累加 间隔×倍速，状态切换那张图对半分），再比。

用法：``clock_accuracy.py``（最近 5 把）或 ``clock_accuracy.py out/runs/<时间> ...``。
只读 ``out/``，不碰游戏。
"""

from __future__ import annotations

import csv
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from waa.clock.cost_model import BAR_W, build_sequence  # noqa: E402

RUNS_DIR = ROOT / "out" / "runs"
SEARCH = 10
LOGIC_FRAME_S = 1.0 / 30.0
SPLIT_MAX_GAP_S = 0.1


def ruler_widths(n_frames: int = 20000) -> list[int]:
    seq = build_sequence(100.0, n_frames)
    assert seq is not None
    return [int(w) for w in seq[0]]


def truth_frame(frame: int, width: int, widths: list[int]) -> int | None:
    """记下的帧号附近找宽度对得上的帧；条看不见、满条或不唯一返回 None。"""
    if width <= 0 or width >= BAR_W:
        return None
    hits = [
        f
        for f in range(max(0, frame - SEARCH), min(len(widths), frame + SEARCH + 1))
        if abs(widths[f] - width) <= 1
    ]
    return hits[0] if len(hits) == 1 else None


def _battle_start_ts(run_dir: Path) -> float | None:
    path = run_dir / "events.jsonl"
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("kind") == "battle_start":
            return float(ev["data"]["sample_ts"])
    return None


def _battle_rows(run_dir: Path, t0: float) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    with open(run_dir / "clock.csv", encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            if float(r["sample_ts"]) < t0:
                continue
            if r["in_battle"] != "True":
                break
            rows.append(r)
    return rows


def _eff_speed(r: dict[str, str]) -> float:
    if r.get("bullet") == "True":
        return 0.2
    return 2.0 if float(r.get("speed_m") or 1.0) >= 1.5 else 1.0


def _running(r: dict[str, str]) -> bool | None:
    v = r.get("running")
    return True if v == "True" else (False if v == "False" else None)


@dataclass
class Accuracy:
    errors: Counter[int] = field(default_factory=Counter)

    def add(self, err: int) -> None:
        self.errors[err] += 1

    @property
    def n(self) -> int:
        return sum(self.errors.values())

    @property
    def hit(self) -> float:
        return self.errors[0] / self.n if self.n else 0.0

    @property
    def max_abs(self) -> int:
        return max((abs(e) for e in self.errors), default=0)

    def line(self) -> str:
        if not self.n:
            return "没有可比的图"
        dist = " ".join(f"{e:+d}:{c}" for e, c in sorted(self.errors.items()))
        return f"命中 {self.hit:.0%}（{self.errors[0]}/{self.n}），最大差 {self.max_abs} 帧；{dist}"


@dataclass
class RunAccuracy:
    name: str
    last_frame: int
    cost_bar: Accuracy
    logic: Accuracy


def measure(run_dir: Path, widths: list[int] | None = None) -> RunAccuracy | None:
    t0 = _battle_start_ts(run_dir)
    if t0 is None or not (run_dir / "clock.csv").exists():
        return None
    rows = _battle_rows(run_dir, t0)
    if not rows:
        return None
    widths = widths if widths is not None else ruler_widths()
    cost, logic = Accuracy(), Accuracy()

    count, acc, last_ts = 0, 0.0, t0
    prev_state: bool | None = None
    prev_eff = 1.0
    for r in rows:
        ts = float(r["sample_ts"])
        state, eff = _running(r), _eff_speed(r)
        dt = ts - last_ts
        last_ts = ts
        if dt > 0:
            if (
                prev_state is not None
                and state is not None
                and prev_state != state
                and dt <= SPLIT_MAX_GAP_S
            ):
                acc += (dt / 2) * (prev_eff if prev_state else 0.0)
                acc += (dt / 2) * (eff if state else 0.0)
            elif state:
                acc += dt * eff
        while acc + 1e-9 >= LOGIC_FRAME_S:
            count += 1
            acc -= LOGIC_FRAME_S
        prev_state, prev_eff = state, eff

        if r.get("warn") or not r.get("bar_width"):
            continue
        frame = int(r["frame"])
        truth = truth_frame(frame, int(r["bar_width"]), widths)
        if truth is None:
            continue
        cost.add(frame - truth)
        logic.add(count - truth)
    return RunAccuracy(run_dir.name, int(rows[-1]["frame"]), cost, logic)


def _recent_runs(limit: int = 5) -> list[Path]:
    if not RUNS_DIR.exists():
        return []
    dirs = sorted(p for p in RUNS_DIR.iterdir() if (p / "clock.csv").exists())
    picked = [d for d in dirs if _battle_start_ts(d) is not None]
    return picked[-limit:]


def main(argv: list[str]) -> int:
    dirs = [Path(a) for a in argv] or _recent_runs()
    widths = ruler_widths()
    total_cost, total_logic = Accuracy(), Accuracy()
    for d in dirs:
        res = measure(d, widths)
        if res is None:
            print(f"{d.name}：没有开局帧或 clock.csv，跳过")
            continue
        print(f"{res.name}（打到第 {res.last_frame} 帧）")
        print(f"  费用条记帧：{res.cost_bar.line()}")
        print(f"  暂停键记帧：{res.logic.line()}")
        total_cost.errors.update(res.cost_bar.errors)
        total_logic.errors.update(res.logic.errors)
    if len(dirs) > 1:
        print("合计")
        print(f"  费用条记帧：{total_cost.line()}")
        print(f"  暂停键记帧：{total_logic.line()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
