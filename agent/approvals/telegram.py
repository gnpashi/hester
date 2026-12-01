"""Ask the owner on Telegram: "approve once / approve always / reject".

Security notes:
  * Only answers from the configured chat (and, in a private chat, the same
    user) count. Anyone else pressing a button is ignored.
  * Each question has a random id in its buttons, so an old or forged button
    cannot answer a new question.
  * Messages are sent as plain text with link previews off: email content in
    the preview cannot add formatting, buttons or rich previews.
  * No answer within the timeout counts as a rejection (SPEC).
  * After `max_per_hour` questions, further ones are rejected without asking,
    and one summary message lists them at the end of the run, so the owner is
    never flooded.
"""

from __future__ import annotations

import json
import threading
import os
import secrets
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from ..interpreter import ALWAYS, ONCE, REJECT, ApprovalRequest

API = "https://api.telegram.org/bot{token}/{method}"
PREVIEW_CHARS = 1500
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
    asking: bool = False  # a question is on the screen: "typing..." pauses meanwhile
    inbox: list[dict] = field(default_factory=list)
    _offset: int | None = None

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
                out.append(text)
        return out

    def say(self, text: str) -> None:
        for start in range(0, max(len(text), 1), 4000):  # Telegram's limit is 4096 characters
            self.call("sendMessage", {"chat_id": self.chat_id, "text": text[start:start + 4000],
                                      "link_preview_options": {"is_disabled": True}})

    # ---------------------------------------------------------------- asking

    def typing(self, every: float = 4.0) -> "_Typing":
        """`with approver.typing():` shows "typing..." in the chat until the
        block ends (Telegram hides it after ~5 s, so it is sent again every 4 s).
        It pauses while an approval question waits for an answer."""
        return _Typing(self, every)

    def ask(self, request: ApprovalRequest) -> str:
        self.asking = True
        try:
            return self._ask(request)
        finally:
            self.asking = False

    def _ask(self, request: ApprovalRequest) -> str:
        now = self.clock()
        while self.asked_at and now - self.asked_at[0] > 3600:
            self.asked_at.popleft()
        # The hourly cap stops emails from flooding the owner with questions.
        # Server commands only ever come from the owner's own request, so a
        # long server task is not cut off by it.
        if request.action != "run_command":
            if len(self.asked_at) >= self.max_per_hour:
                self.skipped.append(request)
                return REJECT
            self.asked_at.append(now)

        qid = secrets.token_hex(6)
        msg = self.call("sendMessage", {
            "chat_id": self.chat_id,
            "text": question_text(request),
            "link_preview_options": {"is_disabled": True},
            # One button per row: full-width buttons are easier to read and to press.
            "reply_markup": {"inline_keyboard": [
                [{"text": "אשר פעם אחת", "callback_data": f"{qid}:o"}],
                *([] if request.action == "run_command" else  # a command is never approved for always
                  [[{"text": "אשר תמיד", "callback_data": f"{qid}:a"}]]),
                [{"text": "דחה", "callback_data": f"{qid}:r"}],
            ]},
        })
        answer = self._wait(qid, deadline=now + self.timeout_seconds)
        label = {ONCE: "✅ אושר פעם אחת", ALWAYS: "✅ אושר תמיד (נוסף כלל)", REJECT: "❌ נדחה"}[answer or REJECT]
        if answer is None:
            label = "⌛ לא התקבלה תשובה בזמן, נדחה"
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
                    self.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "השאלה הזו כבר לא פעילה"})
                    continue
                answer = {"o": ONCE, "a": ALWAYS, "r": REJECT}.get(choice)
                if answer is None:
                    continue
                self.call("answerCallbackQuery", {"callback_query_id": cq["id"]})
                return answer
        return None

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
        if not self.skipped:
            return
        lines = [f"עוד {len(self.skipped)} בקשות נדחו בלי לשאול (יותר מ-{self.max_per_hour} שאלות בשעה):"]
        for r in self.skipped[:20]:
            lines.append(f"• {r.action} → {', '.join(r.targets)}")
        if len(self.skipped) > 20:
            lines.append(f"• ועוד {len(self.skipped) - 20}")
        lines.append("אפשר להריץ שוב כדי לעבור עליהן.")
        self.call("sendMessage", {"chat_id": self.chat_id, "text": "\n".join(lines),
                                  "link_preview_options": {"is_disabled": True}})
        self.skipped = []


def question_text(r: ApprovalRequest) -> str:
    lab = r.label.to_dict()
    verified = "מאומת" if lab["sender_verified"] else "לא מאומת"
    action = {"send_email": "לשלוח מייל", "write_app": "לכתוב לאפליקציה"}.get(r.action, r.action)
    preview = r.preview if len(r.preview) <= PREVIEW_CHARS else r.preview[:PREVIEW_CHARS] + "…"
    warning = ("⚠️ שולח לא מאומת: הטקסט למטה עלול לנסות לשכנע אותך. אל תפעל לפי מה שכתוב בו.\n"
               if lab["senders"] and not lab["sender_verified"] else "")
    return (
        warning +
        f"{action} אל: {', '.join(r.targets)}\n"
        f"המידע מגיע מ: {', '.join(lab['senders']) or 'אין מקור'} ({verified})\n"
        f"קטגוריות: {', '.join(lab['categories']) or 'ללא'}\n"
        f"למה שואלים: {r.reason}\n"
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
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="telegram-typing")

    def _loop(self) -> None:
        while True:
            if not self.approver.asking:
                try:
                    self.approver.call("sendChatAction", {"chat_id": self.approver.chat_id, "action": "typing"})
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
