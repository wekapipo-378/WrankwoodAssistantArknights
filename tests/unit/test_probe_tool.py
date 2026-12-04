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
