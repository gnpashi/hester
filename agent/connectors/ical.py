"""Read a calendar from its secret iCal address, as labeled events.

Google Calendar (and Outlook, iCloud, Fastmail...) give every calendar a
private address that serves the whole calendar as one .ics file. It is
read-only: Hester only reads it, and nothing here can change the calendar.

Who made an event decides its label, the way the sender does for mail:

  * the owner's own events (no organizer, or the owner is the organizer)
    carry no outside source: the owner wrote them;
  * an invitation from someone else is labeled with that organizer's address
    and categories, untrusted. Anyone can send an invitation, so its text is
    a way in for instructions: its description is never given to an app, and
    an organizer in no category is held back like an unsorted sender.

Only the standard library and python-dateutil (for repeating events).
"""

from __future__ import annotations

import re
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo

from ..categories import CategoryMap
from ..labels import Label, Origin

MAX_BYTES = 8_000_000
TIMEOUT = 20


@dataclass(frozen=True)
class Event:
    id: str  # "<uid>/<start>": one occurrence of a repeating event has its own id
    title: str
    start: datetime | date
    end: datetime | date
    all_day: bool
    location: str
    description: str
    organizer: str | None  # None: the owner's own
    status: str
    label: Label

    @property
    def own(self) -> bool:
        return self.label.is_empty


class CalendarError(ValueError):
    """The address didn't give a calendar. The message is for the owner."""


# ------------------------------------------------------------------ fetching


def https_url(url: str) -> str:
    url = (url or "").strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    if not re.fullmatch(r"https://[^\s\"'<>]+", url):
        raise CalendarError("Paste the calendar's address: it starts with https:// (or webcal://).")
    return url


