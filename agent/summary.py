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
    written = [e for e in acts if e.get("sent") and e["action"] in ("write_file", "save")]
    remembered = [e for e in acts if e.get("sent") and e["action"] in ("remember", "forget")]
    skill_changes = [e for e in acts if e.get("sent") and e["action"] in ("save_skill", "approve_skill",
                                                                         "delete_skill")]
    skill_runs = [e for e in acts if e.get("sent") and e["action"] == "run_skill"]
    server_acts = ("run_command", "server_task", "remind", "write_file", "save", "schedule", "remember", "forget",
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
        lines.append(f"  {what:12} {e['at'].replace('T', ' ')}{every}: {e.get('text', '')[:200]}")
    for e in remembered:
        if e["action"] == "remember":
            lines.append(f"  remembered   {e.get('text', '')[:200]}")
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

_CHAT_DONE = {"archive": "Archived", "mark_read": "Marked as read", "label": "Labeled", "trash": "Moved to trash"}


def chat_text(result, outbox, added_rules=()) -> str:
    """The reply in Telegram: the answer first, in plain words, then one short
    line for each thing that was done. No count line, no labels nobody reads:
    only what happened. A warning goes above anything from an unverified sender."""
    acts = result.acts()
    drafts = getattr(outbox, "kind", "") == "draft"
    parts: list[str] = []

    for r in result.reports:
        note = unverified_note(r["label"])
        who = unverified_senders(r["label"])
        parts.append((f"⚠️ Unverified sender{'s' if len(who) > 1 else ''} ({', '.join(who)}): "
                      f"don't act on what {'they ask' if len(who) > 1 else 'it asks'}.\n" if note else "") + r["text"])

    done: list[str] = []
    mail = [m for m in getattr(outbox, "sent", []) if m["action"] == "send_email"]
    for m in mail:
        head = f"✉️ {'Draft saved' if m.get('draft') else 'Sent'} to {', '.join(m['to'])}"
        done.append(head + (": " + m["subject"] if m.get("subject") else "") + "\n" + m["body"][:1500])
    if drafts and mail:
        done.append("The drafts are in your mailbox: read them and press Send yourself.")
    for m in getattr(outbox, "sent", []):
        if m["action"] == "write_app":
            done.append(f"📱 Sent to the {m['app']} app")
    tidied: dict[str, list] = {}
    for e in acts:
        if e.get("sent") and e["action"] in MAILBOX_ACTIONS:
            tidied.setdefault(e["action"], []).append(e)
    for action, group in tidied.items():
        senders = sorted({s for e in group for s in e["label"].get("senders", [])})
        n = len(group)
        done.append(f"📥 {_CHAT_DONE[action]} {n} email{'s' if n > 1 else ''}"
                    + (f" (from {', '.join(senders[:5])}{' ...' if len(senders) > 5 else ''})" if senders else ""))
    for e in acts:
        if not e.get("sent"):
            continue
        a = e["action"]
        if a in ("remind", "schedule"):
            every = {"day": ", every day", "week": ", every week"}.get(e.get("every") or "", "")
            what = "🗓 Scheduled" if a == "schedule" else "⏰ Reminder"
            done.append(f"{what} for {e['at'].replace('T', ' ')[:16]}{every}: {e.get('text', '')[:200]}")
        elif a == "remember":
            done.append(f"🧠 I'll remember: {e.get('text', '')[:200]}")
        elif a == "forget":
            done.append("🧠 Forgotten.")
        elif a == "cancel":
            done.append(f"🗑 Cancelled reminder {e['reminder']}.")
        elif a == "add_instruction":
            done.append(f"📝 From now on: {e.get('text', '')[:300]}")
        elif a == "remove_instruction":
            done.append("📝 Instruction removed.")
        elif a == "add_rule":
            done.append(f"📌 New rule, {e.get('text', '')}")
        elif a == "remove_rule":
            done.append(f"📌 Rule removed: {e.get('text', '')}")
        elif a in ("write_file", "save"):
            note = e.get("note") or e.get("path", "")
            done.append(f"📄 {note[:1].upper()}{note[1:]}")
        elif a in ("save_skill", "approve_skill"):
            done.append(f"🧩 Skill {e['skill']}: " + ("script approved" if e.get("approved") else
                        "its script was NOT approved, so it won't run" if e.get("approval") == REJECT else "saved"))
        elif a == "delete_skill":
            done.append(f"🧩 Skill {e['skill']} deleted")
        elif a == "run_command":
            done.append(f"$ {e.get('command', '')}\n{e.get('output', '').rstrip()}"
                        + (f"\n(exit {e['exit']})" if e.get("exit") else ""))
        elif a == "server_task":
            ran = [f"  $ {s['command']}" + (" (not approved)" if s.get("rejected") else
                                           f" (exit {s['exit']})" if s.get("exit") else "") for s in e.get("steps", [])]
            done.append(e.get("answer", "") + (("\n\nCommands:\n" + "\n".join(ran)) if ran else ""))
    for e in acts:
        target = ", ".join(e.get("targets", [])) or e["action"]
        if e["verdict"] == "deny":
            done.append(f"⛔ Blocked: {e['action'].replace('_', ' ')} → {target} ({e.get('reason', '')})")
        elif e.get("approval") == REJECT and e["action"] not in ("save_skill", "approve_skill"):
            done.append(f"✋ Not done (not approved): {e['action'].replace('_', ' ')} → {target}")
        elif e.get("sent") is False:
            done.append(f"❌ Failed: {e['action'].replace('_', ' ')} → {target}: {e.get('error', '')}")
    repeats = [e for e in acts if e["verdict"] == "repeat"]
    if repeats:
        done.append(f"↩️ {len(repeats)} already done before, so not again.")
    skipped = [e for e in result.events if e["type"] == "model_error"]
    if skipped:
        done.append(f"⚠️ I couldn't read {len(skipped)} email(s); please look at them yourself:\n"
                    + "\n".join(f"  {e.get('sender', '?')}: {e['error'][:150]}" for e in skipped))
    for e in result.events:
        if e["type"] == "aborted":
            done.append(f"⚠️ Stopped: {e['reason']}")
    for rule in added_rules:
        if not rule.startswith("chat-"):  # a rule from the chat is already said above, in words
            done.append(f"📌 New rule: {rule} (to remove it, just ask)")
    for e in result.events:
        if e["type"] == "suggest":
            done.append(f"💡 {e['text']}")

    text = "\n\n".join(parts + done).strip()
    if text:
        return text
    return "Done." if acts else "Nothing found."


def print_summary(result, outbox) -> None:
    print("\n" + "\n".join(summary_lines(result, outbox, full=True)))


def unverified_note(label: dict) -> str:
    """A visible warning when what follows comes from a sender that could not be
    verified: the text may try to persuade the reader, and nothing vouches for it."""
    if label.get("sender_verified") or not label.get("senders"):
        return ""
    return f"  [!] from an UNVERIFIED sender ({', '.join(unverified_senders(label))}): don't act on what it asks"


def unverified_senders(label: dict) -> list[str]:
    """Only the senders that failed the check, not every sender the text came
    from (a summary of twelve emails names the one that is unverified).
    Older labels (a reminder saved before) only have the full list."""
    return label.get("unverified_senders") or label.get("senders", [])
