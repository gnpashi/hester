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
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import yaml

from . import dotenv
from . import log as flowlog
from .approvals.telegram import TelegramApprover, TelegramError, find_chat_ids, http_call, token_from_env
from .categories import load_categories
from .connectors.eml import load_folder
from .conversation import SMALL_TALK, Conversation, small_talk
from .connectors.imap import ImapConfig, fetch_items
from .connectors.drafts import DraftsConfig, DraftsOutbox
from .connectors.mailbox import ImapMailbox, MailboxConfig
from .connectors.smtp import SmtpConfig, SmtpOutbox
from .files import Files
from .sandbox import make_sandbox
from .interpreter import (ALWAYS, ONCE, REJECT, ApprovalRequest, Interpreter, RecordingMailbox, RecordingOutbox,
                          RejectAll, validate_plan)
from .models import Drafter, ModelConfig, OpenRouterClient, Planner, Reader
from .labels import Label, Origin
from .router import MAILBOX_ACTIONS, UNCATEGORIZED, RuleError, make_always_rule
from .rules_file import append_rule, auto_file, load_policy, merge_rules, merge_suggestions, remove_rule
from .upkeep import always_suggestions, stale_rules
from .state import State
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
    cfg["_file"] = Path(path).name
    return cfg


def rules_path(cfg: dict) -> Path:
    return cfg["_base"] / cfg.get("rules", "rules")


def log_path(cfg: dict) -> Path:
    return cfg["_base"] / cfg.get("log", "flows.jsonl")


def config_now(cfg: dict) -> datetime:
    if not cfg.get("now"):
        return datetime.now().astimezone()
    t = datetime.fromisoformat(str(cfg["now"]))
    return t if t.tzinfo else t.astimezone()  # always with a zone, like every email date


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


def build(cfg: dict, *, interactive: bool, seen_ids: set[str] | None = None):
    base: Path = cfg["_base"]
    policy = load_policy(rules_path(cfg))
    categories = load_categories(base / cfg.get("categories", "categories.yaml"))
    now = config_now(cfg)

    src = cfg.get("source", {})
    if src.get("type") == "imap":
        items, read = fetch_items(ImapConfig(**{k: v for k, v in src.items() if k != "type"}), categories, now=now)
    elif src.get("type") == "eml":
        items = load_folder(base / src["path"], authserv_id=src["authserv_id"], categories=categories)
        read = set()
    else:
        raise SystemExit("config: source.type must be 'eml' or 'imap'")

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
    return policy, MemoryStore(items, read_ids=read, seen_ids=seen_ids or set()), outbox, model_cfg, now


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
    return ServerAgent(client or OpenRouterClient(ModelConfig(**cfg.get("models", {}))), host)


def open_state(cfg: dict) -> State:
    return State(cfg["_base"] / cfg.get("state", "state.sqlite"))


def files_for(cfg: dict) -> Files:
    """The owner's folder of files the agent writes (JSON, text)."""
    return Files(cfg["_base"] / cfg.get("files", "files"))


def skills_for(cfg: dict):
    """The owner's skills (instructions, and scripts they approved)."""
    from .skills import Skills
    return Skills(cfg["_base"] / (cfg.get("skills") or {}).get("folder", "skills"))


def planner_context(cfg: dict, conversation=None) -> str:
    """What the planner may know besides the request: the time (for
    reminders), the owner's memory and scheduled tasks (the owner's own words
    only), the names of the owner's files, and the conversation so far.
    Never any email content."""
    now = config_now(cfg)
    lines = [f"Now: {now.isoformat(timespec='minutes')} ({now.strftime('%A')})"]
    state = open_state(cfg)
    try:
        facts, tasks = state.facts(), [r for r in state.reminders() if r["request"]]
    finally:
        state.close()
    if facts:
        lines.append("The owner asked you to remember:\n" + "\n".join(f"  m{f['id']}: {f['text']}" for f in facts))
    if tasks:
        lines.append("Scheduled tasks:\n" + "\n".join(
            f"  {r['due'].isoformat(timespec='minutes')}" + (f" every {r['every']}" if r["every"] else "")
            + f": {r['text']}" for r in tasks))
    skills = skills_for(cfg).context()
    if skills:
        lines.append(skills)
    names = files_for(cfg).names()
    if names:
        lines.append("The owner's files: " + ", ".join(names[:50]) + (" ..." if len(names) > 50 else ""))
    earlier = conversation.context() if conversation is not None else ""
    return "\n".join(lines) + (f"\n\n{earlier}" if earlier else "")


