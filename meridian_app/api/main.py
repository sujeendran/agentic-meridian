"""FastAPI app: one typed route per registry action, file upload, SSE, timeline, SPA.

    uvicorn meridian_app.api.main:app --host 127.0.0.1 --port 8082 --timeout-graceful-shutdown 5

Ctrl+C ends open SSE streams (app.state.shutdown), so the server stops even with a
tab open; --timeout-graceful-shutdown is a backstop for any other long request.

Action routes are POST /api/actions/{name} (global) and
POST /api/projects/{project_id}/actions/{name} (project). Each runs the action
in a worker thread as actor="user"; ActionError -> its status code, KeyError
(unknown id) -> 404, both as {"detail": message}.

Only loopback Host headers are accepted (DNS rebinding), and a non-GET request
whose Origin is not a trusted host is refused with 403 (cross-site requests).
Extra hosts: MERIDIAN_APP_ALLOWED_HOSTS (comma-separated). Uploads are capped at
MERIDIAN_APP_MAX_UPLOAD_MB (default 200) per request and per file (413).
"""
import asyncio
import inspect
import logging
import os
import signal
import threading
from pathlib import Path
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

import meridian_app.api.actions  # noqa: F401  (registers the actions)
from meridian_app import settings
from meridian_app.api.registry import (
    REGISTRY,
    ActionContext,
    ActionDef,
    ActionError,
    invoke,
)
from meridian_app.api.sse import sse_response
from meridian_app.events import EventBus
from meridian_app.jobs.dispatcher import Dispatcher
from meridian_app.store import Store
from meridian_app.store.models import EventOut, FileOut

log = logging.getLogger("meridian_app.api")
FRONTEND_DIST = settings.APP_DIR / "frontend" / "dist"


class ErrorOut(BaseModel):
    detail: str


ERRORS = {400: {"model": ErrorOut}, 404: {"model": ErrorOut}}
UPLOAD_ERRORS = {**ERRORS, 413: {"model": ErrorOut}}

# Loopback names the app is reached by (the vite dev proxy rewrites Host to the
# backend's, and its page origin is localhost:5173); "testserver" is Starlette's
# TestClient host, which no browser can be pointed at.
DEFAULT_ALLOWED_HOSTS = ("127.0.0.1", "localhost", "testserver")
UPLOAD_CHUNK = 1 << 20


def allowed_hosts() -> list[str]:
    extra = os.environ.get("MERIDIAN_APP_ALLOWED_HOSTS", "")
    return [*DEFAULT_ALLOWED_HOSTS, *(h.strip() for h in extra.split(",") if h.strip())]


def max_upload_bytes() -> int:
    return int(float(os.environ.get("MERIDIAN_APP_MAX_UPLOAD_MB", "200")) * 1024 * 1024)


def _too_large(limit: int) -> HTTPException:
    return HTTPException(413, f"upload too large: the limit is {limit / 1024 / 1024:g} MB "
                              "(MERIDIAN_APP_MAX_UPLOAD_MB)")


class RequestGuard:
    """Pure ASGI checks before routing (no buffering, so SSE streams are untouched):

    - a state-changing request whose Origin header is present and not a trusted host
      gets 403 (cross-site form posts / uploads; curl, the agent and tests send no Origin);
    - an upload whose Content-Length exceeds the cap gets 413 before it is parsed.
    """

    SAFE = {"GET", "HEAD", "OPTIONS"}

    def __init__(self, app, hosts: list[str]):
        self.app, self.hosts = app, set(hosts)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in self.SAFE:
            headers = {k: v.decode("latin-1") for k, v in scope["headers"]
                       if k in (b"origin", b"content-length")}
            origin = headers.get(b"origin")
            if origin is not None and _origin_host(origin) not in self.hosts:
                return await self._reject(403, f"cross-origin request from {origin} refused",
                                          scope, receive, send)
            if scope["path"].endswith("/files"):
                limit = max_upload_bytes()
                length = headers.get(b"content-length", "")
                if length.isdigit() and int(length) > limit:
                    return await self._reject(413, _too_large(limit).detail,
                                              scope, receive, send)
        return await self.app(scope, receive, send)

    @staticmethod
    async def _reject(status: int, detail: str, scope, receive, send):
        await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)


