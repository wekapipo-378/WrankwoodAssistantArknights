"""Unit tests for waa.io (json_store, xlsx_adapter, run_recorder)."""

from __future__ import annotations

import codecs
import csv
import json
import os
import re
import threading
import time
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from waa.domain.axis import (
    AxisAction,
    AxisDocument,
    AxisMeta,
    AxisSettings,
    LeadMsConfig,
)
from waa.domain.events import RuntimeEvent
from waa.domain.state import ActionRuntimeResult, ClockSnapshot
from waa.io import (
    CLOCK_FIELDS,
    PAUSE_FIELDS,
    AxisFormatError,
    RunRecorder,
    build_ai_conversion_prompt,
    export_report_xlsx,
    import_waa_xlsx,
    list_axis_files,
    load_axis_json,
    parse_axis_json,
    save_axis_json,
)
from waa.paths import app_root

# ---------------------------------------------------------------------------
# json_store
# ---------------------------------------------------------------------------


def test_save_and_load_axis_json_atomic_and_unique_ids(tmp_path: Path) -> None:
    doc = AxisDocument(
        meta=AxisMeta(name="1-7测试", stage_code="1-7", author="tester"),
        settings=AxisSettings(
            cost_rates=[100.0, 50.0],
            negative_cost="auto",
            clock_mode="hybrid",
            default_2x=True,
            lead_ms=LeadMsConfig(x1=120, x2=75),
        ),
        actions=[
            AxisAction(
                id="dup_id",
                frame=60,
                kind="deploy",
                unit="桃金娘",
                pos="D4",
                dir="右",
                note="开局下桃",
            ),
            AxisAction(
                id="dup_id",
                frame=180,
                frame_end=210,
                kind="skill",
                unit="桃金娘",
                when="cost >= 10",
                note="开技能",
            ),
        ],
    )

    out_file = tmp_path / "axes" / "sample.json"
    save_axis_json(doc, str(out_file))

    assert out_file.exists()
    # No leftover temporary files in directory
    assert [p.name for p in out_file.parent.iterdir()] == ["sample.json"]

    raw = out_file.read_text(encoding="utf-8")
    assert "桃金娘" in raw  # ensure_ascii=False
    parsed_raw = json.loads(raw)
    assert parsed_raw["settings"]["lead_ms"] == {"1x": 120, "2x": 75}
    assert parsed_raw["meta"]["updated_at"] != ""

    loaded = load_axis_json(str(out_file))
    assert loaded.meta.stage_code == "1-7"
    assert loaded.settings.lead_ms.x1 == 120
    assert loaded.settings.lead_ms.x2 == 75
    assert len(loaded.actions) == 2
    assert loaded.actions[0].id != loaded.actions[1].id
    assert loaded.actions[0].dir == "right"
    assert loaded.actions[1].when == "cost >= 10"


def test_parse_axis_json_friendly_chinese_errors() -> None:
    with pytest.raises(AxisFormatError, match="为空"):
        parse_axis_json("   ")

    with pytest.raises(AxisFormatError, match=r"JSON 语法错误.*第 \d+ 行第 \d+ 列"):
        parse_axis_json('{"schema_version": 1, "actions": [}')

    with pytest.raises(AxisFormatError, match="顶层必须是对象"):
        parse_axis_json("[1, 2, 3]")

    bad_payload = json.dumps(
        {
            "schema_version": 1,
            "actions": [
                {"frame": -5, "kind": "unknown_op"},
                {"frame": 100, "frame_end": 50, "kind": "pause"},
            ],
        },
        ensure_ascii=False,
    )
    with pytest.raises(AxisFormatError) as exc_info:
        parse_axis_json(bad_payload)
    msg = str(exc_info.value)
    assert "actions[0].frame" in msg
    assert "第 1 条动作" in msg
    assert "actions[0].kind" in msg
    assert "第 2 条动作" in msg
    assert len(exc_info.value.issues) >= 3

    bad_cond = json.dumps(
        {
            "schema_version": 1,
            "actions": [
                {"frame": 30, "kind": "skill", "unit": "能天使", "when": "__import__('os')"},
            ],
        },
        ensure_ascii=False,
    )
    with pytest.raises(AxisFormatError, match=r"actions\[0\]\.when"):
        parse_axis_json(bad_cond)