def make_plan(cfg: dict, request: str, client, conversation=None) -> dict:
    categories = load_categories(cfg["_base"] / cfg.get("categories", "categories.yaml"))
    check = validate_plan if conversation is None else (lambda p: validate_plan(conversation.resolve(p)))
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
    try:
        if again:
            state.forget_rejections()
        policy, store, outbox, model_cfg, now = build(cfg, interactive=False, seen_ids=state.seen_ids())
        client = None
        if reader is None or drafter is None:
            client = OpenRouterClient(model_cfg)
            reader, drafter = reader or Reader(client), drafter or Drafter(client)
        host = make_host(cfg)
        result = Interpreter(policy=policy, store=store, reader=reader, drafter=drafter, outbox=outbox,
                             approver=approver, now=now, memory=state, mailbox=make_mailbox(cfg),
                             host=host, server=server_for(cfg, host, client), files=files_for(cfg),
                             thread=thread, skills=skills_for(cfg), sandbox=make_sandbox(cfg)).run(plan)
        if hasattr(approver, "finish"):
            approver.finish()
        state.finish_items(result.fetched, result.failed, now)
        with _finish_lock:
            added = finish_run(cfg, policy_before=policy, result=result, request=request, plan=plan)
        return result, outbox, added
    finally:
        state.close()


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


BOT_HELP = ("היי, אני Hester. כתוב לי בקשה, למשל:\n"
            "• מה הגיע היום?\n"
            "• תענה למיילים החדשים\n"
            "• מה קוד האבטחה מפייסבוק?\n"
            "• תזכירי לי מחר ב-9 להתקשר לבנק\n"
            "• תשמרי את השולחים של היום ב-contacts.json\n"
            "• כל בוקר ב-7 תגידי לי מה הגיע מאתמול\n"
            "• תזכרי שרואת החשבון שלי היא dana@example.com\n"
            "אפשר להמשיך משם: «תענה לשני», «תארכב את זה». /new מתחיל שיחה חדשה, "
            "/reminders מראה תזכורות ומשימות מתוזמנות, /memory מראה מה אני זוכרת, /skills מראה סקילים.\n"
            "אפשר לשלוח כמה בקשות בלי לחכות: כל תשובה תגיע כתגובה להודעה שלה.\n"
            "על כל דבר שהכללים לא מתירים, אשאל אותך כאן לפני שהוא יוצא.")


MAX_PARALLEL = 4  # requests that run at the same time; more wait their turn
REMINDER_CHECK_SECONDS = 30


