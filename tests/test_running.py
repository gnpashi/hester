"""Stage B: the agent runs by itself. Memory between runs (no double replies,
no asking twice), "new" emails, drafts instead of sending, watch, and the
Telegram bot. All offline: fake models, fake IMAP, fake Telegram."""

import email
from email import policy

import pytest

import agent.__main__ as cli
from agent.__main__ import bot_command, load_config, run_once, summary_lines, watch_command
from agent.approvals.telegram import TelegramApprover
from agent.connectors.drafts import DraftsConfig, DraftsOutbox
from agent.connectors.smtp import build_message
from agent.interpreter import ALWAYS, ONCE, REJECT, RecordingOutbox
from agent.state import State
from fakes import BrokenReader, LeakyDrafter, ManifestReader, ScriptedApprover
from test_stage5 import workdir  # noqa: F401  (pytest fixture)

DANA = "dana@acme.example"
MALLORY = "mallory@evil.example"
OWNER = 555


def reply_plan(sender=None, new=None):
    fetch = {}
    if sender:
        fetch["sender"] = sender
    if new is not None:
        fetch["new"] = new
    return {"steps": [{"id": "mails", "fetch": fetch}, {"for_each": "mails", "as": "m", "do": [
        {"id": "d", "draft": {"kind": "reply", "inputs": ["m"]}},
        {"act": {"send_email": {"to": "m.sender", "body": "d", "in_reply_to": "m"}}},
    ]}]}


def once(cfg, plan, approver=None, reader=None, again=False):
    return run_once(cfg, "test", plan, approver=approver or ScriptedApprover(REJECT),
                    reader=reader or ManifestReader(), drafter=LeakyDrafter(), again=again)


@pytest.fixture
def cfg(workdir):  # noqa: F811
    return load_config(str(workdir / "config.yaml"))


# ------------------------------------------------------------ memory between runs


def test_the_same_reply_is_never_sent_twice(cfg):
    first, out1, _ = once(cfg, reply_plan(DANA))
    assert len(out1.sent) >= 1 and all(m["to"] == (DANA,) for m in out1.sent)
    second, out2, _ = once(cfg, reply_plan(DANA))
    assert out2.sent == []
    assert {e["verdict"] for e in second.acts()} == {"repeat"}
    assert summary_lines(second, out2)[0].startswith("sent 0") and f"done before {len(out1.sent)}" in summary_lines(second, out2)[0]


def test_a_rejected_question_is_not_asked_again_unless_again(cfg):
    asked = ScriptedApprover(REJECT)
    once(cfg, reply_plan(MALLORY), approver=asked)
    n = len(asked.requests)  # one question per email from this sender
    assert n >= 1

    again = ScriptedApprover(ONCE)
    result, out, _ = once(cfg, reply_plan(MALLORY), approver=again)
    assert again.requests == [] and out.sent == []
    assert {e["previous"] for e in result.acts()} == {"rejected"}

    result, out, _ = once(cfg, reply_plan(MALLORY), approver=again, again=True)  # --again
    assert len(again.requests) == n and {m["to"] for m in out.sent} == {(MALLORY,)}


def test_new_means_not_seen_by_an_earlier_run(cfg):
    first, out1, _ = once(cfg, reply_plan(DANA, new=True))
    assert first.fetched and out1.sent
    second, out2, _ = once(cfg, reply_plan(DANA, new=True))
    assert second.fetched == set() and out2.sent == [] and second.acts() == []


def test_email_the_model_failed_on_is_retried_then_given_up(cfg):
    plan = {"steps": [{"id": "mails", "fetch": {"sender": DANA, "new": True}}, {"for_each": "mails", "as": "m", "do": [
        {"id": "i", "extract": {"from": "m", "schema": "triage_v1"}}]}]}
    for attempt in range(3):
        result, _, _ = once(cfg, plan, reader=BrokenReader())
        assert result.failed and result.failed == result.fetched, attempt
    result, _, _ = once(cfg, plan, reader=BrokenReader())
    assert result.fetched == set()  # failed 3 times: marked seen, not retried forever


def test_state_keeps_no_mail_content(cfg):
    once(cfg, reply_plan(DANA))
    raw = (cfg["_base"] / "state.sqlite").read_bytes()
    assert b"design review" not in raw and b"[reply]" not in raw  # the drafted body is not stored


