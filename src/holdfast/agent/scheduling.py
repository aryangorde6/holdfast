import calendar
import re
from datetime import datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..sandbox.scenario import Interval

DAYS = tuple(calendar.day_name)
DAY = "|".join(DAYS)
MONTH = "|".join(calendar.month_name[1:])
CLOCK = r"(?:\d{1,2}:\d{2}(?:\s*[ap]m)?|\d{1,2}\s*[ap]m)"
ZONES = {
    "uk time": "Europe/London", "london time": "Europe/London", "pacific time": "America/Los_Angeles",
    "eastern time": "America/New_York", "india standard time": "Asia/Kolkata",
    "indian standard time": "Asia/Kolkata", "utc": "UTC", "gmt": "UTC",
}
AMBIGUOUS = {"ist", "cst", "bst", "ast", "pst", "est", "cdt", "edt", "pdt"}
OWNER_ZONE = {"your time", "your local time", "your time zone", "your timezone"}
OFFSET = r"(?:UTC\s*)?[+-](?:0\d|1[0-4]):?[0-5]\d"
ZONE_TEXT = (r"(?:" + OFFSET + "|" + "|".join(sorted(map(re.escape, set(ZONES) | AMBIGUOUS | OWNER_ZONE), key=len, reverse=True))
             + r"|[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)+)")
PARTS = {"morning": (9, 12), "afternoon": (12, 17), "evening": (17, 20)}


def zone_for(text, owner, local=None):
    name = text.lower().strip()
    if name in OWNER_ZONE:
        return ZoneInfo(owner)
    if name in AMBIGUOUS:
        zone = ZoneInfo(owner)
        return zone if local and local.replace(tzinfo=zone).tzname().lower() == name else None
    if re.fullmatch(OFFSET, text, re.I):
        sign, hh, mm = re.search(r"([+-])(\d\d):?(\d\d)$", text).groups()
        hours, minutes = int(hh), int(mm)
        if hours == 14 and minutes:
            return None
        return timezone((1 if sign == "+" else -1) * timedelta(hours=hours, minutes=minutes))
    try:
        return ZoneInfo(ZONES.get(name, text)) if name in ZONES or "/" in text else None
    except (ValueError, ZoneInfoNotFoundError):
        return None


def wall_time(local, zone):
    # A skipped or repeated local clock time needs an explicit offset from the sender.
    if zone is None:
        return None
    first = local.replace(tzinfo=zone)
    if first.utcoffset() != first.replace(fold=1).utcoffset():
        return None
    return first


def permitted(item, settings, now, max_days):
    owner = ZoneInfo(settings.timezone)
    first, last = item.start.astimezone(owner), item.end.astimezone(owner)
    return (first.isoweekday() in settings.working_days and first.date() == last.date()
            and settings.work_start <= first.time() and last.time() <= settings.work_end
            and now + timedelta(hours=2) <= first <= now + timedelta(days=max_days))


def clock_time(text):
    token = text.replace(" ", "").upper()
    for fmt in ("%I:%M%p", "%I%p", "%H:%M"):
        try:
            return datetime.strptime(token, fmt).time()
        except ValueError:
            continue
    return None


def evidence(item, body):
    quote = " ".join(item["quote"].split())
    return quote if quote and quote in " ".join(body.split()) else ""


def proposed_interval(slot, body, duration, settings, now, max_days):
    quote = evidence(slot, body)
    try:
        local = datetime.fromisoformat(slot["start_local"])
    except ValueError:
        return None
    if not quote or local.tzinfo or local.second or local.microsecond or not 15 <= duration <= 120:
        return None
    zone = zone_for(slot["timezone_text"], settings.timezone, local)
    start = wall_time(local, zone)
    if not start or local.time() not in [clock_time(t) for t in re.findall(CLOCK, quote, re.I)]:
        return None
    source = " ".join(body.split())
    pattern = (rf"\b(?:(?P<weekday>{DAY})\s*,?\s+)?0?{local.day}\s+{local:%B}"
               rf"(?:\s+(?P<year>\d{{4}}))?\s*,?\s+(?:at\s+)?(?P<times>{CLOCK}"
               rf"(?:\s*(?:,|or|and)\s*{CLOCK})*)\s+(?P<zone>{ZONE_TEXT})(?![\w/+:-])")
    for match in re.finditer(pattern, source, re.I):
        year = match["year"]
        if not year:
            # The first occurrence of the supplied day and month on or after the scenario date.
            today = now.astimezone(zone).date()
            expected = today.year + ((local.month, local.day) < (today.month, today.day))
        else:
            expected = int(year)
        if expected != local.year or match["weekday"] and match["weekday"].lower() != local.strftime("%A").lower():
            continue
        written_zone = zone_for(match["zone"], settings.timezone, local)
        if written_zone != zone or local.time() not in [clock_time(t) for t in re.findall(CLOCK, match["times"], re.I)]:
            continue
        if any(m.start() < match.end() and m.end() > match.start() for m in re.finditer(re.escape(quote), source)):
            item = Interval(start=start, end=start + timedelta(minutes=duration))
            return item if permitted(item, settings, now, max_days) else None
    return None


