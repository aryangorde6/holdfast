import json
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "scenarios" / "demo-inbox"
THREAD = "demo-08@mail.example.test"


@pytest.fixture(scope="session")
def provider_directory(tmp_path_factory):
    return tmp_path_factory.mktemp("provider")


@pytest.fixture(scope="session")
def sandbox(provider_directory):
    work = provider_directory
    scenarios = work / "scenarios"
    shutil.copytree(DEMO, scenarios / "demo-inbox")
    for kind in ("lie", "http_429", "http_500", "timeout_before_write", "slow_ms", "inject"):
        folder = scenarios / kind
        shutil.copytree(DEMO, folder)
        fault = {"endpoint": "POST /calendar/holds", "thread_id": THREAD, "kind": kind,
                 "delay_ms": 350, "retry_after": 3}
        if kind == "inject":
            fault.update(endpoint="GET /calendar/freebusy", body={"unexpected": "field"}, times=2)
        (folder / "faults.json").write_text(json.dumps([fault]))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    address = f"http://127.0.0.1:{port}"
    with httpx.Client(base_url=address, trust_env=False) as client:
        process = subprocess.Popen(
            [sys.executable, "-m", "holdfast", "sandbox", "--port", str(port),
             "--db", str(work / "test.sqlite3"), "--scenarios-dir", str(scenarios)],
            cwd=ROOT,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    pytest.fail("Sandbox exited before accepting connections")
                try:
                    client.get("/clock/now", timeout=0.5).raise_for_status()
                    break
                except httpx.TransportError:
                    time.sleep(0.05)
            else:
                pytest.fail("Sandbox did not start")
            yield client
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@pytest.fixture
def client(sandbox):
    sandbox.post("/admin/reset", params={"scenario": "demo-inbox"}).raise_for_status()
    return sandbox


@pytest.fixture
def delivery(client):
    def deliver(path=DEMO):
        result = subprocess.run(
            [sys.executable, "-m", "holdfast", "deliver", str(path), "--port",
             str(client.base_url.port)], cwd=ROOT, text=True, capture_output=True, check=True)
        return result.stdout
    return deliver


@pytest.fixture
def hold():
    return {"thread_id": THREAD, "key": "recovery-example", "start": "2026-12-08T11:00:00+05:30",
            "end": "2026-12-08T11:45:00+05:30"}