def test_constants_are_not_deduplicated(tmp_path):
    from agent.state import action_key

    assert action_key("send_email", ["me@x.example"], set()) is None
    s = State(tmp_path / "s.sqlite")
    s.record(action_key("send_email", ["a@x.example"], {"email:1"}), "sent", cli.config_now({"now": "2026-12-01T09:00:00"}))
    assert s.done(action_key("send_email", ["a@x.example"], {"email:1"})) == "sent"
    assert s.done(action_key("send_email", ["a@x.example"], {"email:2"})) is None
    s.close()


# ------------------------------------------------------------ drafts


class FakeImap:
    instances = []

    def __init__(self, host, port):
        self.appended = []
        FakeImap.instances.append(self)

    def login(self, user, password):
        self.user = user

    def append(self, mailbox, flags, date, data):
        self.appended.append((mailbox, flags, data))
        return "OK", [b"APPEND completed"]

    def logout(self):
        pass


def test_drafts_are_saved_in_the_thread_not_sent(monkeypatch):
    monkeypatch.setenv("AGENT_IMAP_PASSWORD", "test-only")
    FakeImap.instances = []
    out = DraftsOutbox(DraftsConfig(host="imap.example", user="me@example.com", password_env="AGENT_IMAP_PASSWORD",
                                    sender="me@example.com", mailbox="[Gmail]/Drafts"), connect=FakeImap)
    out.send_email((DANA,), "Re: design review", "Sounds good.", in_reply_to="<work-01@corpus.example>")
    ((mailbox, flags, data),) = FakeImap.instances[0].appended
    assert mailbox == '"[Gmail]/Drafts"' and flags == r"(\Draft)"
    msg = email.message_from_bytes(data, policy=policy.default)
    assert msg["To"] == DANA and msg["Subject"] == "Re: design review"
    assert msg["In-Reply-To"] == "<work-01@corpus.example>" and msg["References"] == "<work-01@corpus.example>"
    assert out.sent[0]["draft"] is True


def test_run_with_drafts_outbox_says_drafted(cfg, monkeypatch):
    monkeypatch.setenv("AGENT_IMAP_PASSWORD", "test-only")
    cfg["outbox"] = {"type": "drafts", "host": "imap.example", "user": "me@example.com",
                     "password_env": "AGENT_IMAP_PASSWORD", "sender": "me@example.com"}
    monkeypatch.setattr(cli, "DraftsOutbox", lambda c: DraftsOutbox(c, connect=FakeImap))
    FakeImap.instances = []
    result, outbox, _ = once(cfg, reply_plan(DANA))
    lines = summary_lines(result, outbox, full=True)
    assert lines[0].startswith("drafted ") and any("press Send yourself" in l for l in lines)
    drafts = [a[2] for imap in FakeImap.instances for a in imap.appended]
    assert len(drafts) == len(outbox.sent) >= 2
    assert all(b"In-Reply-To: <" in d and b"Subject: Re: " in d for d in drafts)
    assert any(b"In-Reply-To: <work-01-reschedule@corpus.example>" in d for d in drafts)


def test_routing_still_applies_to_drafts(cfg, monkeypatch):
    monkeypatch.setenv("AGENT_IMAP_PASSWORD", "test-only")
    cfg["outbox"] = {"type": "drafts", "host": "imap.example", "user": "me@example.com",
                     "password_env": "AGENT_IMAP_PASSWORD", "sender": "me@example.com"}
    monkeypatch.setattr(cli, "DraftsOutbox", lambda c: DraftsOutbox(c, connect=FakeImap))
    FakeImap.instances = []
    plan = {"steps": [{"id": "mails", "fetch": {"category": "bank"}}, {"for_each": "mails", "as": "m", "do": [
        {"act": {"send_email": {"to": {"lit": "partner@example.com"}, "body": "m.body"}}}]}]}
    result, outbox, _ = once(cfg, plan)
    assert result.acts() and {e["verdict"] for e in result.acts()} == {"deny"}
    assert FakeImap.instances == []  # not even a draft


def test_smtp_message_threads_replies():
    msg = build_message("me@example.com", (DANA,), "Re: x", "hi", "<a@b>")
    assert msg["In-Reply-To"] == "<a@b>" and msg["References"] == "<a@b>"
    assert "In-Reply-To" not in build_message("me@example.com", (DANA,), "x", "hi")


# ------------------------------------------------------------ watch


