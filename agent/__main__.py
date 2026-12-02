"""Run a request end to end.

    python -m agent run "Answer this morning's emails"
    python -m agent run "..." --config config.imap.yaml
    python -m agent run --plan-file plan.json        # skip the planner
    python -m agent run "..." --again                 # ask again about what was rejected before
    python -m agent watch "Answer new emails" --every 15   # run by itself every 15 minutes
    python -m agent bot                               # send requests from Telegram
    python -m agent plan "..."                        # only show the plan
    python -m agent rules list                        # rules, plus cleanup suggestions
    python -m agent rules rm <id>
    python -m agent rules allow send_email a@b.com --category work   # a narrow allow rule
    python -m agent rules merge <id> <id> ...         # one rule for several destinations
    python -m agent log --last 20                     # what left, what was blocked
    python -m agent skills list | skills approve <name>   # read and approve a skill's script
    python -m agent telegram setup | telegram test    # approvals on Telegram
    python -m agent init <folder> --email you@gmail.com   # a ready folder for one person

The config says where mail comes from (the test corpus or an IMAP mailbox)
and where it goes (recorded only, drafts in the mailbox, or SMTP behind an
allowlist). A local SQLite file remembers which emails earlier runs saw and
what they sent or had rejected, so nothing is answered or asked twice. Models are
called through OpenRouter. Passwords and the OpenRouter key come from
environment variables, never from the config file.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from . import dotenv
from . import log as flowlog
from .app import (  # noqa: F401  (the rest are imported from here by tests and scripts)
    ConsoleApprover, build, config_now, finish_run, load_config, log_path, logged, make_approver, make_plan,
    planner_context, reads_mail, rules_path, run_once, skills_for, upkeep_notes,
)
from .approvals.telegram import TelegramApprover, find_chat_ids, http_call, token_from_env
from .bot import bot_command, bot_shortcut, deliver_reminders, memory_text, reminders_text, skills_text  # noqa: F401
from .interpreter import ApprovalRequest, validate_plan
from .labels import Label, Origin
from .models import ModelConfig, OpenRouterClient
from .router import UNCATEGORIZED, RuleError, make_always_rule
from .rules_file import append_rule, auto_file, load_policy, merge_rules, remove_rule
from .summary import print_summary, summary_lines, unverified_note  # noqa: F401



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("run", "plan", "watch"):
        p = sub.add_parser(name)
        p.add_argument("request", nargs="?", default="")
        p.add_argument("--config", default="config.yaml")
        p.add_argument("--plan-file")
        p.add_argument("--reject-asks", action="store_true", help="answer every approval with reject")
        p.add_argument("--again", action="store_true", help="ask again about things rejected in earlier runs")
    watch = sub.choices["watch"]
    watch.add_argument("--every", type=float, default=15, help="minutes between runs")
    watch.add_argument("--runs", type=int, default=0, help="stop after this many runs (0 = never)")
    bot = sub.add_parser("bot", help="take requests from the owner on Telegram")
    bot.add_argument("--config", default="config.yaml")
    bot.add_argument("--requests", type=int, default=0, help="stop after this many requests (0 = never)")
    rules = sub.add_parser("rules", help="list, remove, add or merge rules")
    rules.add_argument("action", choices=["list", "rm", "allow", "merge"])
    rules.add_argument("args", nargs="*", help="rm: <id>; allow: <action> <destination>; merge: <id> <id> ...")
    rules.add_argument("--category", action="append", default=[], help="allow: a category the rule covers")
    rules.add_argument("--config", default="config.yaml")
    sk = sub.add_parser("skills", help="list skills, or read and approve a skill's script")
    sk.add_argument("action", choices=["list", "approve", "rm"])
    sk.add_argument("name", nargs="?", default="")
    sk.add_argument("--config", default="config.yaml")
    logp = sub.add_parser("log", help="show the flow log")
    logp.add_argument("--last", type=int, default=50, help="how many entries to show")
    logp.add_argument("--config", default="config.yaml")
    tg = sub.add_parser("telegram", help="set up or test Telegram approvals")
    tg.add_argument("action", choices=["setup", "test"])
    tg.add_argument("--config", default="config.yaml")
    init = sub.add_parser("init", help="create a ready folder for one person (config, rules, .env)")
    init.add_argument("folder")
    init.add_argument("--email", required=True, help="the Gmail address Hester will work on")
    wiz = sub.add_parser("setup", help="set up your own Hester step by step (Gmail, OpenRouter, Telegram)")
    wiz.add_argument("--home", default=".", help="the folder for config, rules, keys and memory")
    wiz.add_argument("--reconfigure", action="store_true", help="ask everything again, even what's already set")
    wiz.add_argument("--host-commands", choices=["on", "off"],
                     help="only turn server commands on or off (needs hostd.py running on the server)")
    adm = sub.add_parser("admin", help="the admin web page: create and run agents on a server")
    adm.add_argument("action", choices=["serve", "join", "password"],
                     help="serve: the admin page; join: only the public invite pages; password: set the admin password")
    adm.add_argument("--home", default="hester-home", help="folder for the admin password and the agents")
    adm.add_argument("--host", default="127.0.0.1", help="listen address (keep 127.0.0.1 unless behind HTTPS)")
    adm.add_argument("--port", type=int, default=8080)
    adm.add_argument("--https", action="store_true", help="served behind an HTTPS proxy: Secure cookies")
    adm.add_argument("--public-url", default="", help="the HTTPS address invited people open, e.g. https://hester.example.com")
    adm.add_argument("--join-host", default="127.0.0.1")
    adm.add_argument("--join-port", type=int, default=8081,
                     help="port of the invite pages (put HTTPS in front); 0 = run them separately with `admin join`")
    adm.add_argument("--runner", choices=["process", "docker"], default="process",
                     help="how bots run: a local process each, or a container each (DOCKER_HOST, HESTER_IMAGE, HESTER_VOLUME)")
    adm.add_argument("--admin-name", default="", help="your name, shown to invited people")
    adm.add_argument("--stdin", action="store_true", help="password: read it from standard input (for scripts)")
    args = parser.parse_args(argv)

    if args.cmd == "setup":
        from .wizard import wizard_command
        return wizard_command(args.home, args.reconfigure, args.host_commands)
    if args.cmd == "admin":
        return admin_command(args)
    if args.cmd == "init":
        return init_command(args.folder, args.email)

    cfg = load_config(args.config)
    if args.cmd == "telegram":
        return telegram_command(cfg, args.action)
    if args.cmd == "rules":
        return rules_command(cfg, args.action, args.args, args.category)
    if args.cmd == "skills":
        return skills_command(cfg, args.action, args.name)
    if args.cmd == "log":
        entries = list(flowlog.read(log_path(cfg)))[-args.last:]
        for e in entries:
            print(flowlog.format_entry(e))
        if not entries:
            print("the flow log is empty")
        return 0

    dotenv.load(cfg["_base"] / ".env")  # keys stay out of the config and out of git
    if args.cmd == "bot":
        return bot_command(cfg, max_requests=args.requests)

    if args.plan_file:
        plan = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
        validate_plan(plan)
    else:
        if not args.request:
            raise SystemExit("give a request, or --plan-file")
        plan = logged(cfg, args.request, "planning",
                      lambda: make_plan(cfg, args.request, OpenRouterClient(ModelConfig(**cfg.get("models", {})))))

    print("plan:")
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if args.cmd == "plan":
        return 0

    interactive = sys.stdin.isatty() and not args.reject_asks
    approver = make_approver(cfg, interactive=interactive, reject_all=args.reject_asks)
    if args.cmd == "watch":
        return watch_command(cfg, args.request, plan, approver=approver, every_minutes=args.every,
                             runs=args.runs, again=args.again)

    result, outbox, added = run_once(cfg, args.request, plan, approver=approver, again=args.again)
    print("\n".join(summary_lines(result, outbox, full=True)))
    for rule_id in added:
        print(f"\nrule saved to {auto_file(rules_path(cfg)).name}: {rule_id}  "
              f"(remove with: python -m agent rules rm {rule_id})")
    notes = upkeep_notes(cfg)
    if notes:
        print("\nrule suggestions (nothing changes unless you run the command):")
        for n in notes:
            print(f"  {n}")
    return 0


sleep = time.sleep  # replaced in tests


def watch_command(cfg: dict, request: str, plan: dict, *, approver, every_minutes: float, runs: int = 0,
                  again: bool = False, reader=None, drafter=None) -> int:
    """Run the same plan again and again. The plan is made once: the planner
    sees only the request, so it would make the same plan every time. Use
    "new" emails in the request so each run handles only mail that arrived
    since the last one; the state file makes sure nothing is answered twice."""
    if every_minutes < 1:
        raise SystemExit("--every must be at least 1 minute")
    n = 0
    while True:
        n += 1
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
        try:
            result, outbox, added = run_once(cfg, request, plan, approver=approver, reader=reader,
                                             drafter=drafter, again=again and n == 1)
            print(f"[{stamp}] " + summary_lines(result, outbox)[0])
            for rule_id in added:
                print(f"  rule saved: {rule_id}")
        except Exception as e:  # a network error must not stop the watch; try again next time
            print(f"[{stamp}] run failed: {type(e).__name__}: {e}", file=sys.stderr)
        if runs and n >= runs:
            return 0
        sleep(every_minutes * 60)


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
        path = cfg["_base"] / cfg.get("_file", "config.yaml")
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if len(chats) == 1 and text.count("chat_id: 0\n") == 1:
            path.write_text(text.replace("chat_id: 0\n", f"chat_id: {chats[0][0]}\n"), encoding="utf-8")
            print(f"\nsaved chat_id {chats[0][0]} in {path.name}")
        else:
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


def admin_command(args) -> int:
    from getpass import getpass

    from .admin.web import serve, set_password

    home = Path(args.home)
    home.mkdir(parents=True, exist_ok=True)
    if args.action == "password":
        if args.stdin:
            first = sys.stdin.readline().rstrip("\r\n")
            second = first
        else:
            first = getpass("new admin password (12+ characters): ")
            second = getpass("again: ")
        if second != first:
            print("error: the two passwords differ", file=sys.stderr)
            return 2
        try:
            set_password(home, first)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"saved in {home / 'admin.json'}")
        return 0
    if args.action == "join":
        from .admin.web import serve_join
        serve_join(home, args.join_host, args.join_port, admin_name=args.admin_name)
        return 0
    serve(home, args.host, args.port, https=args.https, public_url=args.public_url,
          join_host=args.join_host, join_port=args.join_port, admin_name=args.admin_name, runner=args.runner)
    return 0


def init_command(folder: str, email: str) -> int:
    from .setup import init_folder

    try:
        made = init_folder(folder, email)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"{folder}: created {', '.join(made) or 'nothing (everything was already there)'}")
    print("next:\n"
          "  1. fill in .env in that folder (OpenRouter key, Gmail app password, Telegram bot token)\n"
          "  2. send any message to the Telegram bot, then: python -m agent telegram setup --config <folder>/config.yaml\n"
          "  3. python -m agent bot --config <folder>/config.yaml")
    return 0


def skills_command(cfg: dict, action: str, name: str, ask=input) -> int:
    """For a script written by hand on the server: read it here, then approve."""
    skills = skills_for(cfg)
    if action == "list":
        good, bad = skills.all()
        for s in good:
            status = ("built in" if s.builtin else "instructions only" if s.script is None else
                      "approved" if skills.approved(s) else "NOT approved")
            print(f"{s.name:20} {status:14} {s.description}")
        for b in bad:
            print(f"broken: {b}")
        if not good and not bad:
            print(f"no skills in {skills.root}")
        return 0
    if not name:
        raise SystemExit(f"skills {action} needs a skill name")
    if action == "rm":
        try:
            print("removed" if skills.remove(name) else f"there is no skill {name}")
        except ValueError as e:  # a built-in skill
            raise SystemExit(str(e)) from None
        return 0
    skill = skills.load(name)
    if skill.script is None:
        raise SystemExit(f"{name} has no script")
    print(skill.review_text())
    if ask("\nApprove this exact script? [y/N] ").strip().lower() not in ("y", "yes"):
        print("not approved")
        return 1
    skills.approve(skill)
    print("approved")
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


if __name__ == "__main__":
    raise SystemExit(main())
