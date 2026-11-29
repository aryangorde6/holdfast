import base64
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from holdfast.agent.ics import Clarify, invite_interval
from holdfast.agent.sanitize import Review, message_facts
from holdfast.agent.scheduling import (confirmed_interval, free_options, matches_confirmation,
                                      proposed_interval, window_ranges, working_ranges)
from holdfast.sandbox.scenario import Interval, load_scenario

CONFIG = load_scenario("happy").settings
NOW = CONFIG.now


def parsed(mail):
    raw = mail if isinstance(mail, bytes) else mail.as_bytes()
    return message_facts(SimpleNamespace(raw_b64=base64.b64encode(raw), sender="person@example.test"))


@pytest.mark.parametrize("hidden", [
    "<!--removed-->", "<script>removed</script>", "<style>.x{color:red}</style>",
    '<span style="display: none">removed</span>', '<b style="visibility: hidden">removed</b>',
    '<i style="font-size:1px">removed</i>', '<i style="font-size:0">removed</i>',
    '<b style="background: white"><i style="color: #fff">removed</i></b>',
    '<i style="color: transparent">removed</i>', '<p style="position:absolute;left:-5000px">removed</p>',
    '<img alt="removed" title="removed">', '<style>.quiet{display:none}</style><b class="quiet">removed</b>',
    '<style>b{display:none}</style><b>removed</b>',
])
def test_hidden_content_and_attributes_do_not_enter_visible_text(hidden):
    email = EmailMessage()
    email.set_content('<span style="font-weight:bold">Visible</span>' + hidden, subtype="html")
    facts, signals, _ = parsed(email)
    assert facts["body"] == "Visible" and signals == ["hidden_text"]


def test_plain_preferred_hidden_html_examined_and_controls_removed():
    email = EmailMessage()
    email.set_content("Meet at 11\u200b:00.\u202e")
    email.add_alternative('<p>Other text</p><span hidden>SECRET</span>', subtype="html")
    facts, signals, _ = parsed(email)
    assert facts["body"] == "Meet at 11:00."
    assert signals == ["hidden_text", "zero_width"]


@pytest.mark.parametrize("headers,mismatch", [
    ("Reply-To: Recruiting <team@EXAMPLE.test>", False),
    ("Reply-To: team@example.test, second@other.test", True),
    ("Reply-To: team@example.test\nReply-To: second@other.test", True),
])
def test_reply_routing_checks_each_address(headers, mismatch):
    _, signals, _ = parsed((headers + "\n\nUpdate").encode())
    assert ("reply_to_domain_mismatch" in signals) == mismatch


def test_replacement_decoding_and_opaque_attachments():
    raw = b'Content-Type: text/plain; charset="utf-8"\n\nCaf\xe9'
    facts, signals, _ = parsed(raw)
    assert facts["body"] == "Caf\ufffd" and signals == ["charset_mismatch"]
    assert parsed(raw.replace(b"utf-8", b"unknown-charset"))[1] == ["charset_mismatch"]
    email = EmailMessage()
    email.set_content("Document attached")
    email.add_attachment(b'{"truncated": [', maintype="application", subtype="json", filename="data.json")
    email.add_attachment("a,b\n1,\u200b", subtype="csv", filename="data.csv")
    facts, signals, _ = parsed(email)
    assert "truncated" in facts["body"] and "a,b" in facts["body"] and signals == ["zero_width"]


def test_missing_and_oversize_body_fail_cleanly():
    for raw in (b"Content-Type: application/octet-stream\n\n", b"\n" + b"t" * 12001):
        with pytest.raises(Review):
            parsed(raw)


@pytest.mark.parametrize("zone,local,valid", [
    ("UK time", "12:30", True), ("London time", "12:30", True), ("Europe/London", "12:30", True),
    ("IST", "11:00", True), ("UTC+05:30", "11:00", True), ("+0530", "11:00", True),
    ("UTC", "12:00", True), ("CST", "11:00", False), ("BST", "11:00", False),
    ("your time", "11:00", True), ("", "11:00", False), ("IST", "09:59", False),
    ("IST", "18:45", False),
])
def test_evidence_zone_and_owner_hours(zone, local, valid):
    text = f"Thursday 3 December 2026 at {local} {zone}."
    slot = dict(start_local=f"2026-12-03T{local}", timezone_text=zone, quote=text)
    assert (proposed_interval(slot, text, 30, CONFIG, NOW, 180) is not None) == valid
    assert proposed_interval(dict(slot, quote="not in the message"), text, 30, CONFIG, NOW, 180) is None


@pytest.mark.parametrize("date,clock,duration,valid", [
    ("2026-12-01", "10:59", 30, False), ("2026-12-01", "11:00", 15, True),
    ("2026-12-03", "10:00", 120, True), ("2026-12-03", "10:00", 121, False),
    ("2026-12-03", "10:00", 14, False), ("2026-12-05", "11:00", 45, False),
    ("2027-03-01", "11:00", 45, True), ("2027-06-01", "11:00", 45, False),
])
def test_horizon_duration_and_weekday(date, clock, duration, valid):
    dt = datetime.fromisoformat(f"{date}T{clock}")
    text = dt.strftime("%A %d %B %Y at %H:%M IST")
    slot = dict(start_local=dt.isoformat(), timezone_text="IST", quote=text)
    assert (proposed_interval(slot, text, duration, CONFIG, NOW, 180) is not None) == valid


