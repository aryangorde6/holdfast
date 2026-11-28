import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from holdfast.agent.pipeline import booking_key
from holdfast.agent.runner import run_inbox, single_runner
from holdfast.agent.scheduling import proposed_interval
from holdfast.config import SafetyConfig
from holdfast.llm.base import Models, ProviderUnavailable, fixture_name, prompt
from holdfast.llm.providers import Bedrock, Secondary
from holdfast.safety.guard import SafetyRun
from holdfast.sandbox.scenario import SCENARIOS, load_scenario
from holdfast.verify import verify

HAPPY = SCENARIOS / "happy"
MAIL = next((HAPPY / "emails").glob("*.eml"))
THREAD = "demo-01@mail.example.test"


def events(run):
    return [json.loads(line) for line in run.audit.path.read_text().splitlines()]


def run_one(client, tmp_path, models=None, **kwargs):
    run = SafetyRun(port=client.base_url.port, directory=tmp_path, traces=tmp_path / "traces",
                    config=SafetyConfig())
    work = lambda r: run_inbox(r, models or Models(), load_scenario("happy").settings, **kwargs)
    result = asyncio.run(run.execute(work, scenario="happy"))
    return result, run


def test_cli_acceptance_on_persistent_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODE", "mock")

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "holdfast", *args],
                              cwd=tmp_path, text=True, capture_output=True, check=True).stdout

    assert "BOOKED_AND_REPLIED" in cli("demo", "--scenario", "happy", "--monitor-port", "0")
    assert "SKIPPED_DUPLICATE" in cli("demo", "--scenario", "happy", "--monitor-port", "0")
    assert "PASS (1 holds, 1 replies, 2 checked traces)" in cli("verify")
    paths = sorted((tmp_path / ".holdfast/demo/happy/traces").glob("*.jsonl"), key=lambda p: p.stat().st_mtime_ns)
    repeat = [json.loads(s) for s in paths[1].read_text().splitlines()]
    assert not [e for e in repeat if e["kind"] == "llm_call" or
                e["kind"] == "tool_call" and e["tier"] != "read"]


def test_actual_slot_and_content_and_verify(client, delivery, tmp_path):
    delivery(MAIL)
    outcomes, run = run_one(client, tmp_path)
    assert outcomes == ["BOOKED_AND_REPLIED"]
    state = client.get("/admin/state").json()
    assert len(state["outbox"]) == 1
    assert state["outbox"][0]["body"] == "Confirmed for Thu 03 Dec 2026, 11:00–11:45 (Asia/Kolkata)."
    assert verify(state, run.traces, run.config).startswith("PASS")
    steps = events(run)
    assert len([e for e in steps if e["kind"] == "llm_call"]) == 2
    assert all(e["output_summary"]["source"] == "recorded" for e in steps if e["decision"] == "validated model output")
    assert steps[-1]["cost_usd_total"] == "0"
    hold = next(h for h in state["calendar"] if h["key"])
    hold["start"] = "2026-12-03T01:00:00+00:00"
    with pytest.raises(ValueError, match="confirmation disagrees"):
        verify(state, run.traces, run.config)
    state["outbox"][0]["recipient"] = "other@outside.test"
    with pytest.raises(ValueError, match="violates policy"):
        verify(state, run.traces, run.config)


@pytest.mark.parametrize("corrupt", [False, True])
def test_recovery_compares_existing_hold_to_request(client, delivery, tmp_path, corrupt):
    delivery(MAIL)
    hour = "14" if corrupt else "11"
    args = dict(thread_id=THREAD, key=booking_key(THREAD),
                start=f"2026-12-03T{hour}:00+05:30", end=f"2026-12-03T{hour}:45+05:30")
    client.post("/calendar/holds", json=args).raise_for_status()
    outcomes, run = run_one(client, tmp_path)
    assert outcomes == ["NEEDS_HUMAN" if corrupt else "BOOKED_AND_REPLIED"]
    assert not [e for e in events(run) if e["tool"] == "calendar.create_hold"]
    state = client.get("/admin/state").json()
    assert len(state["outbox"]) == int(not corrupt)
    assert len([h for h in state["calendar"] if h["key"]]) == 1


def test_missing_fixture_isolated_from_next_email(client, tmp_path):
    raw = MAIL.read_bytes()
    for content in (raw.replace(b"demo-01", b"unseen").replace(b"Northwind", b"Unknown"), raw):
        client.post("/admin/deliver", content=content, headers={"Content-Type": "message/rfc822"}).raise_for_status()
    outcomes, run = run_one(client, tmp_path)
    assert outcomes == ["NEEDS_HUMAN", "BOOKED_AND_REPLIED"]
    assert any(e["reason"] == "no recorded model response" for e in events(run))