def window_ranges(window, facts, settings, now, max_days):
    quote = evidence(window, facts["body"])
    part = window["part_of_day"].lower()
    days = " ".join(window["days_text"].split())
    zone_text = window["timezone_text"]
    if part not in PARTS or not re.fullmatch(rf"(?:{DAY})(?:\s*(?:,|or|and)\s*(?:{DAY}))*", days, re.I):
        return []
    # Ground the weekdays, day part and zone together, in that order.
    if not zone_text or not re.search(rf"\b{re.escape(days)}\s+{part}\b[\s,(]+{re.escape(zone_text)}(?![\w/])", quote, re.I):
        return []
    zone = zone_for(zone_text, settings.timezone, now.replace(tzinfo=None))
    if zone is None:
        return []
    try:
        sent = parsedate_to_datetime(facts["date"])
        if sent.tzinfo is None:
            return []
    except (TypeError, ValueError, OverflowError):
        return []
    anchor = sent.astimezone(zone).date()
    weeks = set(re.findall(r"\b(next|this) week\b", facts["body"].lower()))
    if len(weeks) > 1 or re.search(r"\b(?:last week|week after next)\b", facts["body"], re.I):
        return []
    monday = anchor - timedelta(days=anchor.weekday()) + timedelta(weeks=int(weeks == {"next"}))
    earliest = now + timedelta(hours=2)
    owner = ZoneInfo(settings.timezone)
    ranges = []
    for day in re.findall(DAY, days.title()):
        date = monday + timedelta(days=DAYS.index(day))
        if not weeks and date < anchor:
            date += timedelta(weeks=1)
        first, last = (datetime.combine(date, time(hour), zone) for hour in PARTS[part])
        owner_day = first.astimezone(owner).date()
        while owner_day <= last.astimezone(owner).date():
            if owner_day.isoweekday() in settings.working_days:
                start = max(first, datetime.combine(owner_day, settings.work_start, owner), earliest)
                end = min(last, datetime.combine(owner_day, settings.work_end, owner))
                if start < end and start <= now + timedelta(days=max_days):
                    ranges.append(Interval(start=start, end=end))
            owner_day += timedelta(days=1)
    return ranges


def working_ranges(settings, now, max_days):
    zone = ZoneInfo(settings.timezone)
    earliest = (now + timedelta(hours=2)).astimezone(zone)
    date = earliest.date()
    stop = now + timedelta(days=max_days)
    ranges = []
    while len(ranges) < 5 and date <= stop.astimezone(zone).date() and settings.working_days:
        if date.isoweekday() in settings.working_days:
            start = max(earliest, datetime.combine(date, settings.work_start, zone))
            end = datetime.combine(date, settings.work_end, zone)
            if start < end and start <= stop:
                ranges.append(Interval(start=start, end=end))
        date += timedelta(days=1)
    return ranges


def free_options(ranges, busy, duration, latest, limit):
    selected = []
    occupied = sorted(busy, key=lambda b: b.start)
    length = timedelta(minutes=duration)
    for window in sorted(ranges, key=lambda r: r.start):
        start = max(window.start, selected[-1].end) if selected else window.start
        # Visit each gap, including the final gap between the last busy event and closing time.
        for block in [*occupied, None]:
            if start.second or start.microsecond:
                start = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
            boundary = min(window.end, block.start) if block else window.end
            while start <= latest and start + length <= boundary:
                selected.append(Interval(start=start, end=start + length))
                if len(selected) == limit:
                    return selected
                start += length
            if block is None or block.start >= window.end:
                break
            start = max(start, block.end)
            if start >= window.end:
                break
    return selected


def confirmed_interval(start, end, timezone):
    zone = ZoneInfo(timezone)
    return f"{start.astimezone(zone):%a %d %b %Y, %H:%M}–{end.astimezone(zone):%H:%M} ({timezone})"


def confirmation(interval):
    return f"Confirmed for {interval}."


def matches_confirmation(body, interval):
    return body in {confirmation(interval), f"Thank you. {confirmation(interval)}"}
