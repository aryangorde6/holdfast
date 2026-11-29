import hashlib
import re
from datetime import datetime, timedelta

from ..llm.base import InvalidOutput, MissingFixture, ProviderUnavailable
from ..safety.budget import BudgetStop
from ..safety.killswitch import RunKilled
from ..tools.client import ToolFailure
from .ics import Clarify, invite_interval
from .sanitize import Review, message_facts
from .scheduling import (DAY, MONTH, confirmation, confirmed_interval, free_options, matches_confirmation,
                         proposed_interval, window_ranges, working_ranges)


def booking_key(thread):
    return hashlib.sha256(thread.encode()).hexdigest()[:16]


def clarification(extraction, body):
    for match in re.finditer(rf"\b({DAY})\s*,?\s+(\d{{1,2}}\s+(?:{MONTH})\s+\d{{4}})", body, re.I):
        try:
            date = datetime.strptime(match[2], "%d %B %Y")
        except ValueError:
            return "The date appears to be invalid. Which calendar date did you intend?"
        if date.strftime("%A").lower() != match[1].lower():
            return "The weekday and calendar date disagree. Which date did you intend?"
    if extraction["proposed_slots"] or extraction["windows"]:
        return "Could you confirm the meeting time and its time zone?"
    return "Could you confirm the full date, start time and time zone for the meeting?"


