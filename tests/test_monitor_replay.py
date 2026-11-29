import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

from holdfast.agent.runner import run_inbox
from holdfast.cli import monitored_run
from holdfast.config import SafetyConfig
from holdfast.llm.base import Models
from holdfast.monitor.server import create_monitor
from holdfast.replay import read_events, replay
from holdfast.safety.audit import Audit, FIRST_HASH, digest
from holdfast.safety.budget import BudgetStop, ModelResult
from holdfast.safety.guard import SafetyRun
from holdfast.sandbox.scenario import load_scenario


def cli(work, *args):
    return subprocess.run([sys.executable, "-m", "holdfast", *args], cwd=work, text=True,
                          capture_output=True, env={**os.environ, "LLM_MODE": "mock"}, timeout=25)


def token(page):
    return re.search(r'name="run-token" content="([^"]+)"', page.text)[1]


def test_monitor_scopes_controls_and_resumes_stream(tmp_path):
    async def check():
        run = SafetyRun(directory=tmp_path, config=SafetyConfig())
        run.audit = Audit(tmp_path / "traces")
        run._task = asyncio.current_task()
        run.record("run_start", input={"scenario": "happy"})
        run.record("email_start", input={"message_id": "example"})
        connected = asyncio.Event()
        app = create_monitor(run, connected)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            page = await client.get("/")
            key = token(page)
            assert page.headers["cache-control"] == "no-store"
            assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
            assert "img-src 'self'" in page.headers["content-security-policy"]
            photo = await client.get("/workplace.webp")
            assert photo.headers["content-type"] == "image/webp"
            assert photo.content[8:12] == b"WEBP"
            assert "access-control-allow-origin" not in page.headers
            assert (await client.get("/", headers={"Host": "other.test"})).status_code == 400
            for headers in ({}, {"X-Run-Token": "stale"}, {"X-Run-Token": key, "Origin": "http://127.0.0.1:1234"}):
                assert (await client.post("/kill", headers=headers)).status_code == 403
            assert not run.switch.marker.exists()
            url = "/events/" + run.audit.run_id
            assert (await client.get(url, headers={"Last-Event-ID": "-1"})).status_code == 400
            assert (await client.get("/events/old-run")).status_code == 404
            assert (await client.post("/kill", headers={"X-Run-Token": key})).status_code == 202
            assert run.switch.marker.exists()
            run._task = None
            assert (await client.post("/kill", headers={"X-Run-Token": key})).status_code == 409
            run.record("run_end", status="killed")
            run.audit.close()
            events = await client.get(url, headers={"Last-Event-ID": "1"})
            assert events.headers["content-type"].startswith("text/event-stream")
            assert [s for s in events.text.splitlines() if s.startswith("id:")] == ["id: 2", "id: 3"]
            assert key not in events.text and connected.is_set()
            assert (await client.post("/kill", headers={"X-Run-Token": key})).status_code == 409
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_monitor(run, connected)),
                                     base_url="http://127.0.0.1") as client:
            assert token(await client.get("/")) != key
            assert (await client.post("/kill", headers={"X-Run-Token": key})).status_code == 403

    asyncio.run(check())


def test_inspect_opens_completed_trace_read_only(tmp_path):
    audit = Audit(tmp_path)
    audit.event("run_start", input={"scenario": "happy"})
    audit.event("run_end", status="ok")
    audit.close()
    process = subprocess.Popen(
        [sys.executable, "-m", "holdfast", "inspect", str(audit.path), "--monitor-port", "0"],
        cwd=tmp_path, stdout=subprocess.PIPE, text=True)
    try:
        address = process.stdout.readline().strip().removeprefix("Monitor ")
        with httpx.Client(base_url=address, trust_env=False, timeout=3) as client:
            page = client.get("/")
            assert 'name="run-mode" content="recorded"' in page.text
            assert 'name="run-token" content=""' in page.text
            assert client.post("/kill").status_code == 409
            audit.path.write_text("{}\n")
            events = client.get("/events/" + audit.run_id, headers={"Last-Event-ID": "1"})
            assert [s for s in events.text.splitlines() if s.startswith("id:")] == ["id: 2"]
            assert '"kind": "run_end"' in events.text
    finally:
        process.terminate()
        process.wait(timeout=5)
    invalid = cli(tmp_path, "inspect", str(audit.path), "--monitor-port", "0")
    assert invalid.returncode == 1 and "Invalid audit record" in invalid.stderr


