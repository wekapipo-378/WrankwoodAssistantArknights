"""Structured logging configuration for WAA v2.

Replaces stdout hijacking (`_Tee`) with standard `logging` handlers supporting
console output, per-run rotating/session file logs under `app_root()/out/logs`,
and optional in-memory/EventBus forwarding.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Callable

from .paths import app_root

_CONFIGURED = False
_SESSION_HANDLER: logging.FileHandler | None = None
_LOG_FORMAT = "%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s"
_DATE_FORMAT = "%H:%M:%S"


class CallbackLogHandler(logging.Handler):
    """Forwards formatted log records to a lightweight subscriber callback."""

    def __init__(self, callback: Callable[[logging.LogRecord, str], None]) -> None:
        super().__init__()
        self._callback = callback

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._callback(record, msg)
        except Exception:
            self.handleError(record)


def setup_logging(level: int = logging.INFO, *, verbose: bool = False) -> logging.Logger:
    """Configure root `waa` logger idempotently."""
    global _CONFIGURED
    logger = logging.getLogger("waa")
    target_level = logging.DEBUG if verbose else level
    logger.setLevel(target_level)
    if not _CONFIGURED:
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT))
        logger.addHandler(console)
        logger.propagate = False
        _CONFIGURED = True
    return logger


def start_session_log(prefix: str = "run") -> str:
    """Attach a dedicated UTF-8 file handler for the current run session."""
    global _SESSION_HANDLER
    setup_logging()
    stop_session_log()
    log_dir = os.path.join(app_root(), "out", "logs")
    os.makedirs(log_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(log_dir, f"{prefix}_{stamp}.log")
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT))
    logging.getLogger("waa").addHandler(handler)
    _SESSION_HANDLER = handler
    return path


def stop_session_log() -> None:
    """Detach and close the active session file handler if any."""
    global _SESSION_HANDLER
    if _SESSION_HANDLER is not None:
        logger = logging.getLogger("waa")
        try:
            logger.removeHandler(_SESSION_HANDLER)
            _SESSION_HANDLER.close()
        finally:
            _SESSION_HANDLER = None