def bot_command(cfg: dict, *, max_requests: int = 0, approver=None, plan_for=None, reader=None, drafter=None,
                conversation=None) -> int:
    """Take requests from the owner on Telegram. Only the owner's own typed
    messages count (not other people, not forwarded messages). Each request is
    planned and run like `run`, and the summary comes back to the chat.

    Privacy: summaries and reports are sent to Telegram, so mail content the
    owner asks about passes through Telegram's servers.

    Sessions: every request runs in its own thread, so a long one (a server
    task waiting for approvals) doesn't hold up the next. Its answer and its
    questions reply to the message that started it. Each Telegram topic is
    its own conversation (one conversation when the chat has no topics):
    follow-ups ("reply to the second one") work, because the planner sees the
    owner's earlier messages there and which emails they were about (see
    agent/conversation.py). Small talk gets a fixed reply, no model.

    Reminders are checked every REMINDER_CHECK_SECONDS and sent to the topic
    they were set in."""
    if approver is None:
        approvals = cfg.get("approvals", {})
        if approvals.get("type") != "telegram":
            raise SystemExit("config: the bot needs approvals.type: telegram (run: python -m agent telegram setup)")
        approver = make_approver(cfg, interactive=False, reject_all=False)
    approver.listen_messages = True
    approver.dispatched = True
    conversations: dict[int, Conversation] = {}
    if conversation is not None:
        conversations[0] = conversation
    if plan_for is None:
        client = OpenRouterClient(ModelConfig(**cfg.get("models", {})))
        plan_for = lambda request, conv: make_plan(cfg, request, client, conversation=conv)  # noqa: E731
    try:  # the "/" menu in Telegram
        approver.call("setMyCommands", {"commands": [
            {"command": "new", "description": "שיחה חדשה"},
            {"command": "reminders", "description": "תזכורות ומשימות מתוזמנות"},
            {"command": "memory", "description": "מה Hester זוכרת"},
            {"command": "skills", "description": "הסקילים שלי"},
            {"command": "help", "description": "מה אפשר לבקש"},
        ]})
    except Exception:
        pass

    def work(msg: dict, conv: Conversation) -> None:
        text, thread = msg["text"], msg["thread"]
        with approver.replying(thread, msg.get("message_id")):
            try:
                with approver.typing():  # "typing..." until the answer, instead of a "working on it" message
                    plan = logged(cfg, text, "planning", lambda: conv.resolve(plan_for(text, conv)))
                    result, outbox, added = run_once(cfg, text, plan, approver=approver, reader=reader,
                                                     drafter=drafter, thread=thread)
                conv.record(text, result)
                lines = summary_lines(result, outbox, full=True)
                lines += [f"נשמר כלל: {r}" for r in added]
                approver.say("\n".join(lines))
            except Exception as e:
                approver.say(f"נכשל: {type(e).__name__}: {e}")

    pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL, thread_name_prefix="request")
    running: list = []
    handled = 0
    failures = 0
    next_check = 0.0
    try:
        while True:
            running = [f for f in running if not f.done()]
            if max_requests and handled >= max_requests and not running:
                return 0
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + REMINDER_CHECK_SECONDS

                def scheduled(text: str, thread: int) -> None:  # runs like a request the owner typed
                    conv = conversations.setdefault(thread, Conversation())
                    running.append(pool.submit(work, {"text": text, "thread": thread, "message_id": None}, conv))
                try:
                    deliver_reminders(cfg, approver, run=scheduled)
                except Exception as e:  # a reminder failing must not stop the bot
                    print(f"reminders failed ({type(e).__name__}: {e})", file=sys.stderr)
            updates, approver.inbox = approver.inbox, []
            if not updates:
                try:
                    updates = approver.poll(1 if running and max_requests else 25)
                    failures = 0
                except (OSError, TelegramError) as e:  # timeouts and dropped connections: wait, then try again
                    failures += 1
                    print(f"Telegram poll failed ({type(e).__name__}: {e}); retrying", file=sys.stderr)
                    sleep(min(60, 5 * failures))
                    continue
            messages = [u for u in updates if not approver.route(u)]  # button presses go to their question
            for msg in approver.owner_messages(messages):
                if max_requests and handled >= max_requests:
                    continue
                text, thread = msg["text"], msg["thread"]
                conv = conversations.setdefault(thread, Conversation())
                with approver.replying(thread):
                    if bot_shortcut(cfg, approver, text, conv):
                        continue
                running.append(pool.submit(work, msg, conv))
                handled += 1
    finally:
        pool.shutdown(wait=False)


def bot_shortcut(cfg: dict, approver, text: str, conv: Conversation) -> bool:
    """Answers that need no model: small talk, /new, /reminders, /cancel_<n>,
    /memory, /forget_<n>. Returns True if the message was one of them."""
    kind = small_talk(text)
    if kind == "new":
        conv.reset()
    if kind:
        approver.say(SMALL_TALK.get(kind) or BOT_HELP)
        return True
    if text.split("@")[0] == "/reminders":
        approver.say(reminders_text(cfg))
        return True
    if text.startswith("/cancel_"):
        n = text.split("@")[0].removeprefix("/cancel_")
        state = open_state(cfg)
        try:
            ok = n.isdigit() and state.cancel_reminder(int(n))
        finally:
            state.close()
        approver.say("בוטל." if ok else "לא מצאתי תזכורת או משימה כזו.")
        return True
    if text.split("@")[0] == "/skills":
        approver.say(skills_text(cfg))
        return True
    if text.split("@")[0] == "/memory":
        approver.say(memory_text(cfg))
        return True
    if text.startswith("/forget_"):
        n = text.split("@")[0].removeprefix("/forget_")
        state = open_state(cfg)
        try:
            ok = n.isdigit() and state.forget_fact(int(n))
        finally:
            state.close()
        approver.say("שכחתי." if ok else "לא מצאתי דבר כזה בזיכרון.")
        return True
    if text.startswith("/"):
        approver.say(BOT_HELP)
        return True
    return False


