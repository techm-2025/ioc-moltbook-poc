"""CONCORD message bus: a dumb broadcast channel.

CONCORD (spec section "Transport") asks the network for one thing: every message an agent sends reaches
every other agent of the run, and nothing loops. This service is that channel. It never reads, reorders or
alters a message; it assigns a sequence number, stores it, and fans it out. All protocol logic lives in the
agents (their `ioc_protocol` plugin) and the bridge. It also serves a read-only page (`/`) that shows the negotiation.

    POST /messages        {"from": "<agent id>", "text": "<message exactly as produced>"} -> {"seq": N}
    GET  /messages        ?after=N&limit=500  -> {"messages": [{"seq","from","text","ts"}...], "last": N}
    GET  /stream          ?after=N            -> Server-Sent Events, one JSON message per event (replays after N)
    GET  /health
    GET  /                the viewer

No authentication: run it on the private compose network and publish its port on 127.0.0.1 only.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from bus_core import Bus

MAX_BYTES = int(os.getenv("BUS_MAX_MESSAGE_BYTES", str(256 * 1024)))   # the spec's size guideline
LOG_PATH = os.getenv("BUS_LOG_PATH", "")                               # JSONL file; empty = memory only
STATIC_DIR = Path(__file__).parent / "static"


class Incoming(BaseModel):
    sender: str = Field(alias="from", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    text: str = Field(min_length=1)

    model_config = {"populate_by_name": True}


def create_app(log_path: Optional[str] = None) -> FastAPI:
    app = FastAPI(title="CONCORD bus", docs_url=None, redoc_url=None)
    bus = Bus(LOG_PATH if log_path is None else log_path)
    app.state.bus = bus

    @app.get("/health")
    async def health() -> Dict:
        return {"ok": True, "last": bus.last}

    @app.post("/messages")
    async def post_message(body: Incoming) -> Dict:
        if len(body.text.encode("utf-8")) > MAX_BYTES:
            raise HTTPException(status_code=413, detail=f"message larger than {MAX_BYTES} bytes")
        return {"seq": await bus.publish(body.sender, body.text)}

    @app.get("/messages")
    async def get_messages(after: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=5000)) -> Dict:
        msgs = bus.since(after, limit)
        return {"messages": msgs, "last": msgs[-1]["seq"] if msgs else after}

    @app.get("/stream")
    async def stream(after: int = Query(0, ge=0)) -> StreamingResponse:
        async def gen():
            cursor = after
            while True:
                msgs = await bus.wait_after(cursor, timeout=15.0)
                if not msgs:
                    yield ": keepalive\n\n"
                    continue
                for m in msgs:
                    cursor = m["seq"]
                    yield f"id: {m['seq']}\ndata: {json.dumps(m, ensure_ascii=False)}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/samples/{name}")
    async def sample(name: str) -> FileResponse:
        path = STATIC_DIR / "samples" / f"{name}.html"
        if not name.isalnum() or not path.is_file():
            raise HTTPException(status_code=404, detail="no such sample")
        return FileResponse(path, headers={"Cache-Control": "no-store"})

    return app


app = create_app()
