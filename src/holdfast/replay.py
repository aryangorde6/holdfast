import asyncio
import difflib
import hashlib
import json
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .agent.runner import run_inbox
from .config import SafetyConfig
from .demo import deliver_and_run, local_service
from .llm.base import InvalidOutput, MissingFixture, Models, ProviderUnavailable
from .safety.audit import checked_events
from .safety.budget import BudgetStop, ModelResult
from .safety.guard import SafetyRun
from .safety.killswitch import RunKilled
from .sandbox.checkpoint import read_asset, restore, scenario_fingerprint, seed_bytes, state_fingerprint
from .sandbox.scenario import load_scenario


class ReplayMismatch(ProviderUnavailable):
    pass


class RecordedModels(Models):
    """Feed recorded responses through the normal guard, validation and accounting."""
    def __init__(self, events, mode):
        super().__init__("replay")
        self.was_mock = mode == "mock"
        self.calls = deque()
        pending = None
        for event in events:
            if event["kind"] == "llm_call":
                pending = event
            elif pending and event["kind"] in {"tool_result", "cancelled"}:
                if (event["tool"], event["thread_id"]) != (pending["tool"], pending["thread_id"]):
                    raise ValueError("Model call has no matching result in the trace")
                self.calls.append((pending, event))
                pending = None
        if pending:
            raise ValueError("Trace ends with an unanswered model call")

    def identity(self, task, thread, filename):
        if self.calls:
            call = self.calls[0][0]
            return call["model"], call["input"].get("mock", call["model"] == "mock")
        return ("mock" if self.was_mock else "recorded"), self.was_mock

    async def response(self, task, thread, filename, system, user, limit):
        if not self.calls:
            raise ReplayMismatch(f"Unexpected model.{task} call for {thread}")
        call, result = self.calls.popleft()
        if (call["tool"] != "model." + task or call["thread_id"] != thread
                or call["input"].get("fixture", filename) != filename):
            raise ReplayMismatch(f"Model input differs at original event {call['seq']} for {thread}")
        if result["kind"] == "cancelled":
            await asyncio.Future()
        if result["status"] == "error" and not result["tokens"]:
            errors = {"InvalidOutput": InvalidOutput, "MissingFixture": MissingFixture,
                      "ProviderUnavailable": ProviderUnavailable, "TimeoutError": TimeoutError}
            error = errors.get(result["reason"])
            if error is None:
                raise ReplayMismatch(f"Unsupported model error at event {result['seq']}")
            fallback = "no recorded model response" if error is MissingFixture else "Recorded model failure"
            detail = result["output_summary"] or {}
            raise error(detail.get("message", fallback))
        usage = result["tokens"]
        if result["output_summary"] is not None and "value" in result["output_summary"]:
            record = ModelResult(result["output_summary"]["value"], usage["input"], usage["output"])
        elif call["model"] == "mock":
            # Earlier mock traces named a committed fixture instead of embedding its response.
            _, record = await Models().response(task, thread, filename, system, user, limit)
            if (record.input_tokens, record.output_tokens) != (usage["input"], usage["output"]):
                raise ReplayMismatch("Legacy fixture token counts differ")
        else:
            raise ReplayMismatch("This older live trace does not contain the model response")
        return "recorded", record


class ReplayRun(SafetyRun):
    """Reapply an operator stop at the corresponding operation in the isolated run."""
    def __init__(self, events, **kwargs):
        super().__init__(**kwargs)
        self.stop_at = None
        self.delay = 0
        if events[-1]["status"] == "killed":
            end = next(i for i, e in enumerate(events) if e["kind"] == "kill")
            previous = events[end - 1]
            if previous["kind"] == "cancelled":
                call = next(e for e in reversed(events[:end - 1]) if e["kind"] in {"llm_call", "tool_call"}
                            and e["tool"] == previous["tool"] and e["thread_id"] == previous["thread_id"])
                self.stop_at = call["seq"]
                self.delay = (previous["duration_ms"] or 0) / 1000
            else:
                self.stop_at = previous["seq"]

    def record(self, kind, **fields):
        super().record(kind, **fields)
        if self.audit.seq == self.stop_at:
            if self.delay:
                asyncio.get_running_loop().call_later(self.delay, self.switch.trigger)
            else:
                self.switch.trigger()


def decisions(events, *, legacy=False):
    items = []
    for event in events:
        kind = event["kind"]
        write = kind == "tool_call" and event["tier"] != "read"
        if not write and kind not in {"decision", "policy_block", "retry", "reconcile", "verify", "outcome",
                                      "cancelled", "kill", "budget_stop", "run_end"}:
            continue
        data = {k: event[k] for k in ("kind", "thread_id", "tool", "step", "decision", "reason", "status", "policy")
                if event[k] is not None}
        if legacy and kind == "decision":
            data.pop("reason", None)
        if event["input"] is not None:
            data["input"] = event["input"]
        if isinstance(event["output_summary"], dict):
            # Provider provenance and randomized retry backoff do not change the scheduling decision.
            detail = {k: v for k, v in event["output_summary"].items() if k not in {"source", "wait_s"}}
            if detail:
                data["evidence"] = detail
        items.append(json.dumps(data, sort_keys=True, ensure_ascii=False))
    return items


