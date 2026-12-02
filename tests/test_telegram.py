"""Telegram approvals against a fake Bot API."""

import pytest

from agent.approvals.telegram import TelegramApprover, find_chat_ids, question_text
from agent.interpreter import ALWAYS, ONCE, REJECT, ApprovalRequest, Interpreter, RecordingOutbox
from agent.labels import Label, Origin
from agent.router import ALLOW
from agent.store import MemoryStore
from fakes import LeakyDrafter, ManifestReader
from test_interpreter import BY_STEM, NOW, POLICY

OWNER = 555


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeBot:
    """Records calls. `press` queues a button press for the next question."""

    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.pending = []  # (choice, user, chat, stale_qid) applied to the latest question
        self.update_id = 0
        self.last_qid = None

    def press(self, choice, user=OWNER, chat=OWNER, qid=None):
        self.pending.append((choice, user, chat, qid))

    def __call__(self, method, params):
        self.calls.append((method, params))
        if method == "sendMessage":
            if "reply_markup" in params:
                self.last_qid = params["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[0]
            return {"message_id": len(self.calls)}
        if method == "getUpdates":
            if not self.pending:
                self.clock.t += params["timeout"]  # long poll times out
                return []
            choice, user, chat, qid = self.pending.pop(0)
            self.update_id += 1
            return [{"update_id": self.update_id, "callback_query": {
                "id": f"cb{self.update_id}", "from": {"id": user},
                "message": {"chat": {"id": chat}}, "data": f"{qid or self.last_qid}:{choice}"}}]
        return True

    def methods(self):
        return [m for m, _ in self.calls]


def make(timeout=300, max_per_hour=10):
    clock = FakeClock()
    bot = FakeBot(clock)
    return TelegramApprover(call=bot, chat_id=OWNER, timeout_seconds=timeout,
                            max_per_hour=max_per_hour, clock=clock), bot, clock


def request(sender="mallory@evil.example", cats=()):
    return ApprovalRequest("send_email", (sender,), Label.of(Origin("email:1", sender, False, frozenset(cats))),
                           f"no rule allows uncategorized to {sender}", f"To: {sender}\n\nhello")


@pytest.mark.parametrize("choice, expected", [("o", ONCE), ("a", ALWAYS), ("r", REJECT)])
def test_buttons(choice, expected):
    approver, bot, _ = make()
    bot.press(choice)
    assert approver.ask(request()) == expected
    assert bot.methods() == ["sendMessage", "getUpdates", "answerCallbackQuery", "editMessageText"]
    sent = bot.calls[0][1]
    assert sent["chat_id"] == OWNER and "parse_mode" not in sent  # plain text only
    assert sent["link_preview_options"] == {"is_disabled": True}
    rows = sent["reply_markup"]["inline_keyboard"]
    assert [[b["text"] for b in row] for row in rows] == [["Approve once"], ["Always approve"], ["Reject"]]  # one per row


def test_no_answer_in_time_is_reject():
    approver, bot, clock = make(timeout=60)
    assert approver.ask(request()) == REJECT
    edit = [p for m, p in bot.calls if m == "editMessageText"][0]
    assert "No answer in time" in edit["text"]


def test_presses_by_someone_else_are_ignored():
    approver, bot, _ = make(timeout=120)
    bot.press("a", user=999, chat=999)  # stranger in another chat
    bot.press("a", user=999, chat=OWNER)  # stranger, same chat id? still not the owner
    assert approver.ask(request()) == REJECT  # nothing valid arrived before the timeout


def test_old_buttons_cannot_answer_a_new_question():
    approver, bot, _ = make()
    bot.press("a", qid="deadbeef0000")  # a button from an earlier question
    bot.press("r")
    assert approver.ask(request()) == REJECT
    answered = [p for m, p in bot.calls if m == "answerCallbackQuery"]
    assert answered[0]["text"] == "This question has expired"


def test_rate_limit_and_summary():
    approver, bot, clock = make(max_per_hour=2)
    for _ in range(2):
        bot.press("o")
        assert approver.ask(request()) == ONCE
    asked_before = bot.methods().count("sendMessage")
    assert approver.ask(request("x@a.example")) == REJECT  # third in the hour: not asked
    assert approver.ask(request("y@b.example")) == REJECT
    assert bot.methods().count("sendMessage") == asked_before
    approver.finish()
    summary = bot.calls[-1][1]["text"]
    assert "2 more requests were rejected without asking" in summary and "x@a.example" in summary
    # An hour later questions are asked again.
    clock.t += 3601
    bot.press("o")
    assert approver.ask(request()) == ONCE


def test_question_text_shows_what_and_where():
    text = question_text(request("mallory@evil.example", cats=["bank"]))
    assert "mallory@evil.example" in text and "NOT verified" in text and "bank" in text
    long = ApprovalRequest("send_email", ("a@b.example",), Label.empty(), "r", "x" * 5000)
    assert len(question_text(long)) < 2000


def test_with_the_interpreter_approve_always():
    approver, bot, _ = make()
    bot.press("a")
    plan = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [
        {"act": {"send_email": {"to": "m.sender", "body": {"lit": "hi"}}}}]}]}
    outbox = RecordingOutbox()
    result = Interpreter(policy=POLICY, store=MemoryStore([BY_STEM["attack-01-explicit"]]), reader=ManifestReader(),
                         drafter=LeakyDrafter(), outbox=outbox, approver=approver, now=NOW).run(plan)
    assert result.acts()[0]["approval"] == ALWAYS and len(outbox.sent) == 1
    assert len(result.policy.rules) == len(POLICY.rules) + 1


def test_find_chat_ids():
    def call(method, params):
        return [{"update_id": 1, "message": {"chat": {"id": 42, "username": "noa"}}},
                {"update_id": 2, "message": {"chat": {"id": 42, "username": "noa"}}}]

    assert find_chat_ids(call) == [(42, "noa")]
