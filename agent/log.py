"""Flow log: one JSON line per app call, appended to a local file.

Which app, which tool, how much it got, how much was held back and what it
asked for without a rule; rule removals too. The items themselves are NOT
written: the log describes flows, it does not copy data.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Iterator


def write_rule_removed(path: str | Path, rule_id: str, now: datetime | None = None) -> None:
    write_rule_event(path, "rule_removed", rule_id, now)


def write_rule_event(path: str | Path, kind: str, rule_id: str, now: datetime | None = None) -> None:
    """kind: rule_added or rule_removed (a merge is one removal per old rule, one addition)."""
    ts = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    _append(path, [{"ts": ts, "type": kind, "rule_id": rule_id}])


def write_share(path: str | Path, entry: dict, now: datetime | None = None) -> None:
    """One call from a client app (agent/mcp.py): which tool, how many items it got
    and how many were held back. Never the items themselves."""
    ts = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    _append(path, [{"ts": ts, **entry}])


def read(path: str | Path) -> Iterator[dict]:
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            yield json.loads(line)


def read_back(path: str | Path, *, limit: int, end: int | None = None,
              keep=lambda e: True, stop=lambda e: False) -> tuple[list[dict], int]:
    """The newest `limit` entries that `keep` accepts, newest first, read from
    the end of the file (or from byte `end`) without reading the rest. Also
    returns where to continue for older ones: the start of the last line
    returned, or 0 when the start of the file was reached. `stop`: an entry
    that ends the reading (like one from before today), not returned."""
    p = Path(path)
    if not p.is_file():
        return [], 0
    out: list[dict] = []
    with p.open("rb") as f:
        size = f.seek(0, 2)
        pos = size if end is None else max(0, min(end, size))
        buf = b""  # the bytes from pos to where reading stopped
        while True:
            while True:  # take whole lines off the end of buf
                j = len(buf)
                while j and buf[j - 1:j] == b"\n":
                    j -= 1
                if j == 0:
                    buf = b""
                    break
                i = buf.rfind(b"\n", 0, j)
                if i == -1 and pos > 0:
                    break  # the line may start further back: read more first
                line, start = buf[i + 1:j], pos + i + 1
                buf = buf[:i + 1] if i >= 0 else b""
                entry = json.loads(line)
                if stop(entry):
                    return out, 0
                if keep(entry):
                    out.append(entry)
                    if len(out) == limit:
                        return out, start
            if pos == 0:
                return out, 0
            step = min(65536, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf


def read_from(path: str | Path, offset: int) -> tuple[list[dict], int]:
    """Entries added after byte `offset`, and the new end. A shorter file
    (rotated or replaced) is read from the start."""
    p = Path(path)
    if not p.is_file():
        return [], 0
    with p.open("rb") as f:
        size = f.seek(0, 2)
        if size < offset:
            offset = 0
        f.seek(offset)
        data = f.read()
    end = offset + data.rfind(b"\n") + 1  # whole lines only
    lines = data[: end - offset].split(b"\n")
    return [json.loads(x) for x in lines if x.strip()], end


def format_entry(e: dict) -> str:
    t = e["type"]
    if t == "share":
        asked = f"  (no rule for: {', '.join(e['asked'])})" if e.get("asked") else ""
        return f"{e['ts']}  {e['client']} {e['tool']}: gave {e.get('given', 0)}, held back {e.get('withheld', 0)}{asked}"
    if t in ("rule_added", "rule_removed"):
        return f"{e.get('ts', '')}  {t.replace('_', ' ')}: {e['rule_id']}"
    return f"{e.get('ts', '')}  {t}"  # an older kind of entry


def _append(path: str | Path, lines: list[dict]) -> None:
    p = Path(path)
    with p.open("a", encoding="utf-8") as f:
        for line in lines:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
