import asyncio
import multiprocessing
import socket
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import uvicorn

from .agent.runner import run_inbox
from .tools.registry import DeliveredMessage
from .sandbox.scenario import SCENARIOS
from .sandbox.server import create_app


def _serve(sock, database, scenario, scenarios):
    config = uvicorn.Config(create_app(database, scenarios, scenario), log_level="error",
                            access_log=False, proxy_headers=False, ws="none")
    uvicorn.Server(config).run(sockets=[sock])


@contextmanager
def local_service(database: Path, scenario: str, scenarios=SCENARIOS):
    # Keeping the bound socket through startup avoids selecting another process's port.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        proc = multiprocessing.get_context("spawn").Process(target=_serve, args=(sock, database, scenario, scenarios))
        proc.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                limit = time.monotonic() + 10
                while time.monotonic() < limit and proc.is_alive():
                    try:
                        client.get("/clock/now", timeout=0.3).raise_for_status()
                        break
                    except httpx.TransportError:
                        time.sleep(0.05)
                else:
                    raise RuntimeError("Demo sandbox failed to start")
                yield port, client
        finally:
            if proc.is_alive():
                proc.terminate()
            proc.join(3)
            if proc.is_alive():
                proc.kill()
                proc.join()


async def deliver_and_run(run, scenario, models, interval):
    outcomes = []
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{run.port}", trust_env=False) as client:
        for index, file in enumerate(scenario.emails):
            if index and interval:
                await asyncio.sleep(interval)
            response = await client.post("/admin/deliver", content=file.read_bytes(),
                                         headers={"Content-Type": "message/rfc822"})
            response.raise_for_status()
            # An explicit redelivery should exercise the duplicate path even for processed messages.
            receipt = DeliveredMessage.model_validate(response.json())
            outcomes.extend(await run_inbox(run, models, scenario.settings, delivered=[receipt]))
    return outcomes
