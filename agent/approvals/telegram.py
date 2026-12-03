"""Ask the owner on Telegram: "approve once / approve always / reject".

Security notes:
  * Only answers from the configured chat (and, in a private chat, the same
    user) count. Anyone else pressing a button is ignored.
  * Each question has a random id in its buttons, so an old or forged button
    cannot answer a new question.
  * Messages are sent as plain text with link previews off: email content in
    the preview cannot add formatting, buttons or rich previews. The one
    exception is **bold** in answers (`say`), turned into <b> after every
    other character that means something in HTML is escaped, so no link,
    tag or button can come through.
  * No answer within the timeout counts as a rejection (SPEC).
  * After `max_per_hour` questions, further ones are rejected without asking,
    and one summary message lists them at the end of the run, so the owner is
    never flooded.

Several requests can run at once (the bot runs each in its own thread). Then
only the bot's loop reads updates (`dispatched`), and hands each button press
to the question it belongs to, by the random id in the button. Each request's
messages and questions reply to the owner's message that started it, and stay
in its Telegram topic if the chat has topics.
"""

from __future__ import annotations

import contextlib
import json
import threading
import os
import re
import secrets
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from ..interpreter import ALWAYS, ONCE, REJECT, ApprovalRequest

API = "https://api.telegram.org/bot{token}/{method}"


def bold_html(text: str) -> str:
    """**bold** -> <b>bold</b>, with everything else escaped for Telegram's
    HTML mode (only &, < and > mean something there). Nothing but bold can
    come through, whatever the text says."""
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", text)
PREVIEW_CHARS = 1500
# Asked about things only the owner's own words can start (never an email),
# so the hourly cap doesn't cut them off.
OWNER_ONLY_QUESTIONS = frozenset({"run_command", "approve_script", "add_rule", "remove_rule"})
NO_ALWAYS = frozenset({"run_command", "approve_script", "add_rule", "remove_rule"})
POLL_SECONDS = 25


class TelegramError(RuntimeError):
    pass


def http_call(token: str) -> Callable[[str, dict], Any]:
    def call(method: str, params: dict) -> Any:
        req = urllib.request.Request(
            API.format(token=token, method=method),
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=POLL_SECONDS + 15) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            try:
                data = json.loads(e.read())
            except json.JSONDecodeError:
                raise TelegramError(f"Telegram {method}: HTTP {e.code}") from None
        if not data.get("ok"):
            raise TelegramError(f"Telegram {method}: {data.get('description', 'failed')}")
        return data["result"]

    return call


def token_from_env(name: str = "TELEGRAM_BOT_TOKEN") -> str:
    token = os.environ.get(name)
    if not token:
        raise RuntimeError(f"set {name} in .env (from @BotFather)")
    return token


