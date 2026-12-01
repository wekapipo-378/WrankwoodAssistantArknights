"""Minimal openpyxl adapter for legacy WAA .xlsx import and post-run report export.

Strictly pure openpyxl — win32com / Excel COM is forbidden.
"""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from waa.domain.axis import (
    DIR_EN_TO_CN,
    ActionKind,
    AxisAction,
    AxisDocument,
    AxisMeta,
    AxisSettings,
    ClockMode,
    LeadMsConfig,
    parse_direction,
)
from waa.domain.state import ActionRuntimeResult

_KIND_TO_EN: dict[str, ActionKind] = {
    "部署": "deploy",
    "deploy": "deploy",
    "技能": "skill",
    "skill": "skill",
    "撤退": "retreat",
    "retreat": "retreat",
    "暂停": "pause",
    "pause": "pause",
    "回费速度": "rate",
    "rate": "rate",
    "无操作": "noop",
    "noop": "noop",
}

_KIND_TO_CN: dict[ActionKind, str] = {
    "deploy": "部署",
    "skill": "技能",
    "retreat": "撤退",
    "pause": "暂停",
    "rate": "回费速度",
    "noop": "无操作",
}

_STATUS_TO_CN: dict[str, str] = {
    "ok": "成功",
    "failed": "失败",
    "skipped": "跳过",
    "running": "执行中",
    "pending": "未执行",
}

_CLOCK_MODE_MAP: dict[str, ClockMode] = {
    "cost_bar": "cost_bar",
    "费用条": "cost_bar",
    "logic_icon": "logic_icon",
    "逻辑秒表": "logic_icon",
    "秒表": "logic_icon",
    "hybrid": "hybrid",
    "混合": "hybrid",
}

_TRUE_TOKENS = {"true", "1", "yes", "y", "是", "开", "on", "强制开"}
_FALSE_TOKENS = {"false", "0", "no", "n", "否", "关", "off", "强制关"}


