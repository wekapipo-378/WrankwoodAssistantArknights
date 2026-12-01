"""Non-destructive runtime environment & asset self-test diagnostics."""

from __future__ import annotations

import importlib
import os
import sys
import threading
from typing import Any

from waa.paths import app_root, bundle_root, is_frozen
from waa.platform.input_win32 import is_admin


def run_runtime_selftest(
    *,
    resource_manager: Any,
    ocr_service: Any | None = None,
) -> dict[str, Any]:
    """Run non-destructive environment & asset checks for `--selftest` / UI diagnostics."""
    checks: list[dict[str, Any]] = []
    core_ok = True

    def add_check(name: str, ok: bool, detail: str, *, required: bool = True) -> None:
        nonlocal core_ok
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        if required and not ok:
            core_ok = False

    # 1. Python version
    add_check("python", sys.version_info >= (3, 12), sys.version.split()[0])

    # 2-7. Core packages
    for pkg_name, mod_name in (
        ("opencv", "cv2"),
        ("numpy", "numpy"),
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("windows_capture", "windows_capture"),
        ("openpyxl", "openpyxl"),
    ):
        try:
            mod = importlib.import_module(mod_name)
            add_check(pkg_name, True, str(getattr(mod, "__version__", "installed")))
        except Exception as exc:
            add_check(pkg_name, False, repr(exc))

    # Administrator privilege status (required for live UIPI touch/hotkeys, non-fatal offline)
    admin_ok = bool(is_admin())
    add_check(
        "admin_privileges",
        admin_ok,
        (
            "elevated (Administrator)"
            if admin_ok
            else "not elevated (live game touch/hotkeys require Administrator)"
        ),
        required=False,
    )

    # 6. WinRT OCR availability
    try:
        ocr_mod = importlib.import_module("winrt.windows.media.ocr")
        has_engine = hasattr(ocr_mod, "OcrEngine")
        ocr_ready = has_engine and (
            ocr_service is None or bool(getattr(ocr_service, "available", True))
        )
        add_check(
            "winrt_ocr",
            ocr_ready,
            "OcrEngine ready" if ocr_ready else "missing OcrEngine",
            required=False,
        )
    except Exception as exc:
        add_check("winrt_ocr", False, f"unavailable: {exc}", required=False)

    # 7. Writable out/ directory under app_root()
    out_dir = os.path.join(app_root(), "out")
    probe = os.path.join(out_dir, f".selftest_{os.getpid()}_{threading.get_ident()}.tmp")
    try:
        os.makedirs(out_dir, exist_ok=True)
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.unlink(probe)
        add_check("out_writable", True, out_dir)
    except Exception as exc:
        add_check("out_writable", False, f"{out_dir}: {exc}")

    # 8. Built-in templates & resources under bundle_root()
    b_root = bundle_root()
    required_assets = (
        os.path.join(b_root, "waa", "templates", "pause_icon"),
        os.path.join(b_root, "waa", "templates", "speed_icon"),
        os.path.join(b_root, "waa", "resources", "BattleOpersFlag.png"),
        os.path.join(b_root, "waa", "resources", "StartOperation.png"),
    )
    missing_assets = [
        os.path.relpath(p, b_root) for p in required_assets if not os.path.exists(p)
    ]
    add_check(
        "builtin_templates",
        not missing_assets,
        "all present" if not missing_assets else f"missing: {', '.join(missing_assets)}",
    )

    # 9. External ArknightsGameResource status
    res_status = resource_manager.status()
    res_present = bool(res_status.get("present"))
    res_detail = (
        f"present ({res_status.get('repo')})"
        if res_present
        else f"not downloaded yet (git={'yes' if res_status.get('has_git') else 'no'})"
    )
    add_check("game_resources", res_present, res_detail, required=False)

    # 10. Floating frame window companion
    frame_target = (
        os.path.join(app_root(), "WAA_frame.exe")
        if is_frozen()
        else os.path.join(app_root(), "tools", "frame_window.py")
    )
    add_check(
        "frame_window",
        os.path.isfile(frame_target),
        frame_target if os.path.isfile(frame_target) else f"missing: {frame_target}",
        required=False,
    )

    return {"ok": core_ok, "checks": checks}
