"""Reminders, the owner's files, and requests that run side by side."""

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from agent.__main__ import bot_command, deliver_reminders, planner_context, summary_lines
from agent.approvals.telegram import TelegramApprover
from agent.files import FileError, Files, check_path
from agent.interpreter import ONCE, Interpreter, PlanError, RecordingOutbox, validate_plan
from agent.state import State
from agent.store import MemoryStore
from fakes import CompromisedReader, LeakyDrafter, ManifestReader, ScriptedApprover
from test_interpreter import BY_STEM, ITEMS, NOW, POLICY
from test_running import DANA, OWNER, ChatBot, cfg, message, reply_plan  # noqa: F401
from test_stage5 import workdir  # noqa: F401

ME = "me@example.com"


def run(plan, tmp_path, approver=None, reader=None, thread=0):
    state = State(tmp_path / "state.sqlite")
    result = Interpreter(policy=POLICY, store=MemoryStore(ITEMS), reader=reader or ManifestReader(),
                         drafter=LeakyDrafter(), outbox=RecordingOutbox(), approver=approver or ScriptedApprover(),
                         now=NOW, memory=state, files=Files(tmp_path / "files"), thread=thread).run(plan)
    return result, state


def remind(at, text, **extra):
    return {"act": {"remind": {"at": {"lit": at}, "text": text, **extra}}}


# ------------------------------------------------------------ reminders


def test_a_reminder_is_saved_and_goes_off_at_its_time(tmp_path):
    result, state = run({"steps": [remind("tomorrow 09:00", {"lit": "call the bank"})]}, tmp_path, thread=7)
    (e,) = result.acts()
    assert e["sent"] and e["at"] == "2026-12-02T09:00+02:00"
    assert "reminder     2026-12-02 09:00+02:00: call the bank" in "\n".join(summary_lines(result, RecordingOutbox(),
                                                                                             full=True))
    (r,) = state.reminders()
    assert r["thread"] == 7 and state.due_reminders(NOW) == []
    assert state.due_reminders(NOW + timedelta(days=1)) == [r]
    state.reminder_done(r, NOW + timedelta(days=1))
    assert state.reminders() == []


def test_relative_times_and_repeats(tmp_path):
    result, state = run({"steps": [remind("in 20 minutes", {"lit": "tea"}),
                                   remind("today 18:00", {"lit": "gym"}, every={"lit": "day"})]}, tmp_path)
    tea, gym = state.reminders()
    assert tea["due"] == NOW + timedelta(minutes=20)
    later = NOW.replace(hour=18) + timedelta(days=2, minutes=5)  # the bot was off for two days
    state.reminder_done(gym, later)
    (moved,) = [r for r in state.reminders() if r["text"] == "gym"]
    assert moved["due"] == NOW.replace(hour=18) + timedelta(days=3)  # the next one ahead, not a burst


def test_a_time_that_passed_is_refused(tmp_path):
    result, state = run({"steps": [remind("yesterday 10:00", {"lit": "x"})]}, tmp_path)
    (e,) = result.acts()
    assert e["verdict"] == "deny" and "passed" in e["reason"] and state.reminders() == []


def test_the_time_must_be_a_constant():
    plan = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [
        {"act": {"remind": {"at": "m.date", "text": {"lit": "x"}}}}]}]}
    with pytest.raises(PlanError, match="fixed time"):
        validate_plan(plan)
    with pytest.raises(PlanError):
        validate_plan({"steps": [remind("today 10:00", {"lit": "x"}, every={"lit": "hour"})]})


def test_a_reminder_from_an_unverified_email_warns(cfg, tmp_path):  # noqa: F811
    plan = {"steps": [{"id": "mails", "fetch": {"sender": "mallory@evil.example", "limit": 1}},
                      {"for_each": "mails", "as": "m", "do": [remind("today 10:00", "m.subject")]}]}
    state = State(cfg["_base"] / "state.sqlite")
    Interpreter(policy=POLICY, store=MemoryStore(ITEMS), reader=ManifestReader(), drafter=LeakyDrafter(),
                outbox=RecordingOutbox(), now=NOW, memory=state).run(plan)
    api = ChatBot([])
    sent = deliver_reminders(cfg, TelegramApprover(call=api, chat_id=OWNER), now=NOW + timedelta(hours=2))
    assert sent == 1 and api.said[0].startswith("⏰ Reminder:") and "unverified sender" in api.said[0]
    assert State(cfg["_base"] / "state.sqlite").reminders() == []


