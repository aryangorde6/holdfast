import asyncio
import json
import secrets
import socket
from contextlib import asynccontextmanager, nullcontext
from html import escape
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..safety.audit import checked_events

STATIC = Path(__file__).with_name("static")


class MonitorServer(uvicorn.Server):
    # The command owns process signals and cancellation of the pipeline.
    def capture_signals(self):
        return nullcontext()


def create_monitor(run, connected, recording=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    token = secrets.token_urlsafe(32) if recording is None else ""

    def current_id():
        if recording is not None:
            return recording[0]["run_id"]
        return run.audit.run_id if run.audit is not None else None

    @app.middleware("http")
    async def headers(request, next_handler):
        response = await next_handler(request)
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                                       "connect-src 'self'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        })
        return response

    @app.get("/", response_class=HTMLResponse)
    async def page():
        run_id = current_id()
        if run_id is None:
            raise HTTPException(503, "Run is starting")
        page = (STATIC / "index.html").read_text()
        return (page.replace("__TOKEN__", token).replace("__MODE__", "recorded" if recording is not None else "live")
                .replace("__RUN__", escape(run_id, quote=True)))

    @app.get("/monitor.js")
    async def script():
        return Response((STATIC / "monitor.js").read_bytes(), media_type="text/javascript")

    @app.get("/monitor.css")
    async def style():
        return Response((STATIC / "monitor.css").read_bytes(), media_type="text/css")

    @app.get("/workplace.webp")
    async def gallery():
        return Response((STATIC / "workplace.webp").read_bytes(), media_type="image/webp")

    @app.post("/kill", status_code=202)
    async def kill(request: Request):
        if recording is not None:
            raise HTTPException(409, "Recorded run is read-only")
        origin = request.headers.get("origin")
        if origin is not None and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "Cross-origin write refused")
        if not secrets.compare_digest(request.headers.get("x-run-token", "").encode(), token.encode()):
            raise HTTPException(403, "Invalid run token")
        if not run.active:
            raise HTTPException(409, "Run is no longer active")
        run.switch.trigger()
        return {"status": "stopping"}

    @app.get("/events/{run_id}")
    async def events(run_id: str, request: Request):
        if run_id != current_id():
            raise HTTPException(404, "Run unavailable")
        cursor = request.headers.get("last-event-id", "0")
        if not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 16:
            raise HTTPException(400, "Invalid event cursor")
        since = int(cursor)

        async def stream():
            if recording is not None:
                for event in recording[since:]:
                    yield f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n"
                return
            with run.audit.path.open(encoding="utf-8") as source:
                connected.set()
                while True:
                    for line in source:
                        event = json.loads(line)
                        if event["seq"] > since:
                            yield f"id: {event['seq']}\ndata: {line.rstrip()}\n\n"
                        if event["kind"] == "run_end":
                            return
                    if run.audit.file.closed:
                        return
                    await asyncio.sleep(0.05)

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


@asynccontextmanager
async def monitor(run, port, *, recording=None):
    connected = asyncio.Event()
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen()
        app = create_monitor(run, connected, recording)
        server = MonitorServer(uvicorn.Config(app, log_level="error", access_log=False, ws="none",
                                               proxy_headers=False, lifespan="off", timeout_graceful_shutdown=2))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Monitor did not start")
                await asyncio.sleep(0.01)
            print(f"Monitor http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
            yield connected
        finally:
            server.should_exit = True
            await task


async def inspect_trace(path, port):
    if not 0 <= port <= 65535:
        raise ValueError("Monitor port must be between 0 and 65535")
    # Serve exactly the snapshot whose hash chain was checked, even if the file changes.
    recording = list(checked_events(path))
    async with monitor(None, port, recording=recording):
        await asyncio.Event().wait()