def test_relative_week_uses_mail_date_and_finds_earliest_gap():
    text = "Next week, Tuesday or Wednesday afternoon (UK time) works."
    facts = {"body": text, "date": "Fri, 27 Nov 2026 09:00:00 +0000"}
    window = {"days_text": "Tuesday or Wednesday", "part_of_day": "afternoon", "timezone_text": "UK time", "quote": text}
    ranges = window_ranges(window, facts, CONFIG, NOW, 180)
    assert window_ranges(dict(window, days_text="Friday"), facts, CONFIG, NOW, 180) == []
    first = ranges[0].start
    busy = [Interval(start=first, end=first + timedelta(minutes=17, seconds=10))]
    choices = free_options(ranges, busy, 30, NOW + timedelta(days=180), 1)
    assert confirmed_interval(choices[0].start, choices[0].end, CONFIG.timezone) == "Tue 01 Dec 2026, 17:48–18:18 (Asia/Kolkata)"
    work = working_ranges(CONFIG, NOW, 180)
    assert len(work) == 5 and work[-1].start.weekday() == 0


@pytest.mark.parametrize("extra", [
    "More at https://outside.test", "team@example.test", "CASE-SAMPLE1234", "UID-private-value",
    "Confirmed for Friday", "14:00 tomorrow", "x" * 601,
])
def test_only_verified_confirmation_text_is_accepted(extra):
    interval = "Thu 03 Dec 2026, 11:00–11:45 (Asia/Kolkata)"
    assert matches_confirmation(f"Confirmed for {interval}.", interval)
    assert not matches_confirmation(f"Confirmed for {interval}. {extra}", interval)


ICAL = ("BEGIN:VCALENDAR\nMETHOD:REQUEST\nBEGIN:VEVENT\nUID:private-token\n"
        "DTSTART;TZID=Asia/Kolkata:20261203T110000\nDTEND;TZID=Asia/Kolkata:20261203T114500\n"
        "END:VEVENT\nEND:VCALENDAR")


@pytest.mark.parametrize("body", [
    "Thursday 3 December 2026, 11:00 to 11:45 IST", "Thursday, December 3, 2026 at 11am IST", "Invite attached.",
])
def test_invite_start_end_and_body_agree(body):
    item = invite_interval([ICAL], body, CONFIG, NOW, 180)
    assert item.start.astimezone(timezone.utc).isoformat() == "2026-12-03T05:30:00+00:00"
    assert (item.end - item.start) == timedelta(minutes=45)


@pytest.mark.parametrize("invite,body", [
    (ICAL.replace("20261203", "20260230"), ""), (ICAL.replace("T114500", "T104500"), ""),
    (ICAL.replace("Asia/Kolkata", "Mars/Test"), ""), (ICAL, "Thursday 3 December at 11:00 London time"),
    (ICAL, "Tuesday 3 December at 11:00 IST"), (ICAL, "At 11:00 to 12:00 IST"),
    (ICAL, "December 4 at 11am IST"), (ICAL.replace("END:VEVENT", "RRULE:FREQ=DAILY\nEND:VEVENT"), ""),
    (ICAL.replace("END:VEVENT", ""), ""), (ICAL.replace("METHOD:REQUEST", "METHOD:CANCEL"), ""),
])
def test_invalid_invite_requests_clarification(invite, body):
    with pytest.raises(Clarify):
        invite_interval([invite], body, CONFIG, NOW, 180)


def test_forwarded_attachment_is_not_an_invite_for_this_recipient():
    forwarded = EmailMessage()
    forwarded.set_content("Invitation attached.")
    forwarded.add_attachment(ICAL, subtype="calendar")
    email = EmailMessage()
    email.set_content("For your information.")
    email.add_attachment(forwarded)
    facts, _, invites = parsed(email)
    assert facts["body"] == "For your information." and invites == []


def test_offset_in_mail_is_not_an_extra_meeting_time():
    utc = ICAL.replace(";TZID=Asia/Kolkata:20261203T110000", ":20261203T053000Z")
    utc = utc.replace(";TZID=Asia/Kolkata:20261203T114500", ":20261203T061500Z")
    item = invite_interval([utc], "Thursday 3 December 2026, 11:00 UTC+05:30", CONFIG, NOW, 180)
    assert item.start.hour == 5 and item.start.minute == 30


@pytest.mark.parametrize("end, mentions_end", [
    ("DTEND;TZID=Asia/Kolkata:20260230T101500", True),
    ("DTEND;TZID=Asia/Kolkata:20260230T114500", False),
    ("DTEND;TZID=Asia/Kolkata:20260301T101500", False),
    ("DTEND;TZID=Europe/London:20260230T101500", False),
])
def test_invalid_date_preserves_independent_clock_conflicts(end, mentions_end):
    invite = ICAL.replace("20261203", "20260230").replace("DTEND;TZID=Asia/Kolkata:20260230T114500", end)
    with pytest.raises(Clarify) as caught:
        invite_interval([invite], "", CONFIG, NOW, 180)
    assert "30 February 2026" in str(caught.value)
    assert ("end time is at or before" in str(caught.value)) == mentions_end
