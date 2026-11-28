import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import store
from .checkpoint import snapshot
from .faults import perform
from .scenario import SCENARIOS, Interval, Model, load_scenario

MAX_EMAIL_BYTES = 512 * 1024
Identifier = Annotated[str, Field(min_length=1, max_length=1024)]


class Hold(Interval):
    key: Identifier
    thread_id: Identifier


class Reply(Model):
    key: Identifier
    thread_id: Identifier
    body: str = Field(min_length=1, max_length=600)


class ExpectedHold(Interval):
    id: int


class Send(Reply):
    expected_recipient: str | None = None
    expected_hold: ExpectedHold | None = None


class Label(Model):
    label: str = Field(min_length=1, max_length=120)
    message_id: Identifier | None = None


def create_app(database: Path, scenarios: Path = SCENARIOS, default: str = "demo-inbox"):
    storage = store.Store(database)

    @asynccontextmanager
    async def lifespan(app):
        storage.initialize(load_scenario(default, scenarios))
        yield

    async def local_writes(request: Request):
        origin = request.headers.get("origin")
        if request.method == "POST" and origin and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "Cross-origin write refused")

    app = FastAPI(title="Holdfast sandbox", lifespan=lifespan, docs_url=None, redoc_url=None,
                  dependencies=[Depends(local_writes)])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.exception_handler(store.Missing)
    async def missing(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(store.Conflict)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.post("/admin/reset")
    async def reset(scenario: str = default):
        try:
            seed = load_scenario(scenario, scenarios)
        except FileNotFoundError:
            raise HTTPException(404, "Scenario not found") from None
        except (ValueError, ZoneInfoNotFoundError):
            raise HTTPException(422, "Invalid scenario") from None
        with storage.connect(write=True) as db:
            store.reset(db, seed)
        return {"scenario": seed.name}

    @app.post("/admin/deliver")
    async def deliver(request: Request):
        if request.headers.get("content-type", "").partition(";")[0].lower() != "message/rfc822":
            raise HTTPException(415, "Expected message/rfc822")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_EMAIL_BYTES:
                raise HTTPException(413, "Message too large")
            raw.extend(chunk)
        if not raw:
            raise HTTPException(422, "Message is empty")
        with storage.connect(write=True) as db:
            return store.deliver(db, bytes(raw))

    @app.get("/admin/replay-seed")
    async def replay_seed():
        with storage.connect() as db:
            return snapshot(db)

    @app.get("/admin/state")
    async def state():
        with storage.connect() as db:
            return store.state(db)

    @app.get("/clock/now")
    async def clock(request: Request, thread_id: str = ""):
        def now(db):
            config = json.loads(store.one(db, "SELECT settings FROM scenario")["settings"])
            return {"now": config["now"]}
        return await perform(storage, request, thread_id, now)

    @app.get("/mail/messages")
    async def messages(request: Request, unprocessed: bool = False):
        return await perform(storage, request, "", lambda db: store.list_messages(db, unprocessed))

    @app.get("/mail/messages/{id}")
    async def message(request: Request, id: str):
        with storage.connect() as db:
            thread = store.one(db, "SELECT thread_id FROM messages WHERE id=?", (id,))["thread_id"]
        return await perform(storage, request, thread, lambda db: store.message(db, id))

    @app.post("/mail/threads/{id}/labels")
    async def label(request: Request, id: str, data: Label):
        return await perform(storage, request, id,
                             lambda db: store.label_thread(db, id, data.label, data.message_id))

    @app.post("/mail/drafts")
    async def draft(request: Request, data: Reply):
        return await perform(storage, request, data.thread_id,
                             lambda db: store.save_reply(db, data, "draft"))

    @app.post("/mail/send")
    async def send(request: Request, data: Send):
        return await perform(storage, request, data.thread_id,
                             lambda db: store.save_reply(db, data, "sent"))

    @app.get("/mail/replies")
    async def replies(request: Request, key: str, thread_id: str = ""):
        return await perform(storage, request, thread_id, lambda db: store.rows(
            db, "SELECT * FROM replies WHERE key=? ORDER BY id", (key,)))

    @app.get("/calendar/freebusy")
    async def freebusy(request: Request, start: AwareDatetime, end: AwareDatetime, thread_id: str = ""):
        if start >= end:
            raise HTTPException(422, "End must follow start")
        return await perform(storage, request, thread_id, lambda db: store.rows(
            db, "SELECT start,end FROM events WHERE start<? AND end>? ORDER BY start,end",
            (store.utc(end), store.utc(start))))

    @app.post("/calendar/holds")
    async def create_hold(request: Request, data: Hold):
        return await perform(storage, request, data.thread_id, lambda db: store.create_hold(db, data))

    @app.get("/calendar/holds")
    async def holds(request: Request, key: str, thread_id: str = ""):
        return await perform(storage, request, thread_id, lambda db: store.rows(
            db, "SELECT * FROM events WHERE key=? ORDER BY id", (key,)))

    @app.get("/calendar/events/{id}")
    async def event(request: Request, id: int, thread_id: str = ""):
        # Seeded events contribute to free/busy only. Their details stay private.
        return await perform(storage, request, thread_id, lambda db: store.one(
            db, "SELECT * FROM events WHERE id=? AND key IS NOT NULL", (id,)))

    return app
