"""Shared browser and loopback host for mounted GUI tests."""

import socket
import threading
import time
from contextlib import contextmanager

import pytest
import uvicorn


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except sync_api.Error as exc:
            pytest.skip(f"Playwright Chromium is not installed or launchable: {exc}")
        yield browser
        browser.close()


@contextmanager
def serve_gui(host):
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(host, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("Playwright TapDB test server did not start")
    try:
        yield f"http://127.0.0.1:{port}/tapdb"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def set_json_editor(page, selector, payload):
    page.evaluate(
        """([selector, payload]) => {
            const textarea = document.querySelector(selector);
            window.TapdbJsonEditor.setValue(textarea, JSON.stringify(payload, null, 2));
        }""",
        [selector, payload],
    )
