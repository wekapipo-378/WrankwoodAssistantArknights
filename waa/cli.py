"""Unified CLI entry point for WAA v2 local server, browser launch, and floating HUD."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence

import uvicorn

import waa
from waa.logging_setup import setup_logging
from waa.paths import app_root, bundle_root, is_frozen
from waa.platform.browser import open_url_deelevated
from waa.platform.dpi import ensure_dpi_awareness
from waa.platform.input_win32 import is_admin, relaunch_as_admin
from waa.platform.window import SingleInstanceMutex
from waa.server.app import create_app

logger = logging.getLogger("waa.cli")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="waa",
        description="WAA v2 (WrankwoodAssistantArknights) — 本地帧级轴编辑、实时观测与自动执行服务",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听主机地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--no-admin", action="store_true", help="不自动请求 UAC 管理员提权")
    parser.add_argument("--no-frame-window", action="store_true", help="不启动三行半透明悬浮帧窗")
    parser.add_argument("--selftest", action="store_true", help="仅运行环境自检并退出")
    parser.add_argument("--verbose", action="store_true", help="输出详细 DEBUG 日志")
    return parser


def _local_display_host(host: str) -> str:
    cleaned = (host or "").strip()
    if cleaned in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return cleaned


def _wait_healthz_and_open(base_url: str, *, timeout_s: float = 15.0) -> None:
    """Wait until `/healthz` returns 200, then open the WebUI using de-elevated launch."""
    health_url = f"{base_url.rstrip('/')}/healthz"
    deadline = time.monotonic() + max(1.0, timeout_s)
    ready = False
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=0.5) as resp:
                if resp.status == 200:
                    ready = True
                    break
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(0.15)

    if ready:
        logger.info("后端服务就绪，正在打开 WebUI：%s", base_url)
        open_url_deelevated(base_url)
    else:
        logger.warning("等待 %s 就绪超时（%.1fs），未自动打开浏览器", health_url, timeout_s)


def _find_frame_window_cmd(frame_url: str, parent_pid: int) -> list[str] | None:
    """Locate `WAA_frame.exe` (packaged) or `tools/frame_window.py` (development)."""
    candidates = [
        os.path.join(app_root(), "WAA_frame.exe"),
        os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "WAA_frame.exe"),
    ]
    for exe in candidates:
        if os.path.isfile(exe):
            return [exe, "--url", frame_url, "--parent-pid", str(parent_pid)]

    for root in (app_root(), bundle_root()):
        script = os.path.join(root, "tools", "frame_window.py")
        if os.path.isfile(script):
            return [sys.executable, script, "--url", frame_url, "--parent-pid", str(parent_pid)]
    return None


def _launch_frame_window(frame_url: str, parent_pid: int) -> subprocess.Popen[bytes] | None:
    cmd = _find_frame_window_cmd(frame_url, parent_pid)
    if not cmd:
        logger.debug("未找到悬浮帧窗程序（WAA_frame.exe 或 tools/frame_window.py），跳过拉起")
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=app_root(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        logger.info("已启动悬浮帧窗（pid=%s）", proc.pid)
        return proc
    except Exception:
        logger.warning("启动悬浮帧窗失败：%s", cmd, exc_info=True)
        return None


def _run_selftest_cli() -> int:
    from waa.engine.runtime import WaaRuntime

    runtime = WaaRuntime()
    try:
        report = runtime.run_selftest()
    finally:
        if hasattr(runtime, "shutdown"):
            try:
                runtime.shutdown()
            except Exception:
                pass

    checks = report.get("checks") or []
    print(f"WAA v{waa.__version__} 环境自检报告", flush=True)
    print("-" * 56, flush=True)
    for item in checks:
        status = "PASS" if item.get("ok") else "FAIL"
        name = item.get("name", "unknown")
        detail = item.get("detail", "")
        print(f"  [{status}] {name}: {detail}", flush=True)
    print("-" * 56, flush=True)
    ok = bool(report.get("ok"))
    print(f"总体结果: {'PASS' if ok else 'FAIL'}", flush=True)
    return 0 if ok else 1


def _build_relaunch_args(raw_argv: Sequence[str] | None) -> list[str]:
    forwarded = list(raw_argv) if raw_argv is not None else list(sys.argv[1:])
    if is_frozen():
        return forwarded
    return ["-m", "waa.cli", *forwarded]


def main(argv: Sequence[str] | None = None) -> int:
    """Run WAA v2 CLI server."""
    # 1. Process-wide single DPI initialization before any Win32/WGC queries.
    ensure_dpi_awareness()

    args = build_parser().parse_args(argv)

    # 2. Structured logging setup.
    setup_logging(verbose=args.verbose)

    # 3. Selftest fast path.
    if args.selftest:
        return _run_selftest_cli()

    display_host = _local_display_host(args.host)
    base_url = f"http://{display_host}:{args.port}"
    frame_url = f"{base_url}/api/frame"

    # 4. Single-instance guard (prevents WGC / hotkey collisions on double-launch).
    mutex = SingleInstanceMutex(retries=2, retry_delay_s=0.2)
    if not mutex.acquire():
        logger.info("检测到 WAA 实例已在运行，正在唤醒已有 WebUI：%s", base_url)
        if not args.no_browser:
            open_url_deelevated(base_url)
        return 0

    frame_proc: subprocess.Popen[bytes] | None = None
    try:
        # 5. Optional UAC elevation for Windows touch injection into elevated game process.
        if not args.no_admin and sys.platform == "win32" and not is_admin():
            logger.info("当前非管理员权限，正在请求 UAC 提权以支持触控注入...")
            mutex.release()
            if relaunch_as_admin(_build_relaunch_args(argv), cwd=app_root()):
                logger.info("已拉起管理员权限子进程，当前进程退出。")
                return 0
            logger.warning("UAC 提权被取消或失败，将以普通权限继续运行（触控注入可能受限）。")
            if not mutex.acquire():
                logger.info("已有 WAA 实例接管，正在打开 WebUI：%s", base_url)
                if not args.no_browser:
                    open_url_deelevated(base_url)
                return 0

        logger.info(
            "启动 WAA v%s（%s）— %s（管理员=%s）",
            waa.__version__,
            getattr(waa, "VERSION_CHANNEL", "v2"),
            base_url,
            is_admin(),
        )

        # 6. Wait for /healthz asynchronously and open browser de-elevated.
        if not args.no_browser:
            opener = threading.Thread(
                target=_wait_healthz_and_open,
                args=(base_url,),
                daemon=True,
                name="waa-browser-opener",
            )
            opener.start()

        # 7. Launch standalone floating frame window polling /api/frame.
        if not args.no_frame_window:
            frame_proc = _launch_frame_window(frame_url, os.getpid())

        # 8. Start Uvicorn with the FastAPI app.
        app = create_app()
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            log_level="debug" if args.verbose else "warning",
        )
        return 0
    finally:
        if frame_proc is not None and frame_proc.poll() is None:
            try:
                frame_proc.terminate()
            except Exception:
                pass
        mutex.release()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback

        traceback.print_exc()
        if sys.stdin is not None and sys.stdin.isatty():
            try:
                input("\nWAA 启动异常，按回车键退出...")
            except EOFError:
                pass
        raise SystemExit(1)