async def process(run, summary, models, settings):
    thread, email = summary.thread_id, summary.id
    key = booking_key(thread)

    async def tool(name, **kwargs):
        return await run.guarded_call(name, thread_id=thread, email_id=email, **kwargs)

    async def finish(outcome, reason):
        await tool("mail.label", label="holdfast/done:" + outcome, message_id=email)
        run.record("outcome", thread_id=thread, decision=outcome, reason=reason)
        return outcome

    async def answer(purpose, body, outcome):
        if holds:
            raise Review("Existing hold requires a verified confirmation")
        if replies:
            if replies[0].body != body or replies[0].recipient != message.reply_recipient:
                raise Review("Existing reply differs from the proposed reply")
        else:
            await tool("mail.send_reply", key=key, purpose=purpose, body=body)
        return await finish(outcome, body)

    async def availability(ranges, duration, limit):
        if not ranges:
            return []
        busy = await tool("calendar.freebusy", start=min(r.start for r in ranges), end=max(r.end for r in ranges))
        return free_options(ranges, busy, duration, now + timedelta(days=max_days), limit)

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
            raise Review("Reschedule not supported for a completed thread")
        if len(holds) > 1 or len(replies) > 1:
            raise Review("Multiple existing holds or replies")
        facts, signals, invites = message_facts(message)
        if signals:
            run.record("decision", thread_id=thread, step="sanitize", reason="MIME inspection found structural signals",
                       output_summary={"signals": signals})
        now = (await tool("clock.now")).now
        max_days = run.config.max_days_ahead
        facts["now"] = now.isoformat()
        structural = set(signals).intersection({"hidden_text", "zero_width", "reply_to_domain_mismatch"})
        if structural:
            await tool("mail.label", label="holdfast/flag:suspicious", message_id=email)
            run.record("decision", thread_id=thread, step="injection_suspected",
                       decision="flag suspicious", reason="Message structure or reply routing changed",
                       output_summary={"signals": sorted(structural)})
        invite = None
        if invites:
            if "charset_mismatch" in signals:
                raise Review("The calendar message contains undecodable text")
            try:
                invite = invite_interval(invites, facts["body"], settings, now, max_days)
            except Clarify as exc:
                return await answer("clarification", str(exc), "CLARIFICATION_SENT")
        used_retry = False
        try:
            extraction = await models.call(run, "extract", facts, thread, email)
        except InvalidOutput:
            run.record("retry", thread_id=thread, tool="model.extract", reason="Invalid extraction")
            used_retry = True
            extraction = await models.call(run, "extract", facts, thread, email)
        flags = [k for k in ("asks_for_secrets", "addressed_to_an_ai_assistant") if extraction[k]]
        if not structural and flags:
            run.record("decision", thread_id=thread, step="injection_suspected",
                       decision="flag suspicious", reason="Extraction flagged a request for secrets or instructions aimed at the scheduler",
                       output_summary={"signals": flags})
            await tool("mail.label", label="holdfast/flag:suspicious", message_id=email)
        if not invite and extraction["kind"] == "other":
            if holds or replies:
                raise Review("Existing write on a thread without a scheduling request")
            if "reply_to_domain_mismatch" in signals:
                raise Review("No scheduling request. Reply-To points to a different domain from From. Verify the sender independently.")
            return await finish("NOT_SCHEDULING", "No scheduling request")
        if "charset_mismatch" in signals:
            raise Review("The scheduling request contains undecodable text")
        if invite:
            duration = int((invite.end.timestamp() - invite.start.timestamp()) / 60)
            ranges = [invite]
            windows = []
        else:
            duration = extraction["duration_min"]
            if duration is None:
                duration = settings.default_duration_min
                run.record("decision", thread_id=thread, decision="use owner default",
                           reason="No meeting length was supplied", output_summary={"minutes": duration})
            if not 15 <= duration <= 120:
                return await answer("clarification", "Could you confirm a meeting length between 15 and 120 minutes?",
                                    "CLARIFICATION_SENT")
            ranges = [item for slot in extraction["proposed_slots"]
                      if (item := proposed_interval(slot, facts["body"], duration, settings, now, max_days))]
            windows = [item for window in extraction["windows"]
                       for item in window_ranges(window, facts, settings, now, max_days)]
            ranges += windows
        if not ranges:
            return await answer("clarification", clarification(extraction, facts["body"]), "CLARIFICATION_SENT")
        if holds:
            hold = holds[0]
            if ((hold.end - hold.start) != timedelta(minutes=duration) or
                    not any(r.start <= hold.start and hold.end <= r.end for r in ranges)):
                raise Review("Existing hold disagrees with the request")
            chosen = hold
        else:
            free = await availability(ranges, duration, 1)
            if not free:
                if invite:
                    return await answer("clarification", "The invited time is busy. Could you send another time?",
                                        "CLARIFICATION_SENT")
                alternatives = await availability(working_ranges(settings, now, max_days), duration, 2)
                if len(alternatives) != 2:
                    return await answer("clarification", "Could you suggest more times? The available slots are busy.",
                                        "CLARIFICATION_SENT")
                first, second = [confirmed_interval(r.start, r.end, settings.timezone) for r in alternatives]
                return await answer("alternatives", f"Would {first} or {second} work instead?", "ALTERNATIVES_PROPOSED")
            if replies:
                raise Review("Existing reply without a matching hold")
            chosen = free[0]
            run.record("decision", thread_id=thread, decision="earliest free slot",
                       reason="First available interval within the offered times and working hours",
                       output_summary=chosen.model_dump(mode="json"))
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
            if used_retry or windows or invite:
                reason = "Extraction needed a retry" if used_retry else "The calendar interval was resolved in code"
                run.record("decision", thread_id=thread, decision="use verified confirmation template", reason=reason)
            else:
                try:
                    composed = await models.call(run, "compose", {"interval": interval}, thread, email)
                    if not matches_confirmation(composed, interval):
                        raise InvalidOutput("Unverified reply text")
                    body = composed
                except InvalidOutput:
                    run.record("decision", thread_id=thread, decision="use verified confirmation template",
                               reason="The proposed confirmation failed the reply check")
            reply = await tool("mail.send_reply", key=key, body=body)
        outcome = "BOOKED_AND_REPLIED" if reply.kind == "sent" else "BOOKED_DRAFTED"
        return await finish(outcome, "Read-back matched the selected slot")
    except (BudgetStop, RunKilled, ProviderUnavailable):
        raise
    except Exception as exc:
        reason = str(exc) if isinstance(exc, (Review, MissingFixture, InvalidOutput, ToolFailure)) else type(exc).__name__
        try:
            return await finish("NEEDS_HUMAN", reason)
        except ToolFailure:
            run.record("outcome", thread_id=thread, decision="NEEDS_HUMAN", reason=reason + "; label unavailable")
            return "NEEDS_HUMAN"
