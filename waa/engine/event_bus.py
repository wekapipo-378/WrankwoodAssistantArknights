"""Lightweight thread-safe runtime event bus with bounded history and isolated callbacks."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from waa.domain.events import RuntimeEvent

logger = logging.getLogger("waa.engine.event_bus")

EventCallback = Callable[[RuntimeEvent], None]


class EventBus:
    """Thread-safe pub/sub event bus retaining a bounded ring buffer of recent events."""

    def __init__(self, *, history_maxlen: int = 500) -> None:
        self._lock = threading.RLock()
        self._subscribers: list[EventCallback] = []
        self._history: deque[RuntimeEvent] = deque(maxlen=max(1, int(history_maxlen)))

    def subscribe(self, cb: EventCallback) -> Callable[[], None]:
        """Register ``cb`` to receive published events and return an idempotent unsubscribe fn."""
        if not callable(cb):
            raise TypeError("EventBus subscriber must be callable")
        with self._lock:
            self._subscribers.append(cb)

        unsubscribed = False

        def _unsubscribe() -> None:
            nonlocal unsubscribed
            with self._lock:
                if unsubscribed:
                    return
                unsubscribed = True
                try:
                    self._subscribers.remove(cb)
                except ValueError:
                    pass

        return _unsubscribe

    def publish(self, kind: str, **data: Any) -> RuntimeEvent:
        """Record and fan out a ``RuntimeEvent`` without letting subscriber errors propagate."""
        event = RuntimeEvent(kind=str(kind), ts=time.time(), data=dict(data))
        with self._lock:
            self._history.append(event)
            subs = tuple(self._subscribers)

        for cb in subs:
            try:
                cb(event)
            except Exception:
                logger.exception("EventBus subscriber raised on event kind=%s", event.kind)
        return event

    def recent(self, limit: int = 100) -> list[RuntimeEvent]:
        """Return up to ``limit`` most recent events in chronological order."""
        n = int(limit)
        if n <= 0:
            return []
        with self._lock:
            if n >= len(self._history):
                return list(self._history)
            return list(self._history)[-n:]
