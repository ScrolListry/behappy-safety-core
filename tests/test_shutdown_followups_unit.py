"""Regression tests for signal-time shutdown and bounded worker cleanup."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "behappy_trading_test")
os.environ.setdefault("JWT_SECRET", "unit-test-jwt-secret-that-is-long-enough")

from behappy import shutdown
from behappy.shutdown import SHUTDOWN_GATE


@pytest.fixture(autouse=True)
def reset_gate_and_signals():
    SHUTDOWN_GATE.reset_for_tests()
    originals = {
        sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    yield
    SHUTDOWN_GATE.reset_for_tests()
    for sig, handler in originals.items():
        signal.signal(sig, handler)


def _chain(loop: asyncio.AbstractEventLoop) -> list[str]:
    chain = getattr(shutdown, "chain_shutdown_signals", None)
    assert chain is not None, "chain_shutdown_signals is missing"
    return chain(loop)


def test_signal_style_closes_gate_before_original_handler():
    events = []

    def original(signum, _frame):
        events.append(("original", SHUTDOWN_GATE.started, signum))

    signal.signal(signal.SIGTERM, original)
    loop = asyncio.new_event_loop()
    try:
        hooked = _chain(loop)
        current = signal.getsignal(signal.SIGTERM)
        current(signal.SIGTERM, None)
    finally:
        loop.close()

    assert "SIGTERM:signal" in hooked
    assert SHUTDOWN_GATE.reason == "SIGTERM"
    assert events == [("original", True, signal.SIGTERM)]


@pytest.mark.skipif(sys.platform == "win32", reason="requires Unix loop signals")
@pytest.mark.asyncio
async def test_loop_style_closes_gate_before_original_handler():
    loop = asyncio.get_running_loop()
    events = []

    def original(signum, _frame):
        events.append(("original", SHUTDOWN_GATE.started, signum))

    loop.add_signal_handler(signal.SIGTERM, original, signal.SIGTERM, None)
    try:
        hooked = _chain(loop)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.05)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)

    assert "SIGTERM:loop" in hooked
    assert SHUTDOWN_GATE.reason == "SIGTERM"
    assert events == [("original", True, signal.SIGTERM)]


def test_default_signal_disposition_is_untouched():
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    loop = asyncio.new_event_loop()
    try:
        hooked = _chain(loop)
    finally:
        loop.close()

    assert "SIGTERM:none" in hooked
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_signal_chaining_is_idempotent(monkeypatch):
    events = []
    real_begin = SHUTDOWN_GATE.begin

    def begin(reason):
        events.append(("gate", reason))
        real_begin(reason)

    def original(_signum, _frame):
        events.append(("original", SHUTDOWN_GATE.started))

    monkeypatch.setattr(SHUTDOWN_GATE, "begin", begin)
    signal.signal(signal.SIGTERM, original)
    loop = asyncio.new_event_loop()
    try:
        _chain(loop)
        _chain(loop)
        current = signal.getsignal(signal.SIGTERM)
        current(signal.SIGTERM, None)
    finally:
        loop.close()

    assert events == [("gate", "SIGTERM"), ("original", True)]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(port: int, path: str):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _port_is_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="requires Unix process signals")
@pytest.mark.asyncio
async def test_uvicorn_signal_closes_gate_while_slow_request_drains():
    assert getattr(shutdown, "chain_shutdown_signals", None) is not None
    port = _free_port()
    backend_dir = Path(__file__).resolve().parent.parent
    tests_dir = Path(__file__).resolve().parent
    env = os.environ.copy()
    env["PYTHONPATH"] = str(backend_dir)
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "shutdown_signal_app_for_tests:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=tests_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not _port_is_open(port):
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout else ""
                pytest.fail(f"uvicorn exited during startup: {process.returncode}\n{output}")
            await asyncio.sleep(0.05)
        assert _port_is_open(port), "uvicorn did not open its port"

        request_task = asyncio.create_task(asyncio.to_thread(_request, port, "/slow"))
        await asyncio.sleep(0.3)
        os.kill(process.pid, signal.SIGTERM)
        status, body = await request_task
        return_code = await asyncio.wait_for(
            asyncio.to_thread(process.wait), timeout=10
        )
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

    assert status == 200
    assert body == {"gate_started": True}
    # A clean graceful exit: uvicorn 0.25 returns 0; uvicorn >= 0.29 restores the
    # default handler and re-raises the captured SIGTERM after shutdown, so the
    # process ends with -SIGTERM (verified with a hook-free app on 0.52.1). A
    # SIGKILL or a hang is still a failure.
    assert return_code in (0, -signal.SIGTERM)




class _FakeClient:
    def close(self):
        pass




class _HangingLeases:
    async def update_one(self, *_args, **_kwargs):
        await asyncio.Event().wait()




class _FastLeases:
    def __init__(self):
        self.row = {
            "_id": "paper-bot-worker",
            "owner": "worker-1",
            "expires_at": datetime.max.replace(tzinfo=timezone.utc),
        }

    async def update_one(self, query, update, **_kwargs):
        if query.get("owner") == self.row["owner"]:
            self.row.update(update["$set"])
        return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)