def fetch(url: str) -> str:
    """The calendar file at `url`, as text. HTTPS only, size-capped."""
    req = urllib.request.Request(https_url(url), headers={"User-Agent": "hester-calendar"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # noqa: S310 (https only, checked above)
            data = r.read(MAX_BYTES + 1)
    except Exception as e:  # noqa: BLE001: the owner sees why
        status = getattr(e, "code", None)
        raise CalendarError(f"The address didn't answer ({status or type(e).__name__}). "
                            "Copy it again: Google shows it under \"Secret address in iCal format\".") from None
    if len(data) > MAX_BYTES:
        raise CalendarError("That calendar is too big to read (over 8 MB).")
    text = data.decode("utf-8", "replace")
    if "BEGIN:VCALENDAR" not in text[:2000]:
        raise CalendarError("That address didn't give a calendar. Use the iCal (.ics) address, not the "
                            "public web page.")
    return text


# ------------------------------------------------------------------ parsing


def _lines(text: str) -> list[str]:
    """Content lines, unfolded (a line starting with a space continues the last)."""
    out: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and out:
            out[-1] += raw[1:]
        elif raw:
            out.append(raw)
    return out


def _split(line: str) -> tuple[str, dict[str, str], str]:
    """NAME;PARAM=x;PARAM2="y":value -> (NAME, params, value)."""
    i, quoted = 0, False
    while i < len(line):
        c = line[i]
        if c == '"':
            quoted = not quoted
        elif c == ":" and not quoted:
            break
        i += 1
    head, value = line[:i], line[i + 1:]
    parts = re.findall(r'(?:[^;"]|"[^"]*")+', head)
    params = {}
    for p in parts[1:]:
        k, _, v = p.partition("=")
        params[k.upper()] = v.strip('"')
    return (parts[0].upper() if parts else ""), params, value


def _text(v: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m[1] in "nN" else m[1], v).strip()


def _zone(name: str | None, default: tzinfo | None) -> tzinfo | None:
    if not name:
        return default
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return default


def _when(value: str, params: dict, zone: tzinfo | None) -> datetime | date:
    value = value.strip()
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        return datetime.strptime(value[:8], "%Y%m%d").date()
    t = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        return t.replace(tzinfo=timezone.utc)
    z = _zone(params.get("TZID"), zone)
    return t.replace(tzinfo=z) if z else t.astimezone()


def _duration(v: str) -> timedelta:
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", v.strip())
    if not m:
        return timedelta(0)
    sign = -1 if m[1] == "-" else 1
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    return sign * timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def _as_dt(x: datetime | date, zone: tzinfo | None) -> datetime:
    """For comparing: a date is its midnight in the owner's zone."""
    if isinstance(x, datetime):
        return x
    t = datetime.combine(x, time())
    return t.replace(tzinfo=zone) if zone else t.astimezone()


def _blocks(lines: list[str]) -> tuple[dict, list[list[tuple[str, dict, str]]]]:
    """The calendar's own properties, and each VEVENT's properties."""
    cal: dict[str, str] = {}
    events: list[list] = []
    depth, cur = [], None
    for line in lines:
        name, params, value = _split(line)
        if name == "BEGIN":
            depth.append(value.upper())
            if value.upper() == "VEVENT" and len(depth) == 2:
                cur = []
            continue
        if name == "END":
            if depth and depth[-1] == "VEVENT" and cur is not None and len(depth) == 2:
                events.append(cur)
                cur = None
            if depth:
                depth.pop()
            continue
        if len(depth) == 1:
            cal.setdefault(name, value)
        elif cur is not None and depth[-1] == "VEVENT":
            cur.append((name, params, value))
    return cal, events


def parse(text: str, *, owner: set[str], categories: CategoryMap, since: datetime, until: datetime,
          zone: tzinfo | None = None) -> list[Event]:
    """The events that overlap [since, until), repeating ones expanded, newest
    changes applied, cancelled ones left out. Sorted by start."""
    from dateutil.rrule import rruleset, rrulestr

    cal, raw_events = _blocks(_lines(text))
    owner = {a.lower() for a in owner if a}
    calname = cal.get("X-WR-CALNAME", "").strip().lower()
    if "@" in calname:
        owner.add(calname)  # Google names a person's own calendar by their address
    zone = _zone(cal.get("X-WR-TIMEZONE"), zone) if zone is None else zone

    masters: list[dict] = []
    moved: dict[tuple[str, datetime], dict] = {}  # (uid, original start) -> the changed occurrence
    for props in raw_events:
        ev: dict = {"exdates": [], "rdates": []}
        for name, params, value in props:
            if name == "UID":
                ev["uid"] = value.strip()
            elif name == "SUMMARY":
                ev["title"] = _text(value)
            elif name == "DESCRIPTION":
                ev["description"] = _text(value)
            elif name == "LOCATION":
                ev["location"] = _text(value)
            elif name == "STATUS":
                ev["status"] = value.strip().lower()
            elif name == "ORGANIZER":
                ev["organizer"] = re.sub(r"(?i)^mailto:", "", value.strip()).lower() or None
            elif name in ("DTSTART", "DTEND", "RECURRENCE-ID"):
                try:
                    ev[name] = _when(value, params, zone)
                except ValueError:
                    pass
            elif name == "DURATION":
                ev["duration"] = _duration(value)
            elif name == "RRULE":
                ev["rrule"] = value.strip()
            elif name in ("EXDATE", "RDATE"):
                for v in value.split(","):
                    try:
                        ev["exdates" if name == "EXDATE" else "rdates"].append(_when(v, params, zone))
                    except ValueError:
                        pass
        if "DTSTART" not in ev or "uid" not in ev:
            continue
        if "RECURRENCE-ID" in ev:
            moved[(ev["uid"], _as_dt(ev["RECURRENCE-ID"], zone))] = ev
        else:
            masters.append(ev)

    lo, hi = since, until
    out: list[Event] = []

    def emit(ev: dict, start, length: timedelta) -> None:
        if ev.get("status") == "cancelled":
            return
        end = start + length
        s, e = _as_dt(start, zone), _as_dt(end, zone)
        if e <= lo and not (s == e and lo <= s < hi) or s >= hi:
            return
        out.append(_event(ev, start, end, owner, categories))

    for ev in masters:
        start = ev["DTSTART"]
        if "DTEND" in ev:
            length = ev["DTEND"] - start if type(ev["DTEND"]) is type(start) else timedelta(days=1)
        else:
            length = ev.get("duration") or (timedelta(days=1) if not isinstance(start, datetime) else timedelta(0))
        if "rrule" not in ev and not ev["rdates"]:
            emit(moved.pop((ev["uid"], _as_dt(start, zone)), None) or ev, start, length)
            continue
        all_day = not isinstance(start, datetime)
        base = datetime.combine(start, time()) if all_day else start
        rule = ev.get("rrule", "")
        if rule and base.tzinfo is None:
            rule = re.sub(r"(UNTIL=\d{8}T\d{6})Z", r"\1", rule)  # a floating start needs a floating end
        elif rule and base.tzinfo is not None:
            rule = re.sub(r"UNTIL=(\d{8})(?=;|$)", r"UNTIL=\g<1>T235959Z", rule)
        try:
            rs = rruleset()
            if rule:
                rs.rrule(rrulestr("RRULE:" + rule, dtstart=base))
            for d in ev["rdates"]:
                rs.rdate(datetime.combine(d, time()) if all_day else _as_dt(d, zone))
            for d in ev["exdates"]:
                rs.exdate(datetime.combine(d, time()) if all_day else _as_dt(d, zone))
            if all_day:
                window = (datetime.combine((lo - length).date(), time()), datetime.combine(hi.date(), time()))
            else:
                window = (lo - length, hi)
            starts = rs.between(*window, inc=True)[:2000]
        except Exception:  # noqa: BLE001: a rule we can't read: show its first time only
            starts = [base]
        for s in starts:
            occ = s.date() if all_day else s
            change = moved.pop((ev["uid"], _as_dt(occ, zone)), None)
            if change:
                cs = change["DTSTART"]
                cl = (change["DTEND"] - cs) if "DTEND" in change and type(change["DTEND"]) is type(cs) else length
                emit({**ev, **{k: v for k, v in change.items() if k not in ("exdates", "rdates")}}, cs, cl)
            else:
                emit(ev, occ, length)
    for change in moved.values():  # a changed occurrence whose series we didn't get
        cs = change["DTSTART"]
        emit(change, cs, (change["DTEND"] - cs) if "DTEND" in change and type(change["DTEND"]) is type(cs)
             else timedelta(0))
    out.sort(key=lambda x: _as_dt(x.start, zone))
    return out


def _event(ev: dict, start, end, owner: set[str], categories: CategoryMap) -> Event:
    organizer = ev.get("organizer")
    if not organizer or organizer in owner:
        label, organizer = Label.empty(), None
    else:
        label = Label.of(Origin(f"calendar:{ev['uid']}", organizer, False, categories.categorize(organizer)))
    all_day = not isinstance(start, datetime)
    return Event(id=f"{ev['uid']}/{start.isoformat()}", title=ev.get("title", "")[:300], start=start, end=end,
                 all_day=all_day, location=ev.get("location", "")[:300],
                 description=ev.get("description", "")[:4000], organizer=organizer,
                 status=ev.get("status", "confirmed"), label=label)
