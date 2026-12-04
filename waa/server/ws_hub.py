"""Thread-safe and asyncio-safe WebSocket broadcast hub for WAA v2."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

from fastapi import WebSocket

from waa.domain.events import RuntimeEvent

logger = logging.getLogger("waa.server.ws_hub")


class WsHub:
    """Manages active WebSocket clients with 20Hz state push and thread-safe event fan-out."""

    def __init__(
        self,
        state_provider: Callable[[], dict[str, Any]] | None = None,
        *,
        broadcast_interval_s: float = 0.05,
    ) -> None:
        self._state_provider = state_provider
        self._interval_s = max(0.01, float(broadcast_interval_s))
        self._clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._pending_tasks: set[asyncio.Task[None]] = set()
        self._running = False

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def set_state_provider(self, provider: Callable[[], dict[str, Any]] | None) -> None:
        self._state_provider = provider

    async def start(self) -> None:
        """Bind to the running asyncio event loop and start the 20Hz broadcast loop."""
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        self._running = True
        self._task = self._loop.create_task(self._broadcast_loop(), name="waa-ws-state-broadcast")

    async def stop(self) -> None:
        """Stop the broadcast loop and gracefully disconnect active clients."""
        self._running = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        for pending in list(self._pending_tasks):
            pending.cancel()
        if self._pending_tasks:
            await asyncio.gather(*self._pending_tasks, return_exceptions=True)
            self._pending_tasks.clear()

        clients = list(self._clients)
        self._clients.clear()
        for ws in clients:
            try:
                await ws.close()
            except Exception:
                pass
        self._loop = None

    async def connect(self, ws: WebSocket) -> None:
        """Accept a WebSocket connection, register it, and push an immediate state snapshot."""
        await ws.accept()
        self._clients.add(ws)
        if self._state_provider is not None:
            try:
                snapshot = self._state_provider()
                text = json.dumps({"type": "state", "payload": snapshot}, ensure_ascii=False, default=str)
                await ws.send_text(text)
            except Exception:
                self._clients.discard(ws)
                raise

    async def disconnect(self, ws: WebSocket) -> None:
        """Remove a WebSocket client from the active set."""
        self._clients.discard(ws)

    async def broadcast_json(self, payload: dict[str, Any]) -> None:
        """Serialize ``payload`` once and broadcast to all connected clients, pruning dead sockets."""
        if not self._clients:
            return
        try:
            text = json.dumps(payload, ensure_ascii=False, default=str)
        except Exception:
            logger.exception("Failed to serialize WebSocket payload")
            return

        dead: list[WebSocket] = []
        for ws in list(self._clients):
            try:
                await ws.send_text(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)

    def _schedule_broadcast(self, payload: dict[str, Any]) -> None:
        if not self._running or not self._clients or self._loop is None or self._loop.is_closed():
            return
        task = self._loop.create_task(self.broadcast_json(payload))
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    def publish_event_threadsafe(self, evt: RuntimeEvent) -> None:
        """Schedule an event broadcast safely from any synchronous backend thread."""
        if evt.kind == "phase":  # 阶段只进运行记录；网页已经从状态里拿阶段，不刷进事件栏
            return
        loop = self._loop
        if not self._running or loop is None or loop.is_closed() or not self._clients:
            return
        payload = {"type": "event", "payload": evt.to_dict()}
        try:
            loop.call_soon_threadsafe(self._schedule_broadcast, payload)
        except RuntimeError:
            # Event loop closed concurrently during shutdown.
            return

    async def _broadcast_loop(self) -> None:
        """20Hz throttled state push loop; completely idle when zero clients are connected."""
        try:
            while self._running:
                await asyncio.sleep(self._interval_s)
                if not self._clients or self._state_provider is None:
                    continue
                try:
                    state = self._state_provider()
                except Exception:
                    logger.exception("WsHub state_provider failed")
                    continue
                await self.broadcast_json({"type": "state", "payload": state})
        except asyncio.CancelledError:
            return
