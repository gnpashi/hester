"""Wiring for one run: the config, the mailbox, the models, the state, and
running a plan through the interpreter. Used by the command line (`run`,
`watch`) and by the Telegram bot (agent/bot.py)."""

from __future__ import annotations

import copy
import threading
from datetime import datetime
from pathlib import Path

import yaml

from . import log as flowlog
from .approvals.telegram import TelegramApprover, http_call, token_from_env
from .categories import load_categories
from .connectors.drafts import DraftsConfig, DraftsOutbox
from .connectors.eml import load_folder
from .connectors.imap import ImapConfig, fetch_items, search_items
from .connectors.mailbox import ImapMailbox, MailboxConfig
from .connectors.smtp import SmtpConfig, SmtpOutbox
from .files import Files
from .interpreter import (ALWAYS, ONCE, REJECT, ApprovalRequest, Interpreter, RecordingMailbox, RecordingOutbox,
                          RejectAll, validate_plan)
from .models import Drafter, ModelConfig, make_client, Planner, Reader
from .rules_file import AUTO_FILE, append_rule, load_policy, merge_suggestions, remove_rule
from .sandbox import make_sandbox
from .state import State
from .store import MemoryStore
from .summary import unverified_note
from .upkeep import always_suggestions, stale_rules


class ConsoleApprover:
    def ask(self, request: ApprovalRequest) -> str:
        print("\n--- approval needed ---------------------------------")
        print(f"{request.action} to {', '.join(request.targets)}")
        print(f"why: {request.reason}")
        lab = request.label.to_dict()
        warning = unverified_note(lab)
        if warning:
            print(warning.strip())
        print(f"data from: {', '.join(lab['senders']) or '(none)'}  "
              f"verified: {lab['sender_verified']}  categories: {', '.join(lab['categories']) or '-'}")
        # Code to approve is shown in full: the owner must read all of it.
        print(request.preview if request.action == "approve_script" else request.preview[:1500])
        if request.action in ("approve_script", "add_rule", "remove_rule"):
            return ONCE if input("approve this? [y/N] ").strip().lower() in ("y", "yes") else REJECT
        answer = input("[o]nce / [a]lways / [r]eject (default reject): ").strip().lower()
        return {"o": ONCE, "a": ALWAYS}.get(answer[:1], REJECT)


def load_config(path: str) -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    base = Path(path).resolve().parent
    cfg["_base"] = base
    cfg["_file"] = Path(path).name
    return cfg


def rules_path(cfg: dict) -> Path:
    return cfg["_base"] / cfg.get("rules", "rules")


def log_path(cfg: dict) -> Path:
    return cfg["_base"] / cfg.get("log", "flows.jsonl")


def owner_zone(cfg: dict):
    """The owner's time zone (`timezone: Asia/Jerusalem`). Without it, the
    machine's: on a server in Docker that is usually UTC, so "remind me at
    18:00" would go off at 18:00 UTC. The setup wizard asks for it."""
    name = cfg.get("timezone")
    if not name:
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        raise SystemExit(f"config: unknown timezone {name!r} (use a name like Asia/Jerusalem or Europe/London)")


def config_now(cfg: dict) -> datetime:
    zone = owner_zone(cfg)
    if not cfg.get("now"):
        return datetime.now(zone) if zone else datetime.now().astimezone()
    t = datetime.fromisoformat(str(cfg["now"]))
    if t.tzinfo:
        return t
    return t.replace(tzinfo=zone) if zone else t.astimezone()  # always with a zone, like every email date


def upkeep_notes(cfg: dict) -> list[str]:
    """Suggestions for keeping the rules tidy. Nothing changes without the owner."""
    policy = load_policy(rules_path(cfg))
    entries = list(flowlog.read(log_path(cfg)))
    notes = []
    for rule, last in stale_rules(policy, entries, config_now(cfg).date()):
        notes.append(f"unused since {last}: {rule.id}   remove: python -m agent rules rm {rule.id}")
    for s in always_suggestions(policy, entries):
        notes.append(f"approved {s.times} times: {s.action} -> {s.target}   make permanent: {s.command()}")
    for ids in merge_suggestions(rules_path(cfg)):
        notes.append(f"same rule, different destinations: {', '.join(ids)}   "
                     f"merge: python -m agent rules merge {' '.join(ids)}")
    return notes