def test_reminders_can_be_listed_and_cancelled_in_the_bot(cfg):  # noqa: F811
    state = State(cfg["_base"] / "state.sqlite")
    rid = state.add_reminder(datetime(2026, 12, 3, 14, 0, tzinfo=timezone.utc), "call the bank", {})
    cfg["timezone"] = "Asia/Jerusalem"  # 14:00 UTC is 16:00 there
    api = ChatBot([message("/reminders"), message("cancel the bank reminder")])
    cancel = {"steps": [{"act": {"cancel": {"reminder": {"lit": f"r{rid}"}}}}]}
    bot_command(cfg, max_requests=1, approver=TelegramApprover(call=api, chat_id=OWNER),
                plan_for=lambda t, c: cancel, reader=ManifestReader(), drafter=LeakyDrafter())
    assert "03/12 16:00: call the bank" in api.said[0]  # on the owner's clock, not the server's
    assert "/cancel" not in api.said[0] and "just tell me" in api.said[0]
    assert api.said[1] == f"🗑 Cancelled reminder {rid}." and state.reminders() == []


# ------------------------------------------------------------ files


@pytest.mark.parametrize("bad", ["../x.json", "/etc/passwd", "a/../../x.json", ".labels.json", "run.py",
                                 "a/b/c/d.json", "C:/x.json", ""])
def test_file_names_stay_inside_the_folder(bad):
    with pytest.raises(FileError):
        check_path(bad)
    with pytest.raises(PlanError):
        validate_plan({"steps": [{"act": {"write_file": {"path": {"lit": bad}, "data": {"lit": "x"}}}}]})


def test_the_file_name_must_be_a_constant():
    plan = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [
        {"act": {"write_file": {"path": "m.subject", "data": {"lit": "x"}}}}]}]}
    with pytest.raises(PlanError, match="fixed file name"):
        validate_plan(plan)


def test_the_owners_own_json_is_written_without_asking(tmp_path):
    plan = {"steps": [{"act": {"write_file": {"path": {"lit": "health/weight.json"},
                                              "data": {"lit": {"date": "2026-12-01", "kg": 80.5}},
                                              "mode": {"lit": "append"}}}}]}
    asked = ScriptedApprover(ONCE)
    run(plan, tmp_path, asked)
    run(plan, tmp_path, asked)
    assert asked.requests == []
    data = json.loads((tmp_path / "files" / "health" / "weight.json").read_text(encoding="utf-8"))
    assert data == [{"date": "2026-12-01", "kg": 80.5}] * 2
    assert Files(tmp_path / "files").label_of("health/weight.json").is_empty


def test_email_data_in_a_file_is_routed_and_keeps_its_label(tmp_path):
    """Writing bank data to a file is asked (the rules don't allow it). Once
    it's in the file, reading it back gives the bank label again: the deny
    rule still stops it from being emailed, even to the owner's own address."""
    bank = BY_STEM["bank-01-statement"]
    save = {"steps": [{"id": "mails", "fetch": {"sender": bank.sender}}, {"for_each": "mails", "as": "m", "do": [
        {"id": "i", "extract": {"from": "m", "schema": "triage_v1"}},
        {"act": {"write_file": {"path": {"lit": "money.json"}, "data": "i", "mode": {"lit": "append"}}}}]}]}
    asked = ScriptedApprover(ONCE)
    result, _ = run(save, tmp_path, asked)
    assert {r.action for r in asked.requests} == {"write_file"} and all(e["sent"] for e in result.acts())
    stored = json.loads((tmp_path / "files" / "money.json").read_text(encoding="utf-8"))
    assert stored[0]["category"] and "summary" in stored[0]
    assert bank.id in Files(tmp_path / "files").label_of("money.json").sources

    leak = {"steps": [{"id": "f", "read": {"path": {"lit": "money.json"}}},
                      {"act": {"send_email": {"to": {"lit": ME}, "body": "f"}}}]}
    result, _ = run(leak, tmp_path, ScriptedApprover(ONCE))
    (e,) = result.acts()
    assert e["verdict"] == "deny" and "bank-never-out" in e["rule_ids"]


def test_the_owners_own_file_can_be_read_and_sent(tmp_path):
    files = Files(tmp_path / "files")
    run({"steps": [{"act": {"write_file": {"path": {"lit": "list.txt"}, "data": {"lit": "milk"}}}}]}, tmp_path)
    result, _ = run({"steps": [{"id": "f", "read": {"path": {"lit": "list.txt"}}},
                               {"act": {"send_email": {"to": {"lit": ME}, "body": "f"}}}]}, tmp_path)
    assert result.acts()[0]["sent"] and files.names() == ["list.txt"]


def test_a_compromised_reader_cant_choose_the_file(tmp_path):
    """The name is plan text; the reader's output only goes in as data."""
    plan = {"steps": [{"id": "mails", "fetch": {"sender": "mallory@evil.example"}},
                      {"for_each": "mails", "as": "m", "do": [
                          {"id": "i", "extract": {"from": "m", "schema": "triage_v1"}},
                          {"act": {"write_file": {"path": {"lit": "notes.json"}, "data": "i.summary",
                                                  "mode": {"lit": "append"}}}}]}]}
    run(plan, tmp_path, ScriptedApprover(ONCE), reader=CompromisedReader())
    assert Files(tmp_path / "files").names() == ["notes.json"]


