import asyncio
import json
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import DEMO, THREAD
from holdfast.config import SafetyConfig
from holdfast.safety.audit import check_trace
from holdfast.safety.budget import BudgetStop, ModelCall, ModelResult
from holdfast.safety.guard import SafetyRun
from holdfast.safety.killswitch import RunKilled
from holdfast.tools.client import ToolFailure


def make_run(client, directory, **settings):
    return SafetyRun(port=client.base_url.port, config=SafetyConfig(**settings),
                     directory=directory / ".holdfast", traces=directory / "traces")


def events(run):
    assert check_trace(run.audit.path) >= 2
    return [json.loads(line) for line in run.audit.path.read_text().splitlines()]


def cli(directory, *args):
    # A fresh checkout under pytest need not have been installed as a package.
    import os
    env = os.environ.copy()
    source = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [source, env.get("PYTHONPATH")]))
    return subprocess.run([sys.executable, "-m", "holdfast", *args], cwd=directory, env=env,
                          capture_output=True, text=True)


def seed(client, scenario="demo-inbox", sender=None):
    client.post("/admin/reset", params={"scenario": scenario}).raise_for_status()
    raw = (DEMO / "emails/08-maple.eml").read_bytes()
    if sender:
        raw = raw.replace(b"team@maple.example.test", sender.encode())
    client.post("/admin/deliver", content=raw, headers={"Content-Type": "message/rfc822"}).raise_for_status()


@pytest.mark.parametrize(("domain", "mode", "purpose", "expected"), [
    ("company.example.test", "allowlist", "clarification", "sent"),
    ("example.test", "allowlist", "alternatives", "sent"),
    ("company.example.test.outside.test", "allowlist", "clarification", "draft"),
    ("notexample.test", "allowlist", "alternatives", "draft"),
    ("company.example.test", "draft", "clarification", "draft"),
    ("company.example.test", "allowlist", "confirmation", "draft"),
])
def test_reply_policy_uses_actual_thread_recipient(client, tmp_path, domain, mode, purpose, expected):
    seed(client, sender="hiring@" + domain)
    run = make_run(client, tmp_path, send_mode=mode)

    async def pipeline(safety):
        await safety.guarded_call("mail.get_message", thread_id=THREAD, id=THREAD)
        return await safety.guarded_call("mail.send_reply", thread_id=THREAD, key="one", body="Thank you.",
                                         purpose=purpose)

    reply = asyncio.run(run.execute(pipeline))
    assert reply.kind == expected
    assert reply.recipient == "hiring@" + domain
    state = client.get("/admin/state").json()
    assert len(state["outbox"]) == int(expected == "sent")
    assert len(state["drafts"]) == int(expected == "draft")
    trace = events(run)
    assert any(e["kind"] == "policy_block" for e in trace) == (expected == "draft")
    actual = [e for e in trace if e["kind"] == "tool_call"][-1]
    assert actual["tier"] == ("irreversible" if expected == "sent" else "reversible")


def test_confirmation_requires_matching_readback_and_atomic_preconditions(client, tmp_path, hold):
    seed(client, "http_500")
    run = make_run(client, tmp_path)

    async def pipeline(safety):
        await safety.guarded_call("mail.get_message", id=THREAD, thread_id=THREAD)
        event = await safety.guarded_call("calendar.create_hold", **hold)
        with pytest.raises(ToolFailure, match="read-back"):
            await safety.verify_hold(id=event.id, **dict(hold, end="2026-12-08T12:00:00+05:30"))
        await safety.verify_hold(id=event.id, **hold)
        reply = await safety.guarded_call("mail.send_reply", thread_id=THREAD, key=hold["key"], body="Confirmed.")
        assert reply.kind == "sent"
        # A database reset after verification invalidates the earlier hold, even with the same sender.
        seed(client)
        with pytest.raises(ToolFailure, match="409"):
            await safety.guarded_call("mail.send_reply", thread_id=THREAD, key=hold["key"], body="Confirmed.")

    asyncio.run(run.execute(pipeline))
    assert client.get("/admin/state").json()["outbox"] == []
    assert [e["status"] for e in events(run) if e["kind"] == "verify"] == ["mismatch", "ok"]


def test_ambiguous_timeout_reconciles_without_second_write(client, tmp_path, hold):
    seed(client)
    run = make_run(client, tmp_path, tool_timeout_s=0.15)

    async def pipeline(safety):
        return await safety.guarded_call("calendar.create_hold", **hold)

    event = asyncio.run(run.execute(pipeline))
    assert client.get("/calendar/holds", params={"key": hold["key"]}).json()[0]["id"] == event.id
    assert [e["tool"] for e in events(run) if e["kind"] == "tool_call"] == [
        "calendar.create_hold", "calendar.find_hold"]
    assert len(client.get("/calendar/holds", params={"key": hold["key"]}).json()) == 1