def finish_run(cfg: dict, *, policy_before, result, request: str, plan: dict, now=None) -> list[str]:
    """After a run: write "approve always" rules into the rules file and log the run.
    Returns the ids of the rules that were added."""
    added = [r for r in result.policy.rules if r not in policy_before.rules]
    removed = [r for r in policy_before.rules if r not in result.policy.rules]  # only by the owner, in the chat
    for rule in removed:
        remove_rule(rules_path(cfg), rule.id)
    for rule in added:
        how = "in the chat" if rule.id.startswith("chat-") else 'by "approve always"'
        append_rule(rules_path(cfg), rule, note=f"added {how} on {rule.created}")
    flowlog.write_run(log_path(cfg), request=request, plan=plan, result=result,
                      added_rules=[r.id for r in added], now=now)
    return [r.id for r in added]


def editable_rule_ids(cfg: dict) -> frozenset[str]:
    """Rules the owner may remove from the chat: only those in auto.yaml
    (added in the chat or by "Always approve"), never the rules files they
    wrote or the starter deny rules."""
    p = Path(rules_path(cfg))
    f = p / AUTO_FILE
    if not p.is_dir() or not f.exists():
        return frozenset()
    return frozenset(r.id for r in load_policy(f).rules)


def editable_rules_text(cfg: dict) -> str:
    """The removable rules, in plain words, for the planner and /rules."""
    from .owner_actions import describe_rule
    ids = editable_rule_ids(cfg)
    if not ids:
        return ""
    rules = [r for r in load_policy(rules_path(cfg)).rules if r.id in ids]
    return "\n".join(f"  {r.id}: {describe_rule(r)}" for r in rules)


def reads_mail(plan) -> bool:
    """Whether a plan has a fetch step anywhere. A plan that doesn't (a
    reminder, a memory, a skill) skips the mailbox: no IMAP connection."""
    if isinstance(plan, dict):
        return "fetch" in plan or any(reads_mail(v) for v in plan.values())
    if isinstance(plan, list):
        return any(reads_mail(v) for v in plan)
    return False


def build(cfg: dict, *, interactive: bool, seen_ids: set[str] | None = None, fetch_mail: bool = True):
    base: Path = cfg["_base"]
    policy = load_policy(rules_path(cfg))
    categories = load_categories(base / cfg.get("categories", "categories.yaml"))
    now = config_now(cfg)

    src = cfg.get("source", {})
    if src.get("type") not in ("imap", "eml"):
        raise SystemExit("config: source.type must be 'eml' or 'imap'")
    if not fetch_mail:
        items, read = [], set()
    elif src.get("type") == "imap":
        items, read = fetch_items(ImapConfig(**{k: v for k, v in src.items() if k != "type"}), categories, now=now)
    searcher = None
    if src.get("type") == "imap":  # search: the whole mailbox, sent mail, all mail (on demand)
        imap_cfg = ImapConfig(**{k: v for k, v in src.items() if k != "type"})
        searcher = lambda **q: search_items(imap_cfg, categories, **q)  # noqa: E731
    elif src.get("type") == "eml":
        items = load_folder(base / src["path"], authserv_id=src["authserv_id"], categories=categories)
        read = set()

    out = cfg.get("outbox", {"type": "record"})
    fields = {k: v for k, v in out.items() if k != "type"}
    if out.get("type") == "smtp":
        outbox = SmtpOutbox(SmtpConfig(**fields))
    elif out.get("type") == "drafts":
        outbox = DraftsOutbox(DraftsConfig(**fields))
    elif out.get("type") == "record":
        outbox = RecordingOutbox()
    else:
        raise SystemExit("config: outbox.type must be 'record', 'drafts' or 'smtp'")

    model_cfg = ModelConfig(**cfg.get("models", {}))
    store = MemoryStore(items, read_ids=read, seen_ids=seen_ids or set(), searcher=searcher)
    return policy, store, outbox, model_cfg, now


