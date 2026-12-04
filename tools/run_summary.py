"""跑完总结：把一次运行的日志和每把的记录压成十几行中文，省得逐行翻。

用法：``run_summary.py``（最新一次）或 ``run_summary.py out/logs/run_xxx.log``。
只读 ``out/``，不碰游戏。

看什么：
- 日志：多长、各级别多少条、WARNING / ERROR 按内容归并后的次数、最后一行。
- 每把（``out/runs/<时间>/``，按日志时间段挑）：动作成功 / 失败（带原因）、
  暂停落点和目标差几帧（晚帧单独数）、费用条报警次数、结束方式。
"""

from __future__ import annotations

import csv
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "out" / "logs"
RUNS_DIR = ROOT / "out" / "runs"

_LINE_RE = re.compile(r"^(\d\d:\d\d:\d\d\.\d+) \[(\w+)\] ([\w.]+): (.*)$")
_NUM_RE = re.compile(r"\d+")


def _template(msg: str) -> str:
    """把数字换成 #，同一类警告归到一起。"""
    return _NUM_RE.sub("#", msg)[:120]


@dataclass
class LogSummary:
    first: str = ""
    last: str = ""
    levels: Counter = field(default_factory=Counter)
    problems: Counter = field(default_factory=Counter)  # (级别, 模板) -> 次数
    rounds: int = 0
    last_line: str = ""


def summarize_log(lines: Iterable[str]) -> LogSummary:
    out = LogSummary()
    for raw in lines:
        line = raw.rstrip("\n")
        m = _LINE_RE.match(line)
        if not m:
            continue
        ts, level, _name, msg = m.groups()
        out.first = out.first or ts
        out.last = ts
        out.last_line = f"{level} {msg}"[:160]
        out.levels[level] += 1
        if level in ("WARNING", "ERROR", "CRITICAL"):
            out.problems[(level, _template(msg))] += 1
        if msg.startswith("=== WAA run start"):
            out.rounds += 1
    return out


@dataclass
class RoundSummary:
    name: str
    ok: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)  # "act_0001 部署 原因"
    pauses: int = 0
    exact: int = 0
    late: list[int] = field(default_factory=list)  # landing - target > 0
    early_max: int = 0
    clock_warns: int = 0
    end: str = "没有结束记录"


KIND_TEXT = {"deploy": "部署", "skill": "技能", "retreat": "撤退"}


def summarize_round(name: str, events: list[dict], pause_rows: list[dict]) -> RoundSummary:
    out = RoundSummary(name=name)
    kinds: dict[str, str] = {}
    reasons: dict[str, str] = {}
    for ev in events:
        kind = ev.get("kind")
        data = ev.get("data") or {}
        aid = str(data.get("action_id") or "")
        if kind == "action_start":
            kinds[aid] = KIND_TEXT.get(data.get("action_kind"), str(data.get("action_kind")))
        elif kind == "action_retry":
            reasons[aid] = str(data.get("message") or data.get("reason") or "")
        elif kind == "action_done":
            label = f"{aid} {kinds.get(aid, '')}".strip()
            if data.get("status") == "ok":
                out.ok.append(label)
            else:
                why = reasons.get(aid) or str(data.get("note") or "")
                out.failed.append(f"{label}（{why}）")
        elif kind == "clock_warn":
            out.clock_warns += 1
        elif kind in ("run_finished", "run_stopped", "auto_stop", "enter_battle_failed"):
            extra = data.get("reason") or data.get("message") or ""
            out.end = f"{kind} {extra}".strip()
    for row in pause_rows:
        try:
            diff = int(row["landing"]) - int(row["target"])
        except (KeyError, TypeError, ValueError):
            continue
        out.pauses += 1
        if diff == 0:
            out.exact += 1
        elif diff > 0:
            out.late.append(diff)
        else:
            out.early_max = max(out.early_max, -diff)
    return out


def describe(log_name: str, log: LogSummary, rounds: list[RoundSummary]) -> list[str]:
    lines = [
        f"日志 {log_name}：{log.first}~{log.last}，开跑 {log.rounds} 次，"
        + "、".join(f"{k} {v}" for k, v in sorted(log.levels.items())),
    ]
    for (level, tmpl), n in log.problems.most_common(10):
        lines.append(f"  {level} ×{n}：{tmpl}")
    lines.append(f"  最后一行：{log.last_line}")
    for r in rounds:
        late = f"晚 {len(r.late)} 次（最多 {max(r.late)} 帧）" if r.late else "没有晚帧"
        lines.append(
            f"一把 {r.name}：动作成功 {len(r.ok)}、失败 {len(r.failed)}；"
            f"暂停 {r.pauses} 次，正好 {r.exact}，{late}，最多早 {r.early_max} 帧；"
            f"费用条报警 {r.clock_warns}；结束：{r.end}"
        )
        for f in r.failed:
            lines.append(f"  失败 {f}")
    return lines


def _log_start(path: Path) -> datetime | None:
    m = re.search(r"run_(\d{8}_\d{6})", path.name)
    return datetime.strptime(m.group(1), "%Y%m%d_%H%M%S") if m else None


def _run_dirs_for(log_path: Path, runs_dir: Path) -> list[Path]:
    """日志开始之后、下一份日志开始之前建的每把目录。"""
    start = _log_start(log_path)
    if start is None or not runs_dir.is_dir():
        return []
    later = [s for p in log_path.parent.glob("run_*.log") if (s := _log_start(p)) and s > start]
    end = min(later) if later else None
    picked = []
    for d in sorted(runs_dir.iterdir()):
        m = re.match(r"(\d{8}_\d{6})", d.name)
        if not (d.is_dir() and m):
            continue
        t = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
        if t >= start and (end is None or t < end):
            picked.append(d)
    return picked


def _read_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _read_pauses(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:] if argv is None else argv
    if args:
        log_path = Path(args[0])
    else:
        logs = sorted(LOG_DIR.glob("run_*.log"))
        if not logs:
            print("out/logs 里没有运行日志")
            return 1
        log_path = logs[-1]
    log = summarize_log(log_path.read_text(encoding="utf-8", errors="replace").splitlines())
    rounds = [
        summarize_round(d.name, _read_events(d / "events.jsonl"), _read_pauses(d / "pause_log.csv"))
        for d in _run_dirs_for(log_path, RUNS_DIR)
    ]
    print("\n".join(describe(log_path.name, log, rounds)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