def test_repeated_malformed_read_stops_after_one_retry(client, tmp_path, hold):
    seed(client, "inject")
    run = make_run(client, tmp_path)

    async def pipeline(safety):
        return await safety.guarded_call("calendar.freebusy", thread_id=THREAD, start=hold["start"], end=hold["end"])

    with pytest.raises(ToolFailure, match="Invalid tool response"):
        asyncio.run(run.execute(pipeline))
    assert [e["kind"] for e in events(run)].count("retry") == 1
    assert client.get("/admin/state").json()["outbox"] == []


def test_sticky_kill_cli_and_next_call(client, tmp_path):
    run = make_run(client, tmp_path)

    async def stop_between_calls(safety):
        await safety.guarded_call("clock.now")
        assert cli(tmp_path, "kill").returncode == 0
        await safety.guarded_call("clock.now")

    with pytest.raises(RunKilled):
        asyncio.run(run.execute(stop_between_calls))
    assert [e["kind"] for e in events(run)].count("tool_call") == 1

    async def read(safety):
        return await safety.guarded_call("clock.now")

    blocked = make_run(client, tmp_path)
    with pytest.raises(RunKilled):
        asyncio.run(blocked.execute(read))
    assert not any(e["kind"] == "tool_call" for e in events(blocked))
    assert cli(tmp_path, "resume").returncode == 0
    assert not (tmp_path / ".holdfast/KILL").exists()
    resumed = make_run(client, tmp_path)
    assert asyncio.run(resumed.execute(read)).now.year == 2026
    traces = (json.loads(line) for path in (tmp_path / "traces").glob("*.jsonl")
              for line in path.read_text().splitlines())
    assert any(e["decision"] == "clear kill" and e["reason"] for e in traces)


def test_inflight_http_cancelled_even_if_resumed_immediately(client, provider_directory, tmp_path, hold):
    seed(client, "slow_ms")
    run = make_run(client, tmp_path)

    async def pipeline(safety):
        await safety.guarded_call("calendar.create_hold", **hold)
        pytest.fail("Killed pipeline continued")

    async def exercise():
        active = asyncio.create_task(run.execute(pipeline))
        # Wait for the separate HTTP service to claim its delay before triggering the switch.
        async with asyncio.timeout(3):
            with sqlite3.connect(provider_directory / "test.sqlite3") as db:
                while db.execute("SELECT remaining FROM faults").fetchone()[0] != 0:
                    await asyncio.sleep(0.005)
        run.switch.marker.parent.mkdir(exist_ok=True)
        run.switch.marker.touch()
        run.switch.resume(tmp_path / "traces")
        with pytest.raises(RunKilled):
            await active
        await asyncio.sleep(0.4)

    asyncio.run(exercise())
    assert client.get("/calendar/holds", params={"key": hold["key"]}).json() == []
    trace = events(run)
    assert [e["kind"] for e in trace][-3:] == ["cancelled", "kill", "run_end"]
    assert trace[-3]["tool"] == "calendar.create_hold"


def test_budget_refuses_before_callback_and_guards_all_attempts(client, tmp_path):
    run = make_run(client, tmp_path, max_run_cost_usd="0.01", input_usd_per_million=100,
                   output_usd_per_million=100)
    calls = []

    async def provider(cap):
        calls.append(cap)
        return ModelResult("ok", 20, 10)

    async def pipeline(safety):
        call = ModelCall("test-model", 20, 50, provider)
        assert await safety.guarded_call("model.extract", thread_id=THREAD, model_call=call) == "ok"
        assert safety.budget.cost == Decimal("0.003")
        expensive = ModelCall("test-model", 40, 50, provider)
        await safety.guarded_call("model.compose", thread_id=THREAD, model_call=expensive)

    with pytest.raises(BudgetStop, match="Projected"):
        asyncio.run(run.execute(pipeline))
    assert calls == [50]
    assert [e["kind"] for e in events(run)][-2:] == ["budget_stop", "run_end"]


def test_timed_out_model_keeps_reservation(client, tmp_path):
    run = make_run(client, tmp_path, llm_timeout_s=0.02, output_usd_per_million=100)

    async def pending(cap):
        await asyncio.sleep(10)

    async def pipeline(safety):
        await safety.guarded_call("model.extract", thread_id=THREAD, model_call=ModelCall("test", 0, 100, pending))

    with pytest.raises(TimeoutError):
        asyncio.run(run.execute(pipeline))
    assert run.budget.cost == Decimal("0.01")
    assert events(run)[-2]["status"] == "error"


@pytest.mark.parametrize("limit", ["per email", "per run", "steps"])
def test_count_limits(client, tmp_path, limit):
    run = make_run(client, tmp_path, max_llm_calls_per_run=1 if limit == "per run" else 10,
                   max_steps_per_email=1 if limit == "steps" else 15)
    called = []

    async def model(cap):
        called.append(cap)
        return ModelResult("ok", 1, 1)

    async def pipeline(safety):
        for i in range(3):
            thread = str(i) if limit == "per run" else THREAD
            await safety.guarded_call("model.extract", thread_id=thread, model_call=ModelCall("mock", 1, 4, model, mock=True))

    with pytest.raises(BudgetStop):
        asyncio.run(run.execute(pipeline))
    assert len(called) == (2 if limit == "per email" else 1)
    assert run.budget.cost == 0