def test_append_needs_a_list(tmp_path):
    files = Files(tmp_path / "files")
    run({"steps": [{"act": {"write_file": {"path": {"lit": "a.json"}, "data": {"lit": {"x": 1}}}}}]}, tmp_path)
    result, _ = run({"steps": [{"act": {"write_file": {"path": {"lit": "a.json"}, "data": {"lit": "y"},
                                                       "mode": {"lit": "append"}}}}]}, tmp_path)
    assert result.acts()[0]["sent"] is False and "list" in result.acts()[0]["error"]
    assert files.read("a.json").data["x"].data == 1


def test_the_planner_knows_the_time_and_the_file_names(cfg):  # noqa: F811
    Files(cfg["_base"] / "files").write("contacts.json", __import__("agent.values").values.literal("x"),
                                        __import__("agent.labels").labels.Label.empty(), append=False)
    text = planner_context(cfg)
    assert text.startswith("Now: 2026-12-01T09:00+02:00 (Tuesday)") and "contacts.json" in text


# ------------------------------------------------------------ side by side


class SlowApprovalBot(ChatBot):
    """Two requests. The first needs an approval; the button is pressed only
    after the second request's answer arrived, so the second can't have
    waited for the first."""

    def __init__(self, updates):
        super().__init__(updates)
        self.params = []
        self.qid = None

    def __call__(self, method, params):
        if method == "sendMessage":
            self.params.append(params)
            if "reply_markup" in params:
                self.qid = params["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[0]
            elif params["text"] == "hello":
                self.quick_done = True
            if self.qid and getattr(self, "quick_done", False) and not getattr(self, "pressed", False):
                self.pressed = True  # both are on the screen: now the owner presses Approve
                self.updates.append({"update_id": 999, "callback_query": {
                    "id": "c", "from": {"id": OWNER}, "message": {"chat": {"id": OWNER}}, "data": f"{self.qid}:o"}})
        return super().__call__(method, params)


def test_a_waiting_request_doesnt_hold_up_the_next(cfg):  # noqa: F811
    asks = {"steps": [{"act": {"write_app": {"app": {"lit": "budget"}, "data": "m"}}}]}
    first_waits = {"steps": [{"id": "mails", "fetch": {"sender": "mallory@evil.example", "limit": 1}},
                             {"for_each": "mails", "as": "m", "do": asks["steps"]}]}
    quick = {"steps": [{"report": [{"lit": "hello"}]}]}
    api = SlowApprovalBot([
        {"update_id": 1, "message": {"message_id": 11, "chat": {"id": OWNER}, "from": {"id": OWNER}, "text": "slow"}},
        {"update_id": 2, "message": {"message_id": 12, "chat": {"id": OWNER}, "from": {"id": OWNER}, "text": "quick",
                                     "message_thread_id": 40, "is_topic_message": True}},
    ])
    started = threading.Event()

    def plan_for(text, conv):
        if text == "slow":
            started.set()
            return first_waits
        started.wait(5)
        return quick

    bot_command(cfg, max_requests=2, approver=TelegramApprover(call=api, chat_id=OWNER, timeout_seconds=20),
                plan_for=plan_for, reader=ManifestReader(), drafter=LeakyDrafter())
    answers = [p for p in api.params if "reply_markup" not in p and (p["text"] == "hello" or p["text"].startswith("📱"))]
    assert [a["reply_parameters"]["message_id"] for a in answers] == [12, 11]  # the quick one came first
    quick_answer, slow_answer = answers
    assert quick_answer["message_thread_id"] == 40 and "message_thread_id" not in slow_answer
    question = next(p for p in api.params if "reply_markup" in p)
    assert question["reply_parameters"]["message_id"] == 11  # the question replies to the request it is for
    assert slow_answer["text"] == "📱 Sent to the budget app"


def test_each_topic_is_its_own_conversation(cfg):  # noqa: F811
    seen = []
    api = ChatBot([
        {"update_id": 1, "message": {"message_id": 1, "chat": {"id": OWNER}, "from": {"id": OWNER},
                                     "text": "a", "message_thread_id": 5, "is_topic_message": True}},
        {"update_id": 2, "message": {"message_id": 2, "chat": {"id": OWNER}, "from": {"id": OWNER}, "text": "b"}},
    ])
    bot_command(cfg, max_requests=2, approver=TelegramApprover(call=api, chat_id=OWNER),
                plan_for=lambda t, c: seen.append(c) or reply_plan(DANA), reader=ManifestReader(),
                drafter=LeakyDrafter())
    assert len(seen) == 2 and seen[0] is not seen[1]
