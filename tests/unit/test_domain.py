"""Comprehensive unit tests for waa.domain."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from pydantic import ValidationError

from waa.domain import (
    DIR_CN_TO_EN,
    DIR_EN_TO_CN,
    ActionRuntimeResult,
    AxisAction,
    AxisDocument,
    AxisMeta,
    AxisSettings,
    BattleState,
    ClockSnapshot,
    ConditionError,
    DeployedUnit,
    EntryPauseConfig,
    FramePacket,
    HudSnapshot,
    LeadMsConfig,
    OcrSnapshot,
    RateEvent,
    RoiTick,
    RuntimeEvent,
    ViewportGeometry,
    analyze_condition,
    evaluate_condition,
    parse_direction,
    validate_condition,
)

# ---------------------------------------------------------------------------
# Layering & Zero-Dependency Guard
# ---------------------------------------------------------------------------


def test_domain_has_no_win32_opencv_or_upper_layer_imports():
    domain_dir = Path(__file__).resolve().parents[2] / "waa" / "domain"
    forbidden = {
        "cv2",
        "numpy",
        "win32gui",
        "win32api",
        "win32con",
        "win32com",
        "ctypes",
        "windows_capture",
        "openpyxl",
        "waa.io",
        "waa.platform",
        "waa.perception",
        "waa.clock",
        "waa.engine",
        "waa.server",
        "waa.cli",
        "waa.core",
    }
    for py_file in sorted(domain_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden, f"{py_file.name} imports {alias.name}"
                    assert alias.name not in forbidden, f"{py_file.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module
                top = mod.split(".")[0]
                assert top not in forbidden, f"{py_file.name} imports from {mod}"
                assert mod not in forbidden, f"{py_file.name} imports from {mod}"


# ---------------------------------------------------------------------------
# Axis Models
# ---------------------------------------------------------------------------


def test_direction_helpers():
    assert DIR_CN_TO_EN == {"上": "up", "下": "down", "左": "left", "右": "right"}
    assert DIR_EN_TO_CN == {"up": "上", "down": "下", "left": "左", "right": "右"}
    assert parse_direction("上") == "up"
    assert parse_direction(" 下 ") == "down"
    assert parse_direction("LEFT") == "left"
    assert parse_direction("Right") == "right"
    assert parse_direction(None) is None
    assert parse_direction("   ") is None
    assert parse_direction("diagonal") is None


def test_lead_ms_config_aliases_and_names():
    cfg_default = LeadMsConfig()
    assert cfg_default.x1 == 133
    assert cfg_default.x2 == 83
    assert cfg_default.model_dump(by_alias=True) == {"1x": 133, "2x": 83}
    assert cfg_default.model_dump() == {"x1": 133, "x2": 83}

    cfg_alias = LeadMsConfig.model_validate({"1x": 120, "2x": 70})
    assert cfg_alias.x1 == 120
    assert cfg_alias.x2 == 70

    cfg_name = LeadMsConfig.model_validate({"x1": 110, "x2": 65})
    assert cfg_name.x1 == 110
    assert cfg_name.x2 == 65


def test_axis_settings_defaults_and_entry_pause():
    s = AxisSettings()
    assert s.cost_rates == [100.0]
    assert s.negative_cost == "auto"
    assert s.clock_mode == "cost_bar"
    assert s.default_2x is False
    assert s.start_pause is False
    assert s.end_pause is True
    assert s.pause_on_mark is True
    assert s.blind_step is False
    assert s.lead_ms == LeadMsConfig(x1=133, x2=83)
    assert s.entry_pause == EntryPauseConfig(
        enabled=False, trigger="cap", delay_s=None, fallback_cap=True
    )


def test_axis_action_validation_and_properties():
    act = AxisAction(frame=120, kind="deploy", unit="桃金娘", pos="D2", dir="右")
    assert act.id.startswith("act_")
    assert len(act.id) == 12
    assert act.dir == "right"
    assert act.end_frame == 120
    assert act.frame_text == "120"

    act_range = AxisAction(id="act_0001", frame=120, frame_end=150, kind="skill", unit="桃金娘")
    assert act_range.end_frame == 150
    assert act_range.frame_text == "120~150"

    act_same = AxisAction(frame=120, frame_end=120, kind="pause")
    assert act_same.frame_text == "120"

    # Empty id gets auto-generated
    act_empty_id = AxisAction(id="   ", frame=0, kind="noop")
    assert act_empty_id.id.startswith("act_")

    # Negative frame rejected
    with pytest.raises(ValidationError):
        AxisAction(frame=-1, kind="pause")

    # frame_end < frame rejected
    with pytest.raises(ValidationError):
        AxisAction(frame=100, frame_end=99, kind="skill")

    # Invalid direction rejected
    with pytest.raises(ValidationError):
        AxisAction(frame=10, kind="deploy", dir="northwest")

    # Invalid kind rejected
    with pytest.raises(ValidationError):
        AxisAction(frame=10, kind="invalid_kind")


def test_axis_document_json_roundtrip_and_helpers():
    doc = AxisDocument(
        meta=AxisMeta(name="1-7 示例", stage_code="1-7", author="waa"),
        settings=AxisSettings(
            cost_rates=[100.0, 50.0],
            clock_mode="hybrid",
            lead_ms=LeadMsConfig.model_validate({"1x": 140, "2x": 80}),
            entry_pause=EntryPauseConfig(enabled=True, trigger="predict", delay_s=0.35),
        ),
        actions=[
            AxisAction(id="dup", frame=30, kind="deploy", unit="桃金娘", pos="C3", dir="左"),
            AxisAction(id="dup", frame=120, kind="skill", unit="桃金娘"),
            AxisAction(id="a3", frame=150, kind="deploy", unit="银灰", pos="D4", dir="right"),
            AxisAction(id="a4", frame=200, kind="rate", rate_mode="manual", rate_percent=50.0),
            AxisAction(id="a5", frame=250, kind="deploy", unit="  ", enabled=False),
            AxisAction(id="a6", frame=300, kind="retreat", unit="玛恩纳", enabled=False),
        ],
    )

    assert doc.schema_version == 1
    assert doc.referenced_units() == ["桃金娘", "银灰", "玛恩纳"]

    doc.ensure_unique_ids()
    ids = [a.id for a in doc.actions]
    assert len(ids) == len(set(ids))
    assert ids[0] == "dup"
    assert ids[1] != "dup" and ids[1].startswith("act_")

    raw_json = doc.model_dump_json(by_alias=True)
    reloaded = AxisDocument.model_validate_json(raw_json)
    assert reloaded == doc
    assert reloaded.settings.lead_ms.x1 == 140
    assert reloaded.settings.lead_ms.x2 == 80


def test_rate_event_frozen():
    ev = RateEvent(frame=300, rate_percent=50.0, action_id="act_0001")
    assert ev.frame == 300
    assert ev.rate_percent == 50.0
    assert ev.action_id == "act_0001"
    ev_auto = RateEvent(frame=600, rate_percent=None)
    assert ev_auto.rate_percent is None
    assert ev_auto.action_id is None
    with pytest.raises(FrozenInstanceError):
        ev.frame = 301  # type: ignore[misc]


# ---------------------------------------------------------------------------
# ViewportGeometry
# ---------------------------------------------------------------------------


def test_geometry_16_9_identity_and_scaled():
    g1080 = ViewportGeometry.from_16_9(1920, 1080, left=100, top=50)
    assert g1080.vscale == pytest.approx(1.0)
    assert g1080.aspect == pytest.approx(16 / 9)
    assert g1080.map_ratio_to_screen(0.5, 0.5) == (1060, 590)
    assert g1080.content_px_to_screen(100, 200) == (200, 250)
    assert g1080.ui_bottom_ref_to_content_px(1740, 811) == (1740, 811)
    assert g1080.ui_bottom_box_ref_to_content(1740, 811, 1920, 817) == (1740, 811, 1920, 817)
    assert g1080.ui_top_ref_to_content_px(1770, 40) == (1770, 40)
    assert g1080.ui_top_box_ref_to_content(1770, 40, 1860, 120) == (1770, 40, 1860, 120)

    g1440 = ViewportGeometry.from_16_9(2560, 1440)
    assert g1440.vscale == pytest.approx(1.0)
    assert g1440.ui_bottom_ref_to_content_px(1740, 811) == (2320, 1081)
    assert g1440.ui_top_ref_to_content_px(1770, 40) == (2360, 53)


def test_geometry_16_10_stretched_bottom_and_top_anchors():
    # 2560x1600 stretched 16:10: vscale == 0.9, width scale == 4/3
    g = ViewportGeometry(
        client_left=10,
        client_top=20,
        client_w=2560,
        client_h=1600,
        content_x=0,
        content_y=0,
        content_w=2560,
        content_h=1600,
    )
    assert g.vscale == pytest.approx(0.9)
    assert g.aspect == pytest.approx(1.6)

    # Cost bar ref (1740, 811) -> 269px from bottom * 4/3 = 358.67 -> y = 1600 - 358.67 = 1241
    bx, by = g.ui_bottom_ref_to_content_px(1740, 811)
    assert (bx, by) == (2320, 1241)

    # Bottom ratio to screen must agree with content_px_to_screen(ui_bottom_ref_to_content_px)
    sx, sy = g.ui_bottom_ratio_to_screen(1740 / 1920.0, 811 / 1080.0)
    assert (sx, sy) == g.content_px_to_screen(bx, by)

    # Deploy card ratio (15/16, 9/10) -> ry' = 1 - 0.1*0.9 = 0.91 -> y = 20 + 1456 = 1476
    assert g.ui_bottom_ratio_to_screen(15 / 16, 9 / 10) == (10 + 2400, 20 + 1456)

    # Cost sign box (1790, 768, 1875, 779)
    assert g.ui_bottom_box_ref_to_content(1790, 768, 1875, 779) == (2387, 1184, 2500, 1199)

    # Top-anchored pause ROI stays width-scaled from top edge
    assert g.ui_top_box_ref_to_content(1770, 40, 1860, 120) == (2360, 53, 2480, 160)


def test_geometry_16_10_letterbox_and_with_client_origin():
    # 2560x1600 window with 16:9 letterboxed content (80px black bars top/bottom)
    g = ViewportGeometry(
        client_left=0,
        client_top=0,
        client_w=2560,
        client_h=1600,
        content_x=0,
        content_y=80,
        content_w=2560,
        content_h=1440,
    )
    assert g.vscale == pytest.approx(1.0)
    assert g.aspect == pytest.approx(16 / 9)
    assert g.map_ratio_to_screen(0.5, 0.5) == (1280, 800)

    moved = g.with_client_origin(300, 120)
    assert moved.client_left == 300
    assert moved.client_top == 120
    assert moved.content_y == 80
    assert moved.map_ratio_to_screen(0.5, 0.5) == (1580, 920)
    # Original remains unchanged
    assert g.client_left == 0


def test_geometry_zero_size_clamping():
    g0 = ViewportGeometry(0, 0, 0, 0, 0, 0, 0, 0)
    assert g0.ui_bottom_box_ref_to_content(1740, 811, 1920, 817) == (0, 0, 0, 0)
    assert g0.ui_top_box_ref_to_content(1770, 40, 1860, 120) == (0, 0, 0, 0)


# ---------------------------------------------------------------------------
# State & Events
# ---------------------------------------------------------------------------


def test_state_dataclasses_and_immutability():
    g = ViewportGeometry.from_16_9()
    tick = RoiTick(
        seq=1,
        timespan_s=0.016,
        mono_s=10.5,
        geom=g,
        pause_roi=None,
        speed_roi=None,
        bar_strip=None,
        sign_roi=None,
    )
    assert tick.speed_white is False

    pkt = FramePacket(seq=1, timespan_s=0.016, mono_s=10.5, bgr=object(), geom=g)
    assert pkt.seq == 1

    hud = HudSnapshot(
        pkt_seq=1,
        sample_ts=10.5,
        running=True,
        pause_drawn=True,
        speed_m=2.0,
        bullet=False,
        speed_drawn=True,
    )
    assert hud.start_screen is False

    clk = ClockSnapshot(pkt_seq=1, sample_ts=10.5, frame=120)
    assert clk.source == "cost_bar"
    assert clk.speed_m == 1.0
    assert clk.uncertainty == 0

    ocr = OcrSnapshot(seq=2, ts=10.6, name="桃金娘", hp_cur=1565, hp_max=1565, cost=18)
    assert ocr.deploy_left is None

    unit = DeployedUnit(unit="桃金娘", pos="D2", tile_pos=(1, 3), direction="right")
    res = ActionRuntimeResult(action_id="act_0001", status="ok", actual_frame=120)

    state = BattleState(
        phase="running",
        clock=clk,
        hud=hud,
        ocr=ocr,
        deployed=(unit,),
        selected_unit="桃金娘",
        current_action_id="act_0002",
        results={"act_0001": res},
    )
    assert state.manual_paused is False
    assert state.error == ""
    assert state.results["act_0001"].status == "ok"

    with pytest.raises(FrozenInstanceError):
        state.phase = "stopped"  # type: ignore[misc]


def test_runtime_event_to_dict_copies_data():
    src = {"frame": 42}
    ev = RuntimeEvent(kind="action_done", ts=123.45, data=src)
    d = ev.to_dict()
    assert d == {"kind": "action_done", "ts": 123.45, "data": {"frame": 42}}
    d["data"]["frame"] = 999
    assert ev.data["frame"] == 42


# ---------------------------------------------------------------------------
# Condition Analyzer & Evaluator
# ---------------------------------------------------------------------------


def test_condition_analysis_stages_and_ocr_flags():
    a_empty = analyze_condition(None)
    assert a_empty.stage == "always"
    assert a_empty.variables == frozenset()
    assert a_empty.needs_right_ocr is False
    assert a_empty.needs_left_ocr is False

    a_blank = analyze_condition("   ")
    assert a_blank.stage == "always"

    a_frame = analyze_condition("frame >= 100 and prev_ok")
    assert a_frame.stage == "pre_select"
    assert a_frame.variables == frozenset({"frame", "prev_ok"})
    assert a_frame.needs_right_ocr is False
    assert a_frame.needs_left_ocr is False

    a_cost = analyze_condition("cost >= 20 and deploy_left > 0")
    assert a_cost.stage == "pre_select"
    assert a_cost.needs_right_ocr is True
    assert a_cost.needs_left_ocr is False

    a_hp = analyze_condition("hp_cur < 100")
    assert a_hp.stage == "unit_panel"
    assert a_hp.needs_right_ocr is False
    assert a_hp.needs_left_ocr is True

    a_mixed = analyze_condition("hp_cur / hp_max < 0.5 and cost >= 10")
    assert a_mixed.stage == "unit_panel"
    assert a_mixed.variables == frozenset({"hp_cur", "hp_max", "cost"})
    assert a_mixed.needs_right_ocr is True
    assert a_mixed.needs_left_ocr is True

    a_res = analyze_condition('results["act_0001"] == "ok"')
    assert a_res.stage == "pre_select"
    assert a_res.variables == frozenset({"results"})
    assert a_res.needs_right_ocr is False
    assert a_res.needs_left_ocr is False


def test_condition_evaluation_valid_cases():
    assert evaluate_condition(None, {}) is True
    assert evaluate_condition("", {}) is True

    env = {
        "frame": 300,
        "cost": 25,
        "deploy_left": 5,
        "speed": 2.0,
        "bullet": False,
        "neg_cost": False,
        "prev_ok": True,
        "results": {"act_0001": "ok", "act_0002": "failed"},
        "hp_cur": 450,
        "hp_max": 1000,
        "attack": 680,
        "defense": 320,
        "resist": 10,
        "block": 2,
        "selected_name": "银灰",
    }

    assert evaluate_condition("100 <= frame <= 400 and cost >= 20", env) is True
    assert evaluate_condition("hp_cur / hp_max < 0.5", env) is True
    assert evaluate_condition("abs(hp_cur - 500) <= 50", env) is True
    assert evaluate_condition("min(attack, defense) == 320 and max(block, 1) == 2", env) is True
    assert evaluate_condition("int(speed) == 2 and float(block) == 2.0 and bool(prev_ok)", env) is True
    assert evaluate_condition('results["act_0001"] == "ok" and results["act_0002"] != "ok"', env) is True
    assert evaluate_condition('results["act_missing"] is None', env) is True
    assert evaluate_condition('selected_name in ("银灰", "玛恩纳")', env) is True
    assert evaluate_condition("not bullet and not neg_cost", env) is True
    assert evaluate_condition("(1 if prev_ok else 0) == 1", env) is True
    assert evaluate_condition("False", env) is False


def test_condition_evaluation_graceful_none_and_zero_division():
    # Transiently missing OCR value should evaluate to False instead of crashing
    assert evaluate_condition("hp_cur < 100", {"hp_cur": None}) is False
    assert evaluate_condition("hp_cur < 100", {}) is False
    assert evaluate_condition("cost >= 20 or frame >= 300", {"cost": None, "frame": 350}) is True
    assert evaluate_condition("hp_cur / hp_max < 0.5", {"hp_cur": 50, "hp_max": 0}) is False
    assert evaluate_condition("hp_cur / hp_max < 0.5", {"hp_cur": None, "hp_max": 1000}) is False
    assert evaluate_condition("hp_cur is None", {"hp_cur": None}) is True


@pytest.mark.parametrize(
    "bad_expr",
    [
        "foo > 1",
        "__import__('os').system('calc')",
        "().__class__.__bases__[0]",
        "results.get('act_0001')",
        "selected_name.lower() == 'a'",
        "eval('1+1')",
        "open('secret.txt')",
        "import os",
        "(lambda x: x)(1)",
        "[x for x in [1, 2]]",
        "{x for x in [1, 2]}",
        "{'a': 1}",
        "(frame := 10) > 0",
        "f'{frame}' == '10'",
        "results['a':'b']",
        "2 ** 1000",
        "abs > 1",
        "abs()",
        "abs(1, 2)",
        "min()",
        "int('10', base=10)",
        "min(*[1, 2])",
        "1 +",
        "b'bytes' == b'bytes'",
    ],
)
def test_condition_rejects_unsafe_and_invalid_expressions(bad_expr: str):
    with pytest.raises(ConditionError):
        validate_condition(bad_expr)
    with pytest.raises(ConditionError):
        evaluate_condition(bad_expr, {"frame": 10, "results": {}})
