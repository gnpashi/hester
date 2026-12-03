"""The Telegram bot: requests from the owner, run side by side, plus the
answers that need no model (/reminders, /memory, /skills, ...) and the
reminders and scheduled tasks that go off by themselves."""

from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from .app import config_now, logged, make_approver, make_plan, open_state, owner_zone, run_once, skills_for
from .approvals.telegram import TelegramError
from .conversation import SMALL_TALK, Conversation, small_talk
from .models import ModelConfig, make_client
from .state import REQUEST, SUGGESTION
from .summary import chat_text, unverified_senders

sleep = time.sleep  # replaced in tests


BOT_HELP = ("For example:\n"
            "• What came in today?\n"
            "• Answer the new emails\n"
            "• What's the security code from Facebook?\n"
            "• Remind me tomorrow at 9 to call the bank\n"
            "• Save today's senders in contacts.json\n"
            "• Every morning at 7 tell me what came in since yesterday\n"
            "• Remember that my accountant is dana@example.com\n"
            "• Find the contract Dana sent last month\n"
            "• What's the weather in London? How much is 100 dollars in euros?\n"
            "You can follow up: \"answer the second one\", \"archive it\". /new starts a new conversation, "
            "/reminders shows reminders and scheduled tasks, /memory what I remember, /skills my skills, "
            "/instructions how you told me to work.\n"
            "Teach me as we go: \"from now on, keep summaries short\", "
            "\"you may email Dana without asking\".\n"
            "You can send several requests without waiting: each answer comes as a reply to its message.\n"
            "Anything your rules don't allow, I ask you about here before it goes out.")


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
        client = make_client(ModelConfig(**cfg.get("models", {})))
        plan_for = lambda request, conv: make_plan(cfg, request, client, conversation=conv)  # noqa: E731
    try:  # the "/" menu in Telegram
        approver.call("setMyCommands", {"commands": [
            {"command": "new", "description": "start a new conversation"},
            {"command": "reminders", "description": "reminders and scheduled tasks"},
            {"command": "memory", "description": "what Hester remembers"},
            {"command": "instructions", "description": "how you told Hester to work"},
            {"command": "skills", "description": "Hester's skills"},
            {"command": "help", "description": "what you can ask"},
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
                if not msg.get("scheduled"):
                    log_request(cfg, text, result)
                approver.say(chat_text(result, outbox, added))
            except Exception as e:
                approver.say(f"failed: {type(e).__name__}: {e}")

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
                    running.append(pool.submit(work, {"text": text, "thread": thread, "message_id": None,
                                                      "scheduled": True}, conv))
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
    """Answers that need no model: small talk, /new, /reminders, /memory,
    /skills. Returns True if the message was one of them. Cancelling and
    forgetting are just requests ("cancel the dentist reminder")."""
    kind = small_talk(text)
    if kind == "new":
        conv.reset()
    if kind:
        approver.say(SMALL_TALK.get(kind) or BOT_HELP)
        return True
    if text.split("@")[0] == "/reminders":
        approver.say(reminders_text(cfg))
        return True
    if text.split("@")[0] == "/skills":
        approver.say(skills_text(cfg))
        return True
    if text.split("@")[0] == "/memory":
        approver.say(memory_text(cfg))
        return True
    if text.split("@")[0] == "/instructions":
        approver.say(instructions_text(cfg))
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
        return ("No reminders. Try: \"remind me tomorrow at 9 to call the bank\", "
                "or a task: \"every morning at 7 tell me what came in since yesterday\".")
    zone = owner_zone(cfg)
    lines = []
    for title, group in (("Your reminders:", [r for r in waiting if not r["request"]]),
                         ("Scheduled tasks:", [r for r in waiting if r["request"]])):
        if group:
            lines.append(title)
        for r in group:
            every = {"day": " (every day)", "week": " (every week)"}.get(r["every"] or "", "")
            due = r["due"].astimezone(zone) if zone else r["due"]  # always on the owner's clock
            lines.append(f"• {due.strftime('%d/%m %H:%M')}{every}: {r['text'][:200]}")
    lines.append('\nTo cancel one, just tell me ("cancel the reminder about ...").')
    return "\n".join(lines)


def skills_text(cfg: dict) -> str:
    skills = skills_for(cfg)
    good, bad = skills.all()
    if not good and not bad:
        return ("No skills yet. Ask for one, e.g. \"make a skill that ...\"; "
                "before any script runs, you get its code to approve.")
    lines = ["Skills:"]
    for s in good:
        if s.builtin:
            how = "built in"
        elif s.script is None:
            how = "instructions only"
        elif skills.approved(s):
            how = "approved script" + (f", reaches {s.reach()}" if s.network else ", no network")
        else:
            how = f"script NOT approved: to approve it, write \"approve the {s.name} skill\""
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
        return "My memory is empty. Try: \"remember that my accountant is dana@example.com\"."
    return ("What I remember:\n" + "\n".join(f"• {f['text']}" for f in facts)
            + '\n\nTo change something, just tell me ("forget that ...", "remember that ... instead").')


def instructions_text(cfg: dict) -> str:
    state = open_state(cfg)
    try:
        items = state.instructions()
    finally:
        state.close()
    if not items:
        return ("No standing instructions yet. Tell me how you want me to work, for example: "
                "\"from now on, summaries should be one line per email\".")
    return ("How you told me to work:\n" + "\n".join(f"• {i['text']}" for i in items)
            + '\n\nTo change one, just tell me ("stop doing ...", "from now on ... instead").')


def log_request(cfg: dict, text: str, result) -> None:
    """The owner's typed request, and any suggestion made in the answer, so
    later plans can notice habits. A failure here must not lose the answer."""
    try:
        state = open_state(cfg)
        try:
            now = config_now(cfg)
            state.log(REQUEST, text, now)
            for e in result.events:
                if e["type"] == "suggest":
                    state.log(SUGGESTION, e["text"], now)
        finally:
            state.close()
    except Exception as e:
        print(f"request log failed ({type(e).__name__}: {e})", file=sys.stderr)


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
            warn = ("\n⚠️ This text came from an email by an unverified sender: " + ", ".join(unverified_senders(label))
                    if label.get("senders") and not label.get("sender_verified") else "")
            text = f"🗓 Scheduled task: {r['text']}" if r["request"] else f"⏰ Reminder: {r['text']}{warn}"
            thread = r["thread"]
            try:
                approver.say(text, thread=thread)
            except Exception:  # e.g. the topic was deleted: send it to the main chat instead
                thread = 0
                try:
                    approver.say(text, thread=0)
                except Exception as e:  # Telegram is down: leave it for the next check
                    print(f"reminder {r['id']} not sent ({type(e).__name__}: {e})", file=sys.stderr)
                    continue
            # Done before a task runs: a failing task must not repeat every 30 s.
            state.reminder_done(r, now)
            if r["request"] and run is not None:
                run(r["text"], thread)
            sent += 1
    finally:
        state.close()
    return sent
