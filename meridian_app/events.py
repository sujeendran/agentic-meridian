"""Per-project event bus feeding the browser's SSE stream.

`publish` is safe to call from any thread (actions and tools run in worker
threads); delivery always happens on the event loop the bus was bound to.

Event shape: {"type", "actor", "ts", "project_id", **data}. Types are listed in
docs/S1_SPEC.md §Events. Pass persist=True for timeline-worthy events; the
store's add_event hook (set by the app) records them. Persisting runs on one
dedicated thread, so it keeps publish order: a call from an event loop thread
returns without waiting (a busy SQLite never stalls the loop), a call from any
other thread waits for its event to be recorded. Delivery to subscribers never
waits for persisting.
"""
import asyncio
import logging
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

Actor = str  # "user" | "agent" | "system"
log = logging.getLogger(__name__)
_in_persister = threading.local()


class EventBus:
    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._lock = threading.Lock()
        self.persist_hook: Callable[[str, Actor, str, dict], Any] | None = None
        self._persister = ThreadPoolExecutor(max_workers=1, thread_name_prefix="event-persist")

    def bind(self, loop: asyncio.AbstractEventLoop | None = None):
        """Bind to the running loop (call once at app startup)."""
        self._loop = loop or asyncio.get_running_loop()

    def subscribe(self, project_id: str, maxsize: int = 1000) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        with self._lock:
            self._subscribers[project_id].add(queue)
        return queue

    def unsubscribe(self, project_id: str, queue: asyncio.Queue):
        with self._lock:
            self._subscribers[project_id].discard(queue)

    def publish(self, project_id: str, type: str, actor: Actor = "system",
                persist: bool = False, **data) -> dict:
        event = {"type": type, "actor": actor, "ts": time.time(), "project_id": project_id, **data}
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if persist and self.persist_hook:
            self._persist(self.persist_hook, project_id, actor, type, dict(data),
                          wait=running is None)
        loop = self._loop
        if loop is None or loop.is_closed():
            return event
        if running is loop:
            self._deliver(project_id, event)
        else:
            loop.call_soon_threadsafe(self._deliver, project_id, event)
        return event

    def _persist(self, hook, project_id: str, actor: Actor, type: str, data: dict, *,
                 wait: bool):
        def run():
            _in_persister.active = True
            try:
                hook(project_id, actor, type, data)
            except Exception:  # the timeline is best-effort; never break the caller
                log.debug("persisting %s event failed", type, exc_info=True)
        if getattr(_in_persister, "active", False):  # a hook that publishes: no self-wait
            run()
            return
        try:
            fut = self._persister.submit(run)
        except RuntimeError:  # executor shut down (interpreter exit)
            run()
            return
        if wait:
            fut.result()

    def _deliver(self, project_id: str, event: dict):
        with self._lock:
            queues = list(self._subscribers.get(project_id, ()))
        for queue in queues:
            if queue.full():  # a stalled client drops its oldest event, not the stream
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)