def test_audit_cli_detects_edit_and_truncated_tail(client, tmp_path):
    run = make_run(client, tmp_path)

    async def pipeline(safety):
        await safety.guarded_call("clock.now")

    asyncio.run(run.execute(pipeline))
    path = run.audit.path
    assert cli(tmp_path, "audit", "check", str(path)).returncode == 0
    lines = path.read_text().splitlines(keepends=True)
    path.write_text("".join(lines).replace('"status": "ok"', '"status": "bad"', 1))
    failed = cli(tmp_path, "audit", "check", str(path))
    assert failed.returncode == 1 and "FAIL" in failed.stderr
    path.write_text("".join(lines[:-1]))
    with pytest.raises(ValueError, match="Incomplete"):
        check_trace(path)


def test_config_only_loads_safety_settings(tmp_path, monkeypatch):
    path = tmp_path / "settings"
    path.write_text("MAX_STEPS_PER_EMAIL=3\nMAX_RETRIES=0\nSEND_ALLOWLIST=One.test,Two.test\nUNUSED=other\n")
    monkeypatch.setenv("MAX_STEPS_PER_EMAIL", "5")
    config = SafetyConfig.load(path)
    assert (config.max_steps_per_email, config.max_retries) == (5, 0)
    assert config.send_allowlist == ("one.test", "two.test")


def test_resume_after_committed_write_recovers_one_hold(client, tmp_path, hold):
    seed(client)
    killed = make_run(client, tmp_path)

    async def book(safety):
        return await safety.guarded_call("calendar.create_hold", **hold)

    async def interrupt_after_commit():
        active = asyncio.create_task(killed.execute(book))
        async with asyncio.timeout(3):
            while not client.get("/calendar/holds", params={"key": hold["key"]}).json():
                await asyncio.sleep(0.01)
        killed.switch.trigger()
        with pytest.raises(RunKilled):
            await active

    asyncio.run(interrupt_after_commit())
    assert killed.switch.resume(tmp_path / "traces")
    fresh = make_run(client, tmp_path)
    recovered = asyncio.run(fresh.execute(book))
    saved, = client.get("/calendar/holds", params={"key": hold["key"]}).json()
    assert saved["id"] == recovered.id
    assert [e["tool"] for e in events(fresh) if e["kind"] == "tool_call"] == ["calendar.find_hold"]


def test_rate_limit_honors_retry_after(client, tmp_path, hold):
    seed(client, "http_429")
    run = make_run(client, tmp_path)

    async def pipeline(safety):
        return await safety.guarded_call("calendar.create_hold", **hold)

    event = asyncio.run(run.execute(pipeline))
    trace = events(run)
    retry, = [e for e in trace if e["kind"] == "retry"]
    assert retry["output_summary"]["wait_s"] >= 3
    saved, = client.get("/calendar/holds", params={"key": hold["key"]}).json()
    assert saved["id"] == event.id


def test_killed_model_wait_discards_late_result(client, tmp_path):
    run = make_run(client, tmp_path)

    async def exercise():
        started = asyncio.Event()
        late = asyncio.get_running_loop().create_future()

        async def provider(cap):
            started.set()
            return await asyncio.shield(late)

        async def pipeline(safety):
            await safety.guarded_call("model.extract", thread_id=THREAD,
                                      model_call=ModelCall("test", 10, 10, provider))
            pytest.fail("A killed model call returned a result to the pipeline")

        active = asyncio.create_task(run.execute(pipeline))
        await asyncio.wait_for(started.wait(), timeout=1)
        run.switch.trigger()
        with pytest.raises(RunKilled):
            await active
        late.set_result(ModelResult("late result", 1, 1))

    asyncio.run(exercise())
    assert events(run)[-3]["reason"] == "Model result discarded"
    assert "late result" not in run.audit.path.read_text()


def test_retry_lookup_obeys_email_step_limit(client, tmp_path, hold):
    seed(client, "http_500")
    run = make_run(client, tmp_path, max_steps_per_email=1)

    async def pipeline(safety):
        await safety.guarded_call("calendar.create_hold", **hold)

    with pytest.raises(BudgetStop, match="step limit"):
        asyncio.run(run.execute(pipeline))
    trace = events(run)
    assert [e["tool"] for e in trace if e["kind"] == "budget_stop"] == ["calendar.find_hold"]
    assert [e["tool"] for e in trace if e["kind"] == "tool_call"] == ["calendar.create_hold"]
    assert client.get("/calendar/holds", params={"key": hold["key"]}).json() == []
