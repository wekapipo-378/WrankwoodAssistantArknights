"""tools/probe.py 里不碰游戏的部分：回编队每一步点哪、运行停没停、结果怎么打印。"""

from __future__ import annotations

import tools.probe as probe
from waa.perception.nav_detector import DetailInfo, MapNode, NavPage


def _detail(**kw: object) -> NavPage:
    base = dict(code="1-7", glyph_score=1.0, name="暴君", difficulty="normal", practice_enabled=True, proxy_on=False)
    base.update(kw)
    return NavPage(kind="detail", detail=DetailInfo(**base))  # type: ignore[arg-type]


def test_back_step_each_page() -> None:
    assert probe.back_step(NavPage(kind="unknown", hud="clean"), "1-7")[:2] == ("click", (118, 30))
    assert probe.back_step(NavPage(kind="quit"), "1-7")[:2] == ("click", (1440, 862))
    assert probe.back_step(NavPage(kind="failed"), "1-7")[:2] == ("click", (960, 900))
    assert probe.back_step(NavPage(kind="settle"), "1-7")[:2] == ("click", (1700, 300))
    assert probe.back_step(_detail(), "1-7")[:2] == ("click", (1340, 985))
    assert probe.back_step(NavPage(kind="squad", squad_mode="practice"), "1-7")[0] == "done"
    assert probe.back_step(NavPage(kind="unknown"), "1-7")[0] == "wait"
    assert probe.back_step(None, "1-7")[0] == "wait"


def test_back_step_map_needs_exactly_one_target() -> None:
    one = NavPage(kind="map", nodes=(MapNode("1-6", 245, 518, 1.0, 0.99), MapNode("1-7", 959, 338, 1.0, 0.99)))
    assert probe.back_step(one, "1-7")[:2] == ("click", (959, 338))
    assert probe.back_step(one, "1-8")[0] == "stop"
    two = NavPage(kind="map", nodes=(MapNode("1-7", 959, 338, 1.0, 0.99), MapNode("1-7", 1400, 338, 1.0, 0.9)))
    assert probe.back_step(two, "1-7")[0] == "stop"


def test_back_step_refuses_wrong_detail_or_squad() -> None:
    assert probe.back_step(_detail(code="1-8"), "1-7")[0] == "stop"
    assert probe.back_step(_detail(proxy_on=True), "1-7")[0] == "stop"
    assert probe.back_step(_detail(practice_enabled=False), "1-7")[0] == "stop"
    assert probe.back_step(_detail(difficulty="raid"), "1-7")[0] == "stop"
    assert probe.back_step(NavPage(kind="squad", squad_mode="normal"), "1-7")[0] == "stop"


def test_run_finished_and_result_lines() -> None:
    assert probe.run_finished({"running": False, "phase": "idle"})
    assert probe.run_finished({"running": True, "phase": "暂停操作：等待手动恢复"})
    assert not probe.run_finished({"running": True, "phase": "部署：拖动中"})
    lines = probe.result_lines(
        {
            "phase": "轴完成",
            "clock": {"frame": 300},
            "results": {"p_1": {"status": "ok", "actual_frame": 150, "note": "成功"}},
            "deployed": [{"unit": "斑点"}],
        }
    )
    assert lines[0].startswith("阶段：轴完成  帧：300")
    assert "p_1 ok 实际帧 150" in lines[1]
    assert lines[2] == "  场上：斑点"


def test_main_usage_on_bad_args() -> None:
    assert probe.main([]) == 2
    assert probe.main(["click", "1"]) == 2
    assert probe.main(["nope"]) == 2


def _ev(kind: str, ts: float, **data: object) -> dict:
    return {"kind": kind, "ts": ts, "data": data}


def test_step_lines_splits_by_action_and_skips_waiting() -> None:
    events = [
        _ev("phase", 0.0, phase="运行中"),
        _ev("action_start", 1.0, action_id="act_0001", action_kind="deploy", target_frame=30),
        _ev("phase", 1.0, phase="等待目标帧 30"),
        _ev("phase", 2.0, phase="进入子弹时间"),
        _ev("phase", 2.25, phase="步进中 29→30"),
        _ev("clock_warn", 2.4, warn="x"),
        _ev("phase", 2.5, phase="部署：找卡"),
        _ev("phase", 2.75, phase="部署：拖动中"),
        _ev("phase", 3.0, phase="部署：找卡"),
        _ev("phase", 3.1, phase="部署：落点判定"),
        _ev("action_done", 3.5, action_id="act_0001", status="ok", actual_frame=30, note="成功"),
        _ev("action_start", 4.0, action_id="act_0002", action_kind="skill", target_frame=40),
        _ev("phase", 4.0, phase="等待目标帧 40"),
        _ev("action_done", 4.5, action_id="act_0002", status="failed", actual_frame=None, note="执行失败"),
    ]
    lines = probe.step_lines(events, {"act_0001": "芬 D2"})
    assert len(lines) == 2
    assert lines[0].startswith("act_0001 部署 芬 D2 ok 帧30 共1.25s |")
    assert "进入子弹时间0.25" in lines[0]
    assert "找卡0.35" in lines[0]  # 两段找卡合起来
    assert "拖动中0.25" in lines[0] and "落点判定0.40" in lines[0]
    assert "等待" not in lines[0] and "步进" not in lines[0]
    assert lines[1].startswith("act_0002 技能 failed 帧- 共0.00s")
    assert "执行失败" in lines[1]


