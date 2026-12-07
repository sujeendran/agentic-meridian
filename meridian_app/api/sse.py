"""Server-sent events for one project: `{"type":"hello"}` first, then bus events."""
import asyncio
import json
import time
from collections.abc import AsyncIterator

from fastapi import Request
from fastapi.responses import StreamingResponse

from meridian_app.events import EventBus

KEEPALIVE_SECONDS = 15.0


def format_event(event: dict) -> str:
    return f"data: {json.dumps(event, default=str)}\n\n"


async def event_stream(bus: EventBus, project_id: str, request: Request | None = None,
                       keepalive: float = KEEPALIVE_SECONDS,
                       shutdown: asyncio.Event | None = None) -> AsyncIterator[str]:
    """Yield SSE frames until the client disconnects or `shutdown` is set (server
    stopping: an open stream would otherwise hold uvicorn's graceful shutdown);
    always unsubscribes. The browser's EventSource reconnects on its own."""
    queue = bus.subscribe(project_id)
    stop = asyncio.ensure_future(shutdown.wait()) if shutdown is not None else None
    try:
        yield format_event({"type": "hello", "actor": "system", "ts": time.time(),
                            "project_id": project_id})
        while True:
            if stop is None:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=keepalive)
                except TimeoutError:
                    event = None
            else:
                get = asyncio.ensure_future(queue.get())
                done, _ = await asyncio.wait({get, stop}, timeout=keepalive,
                                             return_when=asyncio.FIRST_COMPLETED)
                if get in done:
                    event = get.result()
                else:
                    get.cancel()
                    if stop in done:
                        return
                    event = None
            if event is None:
                if request is not None and await request.is_disconnected():
                    return
                yield ": keep-alive\n\n"
                continue
            yield format_event(event)
    finally:
        if stop is not None:
            stop.cancel()
        bus.unsubscribe(project_id, queue)


def sse_response(bus: EventBus, project_id: str, request: Request,
                 shutdown: asyncio.Event | None = None) -> StreamingResponse:
    return StreamingResponse(event_stream(bus, project_id, request, shutdown=shutdown),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
