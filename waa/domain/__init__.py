"""WAA v2 pure domain layer — zero Win32 / OpenCV / IO dependencies."""

from .axis import (
    DIR_CN_TO_EN,
    DIR_EN_TO_CN,
    ActionKind,
    AxisAction,
    AxisDocument,
    AxisMeta,
    AxisSettings,
    ClockMode,
    Direction,
    EntryPauseConfig,
    LeadMsConfig,
    RateEvent,
    parse_direction,
)
from .condition import (
    ALLOWED_FUNCS,
    ALLOWED_VARS,
    LEFT_OCR_VARS,
    PRE_SELECT_VARS,
    RIGHT_OCR_VARS,
    UNIT_PANEL_VARS,
    ConditionAnalysis,
    ConditionError,
    ConditionStage,
    analyze_condition,
    evaluate_condition,
    validate_condition,
)
from .events import RuntimeEvent
from .geometry import REF_HEIGHT, REF_WIDTH, ViewportGeometry
from .state import (
    ActionRuntimeResult,
    BattleState,
    ClockSnapshot,
    DeployedUnit,
    FramePacket,
    HudSnapshot,
    OcrSnapshot,
    RoiTick,
)

__all__ = [
    # axis
    "ActionKind",
    "Direction",
    "ClockMode",
    "DIR_CN_TO_EN",
    "DIR_EN_TO_CN",
    "parse_direction",
    "EntryPauseConfig",
    "LeadMsConfig",
    "AxisSettings",
    "AxisMeta",
    "AxisAction",
    "AxisDocument",
    "RateEvent",
    # geometry
    "REF_WIDTH",
    "REF_HEIGHT",
    "ViewportGeometry",
    # state
    "RoiTick",
    "FramePacket",
    "HudSnapshot",
    "ClockSnapshot",
    "OcrSnapshot",
    "DeployedUnit",
    "ActionRuntimeResult",
    "BattleState",
    # events
    "RuntimeEvent",
    # condition
    "ConditionStage",
    "ConditionError",
    "ConditionAnalysis",
    "PRE_SELECT_VARS",
    "UNIT_PANEL_VARS",
    "ALLOWED_VARS",
    "RIGHT_OCR_VARS",
    "LEFT_OCR_VARS",
    "ALLOWED_FUNCS",
    "analyze_condition",
    "validate_condition",
    "evaluate_condition",
]
