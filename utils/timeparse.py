"""Parsing and matching helpers for dates and times as booking sites print them."""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december"]

# "9:30 PM", "09:30PM", "9.30 pm", "9 pm", "21:30"
TIME_RE = re.compile(
    r"\b(?P<h>[01]?\d|2[0-3])(?:[:.](?P<m>[0-5]\d))?\s*(?P<ap>[ap]\.?\s?m\.?)?(?![\w])",
    re.IGNORECASE,
)


def now_ist() -> datetime:
    return datetime.now(IST)


def parse_time(value: str) -> time:
    """Parse one human time string. Raises ValueError if it isn't one."""
    s = value.strip().lower().replace("hrs", "").replace("hours", "").strip()
    if re.fullmatch(r"\d{3,4}", s):                       # "2130" / "930"
        s = f"{s[:-2]}:{s[-2:]}"
    m = TIME_RE.fullmatch(s) or TIME_RE.search(s)
    if not m:
        raise ValueError(f"Not a time: {value!r}")
    h, mi, ap = int(m.group("h")), int(m.group("m") or 0), m.group("ap")
    if ap:
        if h < 1 or h > 12:
            raise ValueError(f"Bad 12-hour time: {value!r}")
        pm = ap.replace(".", "").replace(" ", "").startswith("p")
        h = (h % 12) + (12 if pm else 0)
    elif m.group("m") is None:
        raise ValueError(f"Ambiguous time (add minutes or AM/PM): {value!r}")
    return time(h, mi)


def parse_times(values: Iterable[str] | str) -> list[time]:
    if isinstance(values, str):
        values = [v for v in re.split(r"[,;|]", values) if v.strip()]
    out: list[time] = []
    for v in values:
        t = parse_time(str(v))
        if t not in out:
            out.append(t)
    return out


def find_times(text: str) -> list[time]:
    """All clock times mentioned in a chunk of text (requires minutes or AM/PM)."""
    out = []
    for m in TIME_RE.finditer(text or ""):
        if not m.group("m") and not m.group("ap"):
            continue
        try:
            out.append(parse_time(m.group(0)))
        except ValueError:
            continue
    return out


def fmt12(t: time) -> str:
    return t.strftime("%I:%M %p")


def time_aliases(t: time) -> set[str]:
    h12 = t.hour % 12 or 12
    ap = "AM" if t.hour < 12 else "PM"
    return {
        f"{h12:02d}:{t.minute:02d} {ap}", f"{h12}:{t.minute:02d} {ap}",
        f"{h12:02d}:{t.minute:02d}{ap}", f"{h12}:{t.minute:02d}{ap}",
        f"{t.hour:02d}:{t.minute:02d}", f"{t.hour}:{t.minute:02d}",
    }


def minutes_apart(a: time, b: time) -> int:
    return abs((a.hour * 60 + a.minute) - (b.hour * 60 + b.minute))


def order_by_preference(available: Iterable[time], preferred: list[time], flexible: bool) -> list[time]:
    """Preferred times that exist (in the user's order), then, if flexible, the rest by closeness."""
    avail = list(dict.fromkeys(available))
    picked = [t for t in preferred if t in avail]
    if flexible and preferred:
        anchor = preferred[0]
        rest = sorted((t for t in avail if t not in picked), key=lambda t: (minutes_apart(t, anchor), t))
        picked += rest
    elif flexible:
        picked += sorted(t for t in avail if t not in picked)
    return picked