def test_step_lines_ignores_unfinished_action() -> None:
    events = [_ev("action_start", 1.0, action_id="act_0001", action_kind="deploy"), _ev("phase", 2.0, phase="部署：找卡")]
    assert probe.step_lines(events, {}) == ["act_0001 部署 没做完"]


def test_axis_labels() -> None:
    axis = {
        "actions": [
            {"id": "a", "kind": "deploy", "unit": "芬", "pos": "D2"},
            {"id": "b", "kind": "skill", "unit": None, "pos": "D4"},
            {"id": "c", "kind": "noop"},
        ]
    }
    assert probe.axis_labels(axis) == {"a": "芬 D2", "b": "D4", "c": ""}


def test_fit_lines_caps_output() -> None:
    lines = [str(i) for i in range(30)]
    out = probe.fit_lines(lines, 20)
    assert len(out) == 20 and out[-1].startswith("……")
    assert probe.fit_lines(["a"], 20) == ["a"]


def test_step_lines_merges_repeated_start_of_same_action() -> None:
    events = [
        _ev("action_start", 1.0, action_id="a", action_kind="skill", target_frame=598),
        _ev("phase", 1.0, phase="选中干员"),
        _ev("action_start", 2.0, action_id="a", action_kind="skill", target_frame=599),
        _ev("phase", 2.0, phase="选中干员"),
        _ev("action_done", 2.5, action_id="a", status="ok", actual_frame=599, note="成功"),
    ]
    assert probe.step_lines(events, {}) == ["a 技能 ok 帧599 试2次 共1.50s | 选中干员1.50"]


def _rows(*spec: tuple[int, int, int, int]) -> list[dict[str, str]]:
    """(帧号, 相位, 一圈帧数, 条宽) → clock.csv 的行。"""
    return [dict(frame=str(f), phase=str(p), cycle_len=str(c), bar_width=str(w)) for f, p, c, w in spec]


def test_phase_slips_none_when_frames_follow_bar() -> None:
    # 30 帧一圈，接着一圈 31 帧（模型给的），帧号都对得上
    rows = _rows((28, 28, 30, 168), (29, 29, 30, 174), (30, 0, 30, 0), (32, 2, 31, 5), (60, 30, 31, 180), (62, 1, 30, 5))
    assert probe.phase_slips(rows) == []


def test_phase_slips_frame_lags_game() -> None:
    # 20261204_191845：第 30 帧后条宽 0 冻结，第 31 帧时条已到相位 2 → 帧号比游戏慢 1
    rows = _rows((29, 29, 30, 174), (30, 0, 30, 0), (31, 1, 30, 0), (31, 2, 30, 5), (32, 3, 30, 12), (61, 2, 30, 5))
    assert probe.phase_slips(rows) == [(31, -1)]


def test_phase_slips_frame_ahead_of_game() -> None:
    # 帧号走了一格，条没动（相位还是 29）→ 帧号比游戏快 1；之后照新的对齐继续，不重复报
    rows = _rows((1110, 29, 30, 180), (1111, 0, 30, 180), (1111, 29, 30, 180), (1113, 1, 30, 5), (1142, 0, 30, 0), (1143, 1, 30, 5))
    assert probe.phase_slips(rows) == [(1111, 1)]


def test_phase_slips_skips_blank_rows() -> None:
    rows = [dict(frame="0", phase="", cycle_len="", bar_width="")] + _rows((5, 5, 30, 24), (6, 6, 30, 30))
    assert probe.phase_slips(rows) == []


def test_slip_lines_wording() -> None:
    assert probe.slip_lines([]) == []
    assert probe.slip_lines([(31, -1)]) == ["从第 31 帧起帧号比游戏慢 1 帧（动作可能晚）"]
    assert probe.slip_lines([(31, -1), (1111, 1)]) == [
        "从第 31 帧起帧号比游戏慢 1 帧（动作可能晚）",
        "从第 1111 帧起帧号和游戏对上了",
    ]
    assert probe.slip_lines([(1111, 2)]) == ["从第 1111 帧起帧号比游戏快 2 帧（动作可能早）"]
