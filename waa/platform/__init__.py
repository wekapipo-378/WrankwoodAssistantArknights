"""Windows platform isolation layer for WAA v2.

Only depends on standard library, Win32/WGC/OpenCV/numpy bindings, and `waa.domain`.
"""

from __future__ import annotations

from .browser import open_url_deelevated
from .capture_bus import (
    BAR_STRIP_ROI_REF,
    BAR_STRIP_SIZE,
    PAUSE_ROI_REF,
    PAUSE_ROI_SIZE,
    SIGN_ROI_REF,
    SIGN_ROI_SIZE,
    SPEED_ROI_REF,
    SPEED_ROI_SIZE,
    SPEED_WHITE_MIN,
    SPEED_WHITE_ROI_REF,
    CaptureBus,
    extract_roi_tick,
)
from .dpi import ensure_dpi_awareness, is_dpi_awareness_initialized
from .hotkey import (
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    MOD_WIN,
    GlobalHotkeyManager,
    HotkeyBackend,
    parse_hotkey,
)
from .input_listener import (
    VK_E,
    VK_ESC,
    VK_Q,
    LowLevelInputListener,
    RawInputEvent,
    filter_keyboard_event,
    filter_mouse_event,
)
from .input_win32 import (
    is_admin,
    key_down,
    key_up,
    mouse_click,
    mouse_down,
    mouse_move_abs,
    mouse_up,
    press_key,
    relaunch_as_admin,
    screen_to_abs_coords,
    set_cursor,
)
from .timing import HighResTimer, active_timer_refcount, hybrid_sleep, wait_until
from .touch import DOWN_FLAGS, UP_FLAGS, UPDATE_FLAGS, TouchDevice, build_touch_info
from .window import (
    SingleInstanceMutex,
    build_viewport_geometry,
    client_offset,
    client_rect,
    detect_content_rect,
    find_game_window,
    focus_window,
    is_foreground,
    refresh_client_origin,
    visible_window_rect,
)

__all__ = [
    # browser
    "open_url_deelevated",
    # capture_bus
    "BAR_STRIP_ROI_REF",
    "BAR_STRIP_SIZE",
    "CaptureBus",
    "PAUSE_ROI_REF",
    "PAUSE_ROI_SIZE",
    "SIGN_ROI_REF",
    "SIGN_ROI_SIZE",
    "SPEED_ROI_REF",
    "SPEED_ROI_SIZE",
    "SPEED_WHITE_MIN",
    "SPEED_WHITE_ROI_REF",
    "extract_roi_tick",
    # dpi
    "ensure_dpi_awareness",
    "is_dpi_awareness_initialized",
    # hotkey
    "GlobalHotkeyManager",
    "HotkeyBackend",
    "MOD_ALT",
    "MOD_CONTROL",
    "MOD_NOREPEAT",
    "MOD_SHIFT",
    "MOD_WIN",
    "parse_hotkey",
    # input_listener
    "LowLevelInputListener",
    "RawInputEvent",
    "VK_E",
    "VK_ESC",
    "VK_Q",
    "filter_keyboard_event",
    "filter_mouse_event",
    # input_win32
    "is_admin",
    "key_down",
    "key_up",
    "mouse_click",
    "mouse_down",
    "mouse_move_abs",
    "mouse_up",
    "press_key",
    "relaunch_as_admin",
    "screen_to_abs_coords",
    "set_cursor",
    # timing
    "HighResTimer",
    "active_timer_refcount",
    "hybrid_sleep",
    "wait_until",
    # touch
    "DOWN_FLAGS",
    "TouchDevice",
    "UP_FLAGS",
    "UPDATE_FLAGS",
    "build_touch_info",
    # window
    "SingleInstanceMutex",
    "build_viewport_geometry",
    "client_offset",
    "client_rect",
    "detect_content_rect",
    "find_game_window",
    "focus_window",
    "is_foreground",
    "refresh_client_origin",
    "visible_window_rect",
]
