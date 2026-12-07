"""End-to-end UI tests (docs/S6_SPEC.md): a real app server with fake fits and the scripted
LLM, driven through the built React UI with Playwright. Run with `pytest -m e2e`.

Browser: an installed Chromium. Playwright's own revision if present (`python -m playwright
install chromium`), else any Chromium build in ~/.cache/ms-playwright (e.g. one the Playwright
MCP server installed), else the test skips.
"""
import glob
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from meridian_app.tests.live_server import live_server

try:
    import fcntl  # Unix only. Native Windows has no build lock: build the UI first or run e2e without -n
except ImportError:
    fcntl = None

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
ARTIFACTS = Path(os.environ.get("MERIDIAN_E2E_ARTIFACTS", "/tmp/meridian-e2e"))


def _stale(dist: Path) -> bool:
    index = dist / "index.html"
    if not index.exists():
        return True
    built = index.stat().st_mtime
    sources = [FRONTEND / "index.html", FRONTEND / "package.json", *(FRONTEND / "src").rglob("*")]
    return any(p.is_file() and p.stat().st_mtime > built for p in sources)


@pytest.fixture(scope="session")
def built_ui():
    """The built frontend (rebuilt when the sources are newer than frontend/dist). Parallel workers
    (pytest -n) take a lock, so one builds and the others wait for it and find dist fresh."""
    dist = FRONTEND / "dist"
    if not _stale(dist):
        return dist
    with open(Path(tempfile.gettempdir()) / "meridian-e2e-build.lock", "w") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        if _stale(dist):
            if shutil.which("npm") is None:
                pytest.skip("frontend/dist is missing or stale and npm is not installed")
            subprocess.run(["npm", "run", "-s", "build"], cwd=FRONTEND, check=True, capture_output=True,
                           timeout=300)
    return dist


def _chromium() -> str | None:
    """An installed Chromium executable, or None for Playwright's default."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        default = p.chromium.executable_path
    if Path(default).exists():
        return None
    cache = os.path.expanduser("~/.cache/ms-playwright")
    found = sorted(glob.glob(f"{cache}/chromium_headless_shell-*/*/chrome-headless-shell")) or sorted(
        glob.glob(f"{cache}/chromium-*/*/chrome"))
    if not found:
        pytest.skip("no Chromium installed: python -m playwright install chromium")
    return found[-1]


@pytest.fixture(scope="session")
def browser():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright
    exe = _chromium()
    with sync_playwright() as p:
        b = p.chromium.launch(**({"executable_path": exe} if exe else {}))
        yield b
        b.close()


@pytest.fixture
def server(monkeypatch, built_ui):
    with live_server(monkeypatch, preload=True) as env:
        yield env


@pytest.fixture
def page(browser, server, request):
    """A fresh browser page on the server; a screenshot is saved when the test fails."""
    context = browser.new_context(base_url=server.base_url, viewport={"width": 1400, "height": 1000},
                                  accept_downloads=True)
    context.set_default_timeout(20_000)
    pg = context.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.errors = errors
    yield pg
    if getattr(request.node, "rep_call", None) is not None and request.node.rep_call.failed:
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        shot = ARTIFACTS / f"{request.node.name}.png"
        pg.screenshot(path=str(shot), full_page=True)
        print(f"screenshot: {shot}")
    context.close()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)
