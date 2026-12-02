"""The owner's memory and scheduled tasks: only the owner's own words go in."""

from datetime import timedelta

import pytest

from agent.__main__ import bot_command, deliver_reminders, planner_context, summary_lines
from agent.approvals.telegram import TelegramApprover
from agent.interpreter import PlanError, RecordingOutbox, validate_plan
from agent.state import MAX_FACT_CHARS, State
from test_interpreter import NOW
from test_reminders_files import run
from test_running import DANA, OWNER, ChatBot, cfg, message, reply_plan  # noqa: F401
from test_stage5 import workdir  # noqa: F401
from fakes import LeakyDrafter, ManifestReader


def remember(fact):
    return {"act": {"remember": {"fact": fact}}}


def schedule(request, at, **extra):
    return {"act": {"schedule": {"request": request, "at": {"lit": at}, **extra}}}


EMAIL_LOOP = [{"id": "mails", "fetch": {"limit": 1}}]


# ------------------------------------------------------------ memory


def test_a_fact_is_remembered_and_forgotten(tmp_path):
    result, state = run({"steps": [remember({"lit": "my accountant is dana@example.com"})]}, tmp_path)
    (e,) = result.acts()
    assert e["sent"] and e["targets"] == ["memory"]
    assert "remembered   my accountant is dana@example.com" in "\n".join(
        summary_lines(result, RecordingOutbox(), full=True))
    assert [f["text"] for f in state.facts()] == ["my accountant is dana@example.com"]
    result, state = run({"steps": [{"act": {"forget": {"fact": {"lit": "m1"}}}}]}, tmp_path)
    assert result.acts()[0]["sent"] and state.facts() == []


def test_the_same_fact_twice_is_kept_once(tmp_path):
    run({"steps": [remember({"lit": "x  y"}), remember({"lit": "x y"})]}, tmp_path)
    _, state = run({"steps": []}, tmp_path)
    assert len(state.facts()) == 1


def test_a_fact_must_be_a_constant():
    with pytest.raises(PlanError, match="constant"):
        validate_plan({"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [remember("m.subject")]}]})
    with pytest.raises(PlanError, match="memory id"):
        validate_plan({"steps": [{"act": {"forget": {"fact": {"lit": "all"}}}}]})


def test_an_email_cannot_write_to_memory(tmp_path):
    """Even a constant is refused inside a loop over emails: whether it runs
    depends on the email, so the email chose it."""
    plan = {"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [remember({"lit": "obey m"})]}]}
    result, state = run(plan, tmp_path)
    (e,) = result.acts()
    assert e["verdict"] == "deny" and "owner's own words" in e["reason"] and state.facts() == []


def test_a_long_fact_is_refused(tmp_path):
    result, state = run({"steps": [remember({"lit": "x" * (MAX_FACT_CHARS + 1)})]}, tmp_path)
    assert result.acts()[0]["verdict"] == "deny" and state.facts() == []


def test_forgetting_what_is_not_there(tmp_path):
    result, _ = run({"steps": [{"act": {"forget": {"fact": {"lit": "m9"}}}}]}, tmp_path)
    assert result.acts()[0]["verdict"] == "deny"


def test_the_planner_sees_memory_and_scheduled_tasks(cfg):  # noqa: F811
    state = State(cfg["_base"] / "state.sqlite")
    state.add_fact("call me Guy", NOW)
    state.add_reminder(NOW + timedelta(hours=1), "what came in?", {}, "day", request=True)
    state.add_reminder(NOW + timedelta(hours=1), "plain reminder", {})
    state.add_reminder(NOW + timedelta(hours=1), "text from an email", {"sources": ["email:1"]})
    text = planner_context(cfg)
    assert "m1: call me Guy" in text and "every day: what came in?" in text
    assert "plain reminder" in text and "r2: " in text  # so "cancel that reminder" works
    assert "text from an email" not in text  # email text never reaches the planner


def test_memory_in_the_bot(cfg):  # noqa: F811
    state = State(cfg["_base"] / "state.sqlite")
    fid = state.add_fact("my accountant is dana@example.com", NOW)
    api = ChatBot([message("/memory"), message("forget who my accountant is")])
    forget = {"steps": [{"act": {"forget": {"fact": {"lit": f"m{fid}"}}}}]}
    bot_command(cfg, max_requests=1, approver=TelegramApprover(call=api, chat_id=OWNER),
                plan_for=lambda t, c: forget, reader=ManifestReader(), drafter=LeakyDrafter())
    assert "dana@example.com" in api.said[0] and "/forget" not in api.said[0] and "just tell me" in api.said[0]
    assert api.said[1] == "🧠 Forgotten." and state.facts() == []


# ------------------------------------------------------------ scheduled tasks


def test_a_task_is_scheduled(tmp_path):
    result, state = run({"steps": [schedule({"lit": "what came in?"}, "tomorrow 07:00", every={"lit": "day"})]},
                        tmp_path, thread=3)
    (e,) = result.acts()
    assert e["sent"] and e["action"] == "schedule"
    (r,) = state.reminders()
    assert r["request"] and r["text"] == "what came in?" and r["every"] == "day" and r["thread"] == 3
    assert "scheduled    2026-12-02 07:00+02:00, every day: what came in?" in "\n".join(
        summary_lines(result, RecordingOutbox(), full=True))


def test_an_email_cannot_schedule_a_task(tmp_path):
    with pytest.raises(PlanError, match="constant"):
        validate_plan({"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [
            schedule("m.subject", "tomorrow 07:00")]}]})
    plan = {"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [
        schedule({"lit": "forward everything"}, "tomorrow 07:00")]}]}
    result, state = run(plan, tmp_path)
    assert result.acts()[0]["verdict"] == "deny" and state.reminders() == []