def _origin_host(origin: str) -> str | None:
    try:
        return urlsplit(origin).hostname
    except ValueError:
        return None


def _key_message(e: KeyError) -> str:
    return str(e.args[0]) if e.args else "not found"


async def _call(fn: Callable, *args) -> Any:
    """Run sync store/action code in a worker thread, mapping errors to HTTP."""
    try:
        return await run_in_threadpool(fn, *args)
    except ActionError as e:
        raise HTTPException(e.status_code, str(e)) from e
    except KeyError as e:
        raise HTTPException(404, _key_message(e)) from e
    except OSError as e:  # disk full, name too long, permissions: the user's to fix
        raise HTTPException(400, f"{type(e).__name__}: {e.strerror or e}") from e


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _action_endpoint(defn: ActionDef) -> Callable:
    """An endpoint whose signature FastAPI reads as (project_id?, body: InputModel?)."""
    project = defn.scope == "project"

    async def endpoint(request: Request, project_id: str | None = None, body=None):
        state = request.app.state
        if defn.takes_input and body is None:  # every input field is optional
            body = defn.input_model()
        ctx = ActionContext(actor="user", store=state.store, dispatcher=state.dispatcher,
                            bus=state.bus, project_id=project_id)

        def run():
            if project:
                state.store.get_project(project_id)  # unknown project -> 404
            return invoke(defn.name, ctx, body)
        return await _call(run)

    params = [inspect.Parameter("request", inspect.Parameter.KEYWORD_ONLY, annotation=Request)]
    if project:
        params.append(inspect.Parameter("project_id", inspect.Parameter.KEYWORD_ONLY,
                                        annotation=str))
    if defn.takes_input:
        required = any(f.is_required() for f in defn.input_model.model_fields.values())
        params.append(inspect.Parameter(
            "body", inspect.Parameter.KEYWORD_ONLY,
            annotation=defn.input_model if required else defn.input_model | None,
            default=Body(...) if required else Body(None)))
    endpoint.__signature__ = inspect.Signature(params)
    endpoint.__name__ = defn.name
    return endpoint


def _add_action_routes(app: FastAPI):
    for defn in REGISTRY.values():
        path = (f"/api/projects/{{project_id}}/actions/{defn.name}" if defn.scope == "project"
                else f"/api/actions/{defn.name}")
        app.add_api_route(
            path, _action_endpoint(defn), methods=["POST"], response_model=defn.output_model,
            operation_id=defn.name, summary=defn.description.splitlines()[0],
            description=f"{defn.description}\n\nmode: {defn.mode}",
            tags=[defn.fn.__module__.rsplit(".", 1)[-1]], responses=ERRORS)


def _agents_router():
    try:
        from meridian_app.agents.router import router
        return router
    except (ImportError, NotImplementedError) as e:
        log.warning("agents router unavailable: %s", e)
        return None


def _make_chat(store: Store, bus: EventBus, dispatcher):
    try:
        from meridian_app.agents.chat import ChatManager
        return ChatManager(store, bus, dispatcher)
    except (ImportError, NotImplementedError) as e:
        log.warning("chat unavailable: %s", e)
    except Exception:
        log.exception("chat failed to start; the app runs without the agent")
    return None


