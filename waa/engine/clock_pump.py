"""Real-time capture discovery, Channel-A tick pump, clock management, and low-rate perception."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import cv2

from waa.clock import RESET_AFTER_OUT_OF_BATTLE_S, EntryPause, FrameClock, create_clock
from waa.domain.axis import AxisDocument, ClockMode, EntryPauseConfig
from waa.domain.geometry import ViewportGeometry
from waa.domain.state import ClockSnapshot, FramePacket, RoiTick
from waa.perception import HudDetector, OcrService, StageDetector
from waa.platform import CaptureBus, find_game_window
from waa.platform.timing import HighResTimer, wait_until

from .event_bus import EventBus
from .state_store import BattleStateStore

logger = logging.getLogger("waa.engine.clock_pump")

PREVIEW_RATES: list[float] = [50.0, 100.0, 110.0]
WINDOW_POLL_INTERVAL_S: float = 1.5
STAGE_POLL_INTERVAL_S: float = 0.5
OCR_POLL_INTERVAL_S: float = 0.4
VALID_CLOCK_MODES: tuple[ClockMode, ...] = ("cost_bar", "logic_icon", "hybrid")


def with_frame_offset(snap: ClockSnapshot, offset: int) -> ClockSnapshot:
    """Return a copy of ``snap`` shifted by ``offset`` frames (clamped at 0)."""
    return snap if offset == 0 else replace(snap, frame=max(0, int(snap.frame) + int(offset)))


def format_frame_time(frame: int) -> str:
    """Format logical frame (30 fps) as `mm:ss:ff`."""
    total_sec, ff = divmod(max(0, int(frame)), 30)
    mm, ss = divmod(total_sec, 60)
    return f"{mm:02d}:{ss:02d}:{ff:02d}"


def format_cost_phase(clk: ClockSnapshot) -> str:
    if clk.phase is None or not clk.cycle_len:
        return ""
    return f"{int(clk.phase)}/{int(clk.cycle_len)}"


class ClockPump:
    """Single-bus capture lifecycle and ordered Channel-A clock/HUD consumer pump."""

    def __init__(
        self,
        *,
        state_store: BattleStateStore,
        event_bus: EventBus,
        hud_detector: HudDetector,
        stage_detector: StageDetector,
        ocr_service: OcrService,
        capture_bus: CaptureBus | None = None,
        auto_discover_window: bool = True,
        on_battle_exit: Callable[[ClockSnapshot], None] | None = None,
        on_zero_width_warn: Callable[[ClockSnapshot], None] | None = None,
        on_clock_tick: Callable[[ClockSnapshot], None] | None = None,
    ) -> None:
        self._state_store = state_store
        self._event_bus = event_bus
        self._hud_detector = hud_detector
        self._stage_detector = stage_detector
        self._ocr_service = ocr_service
        self._auto_discover_window = bool(auto_discover_window)

        self._on_battle_exit = on_battle_exit
        self._on_zero_width_warn = on_zero_width_warn
        self._on_clock_tick = on_clock_tick

        self._lock = threading.RLock()
        self._clock_lock = threading.RLock()

        self._capture_bus: CaptureBus | None = capture_bus
        self._owns_capture_bus: bool = capture_bus is None
        self._hwnd: int = int(capture_bus.hwnd) if capture_bus is not None else 0
        self._game_window_found: bool = capture_bus is not None
        self._tick_queue: queue.Queue[RoiTick] | None = (
            capture_bus.subscribe_ticks(maxsize=256) if capture_bus is not None else None
        )

        self._clock_mode: ClockMode = "cost_bar"
        self._clock: FrameClock = create_clock(
            "cost_bar", rate_percent=100.0, rate_candidates=list(PREVIEW_RATES), require_hud=True
        )
        self._clock.arm(0)
        self._frame_offset: int = 0
        self._entry_pause: EntryPause | None = None
        self._entry_pause_on_pause: Callable[[], None] | None = None
        self._entry_pause_cancel: threading.Event = threading.Event()
        self._entry_pause_timer_armed_for: EntryPause | None = None
        self._last_speed_white: bool = False

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._start_screen: bool = False
        self._last_stage_poll_mono: float = 0.0
        self._last_ocr_poll_mono: float = 0.0
        self._last_ocr_seq: int = 0
        self._last_window_poll_mono: float = 0.0
        self._was_in_battle: bool = False
        self._battle_exit_emitted: bool = False
        self._last_warn: str = ""

    # ---- Properties & Accessors ----
    @property
    def capture_bus(self) -> CaptureBus | None:
        with self._lock:
            return self._capture_bus

    @property
    def hwnd(self) -> int:
        with self._lock:
            return self._hwnd

    @property
    def game_window_found(self) -> bool:
        with self._lock:
            return self._game_window_found

    @property
    def clock(self) -> FrameClock:
        with self._clock_lock:
            return self._clock

    @property
    def clock_mode(self) -> ClockMode:
        with self._clock_lock:
            return self._clock_mode

    @property
    def frame_offset(self) -> int:
        with self._clock_lock:
            return self._frame_offset

    @property
    def entry_pause(self) -> EntryPause | None:
        return self._entry_pause

    @property
    def last_speed_white(self) -> bool:
        return self._last_speed_white

    def clock_snapshot(self) -> ClockSnapshot:
        with self._clock_lock:
            return with_frame_offset(self._clock.snapshot(), self._frame_offset)

    def advance_blind(self, frames: int = 1) -> int:
        """Advance the active clock blindly by ``frames`` and immediately sync ``state_store``."""
        with self._clock_lock:
            self._clock.advance_blind(frames)
            adjusted = with_frame_offset(self._clock.snapshot(), self._frame_offset)
        self._state_store.update_tick(self._state_store.hud(), adjusted)
        return int(adjusted.frame)

    def get_frame_dict(self) -> dict[str, Any]:
        clk = self._state_store.clock()
        hud = self._state_store.hud()
        return {
            "frame": int(clk.frame),
            "uncertainty": int(clk.uncertainty),
            "time_text": format_frame_time(clk.frame),
            "cost_phase": format_cost_phase(clk),
            "in_battle": bool(clk.in_battle),
            "running": clk.running if clk.running is not None else hud.running,
            "speed_m": float(clk.speed_m),
            "bullet": bool(clk.bullet),
            "source": str(clk.source),
        }

    def latest_packet(self) -> FramePacket | None:
        bus = self.capture_bus
        return bus.latest() if bus is not None else None

    def latest_frame(self) -> Any:
        pkt = self.latest_packet()
        return pkt.bgr if pkt is not None else None

    def latest_geom(self) -> ViewportGeometry | None:
        pkt = self.latest_packet()
        return pkt.geom if pkt is not None else None

    def get_preview_jpeg(self) -> bytes | None:
        frame = self.latest_frame()
        if frame is None or getattr(frame, "size", 0) == 0:
            return None
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        return buf.tobytes() if ok else None

    def crop_latest_frame(self, x: int, y: int, w: int, h: int) -> Any:
        frame = self.latest_frame()
        if frame is None or getattr(frame, "size", 0) == 0:
            raise RuntimeError("当前没有可用游戏画面，无法截取干员头像模板")
        fh, fw = int(frame.shape[0]), int(frame.shape[1])
        x0, y0 = max(0, min(fw - 1, int(x))), max(0, min(fh - 1, int(y)))
        x1 = max(x0 + 1, min(fw, x0 + max(1, int(w))))
        y1 = max(y0 + 1, min(fh, y0 + max(1, int(h))))
        return frame[y0:y1, x0:x1]

    def set_clock_tick_callback(self, cb: Callable[[ClockSnapshot], None] | None) -> None:
        with self._lock:
            self._on_clock_tick = cb

    def _spawn_entry_pause_callback(self, cb: Callable[[], None] | None) -> None:
        if cb is None:
            return

        def _fire() -> None:
            try:
                cb()
            except Exception:
                logger.exception("Async EntryPause on_pause callback failed")

        threading.Thread(target=_fire, name="waa-entry-pause-fire", daemon=True).start()

    def _arm_entry_pause_timer(
        self,
        ep: EntryPause,
        deadline: float,
        on_pause: Callable[[], None] | None,
        cancel_ev: threading.Event,
    ) -> None:
        def _timer_worker() -> None:
            try:
                target = float(deadline) - 0.0015
                with HighResTimer(1):
                    while (
                        not cancel_ev.is_set()
                        and not self._stop_event.is_set()
                        and not ep.pressed
                        and not ep.done
                    ):
                        rem = target - time.perf_counter()
                        if rem <= 0.025:
                            break
                        cancel_ev.wait(timeout=min(0.02, rem - 0.02))
                    if (
                        cancel_ev.is_set()
                        or self._stop_event.is_set()
                        or ep.pressed
                        or ep.done
                    ):
                        return
                    wait_until(target)
                if (
                    cancel_ev.is_set()
                    or self._stop_event.is_set()
                    or ep.pressed
                    or ep.done
                ):
                    return
                if ep.note_external_press(time.perf_counter(), why="predict/timer"):
                    if on_pause is not None:
                        on_pause()
            except Exception:
                logger.exception("EntryPause precision timer failed")

        threading.Thread(target=_timer_worker, name="waa-entry-pause-timer", daemon=True).start()

    def set_entry_pause(
        self,
        cfg: EntryPause | EntryPauseConfig | None,
        *,
        on_pause: Callable[[], None] | None = None,
    ) -> None:
        self._entry_pause_cancel.set()
        self._entry_pause_cancel = threading.Event()
        self._entry_pause_timer_armed_for = None

        if cfg is None:
            self._entry_pause = None
            self._entry_pause_on_pause = None
        elif isinstance(cfg, EntryPause):
            raw_cb = on_pause if on_pause is not None else getattr(cfg, "_on_pause", None)
            self._entry_pause_on_pause = raw_cb
            if getattr(cfg, "_on_pause", None) is not None:
                orig_cb = cfg._on_pause
                cfg._on_pause = lambda fn=orig_cb: self._spawn_entry_pause_callback(fn)
            self._entry_pause = cfg
        elif cfg.enabled and not self._state_store.clock().in_battle:
            self._entry_pause_on_pause = on_pause
            async_cb = (
                (lambda fn=on_pause: self._spawn_entry_pause_callback(fn))
                if on_pause is not None
                else None
            )
            self._entry_pause = EntryPause(
                trigger=cfg.trigger,
                delay_s=cfg.delay_s,
                fallback_cap=cfg.fallback_cap,
                on_pause=async_cb,
            )
        else:
            self._entry_pause = None
            self._entry_pause_on_pause = None

    # ---- Clock Configuration & Calibration ----
    def switch_clock(
        self,
        mode: ClockMode,
        doc: AxisDocument | None = None,
        *,
        preserve_frame: bool = True,
        arm_frame: int | None = None,
        reset_offset: bool = False,
    ) -> ClockSnapshot:
        if mode not in VALID_CLOCK_MODES:
            raise ValueError(f"不支持的时钟模式：{mode!r}")

        with self._clock_lock:
            if reset_offset:
                self._frame_offset = 0
            prev_raw = int(self._clock.snapshot().frame)
            target_raw = (
                max(0, int(arm_frame))
                if arm_frame is not None
                else (prev_raw if preserve_frame else 0)
            )
            if doc is not None:
                rates = [float(r) for r in doc.settings.cost_rates if float(r) >= 0.0]
                base_rate = rates[0] if rates else 100.0
                candidates = rates or [100.0]
                neg = doc.settings.negative_cost
                neg_override = True if neg == "on" else (False if neg == "off" else None)
                neg_declared = neg != "off"
            else:
                base_rate, candidates = 100.0, list(PREVIEW_RATES)
                neg_override, neg_declared = None, True

            new_clock = create_clock(
                mode,
                rate_percent=base_rate,
                rate_candidates=candidates,
                neg_override=neg_override,
                neg_declared=neg_declared,
                require_hud=True,
            )
            new_clock.arm(target_raw)
            self._clock = new_clock
            self._clock_mode = mode
            adjusted = with_frame_offset(new_clock.snapshot(), self._frame_offset)

        self._state_store.update_tick(self._state_store.hud(), adjusted)
        return adjusted

    def calibrate(
        self,
        frame: int | None = None,
        offset: int | None = None,
        mode: str | None = None,
        *,
        doc: AxisDocument | None = None,
        allow_mode_switch: bool = True,
    ) -> ClockSnapshot:
        if mode is not None:
            m = str(mode).strip().lower()
            if m not in VALID_CLOCK_MODES:
                raise ValueError(f"不支持的时钟模式：{mode!r}")
            if not allow_mode_switch:
                raise RuntimeError("轴正在运行，请先停止后再切换时钟模式")
            self.switch_clock(m, doc, preserve_frame=True)  # type: ignore[arg-type]

        with self._clock_lock:
            raw_snap = self._clock.snapshot()
            if offset is not None:
                self._frame_offset = int(offset)
            if frame is not None:
                self._frame_offset = int(frame) - int(raw_snap.frame)
            adjusted = with_frame_offset(raw_snap, self._frame_offset)
            cur_offset, cur_mode = self._frame_offset, self._clock_mode

        self._state_store.update_tick(self._state_store.hud(), adjusted)
        self._event_bus.publish(
            "clock_calibrated", frame=adjusted.frame, offset=cur_offset, mode=cur_mode
        )
        return adjusted

    # ---- Background Lifecycle & Window Discovery ----
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._pump_loop, name="waa-clock-pump", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._entry_pause_cancel.set()
        self._stop_event.set()
        with self._lock:
            t, self._thread = self._thread, None
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=2.0)
        self._detach_capture_bus(stop_if_owned=True)

    def _try_attach_window(self) -> None:
        if not self._auto_discover_window or self._capture_bus is not None:
            return
        now = time.monotonic()
        if (now - self._last_window_poll_mono) < WINDOW_POLL_INTERVAL_S:
            return
        self._last_window_poll_mono = now
        try:
            hwnd = find_game_window()
        except Exception:
            hwnd = None
        if not hwnd:
            with self._lock:
                self._game_window_found = False
            return

        bus = CaptureBus(hwnd)
        try:
            bus.start(timeout=2.5)
        except Exception as exc:
            logger.debug("Failed to start CaptureBus for hwnd=%s: %r", hwnd, exc)
            try:
                bus.stop(timeout=0.5)
            except Exception:
                pass
            return

        q = bus.subscribe_ticks(maxsize=256)
        with self._lock:
            self._capture_bus = bus
            self._owns_capture_bus = True
            self._hwnd = int(hwnd)
            self._tick_queue = q
            self._game_window_found = True
        self._event_bus.publish("window_attached", hwnd=int(hwnd))
        logger.info("Attached CaptureBus to game window hwnd=%s", hwnd)

    def _detach_capture_bus(self, *, stop_if_owned: bool) -> None:
        with self._lock:
            bus, q, owns = self._capture_bus, self._tick_queue, self._owns_capture_bus
            self._capture_bus = None
            self._tick_queue = None
            self._hwnd = 0
            self._game_window_found = False
        if bus is not None:
            if q is not None:
                bus.unsubscribe_ticks(q)
            if stop_if_owned and owns:
                try:
                    bus.stop(timeout=1.0)
                except Exception:
                    logger.debug("CaptureBus stop failed", exc_info=True)

    # ---- Pump Thread & Tick Processing ----
    def _process_tick(self, tick: RoiTick) -> None:
        bus = self.capture_bus
        pkt = bus.latest() if bus is not None else None
        now = time.monotonic()

        with self._clock_lock:
            cur_in_battle = self._clock.snapshot().in_battle
        if (
            not cur_in_battle
            and pkt is not None
            and pkt.bgr is not None
            and (now - self._last_stage_poll_mono) >= STAGE_POLL_INTERVAL_S
        ):
            self._last_stage_poll_mono = now
            try:
                self._start_screen = self._stage_detector.is_start_screen(pkt.bgr)
            except Exception:
                self._start_screen = False
        elif cur_in_battle:
            self._start_screen = False

        self._last_speed_white = bool(tick.speed_white)
        hud = self._hud_detector.detect_tick(tick, start_screen=self._start_screen)
        entry_pause = self._entry_pause
        if entry_pause is not None and not entry_pause.done:
            ev = entry_pause.on_tick(tick, hud)
            if ev is not None:
                self._event_bus.publish(
                    "entry_pause_done",
                    trigger=ev.trigger,
                    paused=ev.paused,
                    landing_frame=ev.landing_frame,
                    note=ev.note,
                )
            elif not entry_pause.done and not entry_pause.pressed:
                deadline = entry_pause.press_deadline()
                if deadline is not None and self._entry_pause_timer_armed_for is not entry_pause:
                    self._entry_pause_timer_armed_for = entry_pause
                    self._arm_entry_pause_timer(
                        entry_pause,
                        deadline,
                        self._entry_pause_on_pause,
                        self._entry_pause_cancel,
                    )

        with self._clock_lock:
            clk = with_frame_offset(self._clock.on_tick(tick, hud), self._frame_offset)
        if bus is not None:
            bus.set_in_battle(clk.in_battle)
        self._state_store.update_tick(hud, clk)

        with self._lock:
            tick_cb = self._on_clock_tick
        if tick_cb is not None:
            try:
                tick_cb(clk)
            except Exception:
                logger.debug("Clock tick callback failed", exc_info=True)

        self._check_lifecycle_alerts(clk)

        if (
            clk.in_battle
            and pkt is not None
            and pkt.bgr is not None
            and (now - self._last_ocr_poll_mono) >= OCR_POLL_INTERVAL_S
        ):
            self._last_ocr_poll_mono = now
            self._ocr_service.submit(pkt.bgr, geom=pkt.geom)

        ocr_snap = self._ocr_service.latest()
        if ocr_snap.seq > self._last_ocr_seq:
            self._last_ocr_seq = ocr_snap.seq
            self._state_store.update_ocr(ocr_snap)

    def _check_lifecycle_alerts(self, clk: ClockSnapshot) -> None:
        if clk.in_battle:
            self._was_in_battle = True
            self._battle_exit_emitted = False
        elif (
            self._was_in_battle
            and not self._battle_exit_emitted
            and clk.out_of_battle_s >= RESET_AFTER_OUT_OF_BATTLE_S
        ):
            self._battle_exit_emitted = True
            if self._on_battle_exit is not None:
                try:
                    self._on_battle_exit(clk)
                except Exception:
                    logger.debug("on_battle_exit callback failed", exc_info=True)

        warn = clk.warn or ""
        if warn and warn != self._last_warn:
            self._last_warn = warn
            self._event_bus.publish("clock_warn", warn=warn, frame=clk.frame)
            if self._on_zero_width_warn is not None:
                try:
                    self._on_zero_width_warn(clk)
                except Exception:
                    logger.debug("on_zero_width_warn callback failed", exc_info=True)
        elif not warn:
            self._last_warn = ""

    def _pump_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                bus, q, owns = self._capture_bus, self._tick_queue, self._owns_capture_bus
            if bus is None or q is None:
                self._try_attach_window()
                self._stop_event.wait(timeout=0.1)
                continue
            if bus.closed and owns:
                logger.info("Game window closed; detaching CaptureBus")
                self._detach_capture_bus(stop_if_owned=True)
                self._event_bus.publish("window_lost")
                continue
            try:
                tick = q.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                self._process_tick(tick)
            except Exception:
                logger.exception("Error processing RoiTick seq=%s", tick.seq)