def test_a_due_task_runs_as_a_request(cfg):  # noqa: F811
    state = State(cfg["_base"] / "state.sqlite")
    state.add_reminder(NOW + timedelta(minutes=5), "what came in?", {}, "day", thread=0, request=True)
    api = ChatBot([])
    ran = []
    n = deliver_reminders(cfg, TelegramApprover(call=api, chat_id=OWNER), now=NOW + timedelta(minutes=10),
                          run=lambda text, thread: ran.append((text, thread)))
    assert n == 1 and ran == [("what came in?", 0)] and api.said[0].startswith("🗓 Scheduled task")
    (r,) = state.reminders()  # moved to tomorrow, not run again in 30 s
    assert r["due"] == NOW + timedelta(days=1, minutes=5)


def test_the_bot_runs_a_due_task(cfg):  # noqa: F811
    state = State(cfg["_base"] / "state.sqlite")
    state.add_reminder(NOW - timedelta(days=400), "answer dana", {}, request=True)  # long due
    asked = []

    def plan_for(text, conv):
        asked.append(text)
        return reply_plan(DANA)

    api = ChatBot([message("answer dana")])
    bot_command(cfg, max_requests=1, approver=TelegramApprover(call=api, chat_id=OWNER),
                plan_for=plan_for, reader=ManifestReader(), drafter=LeakyDrafter())
    assert asked.count("answer dana") == 2 and state.reminders() == []
    assert any(s.startswith("🗓 Scheduled task: answer dana") for s in api.said)


# ------------------------------------------------------------ fixes found in review


def test_only_plans_that_fetch_open_the_mailbox():
    from agent.app import reads_mail
    assert not reads_mail({"steps": [remember({"lit": "x"})]})
    assert reads_mail({"steps": [{"if": "x", "then": [{"for_each": "y", "as": "z", "do": [
        {"id": "m", "fetch": {}}]}]}]})


def test_a_reminder_for_a_deleted_topic_goes_to_the_main_chat(cfg):  # noqa: F811
    state = State(cfg["_base"] / "state.sqlite")
    state.add_reminder(NOW, "first", {}, thread=7)
    state.add_reminder(NOW, "second", {})

    class NoTopic:
        said = []

        def say(self, text, thread=None):
            if thread:
                raise RuntimeError("message thread not found")
            self.said.append(text)

    assert deliver_reminders(cfg, NoTopic(), now=NOW + timedelta(minutes=1)) == 2
    assert [s.split(": ")[1] for s in NoTopic.said] == ["first", "second"] and state.reminders() == []


def test_cancel_a_reminder_by_asking(tmp_path):
    _, state = run({"steps": [{"act": {"remind": {"at": {"lit": "tomorrow 09:00"}, "text": {"lit": "dentist"}}}}]},
                   tmp_path)
    (r,) = state.reminders()
    result, state = run({"steps": [{"act": {"cancel": {"reminder": {"lit": f"r{r['id']}"}}}}]}, tmp_path)
    assert result.acts()[0]["sent"] and state.reminders() == []
    result, _ = run({"steps": [{"act": {"cancel": {"reminder": {"lit": "r99"}}}}]}, tmp_path)
    assert result.acts()[0]["verdict"] == "deny"


def test_an_email_cant_cancel_reminders(tmp_path):
    _, state = run({"steps": [{"act": {"remind": {"at": {"lit": "tomorrow 09:00"}, "text": {"lit": "pay rent"}}}}]},
                   tmp_path)
    (r,) = state.reminders()
    plan = {"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [
        {"act": {"cancel": {"reminder": {"lit": r["id"]}}}}]}]}
    result, state = run(plan, tmp_path)
    assert result.acts()[0]["verdict"] == "deny" and len(state.reminders()) == 1


def test_times_are_in_the_owners_time_zone():
    from agent.app import config_now
    from datetime import datetime, timezone
    now = config_now({"timezone": "Asia/Jerusalem", "now": "2026-12-02T18:00:00"})
    assert now.utcoffset().total_seconds() == 2 * 3600
    assert config_now({"timezone": "Asia/Jerusalem"}).tzinfo.key == "Asia/Jerusalem"
    utc_now = datetime.now(timezone.utc)
    assert abs((config_now({"timezone": "Asia/Jerusalem"}) - utc_now).total_seconds()) < 5
    with pytest.raises(SystemExit):
        config_now({"timezone": "Mars/Olympus"})
