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
