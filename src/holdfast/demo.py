import multiprocessing
import socket
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import uvicorn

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