def reminders_text(cfg: dict) -> str:
    state = open_state(cfg)
    try:
        waiting = state.reminders()
    finally:
        state.close()
    if not waiting:
        return ("אין תזכורות. אפשר לבקש: «תזכירי לי מחר ב-9 להתקשר לבנק», "
                "או משימה: «כל בוקר ב-7 תגידי לי מה הגיע מאתמול».")
    lines = []
    for title, group in (("התזכורות שלך:", [r for r in waiting if not r["request"]]),
                         ("משימות מתוזמנות:", [r for r in waiting if r["request"]])):
        if group:
            lines.append(title)
        for r in group:
            every = {"day": " (כל יום)", "week": " (כל שבוע)"}.get(r["every"] or "", "")
            lines.append(f"• {r['due'].strftime('%d/%m %H:%M')}{every}: {r['text'][:200]}   "
                         f"ביטול: /cancel_{r['id']}")
    return "\n".join(lines)


def skills_text(cfg: dict) -> str:
    skills = skills_for(cfg)
    good, bad = skills.all()
    if not good and not bad:
        return ("אין סקילים. אפשר לבקש למשל: «תיצרי סקיל בשם weather שמביא תחזית מ-api.open-meteo.com», "
                "ולפני שסקריפט רץ תקבלי ממני את הקוד לאישור.")
    lines = ["הסקילים שלך:"]
    for s in good:
        if s.script is None:
            how = "הוראות בלבד"
        elif skills.approved(s):
            how = "סקריפט מאושר" + (f", ניגש ל: {', '.join(s.network)}" if s.network else ", בלי רשת")
        else:
            how = f"סקריפט לא מאושר: כדי לאשר, כתוב «תאשרי את הסקיל {s.name}»"
        lines.append(f"• {s.name}: {s.description} ({how})")
    lines += [f"⚠️ {b}" for b in bad]
    return "\n".join(lines)


def memory_text(cfg: dict) -> str:
    state = open_state(cfg)
    try:
        facts = state.facts()
    finally:
        state.close()
    if not facts:
        return "הזיכרון ריק. אפשר לבקש: «תזכרי שרואת החשבון שלי היא dana@example.com»."
    return "מה שביקשת שאזכור:\n" + "\n".join(f"• {f['text']}   שכחי: /forget_{f['id']}" for f in facts)


def deliver_reminders(cfg: dict, approver, now: datetime | None = None, run=None) -> int:
    """Send every reminder whose time came. Returns how many went out.
    A reminder whose text came from an unverified sender carries a warning.
    A scheduled task is handed to `run(text, thread)` (the bot runs it as a
    request); without `run` it is only announced."""
    now = now or config_now(cfg)
    state = open_state(cfg)
    sent = 0
    try:
        for r in state.due_reminders(now):
            label = r["label"]
            warn = ("\n⚠️ הטקסט הגיע ממייל של שולח לא מאומת: " + ", ".join(label.get("senders", []))
                    if label.get("senders") and not label.get("sender_verified") else "")
            if r["request"]:
                approver.say(f"🗓 משימה מתוזמנת: {r['text']}", thread=r["thread"])
                state.reminder_done(r, now)  # before it runs: a failing task must not repeat every 30 s
                if run is not None:
                    run(r["text"], r["thread"])
                sent += 1
                continue
            approver.say(f"⏰ תזכורת: {r['text']}{warn}", thread=r["thread"])
            state.reminder_done(r, now)
            sent += 1
    finally:
        state.close()
    return sent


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
            status = ("instructions only" if s.script is None else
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
        print("removed" if skills.remove(name) else f"there is no skill {name}")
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


if __name__ == "__main__":
    raise SystemExit(main())