def parse_date(value: str, today: Optional[date] = None) -> date:
    """'2026-12-19', '19/12/2026', '19 Dec', 'Dec 19', 'tomorrow', 'saturday'."""
    today = today or now_ist().date()
    s = value.strip().lower().replace(",", " ")
    s = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", s)
    s = re.sub(r"\s+", " ", s)
    if s in ("today",):
        return today
    if s in ("tomorrow", "tmrw"):
        return today + timedelta(days=1)
    for i, wd in enumerate(WEEKDAYS):
        if s in (wd, wd[:3], f"next {wd}", f"this {wd}"):
            delta = (i - today.weekday()) % 7
            if delta == 0 or s.startswith("next"):
                delta = delta or 7
            return today + timedelta(days=delta)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    # "19 dec [2026]" or "dec 19 [2026]"
    m = re.fullmatch(r"(\d{1,2}) ([a-z]+)(?: (\d{4}))?", s) or None
    if m:
        day, mon, year = int(m.group(1)), m.group(2), m.group(3)
    else:
        m = re.fullmatch(r"([a-z]+) (\d{1,2})(?: (\d{4}))?", s)
        if not m:
            raise ValueError(f"Not a date: {value!r}")
        mon, day, year = m.group(1), int(m.group(2)), m.group(3)
    month = next((i + 1 for i, name in enumerate(MONTHS) if name.startswith(mon[:3])), None)
    if not month:
        raise ValueError(f"Unknown month in {value!r}")
    if year:
        return date(int(year), month, day)
    d = date(today.year, month, day)
    return d if d >= today else date(today.year + 1, month, day)


def parse_drop(value: str, now: Optional[datetime] = None) -> datetime:
    """Drop time in IST: '2026-12-14 20:00', 'monday 8pm', 'mon 20:00', 'now'."""
    now = now or now_ist()
    s = value.strip().lower()
    if s == "now":
        return now
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=IST)
        except ValueError:
            pass
    parts = s.split(maxsplit=1)
    if len(parts) == 2:
        day_part, time_part = parts
        t = parse_time(time_part)
        for i, wd in enumerate(WEEKDAYS):
            if day_part in (wd, wd[:3]):
                return next_weekday_time(i, t, now)
        try:
            d = parse_date(day_part, now.date())
            return datetime.combine(d, t, IST)
        except ValueError:
            pass
    t = parse_time(s)                                     # bare time → today/tomorrow
    cand = datetime.combine(now.date(), t, IST)
    return cand if cand > now else cand + timedelta(days=1)


def next_weekday_time(weekday: int, t: time, now: Optional[datetime] = None, grace_minutes: int = 10) -> datetime:
    """Next occurrence of weekday@t in IST. Still returns today's if we're within the grace window."""
    now = now or now_ist()
    target = datetime.combine(now.date(), t, IST) + timedelta(days=(weekday - now.weekday()) % 7)
    if now > target + timedelta(minutes=grace_minutes):
        target += timedelta(days=7)
    return target


def date_label_regex(d: date) -> re.Pattern:
    """Matches calendar accessible names in en-GB / en-US / en-IN locales.

    e.g. '19 December 2026', 'December 19, 2026', 'Saturday, December 19, 2026', '19 Dec 2026'.
    """
    mon_long = MONTHS[d.month - 1].capitalize()
    mon = f"(?:{mon_long}|{mon_long[:3]})"
    day = f"0?{d.day}"
    y = str(d.year)
    pat = rf"^(?:\w+,?\s+)?(?:{day}\s+{mon},?\s+{y}|{mon}\s+{day},?\s+{y})$"
    return re.compile(pat, re.IGNORECASE)


WEEKLY_OPEN_RE = re.compile(
    r"open(?:s|ing)?\s+(?:every|each|on)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?"
    r"(?:\s+at)?\s+(\d{1,2}(?:[:.]\d{2})?\s*[ap]\.?\s?m\.?)",
    re.IGNORECASE,
)


def infer_weekly_drop(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """Find 'Reservations open every Monday at 8 PM' style notices and return the next occurrence."""
    m = WEEKLY_OPEN_RE.search(text or "")
    if not m:
        return None
    try:
        t = parse_time(m.group(2))
    except ValueError:
        return None
    return next_weekday_time(WEEKDAYS.index(m.group(1).lower()), t, now)
