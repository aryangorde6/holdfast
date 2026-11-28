import asyncio

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .store import Conflict, Store


async def delay(request: Request, milliseconds: int):
    """Observe disconnects before a delayed provider operation can change the database."""
    try:
        async with asyncio.timeout(milliseconds / 1000):
            while True:
                event = await request.receive()
                if event["type"] == "http.disconnect":
                    raise HTTPException(499, "Client disconnected")
    except TimeoutError:
        return


async def perform(store: Store, request: Request, thread: str, operation):
    route = request.scope["route"].path
    endpoint = f"{request.method} {route}"
    generation, fault = store.claim_fault(endpoint, thread)
    if fault:
        if fault.kind == "http_500":
            raise HTTPException(500, "Simulated provider error")
        if fault.kind == "http_429":
            raise HTTPException(429, "Simulated rate limit",
                                headers={"Retry-After": str(fault.retry_after)})
        if fault.kind == "inject":
            return JSONResponse(fault.body)
        if fault.kind in {"slow_ms", "timeout_before_write"}:
            await delay(request, fault.delay_ms)

    with store.connect(write=request.method == "POST") as db:
        if db.execute("SELECT generation FROM scenario").fetchone()[0] != generation:
            raise Conflict("Scenario changed during the request")
        result = operation(db)
        if fault and fault.kind == "lie":
            # Return a normal success payload for a write that never became durable.
            db.rollback()
    if fault and fault.kind == "timeout_after_write":
        await delay(request, fault.delay_ms)
    return result
