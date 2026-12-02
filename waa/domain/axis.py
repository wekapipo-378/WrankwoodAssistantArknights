"""Axis document models (JSON-first single source of truth).

Zero Win32 / OpenCV / filesystem IO dependencies.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ActionKind = Literal["deploy", "skill", "retreat", "pause", "rate", "noop"]
Direction = Literal["up", "down", "left", "right"]
ClockMode = Literal["cost_bar", "logic_icon", "hybrid"]

DIR_CN_TO_EN: dict[str, Direction] = {
    "上": "up",
    "下": "down",
    "左": "left",
    "右": "right",
}

DIR_EN_TO_CN: dict[Direction, str] = {
    "up": "上",
    "down": "下",
    "left": "左",
    "right": "右",
}

_VALID_EN_DIRS: dict[str, Direction] = {
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
}


def parse_direction(value: str | None) -> Direction | None:
    """Parse Chinese or English direction text into canonical Direction, or None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text in DIR_CN_TO_EN:
        return DIR_CN_TO_EN[text]
    return _VALID_EN_DIRS.get(text.lower())


def _new_action_id() -> str:
    return f"act_{uuid.uuid4().hex[:8]}"


class EntryPauseConfig(BaseModel):
    """进图开局暂停：只有 speed（倍速键跳亮 = 开局帧 S）一种触发方式。"""

    enabled: bool = False
    trigger: Literal["speed"] = "speed"

    @field_validator("trigger", mode="before")
    @classmethod
    def _legacy_trigger_to_speed(cls, v: Any) -> Any:
        # 旧轴文件里的 bar / cap / predict 已删除，读进来一律当成 speed；
        # 旧字段 delay_s / fallback_cap 由 pydantic 默认忽略。
        if v in ("bar", "cap", "predict"):
            return "speed"
        return v


class LeadMsConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    x1: int = Field(default=133, alias="1x")
    x2: int = Field(default=83, alias="2x")


class AxisSettings(BaseModel):
    cost_rates: list[float] = Field(default_factory=lambda: [100.0])
    negative_cost: Literal["auto", "on", "off"] = "auto"
    clock_mode: ClockMode = "cost_bar"
    default_2x: bool = False
    start_pause: bool = False
    end_pause: bool = True
    pause_on_mark: bool = True
    blind_step: bool = False
    lead_ms: LeadMsConfig = Field(default_factory=LeadMsConfig)
    entry_pause: EntryPauseConfig = Field(default_factory=EntryPauseConfig)


class AxisMeta(BaseModel):
    name: str = ""
    stage_code: str = ""
    author: str = ""
    updated_at: str = ""


class AxisAction(BaseModel):
    id: str = Field(default_factory=_new_action_id)
    frame: int = Field(ge=0)
    frame_end: int | None = None
    kind: ActionKind
    unit: str | None = None
    alias: str | None = None
    pos: str | None = None
    dir: Direction | None = None
    enabled: bool = True
    when: str | None = None
    rate_mode: Literal["auto", "manual"] | None = None
    rate_percent: float | None = None
    note: str = ""

    @field_validator("id", mode="before")
    @classmethod
    def _ensure_non_empty_id(cls, value: Any) -> Any:
        if value is None:
            return _new_action_id()
        if isinstance(value, str) and not value.strip():
            return _new_action_id()
        return value

    @field_validator("dir", mode="before")
    @classmethod
    def _normalize_dir(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            parsed = parse_direction(text)
            if parsed is not None:
                return parsed
        return value

    @field_validator("note", mode="before")
    @classmethod
    def _normalize_note(cls, value: Any) -> Any:
        if value is None:
            return ""
        return value

    @model_validator(mode="after")
    def _validate_frame_range(self) -> AxisAction:
        if self.frame_end is not None and self.frame_end < self.frame:
            raise ValueError(
                f"frame_end ({self.frame_end}) must be >= frame ({self.frame})"
            )
        return self

    @property
    def end_frame(self) -> int:
        return self.frame_end if self.frame_end is not None else self.frame

    @property
    def frame_text(self) -> str:
        if self.frame_end is not None and self.frame_end != self.frame:
            return f"{self.frame}~{self.frame_end}"
        return str(self.frame)


class AxisDocument(BaseModel):
    schema_version: Literal[1] = 1
    meta: AxisMeta = Field(default_factory=AxisMeta)
    settings: AxisSettings = Field(default_factory=AxisSettings)
    actions: list[AxisAction] = Field(default_factory=list)

    def referenced_units(self) -> list[str]:
        """Return deduplicated non-empty unit names in order of first appearance."""
        seen: set[str] = set()
        units: list[str] = []
        for action in self.actions:
            if action.unit is None:
                continue
            name = action.unit.strip()
            if name and name not in seen:
                seen.add(name)
                units.append(name)
        return units

    def ensure_unique_ids(self) -> None:
        """Ensure every action has a non-empty unique id, mutating duplicates in place."""
        seen: set[str] = set()
        for action in self.actions:
            aid = action.id.strip() if action.id else ""
            if not aid or aid in seen:
                aid = _new_action_id()
                while aid in seen:
                    aid = _new_action_id()
                action.id = aid
            seen.add(aid)


@dataclass(frozen=True)
class RateEvent:
    frame: int
    rate_percent: float | None
    action_id: str | None = None