@dataclass
class TelegramApprover:
    call: Callable[[str, dict], Any]
    chat_id: int
    timeout_seconds: float = 300
    max_per_hour: int = 10
    clock: Callable[[], float] = time.monotonic
    asked_at: deque = field(default_factory=deque)
    skipped: list[ApprovalRequest] = field(default_factory=list)
    # Bot mode also listens for messages. Messages that arrive while waiting
    # for a button press are kept here for the bot, not dropped.
    listen_messages: bool = False
    asking: int = 0  # questions on the screen now: "typing..." pauses meanwhile
    inbox: list[dict] = field(default_factory=list)
    # True in the bot: its loop reads the updates and calls `route` with each
    # button press; a question waits for its own answer instead of polling.
    dispatched: bool = False
    _offset: int | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _waiting: dict = field(default_factory=dict, repr=False)  # question id -> [Event, answer]
    _local: threading.local = field(default_factory=threading.local, repr=False)

    def poll(self, timeout: int) -> list[dict]:
        """One getUpdates call; acknowledges what it returns."""
        params: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["callback_query", "message"] if self.listen_messages else ["callback_query"],
        }
        if self._offset is not None:
            params["offset"] = self._offset
        updates = self.call("getUpdates", params)
        for update in updates:
            self._offset = update["update_id"] + 1
        return updates

    def owner_requests(self, updates: list[dict]) -> list[str]:
        """Texts the owner typed to the bot. Anything else is ignored: other
        people, other chats, and forwarded messages (someone else wrote those)."""
        return [m["text"] for m in self.owner_messages(updates)]

    def owner_messages(self, updates: list[dict]) -> list[dict]:
        """Like owner_requests, with where each message is: {"text",
        "message_id", "thread"} (thread = the Telegram topic, 0 if none)."""
        out = []
        for update in updates:
            msg = update.get("message") or {}
            if not msg or (msg.get("chat") or {}).get("id") != self.chat_id:
                continue
            if self.chat_id > 0 and (msg.get("from") or {}).get("id") != self.chat_id:
                continue
            if any(k in msg for k in ("forward_origin", "forward_from", "forward_from_chat", "forward_date")):
                continue
            text = (msg.get("text") or "").strip()
            if text:
                thread = msg.get("message_thread_id") if msg.get("is_topic_message") else 0
                out.append({"text": text, "message_id": msg.get("message_id"), "thread": int(thread or 0)})
        return out

    # ---------------------------------------------------------------- where

    @contextlib.contextmanager
    def replying(self, thread: int = 0, reply_to: int | None = None):
        """Inside this block (in this thread), messages and questions go to
        that topic and reply to that message."""
        before = getattr(self._local, "where", None)
        self._local.where = (thread, reply_to)
        try:
            yield
        finally:
            self._local.where = before

    def _where(self, thread: int | None = None, reply: bool = True) -> dict:
        t, reply_to = getattr(self._local, "where", None) or (0, None)
        if thread is not None:
            t, reply_to = thread, None
        out: dict[str, Any] = {"chat_id": self.chat_id}
        if t:
            out["message_thread_id"] = t
        if reply and reply_to:
            out["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return out

    def say(self, text: str, thread: int | None = None) -> None:
        """Send text to the owner: to the current request's topic, or to
        `thread` when given (a reminder goes back to where it was set)."""
        for start in range(0, max(len(text), 1), 4000):  # Telegram's limit is 4096 characters
            part = text[start:start + 4000]
            params = {**self._where(thread, reply=start == 0), "text": part,
                      "link_preview_options": {"is_disabled": True}}
            if "**" in part:
                try:
                    self.call("sendMessage", {**params, "text": bold_html(part), "parse_mode": "HTML"})
                    continue
                except Exception:
                    pass  # Telegram didn't take it: send it plain
            self.call("sendMessage", params)

    # ---------------------------------------------------------------- asking

    def typing(self, every: float = 4.0) -> "_Typing":
        """`with approver.typing():` shows "typing..." in the chat until the
        block ends (Telegram hides it after ~5 s, so it is sent again every 4 s).
        It pauses while an approval question waits for an answer."""
        return _Typing(self, every)

    def ask(self, request: ApprovalRequest) -> str:
        with self._lock:
            self.asking += 1
        try:
            return self._ask(request)
        finally:
            with self._lock:
                self.asking -= 1

    def _ask(self, request: ApprovalRequest) -> str:
        now = self.clock()
        with self._lock:
            while self.asked_at and now - self.asked_at[0] > 3600:
                self.asked_at.popleft()
            # The hourly cap stops emails from flooding the owner with questions.
            # Server commands only ever come from the owner's own request, so a
            # long server task is not cut off by it.
            if request.action not in OWNER_ONLY_QUESTIONS:
                if len(self.asked_at) >= self.max_per_hour:
                    self.skipped.append(request)
                    return REJECT
                self.asked_at.append(now)

        qid = secrets.token_hex(6)
        slot = [threading.Event(), None]
        if self.dispatched:
            with self._lock:
                self._waiting[qid] = slot
        if request.action == "approve_script" and len(request.preview) > PREVIEW_CHARS:
            # The owner must be able to read all of the code they approve.
            text = request.preview
            for start in range(0, len(text), 4000):
                self.call("sendMessage", {**self._where(), "text": text[start:start + 4000],
                                          "link_preview_options": {"is_disabled": True}})
        msg = self.call("sendMessage", {
            **self._where(),
            "text": question_text(request),
            "link_preview_options": {"is_disabled": True},
            # One button per row: full-width buttons are easier to read and to press.
            "reply_markup": {"inline_keyboard": [
                [{"text": "Approve once", "callback_data": f"{qid}:o"}],
                *([] if request.action in NO_ALWAYS else  # a command or a script is never approved for always
                  [[{"text": "Always approve", "callback_data": f"{qid}:a"}]]),
                [{"text": "Reject", "callback_data": f"{qid}:r"}],
            ]},
        })
        try:
            if self.dispatched:
                slot[0].wait(max(0.0, self.timeout_seconds))
                answer = slot[1]
            else:
                answer = self._wait(qid, deadline=now + self.timeout_seconds)
        finally:
            with self._lock:
                self._waiting.pop(qid, None)
        label = {ONCE: "✅ Approved once", ALWAYS: "✅ Always approved (rule added)", REJECT: "❌ Rejected"}[answer or REJECT]
        if answer is None:
            label = "⌛ No answer in time: rejected"
        self.call("editMessageText", {
            "chat_id": self.chat_id,
            "message_id": msg["message_id"],
            "text": question_text(request) + f"\n\n{label}",
            "link_preview_options": {"is_disabled": True},
        })
        return answer or REJECT

    def _wait(self, qid: str, deadline: float) -> str | None:
        while self.clock() < deadline:
            for update in self.poll(max(1, min(POLL_SECONDS, int(deadline - self.clock())))):
                cq = update.get("callback_query")
                if not cq:
                    if self.listen_messages and update.get("message"):
                        self.inbox.append(update)
                    continue
                if not self._from_owner(cq):
                    continue  # someone else pressed a button: ignore
                data = cq.get("data", "")
                got_qid, _, choice = data.partition(":")
                if got_qid != qid:
                    self.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "This question has expired"})
                    continue
                answer = {"o": ONCE, "a": ALWAYS, "r": REJECT}.get(choice)
                if answer is None:
                    continue
                self.call("answerCallbackQuery", {"callback_query_id": cq["id"]})
                return answer
        return None

    def route(self, update: dict) -> bool:
        """Bot mode: a button press read by the bot's loop goes to the question
        it belongs to. Returns True if the update was a button press."""
        cq = update.get("callback_query")
        if not cq:
            return False
        if not self._from_owner(cq):
            return True  # someone else pressed a button: ignore
        got_qid, _, choice = cq.get("data", "").partition(":")
        answer = {"o": ONCE, "a": ALWAYS, "r": REJECT}.get(choice)
        with self._lock:
            slot = self._waiting.get(got_qid)
            if slot is not None and answer is not None and slot[1] is None:
                slot[1] = answer
                slot[0].set()
            else:
                slot = None
        try:
            self.call("answerCallbackQuery", {"callback_query_id": cq["id"]} if slot is not None else
                      {"callback_query_id": cq["id"], "text": "This question has expired"})
        except Exception:
            pass
        return True

    def _from_owner(self, cq: dict) -> bool:
        chat = ((cq.get("message") or {}).get("chat") or {}).get("id")
        user = (cq.get("from") or {}).get("id")
        if chat != self.chat_id:
            return False
        # In a private chat, the chat id is the owner's user id.
        return self.chat_id < 0 or user == self.chat_id

    # ---------------------------------------------------------------- end of run

    def finish(self) -> None:
        """One message listing what was rejected without asking."""
        with self._lock:
            skipped, self.skipped = self.skipped, []
        if not skipped:
            return
        self.skipped = skipped  # the lines below read it
        lines = [f"{len(self.skipped)} more requests were rejected without asking (over {self.max_per_hour} questions an hour):"]
        for r in self.skipped[:20]:
            lines.append(f"• {r.action} → {', '.join(r.targets)}")
        if len(self.skipped) > 20:
            lines.append(f"• and {len(self.skipped) - 20} more")
        lines.append("Run the request again to go through them.")
        self.skipped = []
        self.call("sendMessage", {**self._where(), "text": "\n".join(lines),
                                  "link_preview_options": {"is_disabled": True}})