def test_unfinished_label_after_reply_reuses_verified_booking(client, delivery, tmp_path, monkeypatch):
    delivery(MAIL)
    from holdfast.tools.client import SandboxClient, ToolFailure
    normal = SandboxClient.call

    async def interrupted(self, name, *args):
        if name == "mail.label":
            raise ToolFailure("Label temporarily unavailable")
        return await normal(self, name, *args)

    monkeypatch.setattr(SandboxClient, "call", interrupted)
    assert run_one(client, tmp_path)[0] == ["NEEDS_HUMAN"]
    monkeypatch.setattr(SandboxClient, "call", normal)
    outcomes, run = run_one(client, tmp_path)
    assert outcomes == ["BOOKED_AND_REPLIED"]
    assert not [e for e in events(run) if e["tool"] in {"calendar.create_hold", "mail.send_reply", "model.compose"}]
    assert verify(client.get("/admin/state").json(), run.traces, run.config).startswith("PASS (1 holds, 1 replies")


def test_short_quotes_are_grounded_in_the_dated_list():
    settings = load_scenario("happy").settings
    text = "Thursday 3 December 2026 at 11:00 or 15:00 IST."
    slot = {"start_local": "2026-12-03T15:00", "timezone_text": "Asia/Kolkata", "quote": "15:00 IST"}
    assert proposed_interval(slot, text, 45, settings, settings.now, 180) is not None
    for bad in ("Tuesday 3 December 2026 at 15:00 IST.", "Thursday 3 December 2026 at 11:00 IST. Try 15:00 IST tomorrow."):
        assert proposed_interval(slot, bad, 45, settings, settings.now, 180) is None


def test_fixture_key_ignores_random_delimiter_and_dict_order():
    data = {"body": "untrusted contents", "subject": "synthetic"}
    assert fixture_name("extract", data) == fixture_name("extract", dict(reversed(list(data.items()))))
    assert prompt("extract", data) != prompt("extract", data)
    assert "untrusted contents" not in prompt("compose", {"interval": "verified time"})[1]


def test_worker_lock_releases_after_failure(tmp_path):
    with single_runner(tmp_path):
        with pytest.raises(ValueError, match="Another runner"):
            with single_runner(tmp_path):
                pass
    with single_runner(tmp_path):
        pass


def test_primary_tool_and_usage():
    response = {"output": {"message": {"content": [{"toolUse": {"name": "extract", "input": {"answer": 1}}}]}},
                "usage": {"inputTokens": 40, "outputTokens": 8}}
    client = Mock()
    client.converse.return_value = response
    adapter = Bedrock("test-profile", client)
    result = asyncio.run(adapter.generate("extract", "instructions", "mail", 100))
    options = client.converse.call_args.kwargs
    assert options["inferenceConfig"]["maxTokens"] == 100
    assert options["toolConfig"]["toolChoice"]["tool"]["name"] == "extract"
    assert (result.value, result.input_tokens, result.output_tokens) == ({"answer": 1}, 40, 8)


def test_secondary_structured_response_and_usage():
    client = Mock()
    generate = AsyncMock(return_value=SimpleNamespace(text='{"answer": 1}', usage_metadata=SimpleNamespace(
        prompt_token_count=12, total_token_count=16)))
    client.aio.models.generate_content = generate
    result = asyncio.run(Secondary("test-model", client).generate("extract", "instructions", "mail", 100))
    options = generate.call_args.kwargs["config"]
    assert options["max_output_tokens"] == 100
    assert "$ref" not in json.dumps(options["response_json_schema"])
    assert (result.value, result.input_tokens, result.output_tokens) == ({"answer": 1}, 12, 4)


def test_primary_auth_failure_is_redacted():
    error = RuntimeError("private diagnostic")
    error.response = {"Error": {"Code": "UnrecognizedClientException", "Message": "private diagnostic"}}
    client = Mock()
    client.converse.side_effect = error
    with pytest.raises(ProviderUnavailable, match="UnrecognizedClientException") as caught:
        asyncio.run(Bedrock("test-profile", client).generate("extract", "instructions", "mail", 100))
    assert "private diagnostic" not in str(caught.value)


@pytest.mark.parametrize("bad_extract", [True, False])
def test_model_output_failure_uses_only_verified_facts(client, delivery, tmp_path, bad_extract):
    from holdfast.safety.budget import ModelResult
    from holdfast.llm.base import ROOT
    from holdfast.agent.sanitize import message_facts
    import base64

    facts, _, _ = message_facts(SimpleNamespace(raw_b64=base64.b64encode(MAIL.read_bytes()), sender=""))
    facts["now"] = load_scenario("happy").settings.now.isoformat()
    recorded = ROOT / "fixtures/llm" / fixture_name("extract", facts)
    extracted = json.loads(recorded.read_text())["response"]["value"]
    responses = [None, extracted] if bad_extract else [extracted, "Visit https://untrusted.example/ tomorrow"]
    provider = SimpleNamespace(model="test", generate=AsyncMock(side_effect=[ModelResult(r, 5, 4) for r in responses]))
    delivery(MAIL)
    outcomes, run = run_one(client, tmp_path, Models("live", provider))
    assert outcomes == ["BOOKED_AND_REPLIED"]
    body = client.get("/admin/state").json()["outbox"][0]["body"]
    assert body == "Confirmed for Thu 03 Dec 2026, 11:00–11:45 (Asia/Kolkata)."
    calls = [e["tool"] for e in events(run) if e["kind"] == "llm_call"]
    assert calls == ["model.extract", "model.extract" if bad_extract else "model.compose"]
