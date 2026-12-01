"""Run a request end to end.

    python -m agent run "Answer this morning's emails"
    python -m agent run "..." --config config.imap.yaml
    python -m agent run --plan-file plan.json        # skip the planner
    python -m agent plan "..."                        # only show the plan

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
from .categories import load_categories
from .connectors.eml import load_folder
from .connectors.imap import ImapConfig, fetch_items
from .connectors.smtp import SmtpConfig, SmtpOutbox
from .interpreter import ALWAYS, ONCE, REJECT, ApprovalRequest, Interpreter, RecordingOutbox, RejectAll, validate_plan
from .models import Drafter, ModelConfig, OpenRouterClient, Planner, Reader
from .rules_file import load_policy
from .store import MemoryStore


class ConsoleApprover:
    def ask(self, request: ApprovalRequest) -> str:
        print("\n--- approval needed ---------------------------------")
        print(f"{request.action} to {', '.join(request.targets)}")
        print(f"why: {request.reason}")
        lab = request.label.to_dict()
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


def build(cfg: dict, *, interactive: bool):
    base: Path = cfg["_base"]
    policy = load_policy(base / cfg.get("rules", "rules.yaml"))
    categories = load_categories(base / cfg.get("categories", "categories.yaml"))
    now = datetime.fromisoformat(cfg["now"]) if cfg.get("now") else datetime.now().astimezone()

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
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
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
        plan = Planner(client).plan(args.request, validate_plan)

    print("plan:")
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if args.cmd == "plan":
        return 0

    client = client or OpenRouterClient(model_cfg)
    result = Interpreter(
        policy=policy, store=store, reader=Reader(client),
        drafter=Drafter(client), outbox=outbox,
        approver=ConsoleApprover() if interactive else RejectAll(), now=now,
    ).run(plan)

    print_summary(result, outbox)
    return 0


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
    for e in result.events:
        if e["type"] in ("model_error", "aborted"):
            print(f"  {e['type']}: {e.get('error') or e.get('reason')}")
    for r in result.reports:
        print("\nreport:\n" + r["text"])
    for m in getattr(outbox, "sent", []):
        if m["action"] == "send_email":
            print(f"\n=== to {', '.join(m['to'])} ===\n{m['body']}")
    if any(e.get("approval") == ALWAYS for e in acts):
        print("\nnote: 'always' rules apply to this run only; saving them to rules.yaml comes in stage 5.")


if __name__ == "__main__":
    raise SystemExit(main())