def test_list_axis_files(tmp_path: Path) -> None:
    assert list_axis_files(str(tmp_path / "does_not_exist")) == []

    f_json = tmp_path / "a.json"
    f_xlsx = tmp_path / "b.xlsx"
    f_lock = tmp_path / "~$b.xlsx"
    f_hidden = tmp_path / ".secret.json"
    f_txt = tmp_path / "readme.txt"

    f_json.write_text("{}", encoding="utf-8")
    time.sleep(0.02)
    f_xlsx.write_bytes(b"fake")
    f_lock.write_bytes(b"lock")
    f_hidden.write_text("{}", encoding="utf-8")
    f_txt.write_text("hi", encoding="utf-8")

    files = list_axis_files(str(tmp_path))
    assert [f["name"] for f in files] == ["b.xlsx", "a.json"]
    assert files[0]["type"] == "xlsx"
    assert files[1]["type"] == "json"
    assert all("path" in f and "updated_at" in f and "mtime" in f for f in files)


def test_build_ai_conversion_prompt_contains_valid_example() -> None:
    prompt = build_ai_conversion_prompt()
    for token in ("schema_version", "deploy", "skill", "retreat", "cost_bar", "hp_cur", "lead_ms"):
        assert token in prompt

    match = re.search(r"```json\s*(\{.*?\})\s*```", prompt, flags=re.DOTALL)
    assert match is not None
    doc = parse_axis_json(match.group(1))
    assert doc.meta.stage_code == "1-7"
    assert len(doc.actions) >= 2


# ---------------------------------------------------------------------------
# xlsx_adapter
# ---------------------------------------------------------------------------


def test_import_real_waa_template_xlsx() -> None:
    template_path = os.path.join(app_root(), "waa", "templates", "WAA_标准模板.xlsx")
    assert os.path.exists(template_path), f"Missing template: {template_path}"

    doc, warnings = import_waa_xlsx(template_path)
    # Standard template uses bare numbers 4 / 5 for 1x/2x lead_ms -> 2 mild conversion hints
    assert len(warnings) == 2
    assert all("换算为" in w and "ms" in w for w in warnings)
    assert doc.meta.name == "WAA_标准模板"
    assert doc.settings.cost_rates == [100.0]
    assert doc.settings.default_2x is True
    assert doc.settings.start_pause is False
    assert doc.settings.end_pause is True
    assert doc.settings.pause_on_mark is True
    assert doc.settings.blind_step is True
    assert doc.settings.lead_ms.x1 == 133
    assert doc.settings.lead_ms.x2 == 83

    assert len(doc.actions) == 1
    act = doc.actions[0]
    assert act.kind == "rate"
    assert act.frame == 0
    assert act.rate_mode == "auto"
    assert act.rate_percent is None