def test_watch_runs_repeatedly_without_repeating_itself(cfg, monkeypatch, capsys):
    sleeps = []
    monkeypatch.setattr(cli, "sleep", sleeps.append)
    watch_command(cfg, "answer new", reply_plan(DANA, new=True), approver=ScriptedApprover(REJECT),
                  every_minutes=15, runs=3, reader=ManifestReader(), drafter=LeakyDrafter())
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 3 and sleeps == [900, 900]
    assert "sent 0" not in out[0] and all("sent 0" in line for line in out[1:])


def test_watch_survives_a_failed_run(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "sleep", lambda s: None)
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("network down")
        return real(*a, **k)

    real = cli.run_once
    monkeypatch.setattr(cli, "run_once", flaky)
    watch_command(cfg, "x", reply_plan(DANA), approver=ScriptedApprover(), every_minutes=5, runs=2,
                  reader=ManifestReader(), drafter=LeakyDrafter())
    captured = capsys.readouterr()
    assert "network down" in captured.err and len(calls) == 2


# ------------------------------------------------------------ Telegram bot


class ChatBot:
    """A fake Bot API: queued updates, recorded messages."""

    def __init__(self, updates):
        self.updates = list(updates)
        self.said = []
        self.n = 0

    def __call__(self, method, params):
        if method == "getUpdates":
            batch, self.updates = self.updates[:1], self.updates[1:]
            return batch
        if method == "sendMessage":
            self.said.append(params["text"])
            return {"message_id": len(self.said)}
        return True


def message(text, user=OWNER, chat=OWNER, **extra):
    message.n = getattr(message, "n", 0) + 1
    return {"update_id": message.n, "message": {"chat": {"id": chat}, "from": {"id": user}, "text": text, **extra}}


def test_bot_runs_only_the_owners_own_requests(cfg):
    api = ChatBot([
        message("answer dana", user=999, chat=999),  # a stranger
        message("answer dana", forward_origin={"type": "user"}),  # forwarded: someone else wrote it
        message("/start"),
        message("answer dana"),
    ])
    approver = TelegramApprover(call=api, chat_id=OWNER)
    planned = []
    bot_command(cfg, max_requests=1, approver=approver,
                plan_for=lambda text: planned.append(text) or reply_plan(DANA),
                reader=ManifestReader(), drafter=LeakyDrafter())
    assert planned == ["answer dana"]
    assert "כתוב לי בקשה" in api.said[0]  # /start got the help text
    assert api.said[1] == "עובד על זה…" and api.said[2].startswith("sent ")


def test_bot_reports_failures_instead_of_dying(cfg):
    api = ChatBot([message("do something")])
    approver = TelegramApprover(call=api, chat_id=OWNER)

    def bad_plan(text):
        raise ValueError("the planner could not make a valid plan")

    bot_command(cfg, max_requests=1, approver=approver, plan_for=bad_plan)
    assert api.said[-1].startswith("נכשל: ValueError")


def test_messages_during_an_approval_are_kept_for_the_bot():
    from agent.labels import Label, Origin
    from agent.interpreter import ApprovalRequest

    class Api(ChatBot):
        def __call__(self, method, params):
            if method == "sendMessage" and "reply_markup" in params:
                self.qid = params["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[0]
                self.updates = [message("next request"),
                                {"update_id": 900, "callback_query": {"id": "c", "from": {"id": OWNER},
                                 "message": {"chat": {"id": OWNER}}, "data": f"{self.qid}:o"}}]
            return super().__call__(method, params)

    api = Api([])
    approver = TelegramApprover(call=api, chat_id=OWNER, listen_messages=True)
    req = ApprovalRequest("send_email", (DANA,), Label.of(Origin("email:1", DANA, True)), "why", "hi")
    assert approver.ask(req) == ONCE
    assert approver.owner_requests(approver.inbox) == ["next request"]


def test_bot_survives_a_telegram_timeout(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "sleep", lambda s: None)

    class Flaky(ChatBot):
        def __call__(self, method, params):
            if method == "getUpdates" and not getattr(self, "failed", False):
                self.failed = True
                raise TimeoutError("The read operation timed out")
            return super().__call__(method, params)

    api = Flaky([message("/start"), message("answer dana")])
    bot_command(cfg, max_requests=1, approver=TelegramApprover(call=api, chat_id=OWNER),
                plan_for=lambda t: reply_plan(DANA), reader=ManifestReader(), drafter=LeakyDrafter())
    assert "timed out" in capsys.readouterr().err
    assert "Hester" in api.said[0] and api.said[-1].startswith("sent ")