def _text(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def _parse_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _parse_bool(value: Any, default: bool) -> tuple[bool, bool]:
    """Return (parsed_bool, recognized)."""
    if value is None or str(value).strip() == "":
        return default, False
    if isinstance(value, bool):
        return value, True
    if isinstance(value, (int, float)):
        return bool(value), True
    s = str(value).strip().lower()
    if s in _TRUE_TOKENS:
        return True, True
    if s in _FALSE_TOKENS:
        return False, True
    return default, False


def _parse_rate_token(value: Any) -> str | float | None:
    if isinstance(value, bool):
        return None
    s = _text(value)
    if s is None:
        return None
    if s.lower() in ("自动", "auto"):
        return "auto"
    try:
        if s.endswith("%"):
            rate = float(s[:-1])
        else:
            f = float(s)
            rate = f * 100.0 if f <= 2.0 else f
    except ValueError:
        return None
    return round(rate, 4) if 0.0 <= rate <= 1000.0 else None


def _parse_cost_rates(raw: Any) -> list[float]:
    values = raw if isinstance(raw, list) else [raw]
    out: list[float] = []
    for v in values:
        parsed = _parse_rate_token(v)
        if isinstance(parsed, float):
            out.append(parsed)
    return out or [100.0]


def _first_present(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _parse_lead_ms(
    raw: Any,
    speed: float,
    default_ms: int,
    *,
    label: str = "",
    warnings: list[str] | None = None,
) -> int:
    s = _text(raw)
    if s is None:
        return default_ms
    low = s.lower().replace(" ", "")
    tag = f"「{label}」" if label else "操作提前量"
    try:
        for unit in ("毫秒", "ms"):
            if low.endswith(unit):
                return max(0, int(round(float(low[: -len(unit)]))))
        for unit in ("秒", "s"):
            if low.endswith(unit):
                return max(0, int(round(float(low[: -len(unit)]) * 1000.0)))
        for unit in ("帧", "f"):
            if low.endswith(unit):
                frames = float(low[: -len(unit)])
                ms = max(0, int(round(frames / (30.0 * speed) * 1000.0)))
                if warnings is not None:
                    warnings.append(
                        f"设置{tag}填写了「{s}」，已按 {speed:g}X 倍速换算为 {ms}ms"
                    )
                return ms
        num = float(low)
        if num <= 20.0:
            ms = max(0, int(round(num / (30.0 * speed) * 1000.0)))
            if warnings is not None:
                warnings.append(
                    f"设置{tag}填写了裸数字「{s}」，已按 {speed:g}X 倍速换算为 {ms}ms"
                )
            return ms
        ms = max(0, int(round(num)))
        if warnings is not None:
            warnings.append(
                f"设置{tag}填写了裸数字「{s}」（未标注单位），已按 {ms}ms 导入"
            )
        return ms
    except ValueError:
        return default_ms


def _read_settings(ws: Any) -> dict[str, Any]:
    settings_col = 13
    for cell in ws[1]:
        if cell.value is not None and str(cell.value).strip() == "设置":
            settings_col = cell.column
            break

    out: dict[str, Any] = {}
    for r in range(1, ws.max_row + 1):
        key = _text(ws.cell(row=r, column=settings_col).value)
        if not key:
            continue
        vals: list[Any] = []
        for c in range(settings_col + 1, ws.max_column + 1):
            v = ws.cell(row=r, column=c).value
            if v is None or str(v).strip() == "":
                break
            vals.append(v)
        if not vals:
            out[key] = None
        elif key in ("可出现回费速度", "回费速度", "可能出现回费速度"):
            out[key] = vals
        else:
            out[key] = vals[0] if len(vals) == 1 else vals
    return out


def import_waa_xlsx(path: str) -> tuple[AxisDocument, list[str]]:
    """Import a legacy WAA / prts-plus `.xlsx` workbook into an `AxisDocument`."""
    warnings: list[str] = []
    wb_val = load_workbook(path, data_only=True)
    wb_raw = load_workbook(path, data_only=False)
    try:
        if "作战记录" in wb_val.sheetnames:
            ws_val = wb_val["作战记录"]
            ws_raw = wb_raw["作战记录"]
        else:
            ws_val = wb_val.active
            ws_raw = wb_raw.active
            warnings.append(f"未找到「作战记录」工作表，已改为读取活动工作表「{ws_val.title}」")

        headers: dict[str, int] = {}
        for cell in ws_val[1]:
            name = _text(cell.value)
            if name:
                headers[name] = cell.column - 1
        if "单位" not in headers and "干员" in headers:
            headers["单位"] = headers["干员"]

        raw_settings = _read_settings(ws_val)
        rows_val = list(ws_val.iter_rows(min_row=2, values_only=True))
        rows_raw = list(ws_raw.iter_rows(min_row=2, values_only=True))
    finally:
        wb_val.close()
        wb_raw.close()

    def _cell(row: tuple[Any, ...], col_name: str) -> Any:
        idx = headers.get(col_name)
        return row[idx] if idx is not None and idx < len(row) else None

    stage_code = ""
    for row in rows_val:
        val = _text(_cell(row, "关卡名"))
        if val:
            stage_code = val
            break
    if not stage_code:
        stage_code = _text(raw_settings.get("关卡代号") or raw_settings.get("关卡名")) or ""

    rate_raw = _first_present(raw_settings, "可出现回费速度", "回费速度", "可能出现回费速度")
    cost_rates = _parse_cost_rates(rate_raw)
    if any(r == 0.0 for r in cost_rates):
        warnings.append(
            "设置中含 0% 回费率，纯费用条时钟无法计帧，请使用暂停键秒表或混合主备时钟"
        )

    neg_raw = _text(raw_settings.get("局内负费"))
    neg_mode = "auto"
    if neg_raw:
        low = neg_raw.lower()
        if low in _TRUE_TOKENS:
            neg_mode = "on"
        elif low in _FALSE_TOKENS:
            neg_mode = "off"

    clock_raw = _text(raw_settings.get("时钟模式"))
    clock_mode: ClockMode = _CLOCK_MODE_MAP.get(clock_raw.lower(), "cost_bar") if clock_raw else "cost_bar"

    lead_1x = _first_present(raw_settings, "1x操作提前量", "1X操作提前量", "提前量")
    lead_2x = _first_present(raw_settings, "2x操作提前量", "2X操作提前量", "提前量")

    settings = AxisSettings(
        cost_rates=cost_rates,
        negative_cost=neg_mode,  # type: ignore[arg-type]
        clock_mode=clock_mode,
        default_2x=_parse_bool(raw_settings.get("默认2倍速"), False)[0],
        start_pause=_parse_bool(raw_settings.get("开始前暂停"), False)[0],
        end_pause=_parse_bool(raw_settings.get("结束后暂停"), True)[0],
        pause_on_mark=_parse_bool(raw_settings.get("打轴时暂停"), True)[0],
        blind_step=_parse_bool(raw_settings.get("低回费盲步进"), False)[0],
        lead_ms=LeadMsConfig(
            x1=_parse_lead_ms(lead_1x, 1.0, 133, label="1x操作提前量", warnings=warnings),
            x2=_parse_lead_ms(lead_2x, 2.0, 83, label="2x操作提前量", warnings=warnings),
        ),
    )

    alias_map: dict[str, str] = {}
    for row in rows_val:
        alias = _text(_cell(row, "简称"))
        unit = _text(_cell(row, "单位"))
        if alias and unit:
            alias_map[alias] = unit

    actions: list[AxisAction] = []
    for offset, row_val in enumerate(rows_val):
        row_idx = offset + 2
        row_raw = rows_raw[offset] if offset < len(rows_raw) else row_val
        if all(_cell(row_val, k) in (None, "") for k in ("操作", "帧号1", "帧号2", "帧号", "备注")):
            continue

        kind_text = _text(_cell(row_val, "操作")) or "无操作"
        kind = _KIND_TO_EN.get(kind_text.lower()) or _KIND_TO_EN.get(kind_text)
        if kind is None:
            warnings.append(f"第 {row_idx} 行无法识别操作类型「{kind_text}」，已跳过")
            continue

        frame1 = _parse_int(_cell(row_val, "帧号1"))
        if frame1 is None:
            frame1 = _parse_int(_cell(row_val, "帧号"))
        frame2 = _parse_int(_cell(row_val, "帧号2"))
        if frame1 is None:
            if kind == "noop":
                frame1 = 0
            else:
                warnings.append(f"第 {row_idx} 行缺少有效帧号，已跳过")
                continue
        if frame1 < 0:
            warnings.append(f"第 {row_idx} 行帧号为负数 ({frame1})，已跳过")
            continue
        if frame2 is not None and frame2 < frame1:
            warnings.append(f"第 {row_idx} 行帧号2 ({frame2}) < 帧号1 ({frame1})，已按单帧导入")
            frame2 = None

        enabled_raw = _cell(row_raw, "是否运行")
        enabled_val = _cell(row_val, "是否运行")
        if isinstance(enabled_raw, str) and enabled_raw.strip().startswith("="):
            cached_bool, recognized = _parse_bool(enabled_val, True)
            enabled = cached_bool if recognized else True
            warnings.append(
                f"第 {row_idx} 行「是否运行」含 Excel 公式 `{enabled_raw.strip()}`，"
                f"已按 enabled={enabled} 导入；请手动改写为 when 条件或使用 AI 转换"
            )
        else:
            enabled = _parse_bool(enabled_val, True)[0]

        unit = _text(_cell(row_val, "单位"))
        if unit and unit in alias_map:
            unit = alias_map[unit]
        alias = _text(_cell(row_val, "简称"))
        pos = _text(_cell(row_val, "坐标"))
        note = _text(_cell(row_val, "备注")) or ""

        dir_raw = _text(_cell(row_val, "朝向"))
        direction = parse_direction(dir_raw)
        if dir_raw and direction is None:
            warnings.append(f"第 {row_idx} 行朝向「{dir_raw}」无法识别，已置空")

        if kind == "deploy":
            missing_fields: list[str] = []
            if not unit:
                missing_fields.append("单位")
            if not pos:
                missing_fields.append("坐标")
            if direction is None:
                missing_fields.append("朝向")
            if missing_fields:
                warnings.append(
                    f"第 {row_idx} 行部署缺少{'/'.join(missing_fields)}，已保留该动作请补充完善"
                )

        rate_mode = None
        rate_percent = None
        if kind == "rate":
            parsed_rate = _parse_rate_token(_cell(row_val, "单位"))
            if parsed_rate is None:
                warnings.append(f"第 {row_idx} 行回费速度值无法识别，已跳过")
                continue
            unit = None
            if parsed_rate == "auto":
                rate_mode = "auto"
            else:
                rate_mode = "manual"
                rate_percent = float(parsed_rate)

        actions.append(
            AxisAction(
                frame=frame1,
                frame_end=frame2,
                kind=kind,
                unit=unit,
                alias=alias,
                pos=pos,
                dir=direction,
                enabled=enabled,
                rate_mode=rate_mode,  # type: ignore[arg-type]
                rate_percent=rate_percent,
                note=note,
            )
        )

    doc = AxisDocument(
        meta=AxisMeta(
            name=os.path.splitext(os.path.basename(path))[0],
            stage_code=stage_code,
        ),
        settings=settings,
        actions=actions,
    )
    doc.ensure_unique_ids()
    return doc, warnings


def export_report_xlsx(
    doc: AxisDocument,
    results: dict[str, ActionRuntimeResult],
    out_path: str,
) -> str:
    """Export a clean two-sheet battle report (`作战记录` + `运行摘要`) via openpyxl."""
    wb = Workbook()
    ws_rec = wb.active
    ws_rec.title = "作战记录"

    headers = ["序号", "动作ID", "目标帧", "实际帧", "操作", "单位", "坐标", "朝向", "简称", "状态", "备注"]
    ws_rec.append(headers)
    header_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    header_font = Font(bold=True)
    for cell in ws_rec[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
    ws_rec.freeze_panes = "A2"

    counts = {"ok": 0, "failed": 0, "skipped": 0, "pending": 0}
    for idx, action in enumerate(doc.actions, start=1):
        res = results.get(action.id)
        status = res.status if res is not None else "pending"
        counts[status if status in counts else "pending"] += 1

        unit_disp = action.unit or ""
        if action.kind == "rate":
            unit_disp = "自动" if action.rate_mode == "auto" else (
                f"{action.rate_percent:g}%" if action.rate_percent is not None else ""
            )

        notes = [n for n in (action.note.strip(), res.note.strip() if res else "") if n]
        ws_rec.append(
            [
                idx,
                action.id,
                action.frame_text,
                res.actual_frame if res is not None else None,
                _KIND_TO_CN.get(action.kind, action.kind),
                unit_disp,
                action.pos or "",
                DIR_EN_TO_CN.get(action.dir, "") if action.dir else "",
                action.alias or "",
                _STATUS_TO_CN.get(status, status),
                " | ".join(notes),
            ]
        )

    ws_sum = wb.create_sheet("运行摘要")
    ws_sum.append(["项目", "内容"])
    for cell in ws_sum[1]:
        cell.fill = header_fill
        cell.font = header_font
    summary_rows = [
        ("轴名称", doc.meta.name),
        ("关卡代号", doc.meta.stage_code),
        ("作者", doc.meta.author),
        ("导出时间", datetime.now().astimezone().isoformat(timespec="seconds")),
        ("总动作数", len(doc.actions)),
        ("成功", counts["ok"]),
        ("失败", counts["failed"]),
        ("跳过", counts["skipped"]),
        ("未执行", counts["pending"]),
    ]
    for row in summary_rows:
        ws_sum.append(list(row))

    target = os.path.abspath(out_path)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=parent or ".", prefix=".waa_report_", suffix=".xlsx", delete=False
        ) as tmp:
            tmp_path = tmp.name
        wb.save(tmp_path)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    finally:
        wb.close()
    return target