async def replay_polls(run, scenario, models, events, directory, initial_ids):
    batches = []
    mail_inputs = {}
    for event in events:
        if event["kind"] == "tool_call" and event["tool"] == "mail.list_unprocessed" and event["step"] == 1:
            batches.append([])
        elif event["kind"] == "email_start":
            batches[-1].append(event["input"]["message_id"])
        elif event["kind"] == "tool_result" and event["tool"] == "mail.get_message" and event["status"] == "ok":
            mail = event["output_summary"]
            mail_inputs[mail["id"]] = mail.get("mail_hash")
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{run.port}", trust_env=False) as client:
        for batch in batches:
            for mid in batch:
                if mid not in initial_ids:
                    raw = read_asset(directory, mail_inputs.get(mid), ".eml")
                    receipt = await client.post("/admin/deliver", content=raw, headers={"Content-Type": "message/rfc822"})
                    receipt.raise_for_status()
                    initial_ids.add(mid)
            await run_inbox(run, models, scenario.settings)


def read_events(path):
    return list(checked_events(path))


def replay(path: Path, *, pack=None):
    events = read_events(path)
    header = events[0]["input"]
    if not isinstance(header, dict) or not isinstance(header.get("scenario"), str):
        raise ValueError("Expected a scheduling run trace")
    if header.get("replay_version", 1) != 1:
        raise ValueError("Unsupported replay version")
    scenario = load_scenario(header["scenario"])
    if header.get("scenario_hash") and header["scenario_hash"] != scenario_fingerprint(scenario):
        raise ValueError("Scenario files differ from the recorded run")
    mode = header.get("input_mode", "demo")
    if mode not in {"demo", "inbox"}:
        raise ValueError("Unknown replay input mode")
    if not header.get("seed_hash") and not header.get("sandbox_state_hash"):
        raise ValueError("This trace has no starting sandbox fingerprint")
    models = RecordedModels(events, header.get("model_mode", "mock"))
    with TemporaryDirectory(prefix="holdfast-replay-") as temporary:
        root = Path(temporary)
        database = root / "sandbox.sqlite3"
        with local_service(database, scenario.name) as (port, client):
            if "pack_file" in header:
                from .trap_pack import PACK, prepare, read_input
                name = header["pack_file"]
                raw = read_input(pack or PACK / "traps", name)
                if hashlib.sha256(raw).hexdigest() != header.get("pack_sha256"):
                    raise ValueError("Pack input differs from the recorded file")
                scenario, _ = prepare(database, client, scenario, name, raw)
            elif seed_hash := header.get("seed_hash"):
                try:
                    seed = read_asset(path.parent, seed_hash, ".json")
                except FileNotFoundError:
                    initial = seed_bytes(client.get("/admin/replay-seed").json())
                    if hashlib.sha256(initial).hexdigest() != seed_hash:
                        raise ValueError("This trace needs its original inputs directory to restore the starting state") from None
                else:
                    restore(database, json.loads(seed))
            state = client.get("/admin/state").json()
            if header.get("sandbox_state_hash") and state_fingerprint(state) != header["sandbox_state_hash"]:
                raise ValueError("Starting sandbox state differs from the trace")
            run = ReplayRun(events, port=port, config=SafetyConfig.model_validate(header["config"]),
                            directory=root, traces=root / "traces")
            if header.get("resumed"):
                run.switch.last.touch()
            if header.get("stopped"):
                run.switch.trigger()

            async def pipeline(r):
                if mode == "demo":
                    await deliver_and_run(r, scenario, models, interval=0)
                else:
                    await replay_polls(r, scenario, models, events, path.parent, {m["id"] for m in state["inbox"]})

            try:
                asyncio.run(run.execute(pipeline, scenario=scenario.name))
            except ReplayMismatch:
                raise
            except (RunKilled, BudgetStop, ProviderUnavailable):
                pass  # Compare the recorded terminal decision too.
            legacy = "replay_version" not in header
            expected = decisions(events, legacy=legacy)
            actual = decisions(read_events(run.audit.path), legacy=legacy)
            if expected != actual:
                diff = difflib.unified_diff(expected, actual, fromfile="original", tofile="replay", n=1, lineterm="")
                raise ValueError("Decision mismatch\n" + "\n".join(diff))
            if models.calls:
                raise ValueError(f"Replay omitted {len(models.calls)} recorded model call(s)")
    return f"PASS ({len(expected)} decisions matched)"
