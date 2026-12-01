"""Pure unit tests for WAA v2 low-level platform primitives.

All OS input injection, UAC elevation, browser launch, and hotkey registration
calls are mocked or run conflict-free so tests never emit real mouse/keyboard
events, spawn browsers, or collide with global hotkeys.
"""

from __future__ import annotations

import ctypes
import queue
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from waa.platform import browser, dpi, hotkey, input_win32, timing, touch

# ---------------------------------------------------------------------------
# dpi.py
# ---------------------------------------------------------------------------


class TestDpiAwareness:
    def teardown_method(self) -> None:
        dpi._reset_for_testing()

    def test_idempotent_single_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dpi._reset_for_testing()
        calls = 0

        def fake_apply() -> bool:
            nonlocal calls
            calls += 1
            return True

        monkeypatch.setattr(dpi, "_apply_dpi_awareness", fake_apply)
        assert dpi.is_dpi_awareness_initialized() is False
        assert dpi.ensure_dpi_awareness() is True
        assert dpi.is_dpi_awareness_initialized() is True
        assert dpi.ensure_dpi_awareness() is True
        assert dpi.ensure_dpi_awareness() is True
        assert calls == 1

    def test_fallback_chain_pmv2_to_shcore_to_legacy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dpi._reset_for_testing()
        call_order: list[str] = []

        def fake_pmv2(ctx: object) -> int:
            call_order.append("pmv2")
            return 0  # fail

        def fake_shcore(level: int) -> int:
            call_order.append(f"shcore:{level}")
            return 1  # non-zero failure

        def fake_legacy() -> int:
            call_order.append("legacy")
            return 1  # success

        fake_user32 = SimpleNamespace(
            SetProcessDpiAwarenessContext=fake_pmv2,
            SetProcessDPIAware=fake_legacy,
        )
        fake_shcore_dll = SimpleNamespace(SetProcessDpiAwareness=fake_shcore)
        fake_windll = SimpleNamespace(user32=fake_user32, shcore=fake_shcore_dll)

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

        assert dpi.ensure_dpi_awareness() is True
        assert call_order == ["pmv2", "shcore:2", "legacy"]

    def test_shcore_access_denied_counts_as_already_aware(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dpi._reset_for_testing()

        fake_user32 = SimpleNamespace(
            SetProcessDpiAwarenessContext=lambda _ctx: 0,
            SetProcessDPIAware=lambda: 0,
        )
        fake_shcore_dll = SimpleNamespace(
            SetProcessDpiAwareness=lambda _lvl: -2147024891,  # E_ACCESSDENIED
        )
        fake_windll = SimpleNamespace(user32=fake_user32, shcore=fake_shcore_dll)

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

        assert dpi.ensure_dpi_awareness() is True


# ---------------------------------------------------------------------------
# timing.py
# ---------------------------------------------------------------------------


class TestHighResTimer:
    def test_nested_refcounting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        begin_calls: list[int] = []
        end_calls: list[int] = []

        monkeypatch.setattr(
            timing,
            "_winmm_begin_period",
            lambda ms: (begin_calls.append(ms), True)[1],
        )
        monkeypatch.setattr(
            timing,
            "_winmm_end_period",
            lambda ms: (end_calls.append(ms), True)[1],
        )
        monkeypatch.setattr(timing, "_period_refcounts", {})

        assert timing.active_timer_refcount(1) == 0
        with timing.HighResTimer(1) as outer:
            assert outer.active is True
            assert timing.active_timer_refcount(1) == 1
            assert begin_calls == [1]
            assert end_calls == []

            with timing.HighResTimer(1) as inner:
                assert inner.active is True
                assert timing.active_timer_refcount(1) == 2
                assert begin_calls == [1]
                assert end_calls == []

            # Inner exited: period must still be active
            assert timing.active_timer_refcount(1) == 1
            assert end_calls == []

        assert outer.active is False
        assert timing.active_timer_refcount(1) == 0
        assert begin_calls == [1]
        assert end_calls == [1]

        # Double release is a safe no-op
        outer.release()
        assert timing.active_timer_refcount(1) == 0
        assert end_calls == [1]

    def test_distinct_periods_independent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        begin_calls: list[int] = []
        end_calls: list[int] = []
        monkeypatch.setattr(
            timing,
            "_winmm_begin_period",
            lambda ms: (begin_calls.append(ms), True)[1],
        )
        monkeypatch.setattr(
            timing,
            "_winmm_end_period",
            lambda ms: (end_calls.append(ms), True)[1],
        )
        monkeypatch.setattr(timing, "_period_refcounts", {})

        with timing.HighResTimer(1):
            with timing.HighResTimer(2):
                assert timing.active_timer_refcount(1) == 1
                assert timing.active_timer_refcount(2) == 1
            assert end_calls == [2]
            assert timing.active_timer_refcount(1) == 1
        assert begin_calls == [1, 2]
        assert end_calls == [2, 1]

    def test_invalid_period_raises(self) -> None:
        with pytest.raises(ValueError):
            timing.HighResTimer(0)
        with pytest.raises(ValueError):
            timing.HighResTimer(-5)


class TestHybridSleep:
    def test_zero_and_negative_return_immediately(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sleep_calls: list[float] = []
        monkeypatch.setattr(time, "sleep", lambda s: sleep_calls.append(s))

        timing.hybrid_sleep(0.0)
        timing.hybrid_sleep(-0.5)
        assert sleep_calls == []

    def test_yields_via_os_sleep_before_spin_tail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 100.0
        sleep_calls: list[float] = []

        def fake_perf_counter() -> float:
            nonlocal now
            # Advance slightly during spin loop
            now += 0.0005
            return now

        def fake_sleep(duration: float) -> None:
            nonlocal now
            sleep_calls.append(duration)
            now += duration

        monkeypatch.setattr(time, "perf_counter", fake_perf_counter)
        monkeypatch.setattr(time, "sleep", fake_sleep)

        timing.hybrid_sleep(0.050, spin_threshold_s=0.0025)
        assert len(sleep_calls) >= 1
        # Most of the 50ms duration was yielded to time.sleep rather than busy-spun
        assert sleep_calls[0] == pytest.approx(0.0475, abs=0.002)

    def test_real_precision_under_high_res_timer(self) -> None:
        target_s = 0.020
        with timing.HighResTimer(1):
            t0 = time.perf_counter()
            timing.hybrid_sleep(target_s, spin_threshold_s=0.0025)
            elapsed = time.perf_counter() - t0
        # Should never wake early, and should stay reasonably tight even on CI/loaded CPU
        assert elapsed >= target_s - 0.0005
        assert elapsed < 0.080


# ---------------------------------------------------------------------------
# input_win32.py
# ---------------------------------------------------------------------------


class TestInputWin32:
    def test_input_struct_sizes_match_win32_abi(self) -> None:
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            assert ctypes.sizeof(input_win32.INPUT) == 40
            assert ctypes.sizeof(input_win32.MOUSEINPUT) == 32
            assert ctypes.sizeof(input_win32.KEYBDINPUT) == 24
        else:
            assert ctypes.sizeof(input_win32.INPUT) == 28
            assert ctypes.sizeof(input_win32.MOUSEINPUT) == 24
            assert ctypes.sizeof(input_win32.KEYBDINPUT) == 16
        assert ctypes.sizeof(input_win32.HARDWAREINPUT) == 8

    def test_screen_to_abs_coords_single_monitor(self) -> None:
        assert input_win32.screen_to_abs_coords(0, 0, width=1920, height=1080) == (0, 0)
        assert input_win32.screen_to_abs_coords(1919, 1079, width=1920, height=1080) == (
            65535,
            65535,
        )
        cx, cy = input_win32.screen_to_abs_coords(960, 540, width=1920, height=1080)
        assert 32750 <= cx <= 32800
        assert 32750 <= cy <= 32810

    def test_screen_to_abs_coords_multimonitor_negative_origin(self) -> None:
        # Left monitor [-1920, 0), primary monitor [0, 1920) -> total width 3840
        assert input_win32.screen_to_abs_coords(
            -1920, 0, width=3840, height=1080, origin_x=-1920, origin_y=0
        ) == (0, 0)
        assert input_win32.screen_to_abs_coords(
            1919, 1079, width=3840, height=1080, origin_x=-1920, origin_y=0
        ) == (65535, 65535)
        # Boundary clamping for out-of-range coordinates
        assert input_win32.screen_to_abs_coords(
            -5000, 9999, width=1920, height=1080
        ) == (0, 65535)

    def test_mouse_move_abs_uses_virtual_desktop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent_inputs: list[input_win32.INPUT] = []
        metrics = {
            input_win32.SM_XVIRTUALSCREEN: -1920,
            input_win32.SM_YVIRTUALSCREEN: 0,
            input_win32.SM_CXVIRTUALSCREEN: 3840,
            input_win32.SM_CYVIRTUALSCREEN: 1080,
        }

        fake_user32 = MagicMock()
        fake_user32.GetSystemMetrics.side_effect = lambda idx: metrics[idx]

        def fake_send_input(count: int, arr: object, size: int) -> int:
            assert size == ctypes.sizeof(input_win32.INPUT)
            for i in range(count):
                sent_inputs.append(arr[i])  # type: ignore[index]
            return count

        fake_user32.SendInput.side_effect = fake_send_input
        monkeypatch.setattr(input_win32, "_get_user32", lambda: fake_user32)

        input_win32.mouse_move_abs(-1920, 1079)
        assert len(sent_inputs) == 1
        mi = sent_inputs[0].u.mi
        assert mi.dx == 0
        assert mi.dy == 65535
        assert mi.dwFlags == (
            input_win32.MOUSEEVENTF_MOVE
            | input_win32.MOUSEEVENTF_ABSOLUTE
            | input_win32.MOUSEEVENTF_VIRTUALDESK
        )

    def test_mouse_click_and_press_key_mocked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        fake_user32 = MagicMock()
        fake_user32.SetCursorPos.side_effect = lambda x, y: events.append(f"cursor:{x},{y}")
        fake_user32.MapVirtualKeyW.side_effect = lambda vk, _t: vk + 100

        def fake_send(count: int, arr: object, _size: int) -> int:
            item = arr[0]  # type: ignore[index]
            if item.type == input_win32.INPUT_MOUSE:
                events.append(f"mouse:{item.u.mi.dwFlags:#x}")
            elif item.type == input_win32.INPUT_KEYBOARD:
                events.append(
                    f"key:{item.u.ki.wVk}:{item.u.ki.wScan}:{item.u.ki.dwFlags:#x}"
                )
            return count

        fake_user32.SendInput.side_effect = fake_send
        monkeypatch.setattr(input_win32, "_get_user32", lambda: fake_user32)
        monkeypatch.setattr(input_win32, "hybrid_sleep", lambda _s: None)

        input_win32.mouse_click(100, 200)
        input_win32.press_key(0x20)

        assert events == [
            "cursor:100,200",
            f"mouse:{input_win32.MOUSEEVENTF_LEFTDOWN:#x}",
            f"mouse:{input_win32.MOUSEEVENTF_LEFTUP:#x}",
            "key:32:132:0x0",
            f"key:32:132:{input_win32.KEYEVENTF_KEYUP:#x}",
        ]

    def test_relaunch_as_admin_uses_runas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[tuple[object, ...]] = []

        def fake_shell_exec(*args: object) -> int:
            captured.append(args)
            return 42

        fake_windll = SimpleNamespace(
            shell32=SimpleNamespace(ShellExecuteW=fake_shell_exec)
        )
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

        assert input_win32.relaunch_as_admin(["--port", "8765"], cwd="C:\\temp") is True
        assert len(captured) == 1
        hwnd, verb, exe, params, cwd, show = captured[0]
        assert hwnd is None
        assert verb == "runas"
        assert exe == sys.executable
        assert params == "--port 8765"
        assert cwd == "C:\\temp"
        assert show == 1


# ---------------------------------------------------------------------------
# touch.py
# ---------------------------------------------------------------------------


class TestTouchDevice:
    def test_build_touch_info_fields(self) -> None:
        info = touch.build_touch_info(300, 400, touch.DOWN_FLAGS, pointer_id=7)
        assert info.type == touch.PT_TOUCH
        ti = info.u.touchInfo
        assert ti.pointerInfo.pointerType == touch.PT_TOUCH
        assert ti.pointerInfo.pointerId == 7
        assert ti.pointerInfo.pointerFlags == touch.DOWN_FLAGS
        assert ti.pointerInfo.ptPixelLocation.x == 300
        assert ti.pointerInfo.ptPixelLocation.y == 400
        assert (ti.rcContact.left, ti.rcContact.top, ti.rcContact.right, ti.rcContact.bottom) == (
            298,
            398,
            302,
            402,
        )
        assert ti.orientation == 90
        assert ti.pressure == 32000

    def test_touch_device_lifecycle_and_gestures_mocked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        injected: list[tuple[int, int, int]] = []
        destroyed: list[int] = []

        fake_user32 = MagicMock()
        fake_user32.CreateSyntheticPointerDevice.return_value = 999

        def fake_inject(handle: int, arr: object, count: int) -> int:
            assert handle == 999
            assert count == 1
            ti = arr[0].u.touchInfo  # type: ignore[index]
            injected.append(
                (
                    ti.pointerInfo.ptPixelLocation.x,
                    ti.pointerInfo.ptPixelLocation.y,
                    ti.pointerInfo.pointerFlags,
                )
            )
            return 1

        fake_user32.InjectSyntheticPointerInput.side_effect = fake_inject
        fake_user32.DestroySyntheticPointerDevice.side_effect = lambda h: destroyed.append(h)

        monkeypatch.setattr(touch, "_get_user32", lambda: fake_user32)
        monkeypatch.setattr(touch, "hybrid_sleep", lambda _s: None)

        with touch.TouchDevice(pointer_id=2) as dev:
            dev.tap(10, 20)
            dev.drag([(1, 2), (3, 4), (5, 6)], step_ms=10)
            with pytest.raises(ValueError):
                dev.drag([(1, 2)])

        assert destroyed == [999]
        assert injected == [
            (10, 20, touch.DOWN_FLAGS),
            (10, 20, touch.UPDATE_FLAGS),
            (10, 20, touch.UP_FLAGS),
            (1, 2, touch.DOWN_FLAGS),
            (3, 4, touch.UPDATE_FLAGS),
            (5, 6, touch.UPDATE_FLAGS),
            (5, 6, touch.UP_FLAGS),
        ]

        # Post-close injection fails cleanly
        with pytest.raises(RuntimeError):
            dev.touch_down(0, 0)


# ---------------------------------------------------------------------------
# browser.py
# ---------------------------------------------------------------------------


class TestBrowserDeelevated:
    def test_empty_url_rejected(self) -> None:
        assert browser.open_url_deelevated("") is False
        assert browser.open_url_deelevated("   ") is False

    def test_non_admin_uses_webbrowser(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened: list[str] = []
        monkeypatch.setattr(browser, "is_admin", lambda: False)
        monkeypatch.setattr(browser.webbrowser, "open", lambda u: (opened.append(u), True)[1])

        assert browser.open_url_deelevated("http://127.0.0.1:8765") is True
        assert opened == ["http://127.0.0.1:8765"]

    def test_admin_uses_explorer_without_win32com(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        popen_args: list[list[str]] = []
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(browser, "is_admin", lambda: True)
        monkeypatch.setattr(browser, "_explorer_executable", lambda: r"C:\Windows\explorer.exe")

        def fake_popen(cmd: list[str], **_kwargs: object) -> MagicMock:
            popen_args.append(cmd)
            return MagicMock()

        monkeypatch.setattr(browser.subprocess, "Popen", fake_popen)

        assert browser.open_url_deelevated("http://127.0.0.1:8765/?a=1&b=2") is True
        assert popen_args == [[r"C:\Windows\explorer.exe", "http://127.0.0.1:8765/?a=1&b=2"]]
        assert "win32com" not in sys.modules


# ---------------------------------------------------------------------------
# hotkey.py
# ---------------------------------------------------------------------------


class _FakeHotkeyBackend:
    """In-memory deterministic HotkeyBackend for testing GlobalHotkeyManager."""

    def __init__(self) -> None:
        self.messages: queue.Queue[tuple[int, int] | None] = queue.Queue()
        self.registered: dict[int, tuple[int, int]] = {}
        self.unregistered: list[int] = []
        self.fail_vks: set[int] = set()
        self.queue_ensured = False

    def get_current_thread_id(self) -> int:
        return 4242

    def ensure_message_queue(self) -> None:
        self.queue_ensured = True

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        if vk in self.fail_vks:
            return False
        self.registered[hotkey_id] = (modifiers, vk)
        return True

    def unregister_hotkey(self, hotkey_id: int) -> bool:
        self.registered.pop(hotkey_id, None)
        self.unregistered.append(hotkey_id)
        return True

    def get_message(self) -> tuple[int, int] | None:
        item = self.messages.get()
        if item is None:
            return None
        msg, wparam = item
        if msg == hotkey.WM_QUIT:
            return None
        return msg, wparam

    def post_thread_message(self, thread_id: int, msg: int) -> bool:
        assert thread_id == 4242
        self.messages.put((msg, 0))
        return True

    def emit_hotkey(self, hotkey_id: int) -> None:
        self.messages.put((hotkey.WM_HOTKEY, hotkey_id))


class TestGlobalHotkeyManager:
    def test_parse_hotkey_specs(self) -> None:
        assert hotkey.parse_hotkey("F5") == (hotkey.MOD_NOREPEAT, 0x74)
        assert hotkey.parse_hotkey("F6", no_repeat=False) == (0, 0x75)
        assert hotkey.parse_hotkey("Ctrl+Shift+S") == (
            hotkey.MOD_NOREPEAT | hotkey.MOD_CONTROL | hotkey.MOD_SHIFT,
            ord("S"),
        )
        assert hotkey.parse_hotkey("alt+esc") == (
            hotkey.MOD_NOREPEAT | hotkey.MOD_ALT,
            0x1B,
        )
        with pytest.raises(ValueError):
            hotkey.parse_hotkey("")
        with pytest.raises(ValueError):
            hotkey.parse_hotkey("Hyper+F5")
        with pytest.raises(ValueError):
            hotkey.parse_hotkey("Ctrl+UNKNOWNKEY")

    def test_lifecycle_dispatch_exception_isolation_and_dynamic_register(self) -> None:
        backend = _FakeHotkeyBackend()
        mgr = hotkey.GlobalHotkeyManager(backend=backend)

        fired: list[str] = []
        done_event = threading.Event()

        def on_f5() -> None:
            fired.append("F5")
            raise RuntimeError("boom in callback")

        def on_f6() -> None:
            fired.append("F6")
            done_event.set()

        id_f5 = mgr.register("F5", on_f5)
        id_f6 = mgr.register("F6", on_f6)
        assert id_f5 is not None and id_f6 is not None

        status = mgr.start()
        assert backend.queue_ensured is True
        assert status == {id_f5: True, id_f6: True}
        assert mgr.running is True

        # Trigger crashing callback first, then valid callback: loop must survive!
        backend.emit_hotkey(id_f5)
        backend.emit_hotkey(id_f6)
        assert done_event.wait(timeout=2.0) is True
        assert fired == ["F5", "F6"]

        # Dynamic registration while running
        dyn_event = threading.Event()
        id_dyn = mgr.register("Ctrl+Shift+S", lambda: (fired.append("CSS"), dyn_event.set())[1])
        assert id_dyn is not None
        assert id_dyn in backend.registered

        backend.emit_hotkey(id_dyn)
        assert dyn_event.wait(timeout=2.0) is True
        assert fired == ["F5", "F6", "CSS"]

        # Dynamic unregistration
        assert mgr.unregister(id_dyn) is True
        assert id_dyn not in backend.registered

        # Graceful stop unregisters remaining active hotkeys via WM_QUIT
        mgr.stop()
        assert mgr.running is False
        assert backend.registered == {}
        assert set(backend.unregistered) >= {id_f5, id_f6, id_dyn}

    @pytest.mark.skipif(sys.platform != "win32", reason="Win32 message loop test")
    def test_real_win32_loop_start_and_stop_conflict_free(self) -> None:
        # 0 registered hotkeys -> exercises real Win32 PeekMessageW / GetMessageW /
        # PostThreadMessageW(WM_QUIT) without colliding with any global OS hotkey.
        mgr = hotkey.GlobalHotkeyManager()
        assert mgr.start() == {}
        assert mgr.running is True
        mgr.stop(timeout=2.0)
        assert mgr.running is False
