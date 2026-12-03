"""Everything in the store, out: one zip the owner can take anywhere.

  <collection>.json   every record: its data, who wrote it, where it came from
  contacts.vcf        vCard 3.0, for any address book
  calendar.ics        events and tasks, for any calendar
  files/...           the owner's files folder, as it is
"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime
from pathlib import Path

from .records import Record, Records


def _esc(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def vcard(records: list[Record]) -> str:
    out = []
    for r in records:
        d = r.data
        lines = ["BEGIN:VCARD", "VERSION:3.0", f"FN:{_esc(d.get('name', ''))}", f"N:{_esc(d.get('name', ''))};;;;"]
        lines += [f"EMAIL:{_esc(e)}" for e in d.get("emails", [])]
        lines += [f"TEL:{_esc(p)}" for p in d.get("phones", [])]
        if d.get("address"):
            lines.append(f"ADR:;;{_esc(d['address'])};;;;")
        if d.get("birthday"):
            lines.append(f"BDAY:{d['birthday']}")
        if d.get("notes"):
            lines.append(f"NOTE:{_esc(d['notes'])}")
        lines += [f"UID:{r.id}", "END:VCARD"]
        out.append("\r\n".join(lines))
    return "\r\n".join(out) + ("\r\n" if out else "")


def _ics_time(value: str) -> str:
    if len(value) == 10:
        return "VALUE=DATE:" + value.replace("-", "")
    return ":" + datetime.fromisoformat(value).strftime("%Y%m%dT%H%M%S")


def ical(events: list[Record], tasks: list[Record], stamp: datetime) -> str:
    now = stamp.strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//personal-api//export//EN"]
    for r in events:
        d = r.data
        lines += ["BEGIN:VEVENT", f"UID:{r.id}@personal-api", f"DTSTAMP:{now}",
                  "DTSTART" + _ics_time(d["start"]), f"SUMMARY:{_esc(d['title'])}"]
        if d.get("end"):
            lines.append("DTEND" + _ics_time(d["end"]))
        if d.get("place"):
            lines.append(f"LOCATION:{_esc(d['place'])}")
        if d.get("notes"):
            lines.append(f"DESCRIPTION:{_esc(d['notes'])}")
        lines.append("END:VEVENT")
    for r in tasks:
        d = r.data
        lines += ["BEGIN:VTODO", f"UID:{r.id}@personal-api", f"DTSTAMP:{now}", f"SUMMARY:{_esc(d['text'])}"]
        if d.get("due"):
            lines.append("DUE" + _ics_time(d["due"]))
        lines += [f"STATUS:{'COMPLETED' if d.get('done') else 'NEEDS-ACTION'}", "END:VTODO"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def export(records: Records, out, now: datetime, files_dir: str | Path | None = None):
    """`out` is a path, or a binary stream (stdout)."""
    if isinstance(out, (str, Path)):
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
    every = records.all()
    by: dict[str, list[Record]] = {name: [] for name in records.collections}
    for r in every:
        by.setdefault(r.collection, []).append(r)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, rows in by.items():
            z.writestr(f"{name}.json", json.dumps(
                [{"id": r.id, **r.data, "_writer": r.writer, "_created": r.created, "_updated": r.updated,
                  "_from": r.label.to_dict()} for r in rows], ensure_ascii=False, indent=1))
        z.writestr("contacts.vcf", vcard(by.get("contacts", [])))
        z.writestr("calendar.ics", ical(by.get("events", []), by.get("tasks", []), now))
        if files_dir and Path(files_dir).is_dir():
            for p in sorted(Path(files_dir).rglob("*")):
                if p.is_file():
                    z.write(p, "files/" + str(p.relative_to(files_dir)).replace("\\", "/"))
    return out
