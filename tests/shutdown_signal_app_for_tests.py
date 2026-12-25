"""Tiny ASGI app used to exercise uvicorn's real signal/drain behavior."""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from behappy.shutdown import SHUTDOWN_GATE, chain_shutdown_signals


@asynccontextmanager
async def lifespan(_app: FastAPI):
    SHUTDOWN_GATE.reset_for_tests()
    chain_shutdown_signals(asyncio.get_running_loop())
    try:
        yield
    finally:
        SHUTDOWN_GATE.begin("test lifespan shutdown")


app = FastAPI(lifespan=lifespan)


@app.get("/slow")
async def slow():
    await asyncio.sleep(1.5)
    return {"gate_started": SHUTDOWN_GATE.started}
