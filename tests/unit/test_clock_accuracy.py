import csv
import json
from pathlib import Path

import tools.clock_accuracy as ca

FIELDS = ["sample_ts", "pkt_seq", "frame", "uncertainty", "in_battle", "armed", "running",
          "speed_m", "bullet", "neg_cost", "phase", "cycle_len", "rate_percent", "bar_width",
          "source", "warn"]


def _write_run(tmp_path: Path, rows: list[dict]) -> Path:
    run = tmp_path / "20261204_000000_000000"
    run.mkdir()
    (run / "events.jsonl").write_text(
        json.dumps({"kind": "battle_start", "ts": 0, "data": {"sample_ts": 10.0}}) + "\n",
        encoding="utf-8",
    )
    with open(run / "clock.csv", "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    return run


def _row(ts: float, frame: int, width: int, *, running: bool = True, warn: str = "") -> dict:
    return {"sample_ts": ts, "frame": frame, "uncertainty": 0, "in_battle": "True",
            "running": str(running), "speed_m": 1.0, "bullet": "False", "bar_width": width,
            "warn": warn}


def test_truth_frame_uses_ruler_with_31_frame_11th_cycle():
    widths = ca.ruler_widths(400)
    assert widths[300] == 0 and widths[330] == 180  # 第 11 次回费那轮多 1 帧满条
    assert ca.truth_frame(305, widths[303], widths) == 303
    assert ca.truth_frame(30, 0, widths) is None  # 空条不算
    assert ca.truth_frame(330, 180, widths) is None  # 满条不算


def test_measure_cost_bar_shift_and_logic_replay(tmp_path: Path):
    widths = ca.ruler_widths(200)
    rows = [_row(10.0 + i / 30.0, i, widths[i]) for i in range(0, 61)]
    # 第 61 帧起费用条记帧比真实快 1 帧
    rows += [_row(10.0 + i / 30.0, i + 1, widths[i]) for i in range(61, 91)]
    rows.append({**_row(13.1, 91, 0), "in_battle": "False"})
    res = ca.measure(_write_run(tmp_path, rows), widths)
    assert res is not None
    assert res.cost_bar.errors[1] > 0 and res.cost_bar.max_abs == 1
    assert 0 < res.cost_bar.hit < 1
    assert res.logic.max_abs <= 1 and res.logic.hit > 0.9
    assert "命中" in res.cost_bar.line()


def test_measure_logic_stops_counting_while_paused(tmp_path: Path):
    widths = ca.ruler_widths(200)
    rows = [_row(10.0 + i / 30.0, i, widths[i]) for i in range(0, 41)]
    t_pause = 10.0 + 40 / 30.0
    rows += [_row(t_pause + k / 30.0, 40, widths[40], running=False) for k in range(1, 31)]
    rows += [_row(t_pause + 1.0 + i / 30.0, 40 + i, widths[40 + i]) for i in range(1, 30)]
    res = ca.measure(_write_run(tmp_path, rows), widths)
    assert res is not None
    assert res.cost_bar.hit == 1.0
    assert res.logic.max_abs <= 2