def question_text(r: ApprovalRequest) -> str:
    lab = r.label.to_dict()
    verified = "verified" if lab["sender_verified"] else "NOT verified"
    action = {"send_email": "Send an email", "write_app": "Write to an app", "run_skill": "Run a skill that sends data",
              "approve_script": "Approve the script of the skill", "archive": "Archive", "mark_read": "Mark as read",
              "trash": "Move to trash", "label": "Label", "write_file": "Write the file",
              "save": "Save to your store",
              "run_command": "Run a command on the server", "add_rule": "Add a rule",
              "remove_rule": "Remove a rule"}.get(r.action, r.action)
    preview = r.preview if len(r.preview) <= PREVIEW_CHARS else r.preview[:PREVIEW_CHARS] + "…"
    if r.action == "approve_script" and len(r.preview) > PREVIEW_CHARS:
        preview = "(the full code is in the messages above: read it before you approve)"
    warning = ("⚠️ Unverified sender: the text below may try to talk you into something. Don't follow what it says.\n"
               if lab["senders"] and not lab["sender_verified"] else "")
    return (
        warning +
        f"{action}: {', '.join(r.targets)}\n"
        f"Data from: {', '.join(lab['senders']) or 'no source'} ({verified})\n"
        f"Categories: {', '.join(lab['categories']) or 'none'}\n"
        f"Why I ask: {r.reason}\n"
        f"────────\n{preview}"
    )


def find_chat_ids(call: Callable[[str, dict], Any]) -> list[tuple[int, str]]:
    """For setup: chats that recently messaged the bot, as (chat id, name)."""
    seen: dict[int, str] = {}
    for update in call("getUpdates", {"timeout": 0, "allowed_updates": ["message"]}):
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            name = chat.get("username") or chat.get("first_name") or chat.get("title") or ""
            seen[chat["id"]] = name
    return list(seen.items())


class _Typing:
    def __init__(self, approver: TelegramApprover, every: float):
        self.approver, self.every = approver, every
        self.where = approver._where(reply=False)  # the topic of the request that started it
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="telegram-typing")

    def _loop(self) -> None:
        while True:
            if not self.approver.asking:
                try:
                    self.approver.call("sendChatAction", {**self.where, "action": "typing"})
                except Exception:
                    pass  # only a nicety: never let it break a run
            if self._stop.wait(self.every):
                return

    def __enter__(self) -> "_Typing":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(2)
