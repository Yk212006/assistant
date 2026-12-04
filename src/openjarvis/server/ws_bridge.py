"""WebSocket bridge: EventBus → connected WebSocket clients."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from typing import Any

from openjarvis.core.events import Event, EventBus, EventType

try:
    from fastapi import APIRouter, WebSocket, WebSocketDisconnect
except ImportError:  # pragma: no cover
    pass  # FastAPI is optional; create_ws_router will fail at call time

logger = logging.getLogger(__name__)

# Agent-related event types to forward
_AGENT_EVENTS = {
    EventType.AGENT_TICK_START,
    EventType.AGENT_TICK_END,
    EventType.AGENT_TICK_ERROR,
    EventType.AGENT_BUDGET_EXCEEDED,
    EventType.AGENT_STALL_DETECTED,
    EventType.AGENT_MESSAGE_RECEIVED,
    EventType.AGENT_CHECKPOINT_SAVED,
    EventType.TOOL_CALL_START,
    EventType.TOOL_CALL_END,
    EventType.INFERENCE_START,
    EventType.INFERENCE_END,
}


def create_ws_router(event_bus: EventBus) -> Any:
    """Create a FastAPI router with a WebSocket endpoint for agent events."""
    router = APIRouter()
    # Each connected client gets a queue + loop ref for thread-safe event
    # delivery, plus the sequence up to which it has already been served: a
    # reconnecting client replays from a bounded history, and that mark keeps
    # a replayed event from arriving twice.
    clients: dict[
        WebSocket, tuple[asyncio.Queue, asyncio.AbstractEventLoop, int]
    ] = {}

    # A disconnected client can miss events, so the most recent ones are kept
    # to replay on reconnect. ``since`` is a sequence a client already holds.
    history: deque[tuple[int, dict]] = deque(maxlen=256)
    history_lock = threading.Lock()
    sequence = 0

    def _on_event(event: Event) -> None:
        """Forward event to all connected WebSocket client queues (thread-safe)."""
        nonlocal sequence
        payload = {
            "type": event.event_type.value,
            "timestamp": event.timestamp,
            "data": event.data or {},
        }
        with history_lock:
            sequence += 1
            payload["seq"] = sequence
            history.append((sequence, payload))
        for ws, (queue, loop, skip_through) in list(clients.items()):
            if payload["seq"] <= skip_through:
                continue
            agent_filter = getattr(ws, "_agent_filter", None)
            # Tick events carry "agent_id"; tool-call events carry "agent".
            # Match either so a per-agent subscriber actually receives the
            # tool calls that make up its live trace (without this, only
            # tick_start/end pass the filter and the trace looks empty).
            data = event.data or {}
            event_agent = data.get("agent_id") or data.get("agent")
            if agent_filter and event_agent != agent_filter:
                continue
            try:
                loop.call_soon_threadsafe(queue.put_nowait, payload)
            except (RuntimeError, asyncio.QueueFull):
                pass  # Loop closed or client is slow

    # Subscribe to all agent events
    for event_type in _AGENT_EVENTS:
        event_bus.subscribe(event_type, _on_event)

    def _device_token(websocket: WebSocket) -> tuple[bool, str]:
        """Accept a device token on this stream, as the HTTP routes do.

        A device token is an alternative credential exactly where it is an
        alternative for HTTP. When no API key is configured the server is
        open (the keyless loopback default) and no device token is consulted,
        which keeps that behaviour unchanged.
        """
        registry = getattr(websocket.app.state, "device_registry", None)
        expected_key = getattr(websocket.app.state, "api_key", "")
        if not expected_key or registry is None:
            return False, ""
        scheme, _, token = websocket.headers.get("authorization", "").partition(
            " "
        )
        token = token.strip() if scheme.lower() == "bearer" else ""
        if not token:
            return False, ""
        try:
            device = registry.verify(token)
        except Exception:  # noqa: BLE001 - a broken registry refuses access
            logger.warning(
                "Device check failed for a WebSocket handshake", exc_info=True
            )
            return False, ""
        if device is None:
            return False, ""
        return True, token

    def _device_still_valid(websocket: WebSocket) -> bool:
        """Whether the device holding this socket may still receive events.

        A socket outlives the credential that opened it, so a revoked or
        expired device must stop receiving events on the socket it already
        holds. The read-only inspect is used so a re-check never writes on
        every event; a failed read keeps the socket, which was already
        authenticated, rather than dropping a live client on a hiccup.
        """
        token = getattr(websocket, "_device_token", "") or ""
        if not token:
            return True
        registry = getattr(websocket.app.state, "device_registry", None)
        if registry is None:
            return True
        try:
            state, _device = registry.inspect(token)
        except Exception:  # noqa: BLE001 - reported, not swallowed
            logger.warning(
                "Device re-check failed; keeping the open socket",
                exc_info=True,
            )
            return True
        return state == "ok"

    @router.websocket("/v1/agents/events")
    async def agent_events(websocket: WebSocket) -> None:
        from openjarvis.server.auth_middleware import authenticate_websocket

        expected_key = getattr(websocket.app.state, "api_key", "")
        authorized, subprotocol = authenticate_websocket(websocket, expected_key)
        device_token = ""
        if not authorized:
            authorized, device_token = _device_token(websocket)
        if not authorized:
            # Closing before accept rejects the HTTP upgrade request.
            await websocket.close(code=1008)
            return
        await websocket.accept(subprotocol=subprotocol)
        # Kept so the socket can be re-checked while it stays open.
        websocket._device_token = device_token  # type: ignore[attr-defined]
        # Parse agent_id filter from query string
        agent_id = websocket.query_params.get("agent_id")
        websocket._agent_filter = agent_id  # type: ignore[attr-defined]
        queue: asyncio.Queue = asyncio.Queue(maxsize=512)
        loop = asyncio.get_running_loop()

        # A client that reconnects asks for what it missed with
        # ``?since=<last seq it holds>``. Without ``since`` the connection
        # only receives new events, so a first client sees no old history.
        # Snapshot and registration happen under the same lock, so an event
        # is either replayed or delivered live, never both and never neither.
        requested = websocket.query_params.get("since")
        if requested is not None:
            try:
                start = max(0, int(requested))
            except (TypeError, ValueError):
                start = 0
        # Snapshot, replay and registration happen under one lock holding the
        # same sequence counter, so an event is either in the snapshot and
        # skipped live, or live after it and never in the snapshot: no gap
        # and no duplicate. The queue is only filled before the reader task
        # exists, so replayed events stay ahead of live ones.
        with history_lock:
            cutoff = sequence
            if requested is not None:
                # Only the most recent events are retained. A client asking
                # from before them is told it may have missed events
                # instead of silently receiving an incomplete replay; the
                # stored conversation is the authoritative catch-up.
                matching: list[int] = []
                for seq, payload in history:
                    data = payload.get("data") or {}
                    event_agent = data.get("agent_id") or data.get("agent")
                    if agent_id and event_agent != agent_id:
                        continue
                    matching.append(seq)
                oldest = matching[0] if matching else cutoff + 1
                if start < oldest - 1:
                    queue.put_nowait(
                        {
                            "type": "replay_gap",
                            "timestamp": time.time(),
                            "data": {
                                "requested_since": start,
                                "oldest_available": oldest - 1,
                            },
                        }
                    )
                for seq, payload in history:
                    if seq <= start:
                        continue
                    event_agent = (payload.get("data") or {}).get(
                        "agent_id"
                    ) or (payload.get("data") or {}).get("agent")
                    if agent_id and event_agent != agent_id:
                        continue
                    try:
                        queue.put_nowait(payload)
                    except asyncio.QueueFull:
                        break
            clients[websocket] = (queue, loop, cutoff)
        recv: asyncio.Task | None = None
        payload: asyncio.Task | None = None
        disconnected = False
        try:
            recv = asyncio.create_task(websocket.receive())
            payload = asyncio.create_task(queue.get())
            while True:
                done, _ = await asyncio.wait(
                    {recv, payload}, return_when=asyncio.FIRST_COMPLETED
                )
                if recv in done:
                    # Starlette surfaces a disconnect message only when the app
                    # reads from the socket. Without this receive, the handler
                    # can stay parked on queue.get() after the client leaves.
                    message = await recv
                    if message.get("type") == "websocket.disconnect":
                        disconnected = True
                        break
                    recv = asyncio.create_task(websocket.receive())
                if payload in done:
                    if not _device_still_valid(websocket):
                        # Revoked or expired mid-stream: stop the stream
                        # instead of feeding a device that may no longer
                        # read this server.
                        await websocket.close(code=1008)
                        disconnected = True
                        break
                    await websocket.send_json(payload.result())
                    payload = asyncio.create_task(queue.get())
        except WebSocketDisconnect:
            disconnected = True
        finally:
            clients.pop(websocket, None)
            pending = [task for task in (recv, payload) if task is not None]
            for task in pending:
                task.cancel()
            cleanup = asyncio.gather(*pending, return_exceptions=True)
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                if not disconnected:
                    raise

    return router


__all__ = ["create_ws_router"]
