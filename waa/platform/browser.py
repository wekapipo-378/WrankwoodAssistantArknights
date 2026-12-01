"""De-elevated browser launching for Windows Administrator processes.

When WAA runs elevated (required by UIPI for injecting touch/keyboard input into an
elevated Arknights process), calling `webbrowser.open()` directly would launch or
attach to an elevated browser. Delegating to `explorer.exe <url>` forwards the URL
to the existing medium-integrity Windows shell without touching COM apartments on
the main thread (which must stay clean for WinRT OCR / WGC).
"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import webbrowser

from .input_win32 import is_admin

logger = logging.getLogger(__name__)


def _explorer_executable() -> str:
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if sys_root:
        candidate = os.path.join(sys_root, "explorer.exe")
        if os.path.isfile(candidate):
            return candidate
    return "explorer.exe"


def _shell_execute_open(url: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        rc = int(ctypes.windll.shell32.ShellExecuteW(None, "open", url, None, None, 1))
        return rc > 32
    except Exception:
        logger.debug("ShellExecuteW open failed for %s", url, exc_info=True)
        return False


def open_url_deelevated(url: str) -> bool:
    """Open ``url`` in the default browser, de-elevating when running as Admin.

    Never imports ``win32com`` or initializes COM on the calling thread.
    """
    target = (url or "").strip()
    if not target:
        logger.warning("Refusing to open empty URL")
        return False

    if sys.platform != "win32" or not is_admin():
        try:
            return bool(webbrowser.open(target))
        except Exception:
            logger.warning("webbrowser.open failed for %s", target, exc_info=True)
            return False

    # Elevated Windows process: forward URL to the non-elevated Explorer shell.
    explorer = _explorer_executable()
    try:
        subprocess.Popen(
            [explorer, target],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        return True
    except Exception:
        logger.warning("explorer.exe launch failed for %s; falling back", target, exc_info=True)

    if _shell_execute_open(target):
        return True

    try:
        return bool(webbrowser.open(target))
    except Exception:
        logger.warning("Fallback webbrowser.open failed for %s", target, exc_info=True)
        return False