def make_mailbox(cfg: dict):
    """Where archive / mark_read / label / trash happen. Without a
    `mailbox_actions` section they are only recorded, never done."""
    mb = cfg.get("mailbox_actions") or {"type": "record"}
    if mb.get("type") == "imap":
        return ImapMailbox(MailboxConfig(**{k: v for k, v in mb.items() if k != "type"}))
    if mb.get("type") == "record":
        return RecordingMailbox()
    raise SystemExit("config: mailbox_actions.type must be 'record' or 'imap'")


def make_host(cfg: dict):
    """Server commands, only if the owner turned them on (`host_commands`)."""
    hc = cfg.get("host_commands")
    if not hc:
        return None
    from .connectors.host import HostCommands
    return HostCommands(**hc)


def server_for(cfg: dict, host, client=None):
    """The server agent, when server commands are on."""
    if host is None:
        return None
    from .server_agent import ServerAgent
    return ServerAgent(client or make_client(ModelConfig(**cfg.get("models", {}))), host)


def open_state(cfg: dict) -> State:
    return State(cfg["_base"] / cfg.get("state", "state.sqlite"))


def files_for(cfg: dict) -> Files:
    """The owner's folder of files the agent writes (JSON, text)."""
    return Files(cfg["_base"] / cfg.get("files", "files"))


def records_for(cfg: dict):
    """The owner's store of records (agent/records.py), with their own collections."""
    from .records import Records, load_collections
    base = cfg["_base"]
    return Records(base / cfg.get("records", "records.sqlite"), load_collections(base / "collections"))


def skills_for(cfg: dict):
    """The owner's skills (instructions, and scripts they approved)."""
    from .skills import BUILTIN, Skills
    conf = cfg.get("skills") or {}
    return Skills(cfg["_base"] / conf.get("folder", "skills"), BUILTIN if conf.get("builtin", True) else None)


def planner_context(cfg: dict, conversation=None) -> str:
    """What the planner may know besides the request: the time (for
    reminders), the owner's memory and scheduled tasks (the owner's own words
    only), the names of the owner's files, and the conversation so far.
    Never any email content."""
    now = config_now(cfg)
    lines = [f"Now: {now.isoformat(timespec='minutes')} ({now.strftime('%A')})"]
    state = open_state(cfg)
    try:
        facts, waiting, rules_of_owner = state.facts(), state.reminders(), state.instructions()
        log = state.recent_log()
    finally:
        state.close()
    if rules_of_owner:
        lines.append("The owner's standing instructions for how you work and answer (follow them):\n"
                     + "\n".join(f"  i{i['id']}: {i['text']}" for i in rules_of_owner))
    if facts:
        lines.append("The owner asked you to remember:\n" + "\n".join(f"  m{f['id']}: {f['text']}" for f in facts))
    if log:
        lines.append("The owner's recent requests, oldest first (to notice habits), and your suggestions:\n"
                     + "\n".join(f"  {e['at'].replace('T', ' ')}"
                                 f"{' you suggested' if e['kind'] == 'suggestion' else ''}: {e['text']}" for e in log))
    removable = editable_rules_text(cfg)
    if removable:
        lines.append("Rules added in the chat or by \"Always approve\" (remove_rule can remove these):\n" + removable)
    tasks = [r for r in waiting if r["request"]]
    if tasks:
        lines.append("Scheduled tasks:\n" + "\n".join(
            f"  r{r['id']}: {r['due'].isoformat(timespec='minutes')}" + (f" every {r['every']}" if r["every"] else "")
            + f": {r['text']}" for r in tasks))
    own = [r for r in waiting if not r["request"] and not r["label"].get("sources")]
    if own:  # the owner's own reminders; ones made from an email's text stay out of the planner's sight
        lines.append("Reminders:\n" + "\n".join(
            f"  r{r['id']}: {r['due'].isoformat(timespec='minutes')}" + (f" every {r['every']}" if r["every"] else "")
            + f": {r['text']}" for r in own[:50]))
    src = cfg.get("source") or {}
    if src.get("type") == "imap" and src.get("host") != "imap.gmail.com":
        lines.append("The mailbox is not Gmail: a fetch \"search\" matches plain words only "
                     "(no from:, has:, newer_than: operators; use the sender, since and until filters).")
    skills = skills_for(cfg).context()
    if skills:
        lines.append(skills)
    records = records_for(cfg)
    try:
        counts = records.counts()
        lines.append("The owner's store (find / save): " + "; ".join(
            f"{name} ({n}): " + ", ".join(f"{f}:{t}" for f, t in records.collections[name].fields.items())
            for name, n in counts.items()))
    finally:
        records.close()
    names = files_for(cfg).names()
    if names:
        lines.append("The owner's files: " + ", ".join(names[:50]) + (" ..." if len(names) > 50 else ""))
    earlier = conversation.context() if conversation is not None else ""
    return "\n".join(lines) + (f"\n\n{earlier}" if earlier else "")


