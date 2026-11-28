import asyncio
import random
import time
from contextlib import suppress
from pathlib import Path

from ..config import SafetyConfig
from ..llm.base import InvalidOutput, MissingFixture, ProviderUnavailable
from ..sandbox.checkpoint import save_mail
from ..tools.client import Retryable, SandboxClient, ToolFailure
from ..tools.registry import TOOLS, Booking, Event, Reply
from .audit import Audit
from .budget import Budget, BudgetStop, ModelCall, ModelResult
from .killswitch import KillSwitch, RunKilled
from .policy import Purpose, draft_reason

LOOKUP = {"calendar.create_hold": "calendar.find_hold", "mail.send_reply": "mail.find_reply",
          "mail.save_draft": "mail.find_reply"}


class SafetyRun:
    """One sequential inbox pipeline. All effects are scoped to its lifetime."""

    def __init__(self, *, port=8025, config: SafetyConfig | None = None,
                 directory=Path(".holdfast"), traces=Path("traces")):
        self.config = config if config is not None else SafetyConfig.load()
        self.port = port
        self.switch = KillSwitch(directory)
        self.traces = traces
        self.budget = Budget(self.config)
        self._recipients = {}
        self._verified = {}
        self._task = None
        self.audit = None
        self.current_email = ""
        self.capture_mail = False

    @property
    def active(self):
        return self._task is not None and not self._task.done()

    def record(self, kind, **fields):
        if kind == "email_start":
            self.current_email = fields["input"]["message_id"]
        remaining = {
            "usd_left": str(self.config.max_run_cost_usd - self.budget.cost),
            "calls_left": self.config.max_llm_calls_per_run - self.budget.total_calls,
            "steps_left": self.config.max_steps_per_email - self.budget.steps[self.current_email],
        }
        self.audit.event(kind, cost_usd_total=str(self.budget.cost), budget=remaining, **fields)

    def _check(self):
        if asyncio.current_task() is not self._task:
            raise RuntimeError("Tool calls must run inside the active pipeline")
        if self.switch.stopped(self._generation):
            raise RunKilled("Kill switch active")

    async def execute(self, pipeline, *, scenario="demo-inbox", sandbox_state_hash=None, replay_info=None):
        if self.audit is not None:
            raise RuntimeError("Create a fresh SafetyRun for each run")
        self.audit = Audit(self.traces)
        self._generation = self.switch.generation()
        self.record("run_start", input={"scenario": scenario, "sandbox_state_hash": sandbox_state_hash,
                                       "config": self.config.model_dump(mode="json"),
                                       **(replay_info or {}), "resumed": self._generation is not None,
                                       "stopped": self.switch.stopped(self._generation)})
        watcher = None
        status = "failed"
        self._client = SandboxClient(self.port, self.config.tool_timeout_s)
        try:
            if self.switch.stopped(self._generation):
                raise RunKilled("Kill switch active; resume before starting")
            self._task = asyncio.create_task(pipeline(self))
            watcher = asyncio.create_task(self.switch.watch(self._generation, self._task))
            try:
                result = await self._task
            except asyncio.CancelledError:
                if self.switch.stopped(self._generation):
                    raise RunKilled("Pipeline cancelled by kill switch") from None
                status = "cancelled"
                raise
            if self.switch.stopped(self._generation):
                raise RunKilled("Kill switch active")
            status = "ok"
            return result
        except RunKilled:
            status = "killed"
            self.record("kill", status=status)
            raise
        except BudgetStop:
            status = "budget_stop"
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
            self._task = None
            try:
                await self._client.close()
                self.record("run_end", status=status)
            finally:
                self.audit.close()

    async def guarded_call(self, name: str, *, thread_id="", email_id=None,
                           purpose: Purpose = "confirmation", model_call: ModelCall | None = None,
                           **arguments):
        self._check()
        email = email_id or thread_id
        if name != "mail.list_unprocessed" and name != "clock.now" and not thread_id:
            raise ValueError("Thread context is required")
        try:
            if name in ("model.extract", "model.compose"):
                if model_call is None or arguments:
                    raise ValueError("Expected a bounded model call")
                return await self._model(name, thread_id, email, model_call)
            if name not in TOOLS or model_call is not None:
                raise ValueError("Unknown tool or unexpected model call")
            args = TOOLS[name].args.model_validate(arguments)
            recipient = self._recipients.get(thread_id, "")
            verified = None
            if name == "mail.send_reply":
                if purpose == "confirmation":
                    verified = self._verified.get((thread_id, args.key))
                reason = draft_reason(self.config, recipient, purpose, verified is not None)
                if reason:
                    self.record("policy_block", thread_id=thread_id, tool=name, tier="irreversible",
                                decision="mail.save_draft", policy="draft", reason=reason,
                                input={"recipient": recipient, "purpose": purpose})
                    name = "mail.save_draft"
            if self._generation is not None and name in LOOKUP:
                # A previous run may have been killed after a write reached the provider.
                recovered = await self._reconcile(name, thread_id, email, args)
                if recovered is not None:
                    return recovered
            return await self._tool(name, thread_id, email, args, recipient, verified, purpose)
        except BudgetStop as exc:
            if not exc.recorded:
                self.record("budget_stop", thread_id=thread_id, tool=name, status="stopped", reason=str(exc))
                exc.recorded = True
            raise

    async def _tool(self, name, thread, email, args, recipient, verified, purpose):
        malformed = 0
        for attempt in range(self.config.max_retries + 1):
            self._check()
            self.budget.step(email)
            context = {"tool": name, "step": attempt + 1, "thread_id": thread, "tier": TOOLS[name].tier}
            payload = args.model_dump(mode="json")
            if name in {"mail.send_reply", "mail.save_draft"}:
                payload["purpose"] = purpose
            self.record("tool_call", **context, input=payload, policy="allowed")
            started = time.monotonic()

            def elapsed():
                return round((time.monotonic() - started) * 1000)

            try:
                result = await self._client.call(name, thread, args, recipient, verified)
                self._check()
            except (asyncio.CancelledError, RunKilled):
                self.record("cancelled", **context, status="cancelled", duration_ms=elapsed())
                raise
            except ToolFailure as exc:
                self.record("tool_result", **context, status="error", duration_ms=elapsed(), reason=str(exc))
                if not isinstance(exc, Retryable):
                    raise
                failure = exc
            else:
                if name == "mail.get_message":
                    self._recipients[thread] = result.reply_recipient
                summary = self._summary(result)
                if name == "mail.get_message" and self.capture_mail:
                    summary["mail_hash"] = save_mail(self.traces, result.raw_b64)
                self.record("tool_result", **context, status="ok", duration_ms=elapsed(), output_summary=summary)
                return result

            if name in LOOKUP:
                recovered = await self._reconcile(name, thread, email, args)
                if recovered is not None:
                    return recovered
            malformed += int(failure.malformed)
            if attempt == self.config.max_retries or malformed >= 2:
                raise ToolFailure(str(failure))
            if failure.wait > self.config.tool_timeout_s:
                raise ToolFailure("Retry-After exceeds the configured wait")
            wait = max(failure.wait, 0.05 * 2**attempt + random.uniform(0, 0.025))
            self.record("retry", **context, reason=str(failure), decision="retry", output_summary={"wait_s": wait})
            await asyncio.sleep(wait)

    @staticmethod
    def _summary(result):
        if isinstance(result, list):
            return {"count": len(result), "items": [SafetyRun._summary(item) for item in result[:20]]}
        if isinstance(result, Event):
            return result.model_dump(mode="json", exclude={"title"})
        if isinstance(result, Reply):
            return result.model_dump(exclude={"body", "subject"})
        if hasattr(result, "sender"):
            return {"id": result.id, "thread_id": result.thread_id, "sender": result.sender}
        return result.model_dump(mode="json")

    async def _reconcile(self, name, thread, email, args):
        found = await self.guarded_call(LOOKUP[name], thread_id=thread, email_id=email, key=args.key)
        self.record("reconcile", thread_id=thread, tool=name, output_summary={"count": len(found)})
        if not found:
            return None
        if len(found) == 1:
            item = found[0]
            if isinstance(item, Event) and (item.start, item.end) == (args.start, args.end):
                return item
            kind = "sent" if name == "mail.send_reply" else "draft"
            if isinstance(item, Reply) and item.kind == kind and item.body == args.body:
                if kind == "draft" or item.recipient == self._recipients.get(thread):
                    return item
        raise ToolFailure("Ambiguous or inconsistent existing write")

    async def verify_hold(self, *, thread_id, id, key, start, end, email_id=None):
        self._check()
        self._verified.pop((thread_id, key), None)
        expected = Booking(key=key, start=start, end=end)
        try:
            event = await self.guarded_call("calendar.get_event", thread_id=thread_id, email_id=email_id, id=id)
        except ToolFailure as exc:
            self.record("verify", thread_id=thread_id, tool="calendar.get_event", status="unavailable",
                        input=expected.model_dump(mode="json"), reason=str(exc))
            raise
        matches = (event.key, event.start, event.end) == (expected.key, expected.start, expected.end)
        self.record("verify", thread_id=thread_id, tool="calendar.get_event", status="ok" if matches else "mismatch",
                    input=expected.model_dump(mode="json"), output_summary=self._summary(event))
        if not matches:
            raise ToolFailure("Calendar read-back does not match the intended hold")
        self._verified[thread_id, key] = event
        return event

    async def _model(self, name, thread, email, call):
        self.budget.step(email)
        reserved = self.budget.reserve(email, call)
        context = {"tool": name, "thread_id": thread, "tier": "read", "model": call.model}
        self.record("llm_call", **context, status="started", input={
            "input_token_bound": call.input_token_bound, "max_output_tokens": call.max_output_tokens,
            "fixture": call.fixture, "mock": call.mock})
        started = time.monotonic()
        result = None
        try:
            async with asyncio.timeout(self.config.llm_timeout_s):
                result = await call.invoke(call.max_output_tokens)
            self._check()
            if not isinstance(result, ModelResult):
                raise TypeError("Invalid model usage response")
            self.budget.settle(call, reserved, result)
        except (asyncio.CancelledError, RunKilled):
            self.record("cancelled", **context, status="cancelled", reason="Model result discarded")
            raise
        except Exception as exc:
            detail = {}
            if isinstance(exc, (InvalidOutput, MissingFixture, ProviderUnavailable)):
                detail["output_summary"] = {"message": str(exc)}
            elif isinstance(exc, BudgetStop) and isinstance(result, ModelResult):
                detail.update(tokens={"input": result.input_tokens, "output": result.output_tokens},
                              output_summary={"value": result.value})
            self.record("tool_result", **context, status="error", reason=type(exc).__name__, **detail)
            raise
        self.record("tool_result", **context, status="ok", duration_ms=round((time.monotonic() - started) * 1000),
                    tokens={"input": result.input_tokens, "output": result.output_tokens},
                    output_summary={"value": result.value} if call.fixture else None)
        return result.value
