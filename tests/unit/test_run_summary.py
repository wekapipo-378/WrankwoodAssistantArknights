from pathlib import Path

import tools.run_summary as rs

LOG = """\
13:37:37.527 [INFO] waa.engine.runtime: === WAA run start | round=1
13:37:49.079 [WARNING] waa.engine.scheduler: Pause overshot target=30 landing=32
13:37:59.504 [WARNING] waa.engine.primitives: Action key 技能 E (vk=0x45) did not take effect
13:38:10.716 [WARNING] waa.engine.primitives: Action key 技能 E (vk=0x45) did not take effect
13:40:00.587 [INFO] waa.engine.runtime: === WAA run start | round=2
13:40:46.267 [ERROR] waa.engine.runtime: 出错了 7
""".splitlines()


def test_summarize_log_groups_warnings_and_counts_rounds():
    s = rs.summarize_log(LOG)
    assert (s.first, s.last, s.rounds) == ("13:37:37.527", "13:40:46.267", 2)
    assert s.levels == {"INFO": 2, "WARNING": 3, "ERROR": 1}
    assert s.problems[("WARNING", "Action key 技能 E (vk=#x#) did not take effect")] == 2
    assert s.last_line == "ERROR 出错了 7"


def test_summarize_round_actions_pauses_and_end():
    events = [
        {"kind": "action_start", "data": {"action_id": "a1", "action_kind": "deploy"}},
        {"kind": "action_retry", "data": {"action_id": "a1", "message": "费用不足"}},
        {"kind": "action_done", "data": {"action_id": "a1", "status": "failed", "note": "执行失败"}},
        {"kind": "action_start", "data": {"action_id": "a2", "action_kind": "skill"}},
        {"kind": "action_done", "data": {"action_id": "a2", "status": "ok"}},
        {"kind": "clock_warn", "data": {}},
        {"kind": "auto_stop", "data": {"message": "离开战斗"}},
    ]
    pauses = [
        {"target": "30", "landing": "32"},
        {"target": "50", "landing": "50"},
        {"target": "60", "landing": "57"},
        {"target": "x", "landing": "1"},
    ]
    r = rs.summarize_round("r1", events, pauses)
    assert r.ok == ["a2 技能"] and r.failed == ["a1 部署（费用不足）"]
    assert (r.pauses, r.exact, r.late, r.early_max, r.clock_warns) == (3, 1, [2], 3, 1)
    assert r.end == "auto_stop 离开战斗"
    text = "\n".join(rs.describe("run.log", rs.summarize_log(LOG), [r]))
    assert "晚 1 次（最多 2 帧）" in text and "失败 a1 部署（费用不足）" in text


def test_run_dirs_are_picked_by_log_time_window(tmp_path: Path):
    logs = tmp_path / "logs"
    runs = tmp_path / "runs"
    logs.mkdir()
    runs.mkdir()
    for name in ("run_20261204_100000.log", "run_20261204_110000.log"):
        (logs / name).write_text("", encoding="utf-8")
    for name in ("20261204_095959_1", "20261204_100001_2", "20261204_105959_3", "20261204_110001_4"):
        (runs / name).mkdir()
    picked = rs._run_dirs_for(logs / "run_20261204_100000.log", runs)
    assert [p.name for p in picked] == ["20261204_100001_2", "20261204_105959_3"]