def make_plan(cfg: dict, request: str, client, conversation=None) -> dict:
    categories = load_categories(cfg["_base"] / cfg.get("categories", "categories.yaml"))
    # Resolve a copy: the caller resolves the plan itself, once, before running it.
    check = validate_plan if conversation is None else (lambda p: validate_plan(conversation.resolve(copy.deepcopy(p))))
    return Planner(client, categories.names()).plan(request, check, context=planner_context(cfg, conversation))


def logged(cfg: dict, request: str, stage: str, fn):
    """Run fn(); if it raises, write the error to the flow log first, so a
    crashed run never disappears without a trace."""
    try:
        return fn()
    except Exception as e:
        try:
            flowlog.write_error(log_path(cfg), request=request, error=e, stage=stage)
        except Exception:
            pass  # the log itself failing must not hide the real error
        raise


def run_once(cfg: dict, request: str, plan: dict, *, approver, reader=None, drafter=None, again: bool = False,
             thread: int = 0):
    """One run: fetch, run the plan, remember what happened, log it.
    Returns (result, outbox, ids of rules added by "approve always").
    If it crashes, the error is written to the flow log and raised again.
    `thread` is the Telegram topic a reminder set in this run goes back to."""
    return logged(cfg, request, "running",
                  lambda: _run_once(cfg, request, plan, approver=approver, reader=reader, drafter=drafter, again=again,
                                    thread=thread))


_finish_lock = threading.Lock()  # parallel runs: one at a time writes rules and the log


def _run_once(cfg: dict, request: str, plan: dict, *, approver, reader, drafter, again: bool, thread: int = 0):
    state = open_state(cfg)
    records = None
    try:
        if again:
            state.forget_rejections()
        policy, store, outbox, model_cfg, now = build(cfg, interactive=False, seen_ids=state.seen_ids(),
                                                      fetch_mail=reads_mail(plan))
        client = None
        if reader is None or drafter is None:
            client = make_client(model_cfg)
            reader = reader or Reader(client)
            drafter = drafter or Drafter(client, instructions=[i["text"] for i in state.instructions()])
        host = make_host(cfg)
        records = records_for(cfg)
        result = Interpreter(policy=policy, store=store, reader=reader, drafter=drafter, outbox=outbox,
                             approver=approver, now=now, memory=state, mailbox=make_mailbox(cfg),
                             host=host, server=server_for(cfg, host, client), files=files_for(cfg), records=records,
                             thread=thread, skills=skills_for(cfg), sandbox=make_sandbox(cfg),
                             editable_rules=editable_rule_ids(cfg)).run(plan)
        if hasattr(approver, "finish"):
            approver.finish()
        state.finish_items(result.fetched, result.failed, now)
        with _finish_lock:
            added = finish_run(cfg, policy_before=policy, result=result, request=request, plan=plan)
        return result, outbox, added
    finally:
        state.close()
        if records is not None:
            records.close()


def make_approver(cfg: dict, *, interactive: bool, reject_all: bool):
    if reject_all:
        return RejectAll()
    approvals = cfg.get("approvals", {"type": "console"})
    kind = approvals.get("type", "console")
    if kind == "telegram":
        if not approvals.get("chat_id"):
            raise SystemExit("config: approvals.chat_id is missing; run: python -m agent telegram setup")
        return TelegramApprover(
            call=http_call(token_from_env(approvals.get("token_env", "TELEGRAM_BOT_TOKEN"))),
            chat_id=int(approvals["chat_id"]),
            timeout_seconds=float(approvals.get("timeout_seconds", 300)),
            max_per_hour=int(approvals.get("max_per_hour", 10)),
        )
    if kind == "console":
        return ConsoleApprover() if interactive else RejectAll()
    raise SystemExit("config: approvals.type must be 'console' or 'telegram'")
