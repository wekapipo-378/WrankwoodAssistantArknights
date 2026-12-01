"""WAA v2 perception layer: HUD, deployment cards, persistent OCR, stage & map projection."""

from .card_detector import (
    CardDetector,
    find_operator_flags,
    operator_cards,
    rightmost_card_center,
    rightmost_card_info,
    to_frame_ratio,
)
from .hud_detector import (
    PAUSE_ICON_ROI_REF,
    SPEED_ROI_REF,
    HudDetector,
    IconState,
    PauseIconDetector,
    SpeedIconDetector,
    SpeedState,
    crop_pause_roi,
    crop_speed_roi,
    read_speed_roi_geom,
)
from .map_projector import (
    CALIBRATED_ASPECT,
    MapProjector,
    clear_map_cache,
    convert_position,
    load_map_by_code,
    transform_map_to_view,
)
from .ocr_service import (
    OcrService,
    crop_hud_left,
    crop_hud_right,
    ocr_text_boxes,
    parse_hud_lines,
)
from .stage_detector import (
    StageDetector,
    find_start_button,
    hud_begin_score,
    is_start_screen,
    start_screen_score,
)

__all__ = [
    "CALIBRATED_ASPECT",
    "PAUSE_ICON_ROI_REF",
    "SPEED_ROI_REF",
    "CardDetector",
    "HudDetector",
    "IconState",
    "MapProjector",
    "OcrService",
    "PauseIconDetector",
    "SpeedIconDetector",
    "SpeedState",
    "StageDetector",
    "clear_map_cache",
    "convert_position",
    "crop_hud_left",
    "crop_hud_right",
    "crop_pause_roi",
    "crop_speed_roi",
    "find_operator_flags",
    "find_start_button",
    "hud_begin_score",
    "is_start_screen",
    "load_map_by_code",
    "ocr_text_boxes",
    "operator_cards",
    "parse_hud_lines",
    "read_speed_roi_geom",
    "rightmost_card_center",
    "rightmost_card_info",
    "start_screen_score",
    "to_frame_ratio",
    "transform_map_to_view",
]