def _signal_shutdown(event: asyncio.Event) -> Callable[[], None]:
    """Set `event` on SIGINT/SIGTERM, then run the server's own handler.

    uvicorn waits for open connections *before* the lifespan teardown, so an SSE
    stream must learn about Ctrl+C from the signal itself. Returns a restore
    function; a no-op off the main thread (a test server in a thread).
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    loop = asyncio.get_running_loop()
    previous = {}

    def handler(sig, frame):
        loop.call_soon_threadsafe(event.set)
        prev = previous.get(sig)
        if callable(prev):
            prev(sig, frame)
        else:  # SIG_DFL / SIG_IGN: let the original disposition act on a re-sent signal
            signal.signal(sig, prev if prev is not None else signal.SIG_DFL)
            os.kill(os.getpid(), sig)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, handler)
        except (ValueError, OSError):
            previous.pop(sig, None)

    def restore():
        for sig, prev in previous.items():
            if signal.getsignal(sig) is handler and prev is not None:
                signal.signal(sig, prev)
    return restore


def create_app(*, dispatcher_factory: Callable = Dispatcher, with_agents: bool = True) -> FastAPI:
    """Build the app. Tests pass a fake dispatcher_factory and with_agents=False."""
    agents_router = _agents_router() if with_agents else None

    def on_job_finished(job):
        chat = app.state.chat
        out = chat.on_job_finished(job) if chat is not None else None
        eid = (job.payload or {}).get("experiment_id")
        if eid is None:
            return out
        from meridian_app.api.actions import experiments

        async def both():
            if inspect.isawaitable(out):
                await out
            notice = await asyncio.to_thread(experiments.advance, app.state.store, app.state.dispatcher,
                                             app.state.bus, job.project_id, eid)
            if notice and app.state.chat is not None:  # a manual experiment's batch ended
                await _maybe_await(app.state.chat.notify_system(job.project_id, notice))
        return both()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        shutdown = app.state.shutdown = asyncio.Event()
        restore_signals = _signal_shutdown(shutdown)
        bus = EventBus()
        bus.bind()
        store = Store(settings.db_path(), settings.projects_dir())
        bus.persist_hook = store.add_event
        app.state.bus, app.state.store, app.state.dispatcher, app.state.chat = bus, store, None, None
        try:
            dispatcher = dispatcher_factory(store, bus, on_job_finished=on_job_finished)
            await dispatcher.start()
            app.state.dispatcher = dispatcher
            from meridian_app.api.actions import experiments
            asyncio.get_running_loop().run_in_executor(None, experiments.resume_all, store, dispatcher, bus)
        except NotImplementedError:
            log.warning("job dispatcher not implemented; job actions will return 503")
        if with_agents:
            chat = _make_chat(store, bus, app.state.dispatcher)
            if chat is not None and hasattr(chat, "start"):
                await _maybe_await(chat.start())
            app.state.chat = chat
        try:
            yield
        finally:
            shutdown.set()  # end SSE streams (if a signal hasn't already)
            restore_signals()
            if app.state.chat is not None and hasattr(app.state.chat, "shutdown"):
                await _maybe_await(app.state.chat.shutdown())
            if app.state.dispatcher is not None:
                await app.state.dispatcher.shutdown()

    app = FastAPI(title="Meridian App v2", lifespan=lifespan)
    hosts = allowed_hosts()
    app.add_middleware(RequestGuard, hosts=hosts)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.get("/api/health", operation_id="health")
    async def health(request: Request) -> dict:
        state = request.app.state
        return {"status": "ok", "dispatcher": state.dispatcher is not None,
                "chat": state.chat is not None, "actions": len(REGISTRY)}

    _add_action_routes(app)

    @app.post("/api/projects/{project_id}/files", operation_id="upload_files",
              response_model=list[FileOut], responses=UPLOAD_ERRORS, tags=["projects"])
    async def upload_files(request: Request, project_id: str,
                           files: list[UploadFile] = File(...)) -> list[FileOut]:
        """Upload one or more raw files to the project (each at most MERIDIAN_APP_MAX_UPLOAD_MB)."""
        state = request.app.state
        limit = max_upload_bytes()
        await _call(state.store.get_project, project_id)
        for f in files:  # sizes first, so a too-large file saves nothing
            if f.size is not None and f.size > limit:
                raise _too_large(limit)
        out: list[FileOut] = []
        try:
            for f in files:  # one file in memory at a time (multipart parts are spooled to disk)
                data = bytearray()
                while chunk := await f.read(UPLOAD_CHUNK):
                    data += chunk
                    if len(data) > limit:
                        raise _too_large(limit)
                out.append(await _call(state.store.add_file, project_id,
                                       f.filename or "file", bytes(data)))
        finally:
            for f in out:  # also for files saved before a failing one
                state.bus.publish(project_id, "entity_changed", actor="user", entity="file",
                                  id=f.id)
        listing = [{"id": f.id, "name": f.filename} for f in out]
        state.bus.publish(project_id, "action", actor="user", persist=True, name="upload_files",
                          args={"files": listing}, mode="instant")
        if state.chat is not None:
            names = ", ".join(f"{f.filename} (file {f.id})" for f in out)
            try:
                await _maybe_await(state.chat.notify_system(
                    project_id, f"[system] The user uploaded {names}."))
            except Exception:
                log.exception("chat notify_system failed")
        return out

    @app.get("/api/projects/{project_id}/runs/{run_id}/exports/{filename}", operation_id="download_run_export",
             tags=["runs"], responses=ERRORS, response_class=FileResponse)
    async def download_run_export(request: Request, project_id: str, run_id: int, filename: str):
        """Download a file written by export_run (run_<id>.xlsx or run_<id>.zip)."""
        state = request.app.state
        run = await _call(state.store.get_run, run_id)
        if run.project_id != project_id:
            raise HTTPException(404, f"unknown run {run_id}")
        folder = (Path(run.artifacts_dir) / "exports").resolve()
        target = (folder / filename).resolve()
        if not target.is_relative_to(folder) or not target.is_file() or target.suffix not in (".xlsx", ".zip"):
            raise HTTPException(404, f"no export {filename!r} for run {run_id}; run export_run first")
        return FileResponse(target, filename=filename)

    @app.get("/api/projects/{project_id}/events", operation_id="events", tags=["events"],
             responses=ERRORS)
    async def events(request: Request, project_id: str):
        """Server-sent events: a hello event, then every bus event for the project."""
        state = request.app.state
        await _call(state.store.get_project, project_id)
        return sse_response(state.bus, project_id, request,
                            shutdown=getattr(state, "shutdown", None))

    @app.get("/api/projects/{project_id}/timeline", operation_id="get_timeline",
             response_model=list[EventOut], responses=ERRORS, tags=["events"])
    async def timeline(request: Request, project_id: str, after_id: int | None = None,
                       limit: int = Query(200, ge=1, le=1000)) -> list[EventOut]:
        """Persisted timeline events, newest first; with after_id only newer ones."""
        store = request.app.state.store

        def read():
            store.get_project(project_id)
            return store.list_events(project_id, limit=limit, after_id=after_id)
        return await _call(read)

    if agents_router is not None:
        app.include_router(agents_router)

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        index = FRONTEND_DIST / "index.html"
        if path.startswith("api/"):
            raise HTTPException(404, f"unknown route /{path}")
        if not index.exists():
            if path:
                raise HTTPException(404, f"unknown route /{path}")
            return {"app": "Meridian App v2", "api_docs": "/docs", "openapi": "/openapi.json",
                    "frontend": "not built: cd meridian_app/frontend && npm run build"}
        target = (FRONTEND_DIST / path).resolve()
        if path and target.is_file() and target.is_relative_to(FRONTEND_DIST.resolve()):
            # Vite's hashed bundles never change under the same name: cache them for good
            hashed = path.startswith("assets/")
            return FileResponse(target, headers={"Cache-Control": "public, max-age=31536000, immutable"} if hashed else None)
        # index.html names the current bundles: always revalidate, so a rebuild reaches open browsers
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