@pytest.mark.parametrize("scenario,committed", [("kill-mid-write", 0), ("timeout-after-write", 1)])
def test_monitor_kill_then_resume_on_either_side_of_commit(tmp_path, scenario, committed):
    process = subprocess.Popen(
        [sys.executable, "-m", "holdfast", "demo", "--scenario", scenario, "--monitor-port", "0", "--wait-for-monitor"],
        cwd=tmp_path, env={**os.environ, "LLM_MODE": "mock"}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        trace_dir = tmp_path / process.stdout.readline().strip().removeprefix("Trace ")
        address = process.stdout.readline().strip().removeprefix("Monitor ")
        db = trace_dir.parent / "sandbox.sqlite3"
        with httpx.Client(base_url=address, trust_env=False, timeout=8) as client:
            page = client.get("/")
            run_id = re.search(r'name="run-id" content="([^"]+)"', page.text)[1]
            observed = []
            with client.stream("GET", "/events/" + run_id) as connection:
                for line in connection.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    observed.append(event)
                    if event["kind"] == "tool_call" and event["tool"] == "calendar.create_hold":
                        with sqlite3.connect(db, isolation_level=None) as conn:
                            deadline = time.monotonic() + 2
                            while (conn.execute("SELECT remaining FROM faults WHERE thread_id=?", (event["thread_id"],)).fetchone()[0]
                                   or conn.execute("SELECT COUNT(*) FROM events WHERE key IS NOT NULL").fetchone()[0] != committed):
                                assert time.monotonic() < deadline
                                time.sleep(0.01)
                        assert client.post("/kill", headers={"X-Run-Token": token(page)}).status_code == 202
            assert [e["kind"] for e in observed[-3:]] == ["cancelled", "kill", "run_end"]
            assert observed[-3]["tool"] == "calendar.create_hold"
        assert process.wait(timeout=5) == 1
        assert (tmp_path / ".holdfast/KILL").exists()
        assert "decisions matched" in replay(trace_dir / (run_id + ".jsonl"))
        assert cli(tmp_path, "resume").returncode == 0
        resumed = cli(tmp_path, "demo", "--scenario", scenario, "--monitor-port", "0")
        assert "PASS (1 holds, 1 replies, 2 checked traces)" in resumed.stdout, resumed.stderr
        recovered, = (p for p in trace_dir.glob("*.jsonl") if p.stem != run_id)
        assert "decisions matched" in replay(recovered)
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)


def test_replay_uses_recorded_retry_and_seed_and_reports_changed_decision(tmp_path, client):
    scenario = load_scenario("happy")
    client.post("/admin/deliver", content=scenario.emails[0].read_bytes(),
                headers={"Content-Type": "message/rfc822"}).raise_for_status()

    class TestProvider:
        model = "test-provider"
        attempts = 0

        async def generate(self, task, system, user, limit):
            self.attempts += 1
            # The second response deliberately differs from the bundled recording for this email.
            value = None if self.attempts == 1 else dict(kind="other", proposed_slots=[], windows=[], duration_min=None,
                addressed_to_an_ai_assistant=False, asks_for_secrets=False, pressure_or_authority_claim=False)
            return ModelResult(value, 300, 50)

    args = SimpleNamespace(command="run", monitor_port=0, wait_for_monitor=False)
    provider = TestProvider()
    models = Models("live", provider)
    run = SafetyRun(port=client.base_url.port, config=SafetyConfig(), directory=tmp_path, traces=tmp_path / "traces")
    result = asyncio.run(monitored_run(run, args, client, scenario, models,
                                     lambda r: run_inbox(r, models, scenario.settings)))
    assert result == ["NOT_SCHEDULING"] and provider.attempts == 2
    original = run.audit.path
    before = client.get("/admin/state").json()
    assert "decisions matched" in replay(original)
    assert client.get("/admin/state").json() == before

    events = read_events(original)
    altered = original.with_name("altered.jsonl")
    next(e for e in events if e["kind"] == "outcome")["decision"] = "NEEDS_HUMAN"
    altered.write_text("".join(json.dumps(e) + "\n" for e in events))
    with pytest.raises(ValueError, match="Invalid audit record"):
        replay(altered)
    previous = FIRST_HASH
    with altered.open("w") as destination:
        for event in events:
            del event["hash"]
            event["prev_hash"] = previous
            event["hash"] = previous = digest(event)
            destination.write(json.dumps(event) + "\n")
    with pytest.raises(ValueError, match=r"(?s)Decision mismatch.*NEEDS_HUMAN.*NOT_SCHEDULING"):
        replay(altered)
    seed = run.traces / "inputs" / (events[0]["input"]["seed_hash"] + ".json")
    seed.write_text("[]")
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        replay(original)


def test_replay_of_mail_delivered_between_inbox_polls(tmp_path, client):
    scenario = load_scenario("happy")
    run = SafetyRun(port=client.base_url.port, config=SafetyConfig(send_mode="draft"),
                    directory=tmp_path, traces=tmp_path / "traces")
    models = Models()

    async def process_arrival(r):
        assert await run_inbox(r, models, scenario.settings) == []
        client.post("/admin/deliver", content=scenario.emails[0].read_bytes(),
                    headers={"Content-Type": "message/rfc822"}).raise_for_status()
        return await run_inbox(r, models, scenario.settings)

    args = SimpleNamespace(command="run", monitor_port=0, wait_for_monitor=False)
    assert asyncio.run(monitored_run(run, args, client, scenario, models, process_arrival)) == ["BOOKED_DRAFTED"]
    events = read_events(run.audit.path)
    assert any(e["kind"] == "policy_block" and e["reason"] for e in events)
    assert "decisions matched" in replay(run.audit.path)
    archived, = (run.traces / "inputs").glob("*.eml")
    assert archived.read_bytes() == scenario.emails[0].read_bytes()


def test_replay_charges_original_budget_without_contacting_provider(tmp_path, client):
    scenario = load_scenario("happy")
    client.post("/admin/deliver", content=scenario.emails[0].read_bytes(),
                headers={"Content-Type": "message/rfc822"}).raise_for_status()
    args = SimpleNamespace(command="run", monitor_port=0, wait_for_monitor=False)
    run = SafetyRun(port=client.base_url.port, config=SafetyConfig(max_run_cost_usd=0),
                    directory=tmp_path, traces=tmp_path / "traces")
    models = Models("live", SimpleNamespace(model="test-provider"))
    with pytest.raises(BudgetStop, match="Projected cost"):
        asyncio.run(monitored_run(run, args, client, scenario, models,
                                  lambda r: run_inbox(r, models, scenario.settings)))
    assert "decisions matched" in replay(run.audit.path)
