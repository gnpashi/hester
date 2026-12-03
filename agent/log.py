"""Flow log: one JSON line per decision, appended to a local file.

Every action that left, was blocked, or waited for approval is recorded with
its destination, its labels and the rule that decided it. Message bodies and
report texts are NOT written: the log describes flows, it does not copy the
mail. The plan is written, since the planner never sees mail content.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .interpreter import RunResult

_ACT_FIELDS = ("action", "targets", "verdict", "approval", "rule_ids", "sent", "error", "reason", "label",
               "previous", "command", "exit", "task", "steps", "reminder", "at", "every", "path", "fact", "skill",
               "approved")
# commands and reminder times, never command output, reminder text, memory text or file content


def write_run(path: str | Path, *, request: str, plan: dict, result: RunResult,
              added_rules: list[str], now: datetime | None = None) -> str:
    run_id = uuid.uuid4().hex[:12]
    ts = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    lines = [{"ts": ts, "run": run_id, "type": "run", "request": request, "plan": plan}]
    for e in result.events:
        if e["type"] == "act":
            entry = {k: e[k] for k in _ACT_FIELDS if k in e}
        else:  # model_error, aborted
            entry = {k: v for k, v in e.items() if k != "type"}
        lines.append({"ts": ts, "run": run_id, "type": e["type"], **entry})
    for r in result.reports:
        lines.append({"ts": ts, "run": run_id, "type": "report", "label": r["label"]})
    for rule_id in added_rules:
        lines.append({"ts": ts, "run": run_id, "type": "rule_added", "rule_id": rule_id})
    _append(path, lines)
    return run_id


def write_error(path: str | Path, *, request: str, error: BaseException, stage: str,
                now: datetime | None = None) -> None:
    """A run that crashed. Only the error's type and a short message: no mail."""
    ts = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    message = " ".join(str(error).split())[:300]
    _append(path, [{"ts": ts, "type": "error", "stage": stage, "request": request,
                    "error": f"{type(error).__name__}: {message}"}])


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
    if t == "run":
        return f"{e['ts']}  run {e['run']}: {e['request'] or '(plan file)'}"
    if t == "act":
        lab = e.get("label", {})
        what = ("done" if e["action"] in ("archive", "mark_read", "label", "trash") else "sent") if e.get("sent") else ("FAILED" if e.get("sent") is False else
                                             {"deny": "blocked", "ask": "not approved", "repeat": "done before"}.get(e["verdict"], e["verdict"]))
        rules = ", ".join(e.get("rule_ids") or []) or e.get("reason", "")
        return (f"    {what:12} {e['action']} -> {', '.join(e.get('targets', []))}"
                f"  [{', '.join(lab.get('categories', [])) or '-'}; from {', '.join(lab.get('senders', [])) or '-'}]"
                f"  {rules}")
    if t in ("rule_added", "rule_removed"):
        return f"    {t.replace('_', ' ')}: {e['rule_id']}" if "run" in e else f"{e['ts']}  {t.replace('_', ' ')}: {e['rule_id']}"
    if t == "share":
        asked = f"  (no rule for: {', '.join(e['asked'])})" if e.get("asked") else ""
        return f"{e['ts']}  {e['client']} {e['tool']}: gave {e.get('given', 0)}, held back {e.get('withheld', 0)}{asked}"
    if t == "report":
        return f"    report [{', '.join(e['label'].get('categories', [])) or '-'}]"
    if t == "error":
        return f"{e['ts']}  CRASHED while {e['stage']}: {e['request'] or '(plan file)'}\n    {e['error']}"
    return f"    {t}: {e.get('error') or e.get('reason')}"


def _append(path: str | Path, lines: list[dict]) -> None:
    p = Path(path)
    with p.open("a", encoding="utf-8") as f:
        for line in lines:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