def test_import_xlsx_zero_rate_missing_deploy_fields_and_lead_hints(tmp_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "作战记录"
    ws.append(
        [
            "帧号1",
            "帧号2",
            "操作",
            "单位",
            "坐标",
            "朝向",
            "简称",
            "备注",
            "是否运行",
            "关卡名",
            None,
            "设置",
        ]
    )
    ws.append([0, None, "回费速度", 0, None, None, None, "0回费段", "是", "H12-4", None, "可出现回费速度", "100%", "0%"])
    ws.append([60, None, "回费速度", "0%", None, None, None, "保持0回费", "是", None, None, "1x操作提前量", 4])
    ws.append([120, None, "部署", "桃金娘", None, None, None, "缺坐标与朝向", "是", None, None, "2x操作提前量", "5帧"])
    ws.append([180, None, "部署", None, "D4", "右", None, "缺单位", "是", None, None, None, None])

    xlsx_path = tmp_path / "zero_rate_and_warnings.xlsx"
    wb.save(xlsx_path)
    wb.close()

    doc, warnings = import_waa_xlsx(str(xlsx_path))

    # 0% cost rate is preserved in settings with explicit warning
    assert doc.settings.cost_rates == [100.0, 0.0]
    assert any(
        "设置中含 0% 回费率，纯费用条时钟无法计帧，请使用暂停键秒表或混合主备时钟" in w
        for w in warnings
    )

    # Lead ms bare number (4) and 帧 suffix (5帧) converted & emit mild hints
    assert doc.settings.lead_ms.x1 == 133
    assert doc.settings.lead_ms.x2 == 83
    assert any("1x操作提前量" in w and "133ms" in w for w in warnings)
    assert any("2x操作提前量" in w and "83ms" in w for w in warnings)

    # 0 / 0% rate action rows preserved as manual 0.0 (not dropped)
    assert len(doc.actions) == 4
    assert doc.actions[0].kind == "rate"
    assert doc.actions[0].rate_mode == "manual"
    assert doc.actions[0].rate_percent == 0.0
    assert doc.actions[1].kind == "rate"
    assert doc.actions[1].rate_mode == "manual"
    assert doc.actions[1].rate_percent == 0.0

    # Deploy rows missing unit/pos/dir are preserved with explicit warnings
    assert doc.actions[2].kind == "deploy"
    assert doc.actions[2].unit == "桃金娘"
    assert doc.actions[2].pos is None
    assert doc.actions[2].dir is None
    assert any("第 4 行" in w and "坐标" in w and "朝向" in w for w in warnings)

    assert doc.actions[3].kind == "deploy"
    assert doc.actions[3].unit is None
    assert doc.actions[3].pos == "D4"
    assert doc.actions[3].dir == "right"
    assert any("第 5 行" in w and "单位" in w for w in warnings)


def test_import_synthetic_xlsx_multi_actions_and_formula_warning(tmp_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "作战记录"
    ws.append(
        [
            "帧号1",
            "帧号2",
            "操作",
            "干员",
            "坐标",
            "朝向",
            "简称",
            "备注",
            "是否运行",
            "关卡名",
            None,
            "设置",
        ]
    )
    ws.append([0, None, "回费速度", "80%", None, None, None, "降速", "是", "4-10", None, "可出现回费速度", 1, 0.5])
    ws.append([90, None, "部署", "桃金娘", "D4", "右", "桃", "开局部署", True, None, None, "局内负费", "开"])
    ws.append([180, 210, "技能", "桃", None, None, None, "公式行", "=IF(A4>100,TRUE,FALSE)", None, None, "默认2倍速", "否"])
    ws.append([300, None, "撤退", "桃", None, None, None, "撤退", "否", None, None, "1x操作提前量", "120ms"])
    ws.append([400, None, "暂停", None, None, None, None, "等手操", None, None, None, "2x操作提前量", "0.09s"])
    ws.append([None, None, "无操作", None, None, None, None, "纯备注行", None, None, None, "时钟模式", "混合"])

    xlsx_path = tmp_path / "synthetic.xlsx"
    wb.save(xlsx_path)
    wb.close()

    doc, warnings = import_waa_xlsx(str(xlsx_path))
    assert doc.meta.stage_code == "4-10"
    assert doc.settings.cost_rates == [100.0, 50.0]
    assert doc.settings.negative_cost == "on"
    assert doc.settings.default_2x is False
    assert doc.settings.lead_ms.x1 == 120
    assert doc.settings.lead_ms.x2 == 90
    assert doc.settings.clock_mode == "hybrid"

    assert len(doc.actions) == 6
    assert doc.actions[0].kind == "rate"
    assert doc.actions[0].rate_mode == "manual"
    assert doc.actions[0].rate_percent == 80.0

    assert doc.actions[1].kind == "deploy"
    assert doc.actions[1].unit == "桃金娘"
    assert doc.actions[1].dir == "right"
    assert doc.actions[1].pos == "D4"

    assert doc.actions[2].kind == "skill"
    assert doc.actions[2].unit == "桃金娘"  # resolved from alias 桃
    assert doc.actions[2].frame == 180
    assert doc.actions[2].frame_end == 210
    assert doc.actions[2].enabled is True  # uncached openpyxl formula defaults to True

    assert doc.actions[3].kind == "retreat"
    assert doc.actions[3].enabled is False

    assert doc.actions[4].kind == "pause"
    assert doc.actions[5].kind == "noop"

    assert len(warnings) == 1
    assert "=IF(A4>100,TRUE,FALSE)" in warnings[0]
    assert "when" in warnings[0]


def test_export_report_xlsx(tmp_path: Path) -> None:
    doc = AxisDocument(
        meta=AxisMeta(name="测试战报", stage_code="1-7", author="WAA"),
        actions=[
            AxisAction(id="a1", frame=30, kind="deploy", unit="桃金娘", pos="D4", dir="right", note="首发"),
            AxisAction(id="a2", frame=120, frame_end=150, kind="skill", unit="桃金娘", note="技能"),
            AxisAction(id="a3", frame=200, kind="retreat", unit="桃金娘"),
            AxisAction(id="a4", frame=300, kind="pause"),
        ],
    )
    results = {
        "a1": ActionRuntimeResult(action_id="a1", status="ok", actual_frame=31, note="落点正常"),
        "a2": ActionRuntimeResult(action_id="a2", status="failed", actual_frame=151, note="晚帧"),
        "a3": ActionRuntimeResult(action_id="a3", status="skipped", actual_frame=None, note="条件未满足"),
    }

    report_path = tmp_path / "reports" / "run_report.xlsx"
    saved = export_report_xlsx(doc, results, str(report_path))
    assert os.path.exists(saved)

    wb = load_workbook(saved, data_only=True)
    try:
        assert wb.sheetnames == ["作战记录", "运行摘要"]

        ws_rec = wb["作战记录"]
        rec_rows = list(ws_rec.iter_rows(values_only=True))
        assert rec_rows[0] == ("序号", "动作ID", "目标帧", "实际帧", "操作", "单位", "坐标", "朝向", "简称", "状态", "备注")
        assert rec_rows[1][2] == "30"
        assert rec_rows[1][3] == 31
        assert rec_rows[1][4] == "部署"
        assert rec_rows[1][7] == "右"
        assert rec_rows[1][9] == "成功"
        assert "首发" in str(rec_rows[1][10]) and "落点正常" in str(rec_rows[1][10])
        assert rec_rows[2][2] == "120~150"
        assert rec_rows[2][9] == "失败"
        assert rec_rows[3][9] == "跳过"
        assert rec_rows[4][9] == "未执行"

        ws_sum = wb["运行摘要"]
        summary = {row[0]: row[1] for row in ws_sum.iter_rows(min_row=2, values_only=True)}
        assert summary["轴名称"] == "测试战报"
        assert summary["关卡代号"] == "1-7"
        assert summary["总动作数"] == 4
        assert summary["成功"] == 1
        assert summary["失败"] == 1
        assert summary["跳过"] == 1
        assert summary["未执行"] == 1
    finally:
        wb.close()


def test_xlsx_adapter_forbids_win32com() -> None:
    src = Path(app_root(), "waa", "io", "xlsx_adapter.py").read_text(encoding="utf-8")
    assert "import win32com" not in src
    assert "from win32com" not in src


# ---------------------------------------------------------------------------
# run_recorder
# ---------------------------------------------------------------------------


def test_run_recorder_jsonl_and_bom_csv(tmp_path: Path) -> None:
    run_dir = tmp_path / "run_001"
    with RunRecorder(str(run_dir)) as rec:
        rec.record_event(RuntimeEvent(kind="action_ok", ts=100.5, data={"unit": "桃金娘", "frame": 60}))
        rec.record_event(RuntimeEvent(kind="paused", ts=101.0, data={"reason": "manual"}))

        snap = ClockSnapshot(
            pkt_seq=10,
            sample_ts=12.345,
            frame=60,
            uncertainty=1,
            in_battle=True,
            armed=True,
            running=True,
            speed_m=2.0,
            bullet=False,
            neg_cost=False,
            phase=5,
            cycle_len=30,
            rate_percent=100.0,
            bar_width=32,
            source="cost_bar",
            warn="",
        )
        rec.record_clock_row(snap)
        rec.record_clock_row(ts=12.378, pkt_seq=11, frame=61, speed_m=2.0, source="hybrid")

        rec.record_pause_sample(
            action_id="act_01",
            index=1,
            kind="deploy",
            target=60,
            trigger=56,
            landing=59,
            lead=4,
            lead_s=0.133,
            speed_m=1.0,
            ts="2026-12-01T00:00:01.000",
        )
        rec.record_pause_sample(
            action_id="act_02",
            index=2,
            kind="skill",
            target=120,
            trigger=115,
            landing=119,
            lead=5,
            lead_s=0.083,
            speed_m=2.0,
            ts="2026-12-01T00:00:02.000",
        )

    assert rec.closed is True
    # Idempotent close & safe no-op after close
    rec.close()
    rec.record_event(RuntimeEvent(kind="ignored", ts=999.0))

    # Verify events.jsonl
    event_lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(event_lines) == 2
    ev0 = json.loads(event_lines[0])
    assert ev0["kind"] == "action_ok"
    assert ev0["data"]["unit"] == "桃金娘"

    # Verify clock.csv has single UTF-8 BOM + expected rows
    clock_bytes = (run_dir / "clock.csv").read_bytes()
    assert clock_bytes.startswith(codecs.BOM_UTF8)
    assert clock_bytes.count(codecs.BOM_UTF8) == 1
    with open(run_dir / "clock.csv", encoding="utf-8-sig", newline="") as fh:
        clock_rows = list(csv.DictReader(fh))
    assert tuple(clock_rows[0].keys()) == CLOCK_FIELDS
    assert len(clock_rows) == 2
    assert clock_rows[0]["frame"] == "60"
    assert clock_rows[0]["bar_width"] == "32"
    assert clock_rows[1]["frame"] == "61"
    assert clock_rows[1]["source"] == "hybrid"

    # Verify pause_log.csv has single UTF-8 BOM + auto-computed latency
    pause_bytes = (run_dir / "pause_log.csv").read_bytes()
    assert pause_bytes.startswith(codecs.BOM_UTF8)
    assert pause_bytes.count(codecs.BOM_UTF8) == 1
    with open(run_dir / "pause_log.csv", encoding="utf-8-sig", newline="") as fh:
        pause_rows = list(csv.DictReader(fh))
    assert tuple(pause_rows[0].keys()) == PAUSE_FIELDS
    assert len(pause_rows) == 2
    assert pause_rows[0]["latency"] == "3"  # 59 - 56
    assert pause_rows[1]["latency"] == "4"  # 119 - 115


def test_run_recorder_thread_safety(tmp_path: Path) -> None:
    run_dir = tmp_path / "concurrent_run"
    with RunRecorder(str(run_dir), auto_flush=False) as rec:
        def worker(tid: int) -> None:
            for i in range(25):
                rec.record_event(RuntimeEvent(kind="tick", ts=float(i), data={"tid": tid, "i": i}))
                rec.record_clock_row(sample_ts=float(i), pkt_seq=tid * 100 + i, frame=i)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    event_lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(event_lines) == 100
    for line in event_lines:
        parsed = json.loads(line)
        assert parsed["kind"] == "tick"

    with open(run_dir / "clock.csv", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 100
