"""Read an explicit "as of <date>" from a recall query.

``parse(query, now)`` returns ``(timestamp, query_without_the_phrase)`` or ``(None, query)``.
Only explicit phrasing counts, so a date that is the *subject* of a question ("what caused
the outage on 1 March?") never hides a note written about it later:

    as of / as at / as on / back in   +   2026-03-14 | 2026-03 | 14 March 2026 | March 14, 2026
                                          | March 2026 | March | yesterday | last week | last month
                                          | last year | 3 days ago | 2 weeks ago | 6 months ago

A day or month means the end of it ("as of March" = what was known by the end of March).
A month without a year is the latest one not in the future. Dates are in local time.
"""

from __future__ import annotations

import calendar
import re
import time
from datetime import datetime, timedelta

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
_MONTHS["sept"] = 9
_MONTH = "(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_UNITS = {"day": 1, "week": 7, "month": 30, "year": 365}

_DATE = (
    r"(?P<iso>\d{4}-\d{2}(?:-\d{2})?)"
    rf"|(?P<dmy>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<dmy_m>{_MONTH})(?:,?\s+(?P<dmy_y>\d{{4}}))?"
    rf"|(?P<mdy_m>{_MONTH})\s+(?P<mdy>\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(?P<mdy_y>\d{{4}}))?"
    rf"|(?P<my_m>{_MONTH})(?:\s+(?P<my_y>\d{{4}}))?"
    r"|(?P<yesterday>yesterday)"
    r"|last\s+(?P<last>week|month|year)"
    r"|(?P<n>\d{1,3})\s+(?P<unit>day|week|month|year)s?\s+ago"
)
_PHRASE = re.compile(rf"\b(?:as\s+of|as\s+at|as\s+on|back\s+in)\s+(?:{_DATE})\b[?.!,]?", re.IGNORECASE)


def _end_of_day(d: datetime) -> float:
    return d.replace(hour=23, minute=59, second=59, microsecond=0).timestamp()


def _end_of_month(year: int, month: int) -> float:
    return _end_of_day(datetime(year, month, calendar.monthrange(year, month)[1]))


def _month_year(month: int, year: str | None, now: datetime) -> int:
    if year:
        return int(year)
    return now.year if month <= now.month else now.year - 1  # the latest one not in the future


def _resolve(m: re.Match, now: datetime) -> float | None:
    g = m.groupdict()
    try:
        if g["iso"]:
            parts = [int(p) for p in g["iso"].split("-")]
            return _end_of_day(datetime(*parts)) if len(parts) == 3 else _end_of_month(*parts)
        if g["dmy"]:
            month = _MONTHS[g["dmy_m"].rstrip(".").lower()]
            return _end_of_day(datetime(_month_year(month, g["dmy_y"], now), month, int(g["dmy"])))
        if g["mdy"]:
            month = _MONTHS[g["mdy_m"].rstrip(".").lower()]
            return _end_of_day(datetime(_month_year(month, g["mdy_y"], now), month, int(g["mdy"])))
        if g["my_m"]:
            month = _MONTHS[g["my_m"].rstrip(".").lower()]
            return _end_of_month(_month_year(month, g["my_y"], now), month)
        if g["yesterday"]:
            return _end_of_day(now - timedelta(days=1))
        if g["last"]:
            return (now - timedelta(days=_UNITS[g["last"].lower()])).timestamp()
        if g["n"]:
            return (now - timedelta(days=int(g["n"]) * _UNITS[g["unit"].lower()])).timestamp()
    except (ValueError, KeyError):  # 31 February and friends: not a date
        return None
    return None


def parse(query: str, now: float | None = None) -> tuple[float | None, str]:
    """``(as_of_timestamp, query without the phrase)``, or ``(None, query)`` when there is none."""
    match = _PHRASE.search(query or "")
    if not match:
        return None, query
    as_of = _resolve(match, datetime.fromtimestamp(time.time() if now is None else now))
    if as_of is None:
        return None, query
    rest = (query[:match.start()] + " " + query[match.end():]).strip()
    return as_of, " ".join(rest.split()) or query
