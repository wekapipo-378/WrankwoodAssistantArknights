"""Atomic JSON persistence, human-friendly validation, and AI conversion prompt."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from waa.domain.axis import AxisDocument
from waa.domain.condition import (
    ALLOWED_FUNCS,
    PRE_SELECT_VARS,
    UNIT_PANEL_VARS,
    ConditionError,
    validate_condition,
)
from waa.paths import app_root

_FIELD_LABELS: dict[str, str] = {
    "schema_version": "架构版本",
    "meta": "元信息",
    "name": "轴名称",
    "stage_code": "关卡代号",
    "author": "作者",
    "updated_at": "更新时间",
    "settings": "轴设置",
    "cost_rates": "可出现回费速度",
    "negative_cost": "局内负费",
    "clock_mode": "时钟模式",
    "default_2x": "默认2倍速",
    "start_pause": "开始前暂停",
    "end_pause": "结束后暂停",
    "pause_on_mark": "打轴时暂停",
    "blind_step": "低回费盲步进",
    "lead_ms": "操作提前量(ms)",
    "1x": "1倍速提前量",
    "2x": "2倍速提前量",
    "x1": "1倍速提前量",
    "x2": "2倍速提前量",
    "entry_pause": "入场暂停",
    "trigger": "触发方式",
    "delay_s": "延迟秒数",
    "actions": "动作列表",
    "id": "动作ID",
    "frame": "帧号",
    "frame_end": "结束帧号",
    "kind": "操作类型",
    "unit": "单位",
    "alias": "简称",
    "pos": "坐标",
    "dir": "朝向",
    "enabled": "是否运行",
    "when": "触发条件",
    "rate_mode": "回费模式",
    "rate_percent": "回费百分比",
    "note": "备注",
}


class AxisFormatError(ValueError):
    """Raised when axis JSON cannot be parsed or fails schema validation."""

    def __init__(self, message: str, issues: list[str] | None = None) -> None:
        super().__init__(message)
        self.issues: list[str] = list(issues or [message])


def _format_loc(loc: tuple[Any, ...]) -> str:
    """Turn a Pydantic error location tuple into a readable path with Chinese hints."""
    if not loc:
        return "根节点"
    parts: list[str] = []
    action_idx: int | None = None
    last_field: str | None = None
    for i, seg in enumerate(loc):
        if isinstance(seg, int):
            if parts:
                parts[-1] = f"{parts[-1]}[{seg}]"
            else:
                parts.append(f"[{seg}]")
            if i > 0 and loc[i - 1] == "actions":
                action_idx = seg
        else:
            key = str(seg)
            parts.append(key)
            last_field = key

    path_str = ".".join(parts)
    hints: list[str] = []
    if action_idx is not None:
        hints.append(f"第 {action_idx + 1} 条动作")
    if last_field and last_field in _FIELD_LABELS and not (
        action_idx is not None and last_field == "actions"
    ):
        hints.append(_FIELD_LABELS[last_field])
    if hints:
        return f"{path_str}（{'的'.join(hints)}）"
    return path_str


def _translate_error(err: dict[str, Any]) -> str:
    err_type = str(err.get("type", ""))
    ctx = err.get("ctx") or {}
    msg = str(err.get("msg", ""))

    if err_type == "missing":
        return "缺少必填字段"
    if err_type in ("int_parsing", "int_type"):
        return "必须是整数"
    if err_type in ("float_parsing", "float_type"):
        return "必须是数字"
    if err_type in ("bool_parsing", "bool_type"):
        return "必须是布尔值（true / false）"
    if err_type == "string_type":
        return "必须是字符串"
    if err_type == "list_type":
        return "必须是数组"
    if err_type in ("dict_type", "model_type"):
        return "必须是 JSON 对象"
    if err_type == "greater_than_equal":
        return f"数值不能小于 {ctx.get('ge')}"
    if err_type == "literal_error":
        expected = ctx.get("expected", "")
        return f"取值不合法，允许值：{expected}"
    if err_type == "value_error":
        if "frame_end" in msg and "frame" in msg:
            return "结束帧 frame_end 不能小于起始帧 frame"
        return msg.removeprefix("Value error, ")
    return msg


def _format_validation_error(exc: ValidationError) -> AxisFormatError:
    issues: list[str] = []
    for err in exc.errors():
        loc_text = _format_loc(tuple(err.get("loc") or ()))
        reason = _translate_error(err)
        issues.append(f"{loc_text}：{reason}")
    header = f"轴 JSON 校验失败（共 {len(issues)} 处错误）："
    return AxisFormatError(header + "\n" + "\n".join(f"- {item}" for item in issues), issues)


def parse_axis_json(raw_text: str) -> AxisDocument:
    """Parse and validate a JSON string into an AxisDocument."""
    text = raw_text.lstrip("\ufeff").strip()
    if not text:
        raise AxisFormatError("轴 JSON 内容为空")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AxisFormatError(
            f"JSON 语法错误（第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}"
        ) from exc

    if not isinstance(data, dict):
        raise AxisFormatError("轴 JSON 顶层必须是对象（{...}）")

    try:
        doc = AxisDocument.model_validate(data)
    except ValidationError as exc:
        raise _format_validation_error(exc) from exc

    cond_issues: list[str] = []
    for idx, action in enumerate(doc.actions):
        if action.when and action.when.strip():
            try:
                validate_condition(action.when)
            except ConditionError as exc:
                cond_issues.append(f"actions[{idx}].when（第 {idx + 1} 条动作的触发条件）：{exc}")
    if cond_issues:
        header = f"轴 JSON 条件表达式不合法（共 {len(cond_issues)} 处错误）："
        raise AxisFormatError(
            header + "\n" + "\n".join(f"- {item}" for item in cond_issues),
            cond_issues,
        )

    doc.ensure_unique_ids()
    return doc


def load_axis_json(path: str) -> AxisDocument:
    """Load an AxisDocument from a UTF-8 JSON file."""
    with open(path, encoding="utf-8-sig") as fh:
        return parse_axis_json(fh.read())


def save_axis_json(doc: AxisDocument, path: str) -> None:
    """Atomically write an AxisDocument to disk as formatted UTF-8 JSON."""
    doc.ensure_unique_ids()
    doc.meta.updated_at = datetime.now().astimezone().isoformat(timespec="seconds")

    payload = doc.model_dump(mode="json", by_alias=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=parent or ".",
            prefix=".waa_axis_",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def list_axis_files(directory: str | None = None) -> list[dict[str, Any]]:
    """Scan `.json` and `.xlsx` axis files under `app_root()/axes` (or given dir)."""
    root = directory if directory is not None else os.path.join(app_root(), "axes")
    if not os.path.isdir(root):
        return []

    items: list[dict[str, Any]] = []
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.is_file():
                continue
            name = entry.name
            if name.startswith("~$") or name.startswith("."):
                continue
            stem, ext = os.path.splitext(name)
            ext_lower = ext.lower()
            if ext_lower not in (".json", ".xlsx"):
                continue
            stat = entry.stat()
            items.append(
                {
                    "path": os.path.abspath(entry.path),
                    "name": name,
                    "stem": stem,
                    "type": ext_lower.lstrip("."),
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "updated_at": datetime.fromtimestamp(stat.st_mtime)
                    .astimezone()
                    .isoformat(timespec="seconds"),
                }
            )
    items.sort(key=lambda item: (-item["mtime"], item["name"].lower()))
    return items


def build_ai_conversion_prompt() -> str:
    """Return a concise Chinese prompt template for converting raw guides/Excel to WAA v2 JSON."""
    pre_vars = ", ".join(sorted(PRE_SELECT_VARS))
    unit_vars = ", ".join(sorted(UNIT_PANEL_VARS))
    funcs = ", ".join(sorted(ALLOWED_FUNCS))

    example = {
        "schema_version": 1,
        "meta": {
            "name": "1-7_示例轴",
            "stage_code": "1-7",
            "author": "WAA",
            "updated_at": "",
        },
        "settings": {
            "cost_rates": [100.0],
            "negative_cost": "auto",
            "clock_mode": "cost_bar",
            "default_2x": True,
            "start_pause": False,
            "end_pause": True,
            "pause_on_mark": True,
            "blind_step": False,
            "lead_ms": {"1x": 133, "2x": 83},
            "entry_pause": {"enabled": False, "trigger": "bar", "delay_s": None},
        },
        "actions": [
            {
                "id": "act_0001",
                "frame": 0,
                "frame_end": None,
                "kind": "rate",
                "unit": None,
                "alias": None,
                "pos": None,
                "dir": None,
                "enabled": True,
                "when": None,
                "rate_mode": "auto",
                "rate_percent": None,
                "note": "开局自动识别回费速度",
            },
            {
                "id": "act_0002",
                "frame": 120,
                "frame_end": None,
                "kind": "deploy",
                "unit": "桃金娘",
                "alias": None,
                "pos": "D4",
                "dir": "right",
                "enabled": True,
                "when": None,
                "rate_mode": None,
                "rate_percent": None,
                "note": "下桃子",
            },
            {
                "id": "act_0003",
                "frame": 360,
                "frame_end": 390,
                "kind": "skill",
                "unit": "桃金娘",
                "alias": None,
                "pos": None,
                "dir": None,
                "enabled": True,
                "when": "cost >= 10",
                "rate_mode": None,
                "rate_percent": None,
                "note": "费用足够时开技能",
            },
        ],
    }
    example_json = json.dumps(example, ensure_ascii=False, indent=2)

    return (
        "请把下面我提供的明日方舟打轴资料（Excel 表格、文字攻略或 PRTS 轴）"
        "转换为合法的 WAA v2 JSON 轴文件。\n"
        "要求：只输出纯 JSON（不要加多余解释），严格遵守以下字段规范：\n\n"
        "1. 顶层结构：`schema_version` 固定为 `1`，包含 `meta`、`settings`、`actions`。\n"
        "2. `meta`：`name`（轴名）、`stage_code`（关卡代号，如 `1-7`）、`author`（作者）。\n"
        "3. `settings`：\n"
        "   - `cost_rates`: 本局可能出现的正常回费速度百分比数组（如 `[100.0]` 或 `[100.0, 50.0]`）\n"
        "   - `negative_cost`: `\"auto\"` | `\"on\"` | `\"off\"`\n"
        "   - `clock_mode`: `\"cost_bar\"` | `\"logic_icon\"` | `\"hybrid\"`\n"
        "   - `default_2x` / `start_pause` / `end_pause` / `pause_on_mark` / `blind_step`: 布尔值\n"
        "   - `lead_ms`: `{\"1x\": 133, \"2x\": 83}`（单位毫秒）\n"
        "   - `entry_pause`: `{\"enabled\": false, \"trigger\": \"bar\"|\"cap\"|\"predict\", \"delay_s\": null}`\n"
        "4. `actions[]` 每条动作字段：\n"
        "   - `id`: 唯一字符串（如 `\"act_0001\"`）\n"
        "   - `frame`: 起始逻辑帧（>= 0 整数，30 帧 = 1 秒）\n"
        "   - `frame_end`: 可选结束帧（整数或 `null`，若填写必须 `>= frame`）\n"
        "   - `kind`: 枚举 `\"deploy\"`（部署）| `\"skill\"`（技能）| `\"retreat\"`（撤退）| "
        "`\"pause\"`（暂停）| `\"rate\"`（回费速度）| `\"noop\"`（无操作）\n"
        "   - `unit`: 干员或装置全称（`pause`/`rate`/`noop` 填 `null`）\n"
        "   - `alias`: 简称（可选，`null`）\n"
        "   - `pos`: 地图坐标如 `\"D4\"`（`deploy` 必填，`skill`/`retreat` 可省略以沿用最近部署位置）\n"
        "   - `dir`: `\"up\"` | `\"down\"` | `\"left\"` | `\"right\"`（`deploy` 必填，其余填 `null`）\n"
        "   - `enabled`: 布尔值，默认 `true`\n"
        "   - `when`: 可选安全条件表达式字符串（替代 Excel 公式，如 `\"hp_cur < 1000 and cost >= 15\"`）\n"
        f"     - 选人前可用变量：{pre_vars}\n"
        f"     - 选人后可用变量：{unit_vars}\n"
        f"     - 允许函数：{funcs}\n"
        "   - `rate_mode`: 仅 `kind=\"rate\"` 使用，`\"auto\"` 或 `\"manual\"`\n"
        "   - `rate_percent`: 仅 `rate_mode=\"manual\"` 使用（如 `80.0` 表示 80%）\n"
        "   - `note`: 备注字符串\n\n"
        "参考示例 JSON：\n"
        "```json\n"
        f"{example_json}\n"
        "```\n\n"
        "以下是待转换的原始轴内容：\n"
    )
