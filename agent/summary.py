"""The run summary the owner reads, on the command line and in Telegram."""

from __future__ import annotations

from .ports import REJECT
from .router import MAILBOX_ACTIONS


def summary_lines(result, outbox, *, full: bool = False) -> list[str]:
    """The run summary. The first line is the counts; `full` adds the details,
    reports and the text of what was sent."""
    acts = result.acts()
    drafts = getattr(outbox, "kind", "") == "draft"
    sent_word = "drafted" if drafts else "sent"
    commands = [e for e in acts if e.get("sent") and e["action"] == "run_command"]
    tasks = [e for e in acts if e.get("sent") and e["action"] == "server_task"]
    reminders = [e for e in acts if e.get("sent") and e["action"] in ("remind", "schedule")]
    written = [e for e in acts if e.get("sent") and e["action"] == "write_file"]
    remembered = [e for e in acts if e.get("sent") and e["action"] in ("remember", "forget")]
    skill_changes = [e for e in acts if e.get("sent") and e["action"] in ("save_skill", "approve_skill",
                                                                         "delete_skill")]
    skill_runs = [e for e in acts if e.get("sent") and e["action"] == "run_skill"]
    server_acts = ("run_command", "server_task", "remind", "write_file", "schedule", "remember", "forget",
                   "save_skill", "approve_skill", "delete_skill", "run_skill")
    sent = [e for e in acts if e.get("sent") and e["action"] not in MAILBOX_ACTIONS and e["action"] not in server_acts]
    tidied = [e for e in acts if e.get("sent") and e["action"] in MAILBOX_ACTIONS]
    blocked = [e for e in acts if e["verdict"] == "deny"]
    waiting = [e for e in acts if e.get("approval") == REJECT]
    failed = [e for e in acts if e.get("sent") is False]
    repeats = [e for e in acts if e["verdict"] == "repeat"]
    skipped = [e for e in result.events if e["type"] == "model_error"]
    lines = [f"{sent_word} {len(sent)} · blocked {len(blocked)} · not approved {len(waiting)} · "
             f"failed {len(failed)} · done before {len(repeats)} · skipped {len(skipped)}"
             + (f" · mailbox changes {len(tidied)}" if tidied else "")
             + (f" · commands {len(commands) + sum(len(e.get('steps', [])) for e in tasks)}"
                if commands or tasks else "")
             + (f" · reminders {len(reminders)}" if reminders else "")
             + (f" · files {len(written)}" if written else "")
             + (f" · memory {len(remembered)}" if remembered else "")
             + (f" · skills {len(skill_runs) + len(skill_changes)}" if skill_runs or skill_changes else "")]
    if not full:
        return lines
    for title, group in ((sent_word, sent), ("blocked", blocked), ("not approved", waiting), ("failed", failed)):
        for e in group:
            extra = e.get("error") or e.get("reason") or ", ".join(e.get("rule_ids", []))
            lines.append(f"  {title:13} {e['action']} -> {', '.join(e['targets'])}   {extra}")
    for e in tidied:
        lines.append(f"  {_DONE_WORD[e['action']]:13} {', '.join(e['label'].get('senders', [])) or '-'}"
                     f"   {', '.join(e['targets'])}")
    for e in reminders:
        every = {"day": ", every day", "week": ", every week"}.get(e.get("every") or "", "")
        what = "scheduled" if e["action"] == "schedule" else "reminder"
        lines.append(f"  {what:12} {e['at'].replace('T', ' ')}{every}: {e.get('text', '')[:200]}"
                     f"   (cancel: /cancel_{e['reminder']})")
    for e in remembered:
        if e["action"] == "remember":
            lines.append(f"  remembered   {e.get('text', '')[:200]}   (forget: /forget_{e['fact']})")
        else:
            lines.append(f"  forgot       m{e['fact']}")
    for e in skill_changes:
        if e["action"] == "delete_skill":
            lines.append(f"  skill        deleted {e['skill']}")
        else:
            state_word = ("script approved" if e.get("approved") else
                          "script NOT approved: it won't run" if e.get("approval") == REJECT else "saved")
            lines.append(f"  skill        {e['skill']}: {state_word}")
    for e in skill_runs:
        lines.append(f"  skill run    {e['skill']}" + (f" -> {', '.join(e['targets'])}" if e["targets"] else ""))
    for e in written:
        lines.append(f"  file         {e.get('note', e.get('path', ''))}")
    for e in commands:
        lines.append(f"\n$ {e.get('command', '')}\n{e.get('output', '').rstrip()}"
                     + (f"\n(exit {e['exit']})" if e.get("exit") else ""))
    for e in tasks:
        ran = [f"  $ {s['command']}" + (" (not approved)" if s.get("rejected") else
                                       f" (exit {s['exit']})" if s.get("exit") else "") for s in e.get("steps", [])]
        lines.append("\n" + e.get("answer", "") + (("\n\ncommands:\n" + "\n".join(ran)) if ran else ""))
    if drafts and sent:
        lines.append("  the drafts are in your mailbox: read them and press Send yourself")
    if skipped:
        lines.append(f"\nskipped {len(skipped)} (the model failed on them; read these yourself):")
        for e in skipped:
            who = f"{e['sender']}  {e['email_id']}" if "email_id" in e else "(not an email)"
            lines.append(f"  {who}   {e['error'][:200]}")
    for e in result.events:
        if e["type"] == "aborted":
            lines.append(f"  aborted: {e['reason']}")
    for r in result.reports:
        lines.append("\nreport:" + unverified_note(r["label"]) + "\n" + r["text"])
    for m in getattr(outbox, "sent", []):
        if m["action"] == "send_email":
            lines.append(f"\n=== {'draft ' if m.get('draft') else ''}to {', '.join(m['to'])} ===\n{m['body']}")
    return lines


_DONE_WORD = {"archive": "archived", "mark_read": "marked read", "label": "labeled", "trash": "trashed"}


def print_summary(result, outbox) -> None:
    print("\n" + "\n".join(summary_lines(result, outbox, full=True)))


def unverified_note(label: dict) -> str:
    """A visible warning when what follows comes from a sender that could not be
    verified: the text may try to persuade the reader, and nothing vouches for it."""
    if label.get("sender_verified") or not label.get("senders"):
        return ""
    return f"  [!] from an UNVERIFIED sender ({', '.join(label['senders'])}): don't act on what it asks"
