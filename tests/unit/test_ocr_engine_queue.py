"""后台识字和撤退核对的临时识字共用一个 Windows OCR 引擎：要排队，不能撞车。"""

from __future__ import annotations

import asyncio
import types
from typing import Any

import numpy as np

from waa.perception.ocr_service import OcrService


class _OneAtATimeEngine:
    """像 WinRT OcrEngine：上一次 recognize_async 没完就再调，直接报错。"""

    def __init__(self) -> None:
        self.running = False
        self.calls = 0

    async def recognize_async(self, _bitmap: Any) -> Any:
        if self.running:
            raise OSError(22, "Another RecognizeAsync operation is already running!")
        self.running = True
        try:
            await asyncio.sleep(0.05)
            self.calls += 1
            return types.SimpleNamespace(lines=[types.SimpleNamespace(text="芬", words=[])])
        finally:
            self.running = False


def test_concurrent_recognitions_take_turns() -> None:
    svc = OcrService()
    engine = _OneAtATimeEngine()
    svc._get_engine = lambda: engine  # type: ignore[method-assign]

    async def _bitmap(_bgr: np.ndarray) -> Any:
        return types.SimpleNamespace(close=lambda: None)

    svc._bgr_to_bitmap = _bitmap  # type: ignore[method-assign]
    img = np.zeros((10, 10, 3), np.uint8)

    async def _both() -> list[Any]:
        return await asyncio.gather(
            svc._recognize_lines_async(img),
            svc._recognize_boxes_async(img, 0, 0),
        )

    try:
        loop = svc._ensure_worker()
        lines, boxes = asyncio.run_coroutine_threadsafe(_both(), loop).result(timeout=2.0)
    finally:
        svc.close()
    assert lines == ["芬"]
    assert boxes == []  # 假引擎的行没有字框
    assert engine.calls == 2
