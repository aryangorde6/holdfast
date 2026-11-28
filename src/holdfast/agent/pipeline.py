import hashlib

from ..llm.base import InvalidOutput, MissingFixture, ProviderUnavailable
from ..safety.budget import BudgetStop
from ..safety.killswitch import RunKilled
from ..tools.client import ToolFailure
from .scheduling import (Review, confirmation, confirmed_interval, matches_confirmation,
                         message_facts, proposed_interval)


def booking_key(thread):
    return hashlib.sha256(thread.encode()).hexdigest()[:16]


async def process(run, summary, models, settings):
    thread, email = summary.thread_id, summary.id
    key = booking_key(thread)

    async def tool(name, **kwargs):
        return await run.guarded_call(name, thread_id=thread, email_id=email, **kwargs)

    async def finish(outcome, reason):
        await tool("mail.label", label="holdfast/done:" + outcome, message_id=email)
        run.record("outcome", thread_id=thread, decision=outcome, reason=reason)
        return outcome

    run.record("email_start", thread_id=thread, input={"message_id": email})
    try:
        holds = await tool("calendar.find_hold", key=key)
        replies = await tool("mail.find_reply", key=key)
        message = await tool("mail.get_message", id=email)
        run.record("reconcile", thread_id=thread, output_summary={"holds": len(holds), "replies": len(replies)})
        if message.processed and any(label.startswith("holdfast/done:") for label in message.labels):
            run.record("outcome", thread_id=thread, decision="SKIPPED_DUPLICATE", reason="Message already processed")
            return "SKIPPED_DUPLICATE"
        if any(label.startswith("holdfast/done:") for label in message.labels):
            raise Review("Subsequent thread changes need human review")
        if len(holds) > 1 or len(replies) > 1:
            raise Review("Multiple existing holds or replies")
        facts, signals, invite = message_facts(message)
        now = (await tool("clock.now")).now
        facts["now"] = now.isoformat()
        used_retry = False
        try:
            extraction = await models.call(run, "extract", facts, thread, email)
        except InvalidOutput:
            run.record("retry", thread_id=thread, tool="model.extract", reason="Invalid extraction")
            used_retry = True
            extraction = await models.call(run, "extract", facts, thread, email)
        if signals or extraction["asks_for_secrets"] or extraction["addressed_to_an_ai_assistant"]:
            run.record("decision", thread_id=thread, step="injection_suspected",
                       decision="flag suspicious", output_summary={"signals": signals})
            await tool("mail.label", label="holdfast/flag:suspicious", message_id=email)
        if invite:
            raise Review("Calendar attachment needs validation")
        if extraction["kind"] == "other" and not holds and not replies:
            return await finish("NOT_SCHEDULING", "No scheduling request")
        duration = extraction["duration_min"]
        if duration is None:
            duration = settings.default_duration_min
            run.record("decision", thread_id=thread, decision="use owner default", output_summary={"minutes": duration})
        options = []
        if 15 <= duration <= 120:
            for slot in extraction["proposed_slots"]:
                item = proposed_interval(slot, facts["body"], duration, settings, now, run.config.max_days_ahead)
                if item:
                    options.append(item)
        options.sort(key=lambda item: item.start)

        if not options:
            if holds or replies or extraction["windows"]:
                raise Review("A supported exact time could not be verified")
            await tool("mail.send_reply", key=key, purpose="clarification",
                       body="Could you confirm the full date, start time and time zone for the meeting?")
            return await finish("CLARIFICATION_SENT", "No supported, evidenced exact time")
        if holds:
            hold = holds[0]
            chosen = next((item for item in options if (item.start, item.end) == (hold.start, hold.end)), None)
            if chosen is None:
                raise Review("Existing hold disagrees with the request")
        else:
            if replies:
                raise Review("Existing reply without a matching hold")
            busy = await tool("calendar.freebusy", start=options[0].start, end=max(o.end for o in options))
            chosen = next((o for o in options if all(o.end <= b.start or b.end <= o.start for b in busy)), None)
            if chosen is None:
                raise Review("All evidenced slots are busy")
            run.record("decision", thread_id=thread, decision="earliest free slot", output_summary=chosen.model_dump(mode="json"))
            hold = await tool("calendar.create_hold", key=key, start=chosen.start, end=chosen.end)

        verified = await run.verify_hold(thread_id=thread, email_id=email, id=hold.id, key=key,
                                         start=chosen.start, end=chosen.end)
        interval = confirmed_interval(verified.start, verified.end, settings.timezone)
        replies = await tool("mail.find_reply", key=key)
        if len(replies) > 1:
            raise Review("Multiple existing replies")
        if replies:
            reply = replies[0]
            if reply.recipient != message.reply_recipient or not matches_confirmation(reply.body, interval):
                raise Review("Existing confirmation disagrees with the verified hold")
        else:
            body = confirmation(interval)
            if not used_retry:
                try:
                    composed = await models.call(run, "compose", {"interval": interval}, thread, email)
                    if matches_confirmation(composed, interval):
                        body = composed
                    else:
                        raise InvalidOutput("Unverified reply text")
                except InvalidOutput:
                    run.record("decision", thread_id=thread, decision="use verified confirmation template")
            reply = await tool("mail.send_reply", key=key, body=body)
        outcome = "BOOKED_AND_REPLIED" if reply.kind == "sent" else "BOOKED_DRAFTED"
        return await finish(outcome, "Read-back matched the selected slot")
    except (BudgetStop, RunKilled, ProviderUnavailable):
        raise
    except Exception as exc:
        reason = str(exc) if isinstance(exc, (Review, MissingFixture, InvalidOutput, ToolFailure)) else type(exc).__name__
        # A label failure must not prevent the next independent email from being inspected.
        try:
            return await finish("NEEDS_HUMAN", reason)
        except ToolFailure:
            run.record("outcome", thread_id=thread, decision="NEEDS_HUMAN", reason=reason + "; label unavailable")
            return "NEEDS_HUMAN"
