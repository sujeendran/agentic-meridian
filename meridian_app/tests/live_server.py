"""A live app server for end-to-end tests: real uvicorn in a thread, HTTP + SSE clients.

The server's event loop is its own (not the test's), so a blocked loop shows up
as a timeout. Used by test_interactivity and test_e2e.
"""
import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import uvicorn

from meridian_app.api.main import create_app

TIMEOUT = 30


def _alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, IndexError):
        return False
    return state not in ("Z", "X")


class Events:
    """Collects one project's SSE events in a background thread."""

    def __init__(self, base_url: str, project_id: str):
        self.items: list[dict] = []
        self._cond = threading.Condition()
        self._client = httpx.Client(base_url=base_url, timeout=httpx.Timeout(10, read=None))
        self._ready = threading.Event()
        self._response: httpx.Response | None = None
        self._thread = threading.Thread(target=self._read, args=(project_id,), daemon=True)
        self._thread.start()
        assert self._ready.wait(10), "SSE stream did not start"

    def _read(self, pid: str):
        try:
            with self._client.stream("GET", f"/api/projects/{pid}/events") as r:
                self._response = r
                for line in r.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    if event["type"] == "hello":
                        self._ready.set()
                    with self._cond:
                        self.items.append(event)
                        self._cond.notify_all()
        except (httpx.HTTPError, RuntimeError):
            pass  # closed by the test

    def wait(self, pred, timeout: float = TIMEOUT, after: int = 0) -> dict:
        """The first event (at index >= after) matching pred; waits for it."""
        deadline = time.time() + timeout
        with self._cond:
            while True:
                for event in self.items[after:]:
                    if pred(event):
                        return event
                left = deadline - time.time()
                if left <= 0:
                    types = [e["type"] for e in self.items[after:]]
                    raise AssertionError(f"no matching event within {timeout}s; saw {types}")
                self._cond.wait(left)

    def of(self, type_: str, **match) -> list[dict]:
        with self._cond:
            return [e for e in self.items if e["type"] == type_
                    and all(e.get(k) == v for k, v in match.items())]

    def close(self):
        # Shut the socket down: that interrupts the reader thread's blocking recv
        # and lets the server see the disconnect (response.close() does neither).
        stream = self._response.extensions.get("network_stream") if self._response else None
        sock = stream.get_extra_info("socket") if stream is not None else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._thread.join(5)
        self._client.close()


class App:
    """The running server plus helpers."""

    def __init__(self, app, base_url: str):
        self.app, self.base_url = app, base_url
        self.http = httpx.Client(base_url=base_url, timeout=15)
        self.streams: list[Events] = []

    def events(self, pid: str) -> "Events":
        """Start collecting the project's SSE events (closed with the server)."""
        self.streams.append(Events(self.base_url, pid))
        return self.streams[-1]

    @property
    def llm(self):
        return self.app.state.chat.agent.model  # the coordinator's FakeLlm

    def action(self, pid: str | None, name: str, body: dict | None = None):
        path = f"/api/projects/{pid}/actions/{name}" if pid else f"/api/actions/{name}"
        r = self.http.post(path, json=body)
        assert r.status_code == 200, (name, r.status_code, r.text)
        return r.json()

    def chat(self, pid: str, text: str) -> dict:
        r = self.http.post(f"/api/projects/{pid}/chat", json={"text": text})
        assert r.status_code == 200, r.text
        return r.json()

    def job(self, pid: str, job_id: int) -> dict:
        return self.action(pid, "get_job", {"job_id": job_id})

    def wait_job(self, pid: str, job_id: int, timeout: float = 120) -> dict:
        """Poll get_job over HTTP until the job is no longer queued/running."""
        deadline = time.time() + timeout
        while True:
            job = self.job(pid, job_id)
            if job["status"] not in ("queued", "running"):
                return job
            assert time.time() < deadline, f"job {job_id} still {job['status']} after {timeout}s"
            time.sleep(0.25)

    def submit(self, pid: str, kind: str, payload: dict) -> int:
        """Submit a test kind (no action exposes the sleep kinds)."""
        return self.app.state.dispatcher.submit(pid, kind, payload, actor="user").id


@contextmanager
def live_server(monkeypatch, *, preload: bool = False):
    """Start the full app (real Dispatcher, ChatManager with FakeLlm); stop it and check
    that no worker process is left behind."""
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "1" if preload else "0")
    app = create_app()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning",
                                        timeout_graceful_shutdown=5))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.time() + 60
    while not srv.started and time.time() < deadline:
        assert thread.is_alive(), "server failed to start"
        time.sleep(0.05)
    assert srv.started
    port = srv.servers[0].sockets[0].getsockname()[1]
    env = App(app, f"http://127.0.0.1:{port}")
    assert app.state.dispatcher is not None and app.state.chat is not None
    pids = {p for p in app.state.dispatcher.worker_pids.values() if p}
    try:
        yield env
    finally:
        pids |= {p for p in app.state.dispatcher.worker_pids.values() if p}
        for s in env.streams:
            s.close()
        env.http.close()
        srv.should_exit = True
        thread.join(30)
        assert not thread.is_alive(), "server did not shut down"
        deadline = time.time() + 10
        while any(_alive(p) for p in pids) and time.time() < deadline:
            time.sleep(0.05)
        assert not any(_alive(p) for p in pids), "worker processes left behind"
