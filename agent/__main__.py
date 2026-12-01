"""Run a request end to end.

    python -m agent run "Answer this morning's emails"
    python -m agent run "..." --config config.imap.yaml
    python -m agent run --plan-file plan.json        # skip the planner
    python -m agent plan "..."                        # only show the plan
    python -m agent rules list                        # rules, plus cleanup suggestions
    python -m agent rules rm <id>
    python -m agent rules allow send_email a@b.com --category work   # a narrow allow rule
    python -m agent rules merge <id> <id> ...         # one rule for several destinations
    python -m agent log --last 20                     # what left, what was blocked
    python -m agent telegram setup | telegram test    # approvals on Telegram

The config says where mail comes from (the test corpus or an IMAP mailbox)
and where it goes (recorded only, or SMTP behind an allowlist). Models are
called through OpenRouter. Passwords and the OpenRouter key come from
environment variables, never from the config file.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import yaml

from . import dotenv
from . import log as flowlog
from .approvals.telegram import TelegramApprover, find_chat_ids, http_call, token_from_env
from .categories import load_categories
from .connectors.eml import load_folder
from .connectors.imap import ImapConfig, fetch_items
from .connectors.smtp import SmtpConfig, SmtpOutbox
from .interpreter import ALWAYS, ONCE, REJECT, ApprovalRequest, Interpreter, RecordingOutbox, RejectAll, validate_plan
from .models import Drafter, ModelConfig, OpenRouterClient, Planner, Reader
from .labels import Label, Origin
from .router import UNCATEGORIZED, RuleError, make_always_rule
from .rules_file import append_rule, auto_file, load_policy, merge_rules, merge_suggestions, remove_rule
from .upkeep import always_suggestions, stale_rules
from .store import MemoryStore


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
        print(request.preview[:1500])
        answer = input("[o]nce / [a]lways / [r]eject (default reject): ").strip().lower()
        return {"o": ONCE, "a": ALWAYS}.get(answer[:1], REJECT)


def load_config(path: str) -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    base = Path(path).resolve().parent
    cfg["_base"] = base
    return cfg


def rules_path(cfg: dict) -> Path:
    return cfg["_base"] / cfg.get("rules", "rules")


def log_path(cfg: dict) -> Path:
    return cfg["_base"] / cfg.get("log", "flows.jsonl")


def config_now(cfg: dict) -> datetime:
    return datetime.fromisoformat(cfg["now"]) if cfg.get("now") else datetime.now().astimezone()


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
    for rule in added:
        append_rule(rules_path(cfg), rule, note=f'added by "approve always" on {rule.created}')
    flowlog.write_run(log_path(cfg), request=request, plan=plan, result=result,
                      added_rules=[r.id for r in added], now=now)
    return [r.id for r in added]


def build(cfg: dict, *, interactive: bool):
    base: Path = cfg["_base"]
    policy = load_policy(rules_path(cfg))
    categories = load_categories(base / cfg.get("categories", "categories.yaml"))
    now = config_now(cfg)

    src = cfg.get("source", {})
    if src.get("type") == "imap":
        items, seen = fetch_items(ImapConfig(**{k: v for k, v in src.items() if k != "type"}), categories, now=now)
    elif src.get("type") == "eml":
        items = load_folder(base / src["path"], authserv_id=src["authserv_id"], categories=categories)
        seen = set()
    else:
        raise SystemExit("config: source.type must be 'eml' or 'imap'")

    out = cfg.get("outbox", {"type": "record"})
    if out.get("type") == "smtp":
        outbox = SmtpOutbox(SmtpConfig(**{k: v for k, v in out.items() if k != "type"}))
    elif out.get("type") == "record":
        outbox = RecordingOutbox()
    else:
        raise SystemExit("config: outbox.type must be 'record' or 'smtp'")

    model_cfg = ModelConfig(**cfg.get("models", {}))
    return policy, MemoryStore(items, read_ids=seen), outbox, model_cfg, now


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("run", "plan"):
        p = sub.add_parser(name)
        p.add_argument("request", nargs="?", default="")
        p.add_argument("--config", default="config.yaml")
        p.add_argument("--plan-file")
        p.add_argument("--reject-asks", action="store_true", help="answer every approval with reject")
    rules = sub.add_parser("rules", help="list, remove, add or merge rules")
    rules.add_argument("action", choices=["list", "rm", "allow", "merge"])
    rules.add_argument("args", nargs="*", help="rm: <id>; allow: <action> <destination>; merge: <id> <id> ...")
    rules.add_argument("--category", action="append", default=[], help="allow: a category the rule covers")
    rules.add_argument("--config", default="config.yaml")
    logp = sub.add_parser("log", help="show the flow log")
    logp.add_argument("--last", type=int, default=50, help="how many entries to show")
    logp.add_argument("--config", default="config.yaml")
    tg = sub.add_parser("telegram", help="set up or test Telegram approvals")
    tg.add_argument("action", choices=["setup", "test"])
    tg.add_argument("--config", default="config.yaml")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.cmd == "telegram":
        return telegram_command(cfg, args.action)
    if args.cmd == "rules":
        return rules_command(cfg, args.action, args.args, args.category)
    if args.cmd == "log":
        entries = list(flowlog.read(log_path(cfg)))[-args.last:]
        for e in entries:
            print(flowlog.format_entry(e))
        if not entries:
            print("the flow log is empty")
        return 0

    dotenv.load(cfg["_base"] / ".env")  # keys stay out of the config and out of git
    interactive = sys.stdin.isatty() and not args.reject_asks
    policy, store, outbox, model_cfg, now = build(cfg, interactive=interactive)

    client = None
    if args.plan_file:
        plan = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
        validate_plan(plan)
    else:
        if not args.request:
            raise SystemExit("give a request, or --plan-file")
        client = OpenRouterClient(model_cfg)
        categories = load_categories(cfg["_base"] / cfg.get("categories", "categories.yaml"))
        plan = Planner(client, categories.names()).plan(args.request, validate_plan)

    print("plan:")
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if args.cmd == "plan":
        return 0

    client = client or OpenRouterClient(model_cfg)
    approver = make_approver(cfg, interactive=interactive, reject_all=args.reject_asks)
    result = Interpreter(
        policy=policy, store=store, reader=Reader(client),
        drafter=Drafter(client), outbox=outbox,
        approver=approver, now=now,
    ).run(plan)
    if hasattr(approver, "finish"):
        approver.finish()

    added = finish_run(cfg, policy_before=policy, result=result, request=args.request, plan=plan)
    print_summary(result, outbox)
    for rule_id in added:
        print(f"\nrule saved to {auto_file(rules_path(cfg)).name}: {rule_id}  "
              f"(remove with: python -m agent rules rm {rule_id})")
    notes = upkeep_notes(cfg)
    if notes:
        print("\nrule suggestions (nothing changes unless you run the command):")
        for n in notes:
            print(f"  {n}")
    return 0


def make_approver(cfg: dict, *, interactive: bool, reject_all: bool):
    if reject_all:
        return RejectAll()
    approvals = cfg.get("approvals", {"type": "console"})
    kind = approvals.get("type", "console")
    if kind == "telegram":
        if "chat_id" not in approvals:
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


def telegram_command(cfg: dict, action: str) -> int:
    dotenv.load(cfg["_base"] / ".env")
    approvals = cfg.get("approvals", {})
    call = http_call(token_from_env(approvals.get("token_env", "TELEGRAM_BOT_TOKEN")))
    if action == "setup":
        me = call("getMe", {})
        print(f"bot: @{me.get('username')}")
        chats = find_chat_ids(call)
        if not chats:
            print("no messages yet: send any message to the bot in Telegram, then run this again")
            return 1
        for chat_id, name in chats:
            print(f"chat_id {chat_id}  ({name})")
        print("\nput it in the config:\napprovals:\n  type: telegram\n  chat_id: <the number above>")
        return 0
    # test: one sample question, nothing is sent anywhere
    approver = make_approver(cfg, interactive=False, reject_all=False)
    if not isinstance(approver, TelegramApprover):
        raise SystemExit("config: approvals.type is not telegram")
    from .labels import Label, Origin

    sample = ApprovalRequest(
        action="send_email", targets=("someone@example.com",),
        label=Label.of(Origin("email:test", "someone@example.com", False)),
        reason="this is a test question; nothing will be sent", preview="To: someone@example.com\n\nHello!",
    )
    print(f"answer: {approver.ask(sample)}")
    return 0


def rules_command(cfg: dict, action: str, args: list[str], categories: list[str]) -> int:
    path = rules_path(cfg)
    log = log_path(cfg)
    try:
        if action == "list":
            policy = load_policy(path)
            print(f"default: {policy.default}")
            for r in policy.rules:
                created = f"  (added {r.created})" if r.created else ""
                print(f"  {r.effect:5} {r.id}{created}")
            notes = upkeep_notes(cfg)
            if notes:
                print("\nsuggestions:")
                for n in notes:
                    print(f"  {n}")
            return 0
        if action == "rm":
            if len(args) != 1:
                raise SystemExit("usage: rules rm <id>")
            removed = remove_rule(path, args[0])
            flowlog.write_rule_removed(log, removed.id)
            print(f"removed {removed.effect} rule {removed.id}")
            return 0
        if action == "allow":
            if len(args) != 2:
                raise SystemExit("usage: rules allow <action> <destination> [--category c ...]")
            kind, target = args
            cats = frozenset(c.strip().lower() for c in categories) - {UNCATEGORIZED}
            label = Label.of(Origin("rules-allow", None, False, cats))
            today = config_now(cfg).date().isoformat()
            rule = make_always_rule(load_policy(path), kind, target, label, today)
            written = append_rule(path, rule, note=f"added by 'rules allow' on {today}")
            flowlog.write_rule_event(log, "rule_added", rule.id)
            print(f"added allow rule {rule.id} to {written.name}: {kind} -> {target}, "
                  f"categories: {', '.join(sorted(rule.categories))}")
            return 0
        # merge
        merged = merge_rules(path, args, config_now(cfg).date().isoformat())
        for rule_id in args:
            flowlog.write_rule_event(log, "rule_removed", rule_id)
        flowlog.write_rule_event(log, "rule_added", merged.id)
        print(f"merged {', '.join(args)} into {merged.id}")
        return 0
    except (RuleError, ValueError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def print_summary(result, outbox) -> None:
    acts = result.acts()
    sent = [e for e in acts if e.get("sent")]
    blocked = [e for e in acts if e["verdict"] == "deny"]
    waiting = [e for e in acts if e.get("approval") == REJECT]
    failed = [e for e in acts if e.get("sent") is False]
    print(f"\nsent {len(sent)} · blocked {len(blocked)} · not approved {len(waiting)} · failed {len(failed)}")
    for title, group in (("sent", sent), ("blocked", blocked), ("not approved", waiting), ("failed", failed)):
        for e in group:
            extra = e.get("error") or e.get("reason") or ", ".join(e.get("rule_ids", []))
            print(f"  {title:13} {e['action']} -> {', '.join(e['targets'])}   {extra}")
    skipped = [e for e in result.events if e["type"] == "model_error"]
    if skipped:
        print(f"\nskipped {len(skipped)} (the model failed on them; read these yourself):")
        for e in skipped:
            who = f"{e['sender']}  {e['email_id']}" if "email_id" in e else "(not an email)"
            print(f"  {who}   {e['error'][:200]}")
    for e in result.events:
        if e["type"] == "aborted":
            print(f"  aborted: {e['reason']}")
    for r in result.reports:
        print("\nreport:" + unverified_note(r["label"]) + "\n" + r["text"])
    for m in getattr(outbox, "sent", []):
        if m["action"] == "send_email":
            print(f"\n=== to {', '.join(m['to'])} ===\n{m['body']}")


def unverified_note(label: dict) -> str:
    """A visible warning when what follows comes from a sender that could not be
    verified: the text may try to persuade the reader, and nothing vouches for it."""
    if label.get("sender_verified") or not label.get("senders"):
        return ""
    return f"  [!] from an UNVERIFIED sender ({', '.join(label['senders'])}): don't act on what it asks"


if __name__ == "__main__":
    raise SystemExit(main())
