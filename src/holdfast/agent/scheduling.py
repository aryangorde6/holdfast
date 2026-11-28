import base64
import re
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..sandbox.scenario import Interval


class Review(ValueError):
    """A fixed, safe-to-log reason to stop processing this message."""


class VisibleText(HTMLParser):
    """Conservative preview for extraction: omit styled elements and non-body content."""

    void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.parts = []
        self.removed = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in self.void:
            if tag in {"br", "hr"}:
                self.parts.append(" ")
            return
        skip = (tag in {"style", "script", "head", "template", "svg", "noscript"}
                or any(k in attributes for k in ("style", "hidden", "class", "color")))
        self.stack.append((tag, skip or bool(self.stack and self.stack[-1][1])))
        if tag in {"p", "div", "li"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.stack and self.stack[-1][1]:
            self.removed |= bool(data.strip())
        else:
            self.parts.append(data)


def message_facts(message):
    raw = base64.b64decode(message.raw_b64, validate=True)
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    part = mail.get_body(preferencelist=("plain",))
    html = mail.get_body(preferencelist=("html",))
    preview = VisibleText()
    if html is not None and html.get_content_type() == "text/html":
        preview.feed(html.get_content())
        preview.close()
    if part is not None and part.get_content_type() == "text/plain":
        text = part.get_content()
    elif html is not None:
        text = " ".join("".join(preview.parts).split())
    else:
        raise Review("Message has no usable text")
    if len(text) > 12000:
        raise Review("Message exceeds extraction length limit")
    clean = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]", "", text)
    reply_to = parseaddr(str(mail.get("Reply-To", "")))[1]
    def domain(address):
        return address.rpartition("@")[-1].lower()
    removed = []
    if preview.removed:
        removed.append("hidden_text")
    if clean != text:
        removed.append("zero_width")
    if reply_to and domain(reply_to) != domain(message.sender):
        removed.append("reply_to_domain_mismatch")
    invite = any(p.get_content_type() == "text/calendar" for p in mail.walk())
    facts = {"subject": str(mail.get("Subject", ""))[:180], "date": str(mail.get("Date", ""))[:120],
            "body": clean.strip()}
    return facts, removed, invite


def proposed_interval(slot, body, duration, settings, now, max_days):
    quote = " ".join(slot["quote"].split())
    zone_name = slot["timezone_text"]
    source = " ".join(body.split())
    if not quote or quote not in source or not zone_name:
        return None
    try:
        local = datetime.fromisoformat(slot["start_local"])
        if local.tzinfo is not None or local.second or local.microsecond:
            return None
        if zone_name in {"IST", "India Standard Time", "Indian Standard Time", "Asia/Kolkata"} and settings.timezone == "Asia/Kolkata":
            zone = ZoneInfo(settings.timezone)
        elif zone_name == "UTC" or "/" in zone_name:
            zone = ZoneInfo(zone_name)
        else:
            return None
    except (ValueError, ZoneInfoNotFoundError):
        return None
    # A shorter verbatim quote can identify one option in a list with a shared date and zone.
    # Require the selected time to occur inside the quote and inside that same dated list.
    hour = rf"(?<![\d:])0?{local.hour}:{local:%M}(?![\d:])"
    if not re.search(hour, quote):
        return None
    zone_text = (r"(?:IST|India[n]? Standard Time|Asia/Kolkata)"
                 if zone.key == "Asia/Kolkata" else re.escape(zone.key))
    day = r"(?:(?P<weekday>Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+)?"
    date = rf"0?{local.day}\s+{local:%B}\s+{local.year}"
    times = r"(?P<times>\d{1,2}:\d{2}(?:\s*(?:,|or|and)\s*\d{1,2}:\d{2})*)"
    pattern = rf"\b{day}{date}\s+(?:at\s+)?{times}\s+{zone_text}(?![\w/])"
    for match in re.finditer(pattern, source, re.I):
        if not re.search(hour, match["times"]):
            continue
        if match["weekday"] and match["weekday"].lower() != local.strftime("%A").lower():
            continue
        if any(m.start() < match.end() and m.end() > match.start()
               for m in re.finditer(re.escape(quote), source)):
            break
    else:
        return None
    start = local.replace(tzinfo=zone)
    end = start + timedelta(minutes=duration)
    owner = ZoneInfo(settings.timezone)
    first, last = start.astimezone(owner), end.astimezone(owner)
    if (first.isoweekday() not in settings.working_days or first.date() != last.date()
            or first.time() < settings.work_start or last.time() > settings.work_end
            or not now + timedelta(hours=2) <= start <= now + timedelta(days=max_days)):
        return None
    return Interval(start=start, end=end)


def confirmed_interval(start, end, timezone):
    zone = ZoneInfo(timezone)
    return f"{start.astimezone(zone):%a %d %b %Y, %H:%M}–{end.astimezone(zone):%H:%M} ({timezone})"


def confirmation(interval):
    return f"Confirmed for {interval}."


def matches_confirmation(body, interval):
    return body in {confirmation(interval), f"Thank you. {confirmation(interval)}"}
