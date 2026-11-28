import calendar
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..sandbox.scenario import Interval
from .scheduling import CLOCK, DAY, MONTH, ZONE_TEXT, clock_time, permitted, wall_time, zone_for


class Clarify(ValueError):
    """Only fixed, recipient-safe questions are used for invite errors."""


class InvalidStamp(Clarify):
    pass


def reversed_written_times(start, end):
    # An invalid date has no instant. Compare clock readings only on the same
    # written date and with the same explicit zone.
    pattern = r"(;TZID=[^:;]+|):(\d{8})T((?:[01]\d|2[0-3])[0-5]\d[0-5]\d)(Z?)"
    a = re.fullmatch(pattern, start[len("DTSTART"):], re.I)
    b = re.fullmatch(pattern, end[len("DTEND"):], re.I)
    if not a or not b:
        return False
    return (bool(a[1]) != bool(a[4]) and (a[1], a[2], a[4]) == (b[1], b[2], b[4])
            and b[3] <= a[3])


def stamp(line):
    params, sep, value = line.partition(":")
    if not sep or not re.fullmatch(r"\d{8}T\d{6}Z?", value):
        raise Clarify("Could you send a calendar invite with a full date, time and time zone?")
    try:
        local = datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
    except ValueError:
        month, day = int(value[4:6]), int(value[6:8])
        if 1 <= month <= 12:
            detail = f"{day} {calendar.month_name[month]} {value[:4]}"
            raise InvalidStamp(f"The invite contains an invalid date or time on {detail}. Could you correct it?") from None
        raise Clarify("The invite contains an invalid month. Could you send a corrected invite?") from None
    if local.second:
        raise Clarify("Could you confirm the start and end to the nearest minute?")
    parts = params.split(";")[1:]
    parts = [p for p in parts if p.upper() != "VALUE=DATE-TIME"]
    if not parts and value.endswith("Z"):
        zone = timezone.utc
    elif len(parts) == 1 and parts[0].upper().startswith("TZID=") and not value.endswith("Z"):
        try:
            zone = ZoneInfo(parts[0][5:].strip('"'))
        except (ValueError, ZoneInfoNotFoundError):
            raise Clarify("Could you confirm the invite's time zone?") from None
    else:
        raise Clarify("Could you specify an unambiguous time zone in the invite?")
    result = wall_time(local, zone)
    if result is None:
        raise Clarify("Could you confirm the UTC offset at the clock change?")
    return result


def check_body(body, item, settings):
    start, end = item.start, item.end
    zone = start.tzinfo
    zones = re.compile(rf"(?<![\w/])({ZONE_TEXT})(?![\w/+:-])", re.I)
    for match in zones.finditer(body):
        stated = zone_for(match[0], settings.timezone, start.replace(tzinfo=None))
        if stated is None or (zone != timezone.utc and stated != zone):
            raise Clarify("The email and invite specify different or unclear zones. Which time zone should I use?")
        zone = stated
    start, end = start.astimezone(zone), end.astimezone(zone)
    without_zones = zones.sub(" ", body)
    clocks = [clock_time(t) for t in re.findall(rf"(?<![\w:]){CLOCK}(?![\w:])", without_zones, re.I)]
    weekdays = {d.lower() for d in re.findall(rf"\b(?:{DAY})\b", body, re.I)}
    # Associate weekdays with dates or meeting times. Other weekdays can be reply deadlines.
    dates = list(re.finditer(rf"\b(?:(?P<day>{DAY})\s*,?\s+)?(?P<num>\d{{1,2}})\s+"
                             rf"(?P<month>{MONTH})\b(?:\s+(?P<year>\d{{4}}))?", body, re.I))
    dates.extend(re.finditer(rf"\b(?:(?P<day>{DAY})\s*,?\s+)?(?P<month>{MONTH})\s+"
                             rf"(?P<num>\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(?P<year>\d{{4}}))?", body, re.I))
    mismatch = bool(clocks and clocks != [start.time()] and clocks != [start.time(), end.time()])
    for match in dates:
        mismatch |= (int(match["num"]) != start.day or match["month"].lower() != start.strftime("%B").lower()
                     or bool(match["year"] and int(match["year"]) != start.year)
                     or bool(match["day"] and match["day"].lower() != start.strftime("%A").lower()))
    if not dates and weekdays and start.strftime("%A").lower() not in weekdays:
        mismatch = True
    for stamp_text in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", body):
        mismatch |= stamp_text != start.date().isoformat()
    for duration in re.findall(r"\b(\d+)[ -]minutes?\b", body, re.I):
        mismatch |= int(duration) * 60 != (end - start).total_seconds()
    if mismatch:
        raise Clarify("The date or time in the email differs from the invite. Could you confirm the intended interval?")


def invite_interval(invites, body, settings, now, max_days):
    if len(invites) != 1:
        raise Clarify("Could you send one invite for the intended meeting?")
    source = re.sub(r"\n[ \t]", "", invites[0].replace("\r\n", "\n"))
    lines = source.strip().splitlines()
    stack = []
    stamps = {}
    count = 0
    for line in lines:
        upper = line.upper()
        if upper.startswith("BEGIN:"):
            stack.append(upper[6:])
            if stack == ["VCALENDAR", "VEVENT"]:
                count += 1
        elif upper.startswith("END:"):
            if not stack or stack.pop() != upper[4:]:
                raise Clarify("The calendar attachment is incomplete. Could you resend it?")
        elif stack == ["VCALENDAR"] and upper.startswith("METHOD:") and upper not in {"METHOD:REQUEST", "METHOD:PUBLISH"}:
            raise Clarify("Could you send a new invitation for a single meeting?")
        elif stack == ["VCALENDAR", "VEVENT"]:
            field = re.split(r"[;:]", upper, maxsplit=1)[0]
            if field in {"RRULE", "RDATE", "RECURRENCE-ID", "EXDATE"} or upper == "STATUS:CANCELLED":
                raise Clarify("Could you send a single, active meeting time?")
            if field in {"DTSTART", "DTEND"}:
                if field in stamps:
                    raise Clarify("The invite gives conflicting times. Could you send a corrected invite?")
                stamps[field] = line
    if (stack or count != 1 or set(stamps) != {"DTSTART", "DTEND"} or not lines
            or lines[0].upper() != "BEGIN:VCALENDAR" or lines[-1].upper() != "END:VCALENDAR"):
        raise Clarify("Could you resend one complete invite with a start and end time?")
    try:
        start, end = stamp(stamps["DTSTART"]), stamp(stamps["DTEND"])
    except InvalidStamp as exc:
        if reversed_written_times(stamps["DTSTART"], stamps["DTEND"]):
            problem = str(exc).partition(".")[0]
            raise Clarify(f"{problem}. The end time is at or before the start time. "
                          "Could you confirm the correct date, start time, end time and time zone?") from None
        raise
    length = (end.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds()
    if length <= 0:
        raise Clarify("The invite ends before or at its start. Could you correct its end time?")
    if not 15 * 60 <= length <= 120 * 60 or length % 60:
        raise Clarify("Could you confirm a meeting length between 15 and 120 whole minutes?")
    item = Interval(start=start, end=end)
    check_body(body, item, settings)
    if not permitted(item, settings, now, max_days):
        raise Clarify("Could you send a future time within the calendar's working hours?")
    return item
