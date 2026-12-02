"""Skills: the owner's instructions, and scripts that run only once approved."""

import json
import os
import threading
from pathlib import Path

import pytest

from agent.__main__ import planner_context, skills_command, skills_text, summary_lines
from agent.approvals.telegram import PREVIEW_CHARS, TelegramApprover
from agent.interpreter import ALWAYS, ONCE, REJECT, Interpreter, PlanError, RecordingOutbox, validate_plan
from agent.rules_file import load_policy
from agent.sandbox import Result, SubprocessSandbox
from agent.skills import SkillError, Skills, make_skill
from agent.state import State
from agent.store import MemoryStore
from fakes import LeakyDrafter, ManifestReader, ScriptedApprover
from test_interpreter import ITEMS, NOW, POLICY
from test_running import OWNER, ChatBot, cfg  # noqa: F401
from test_stage5 import workdir  # noqa: F401

DOUBLE = "import json, sys\nx = json.load(sys.stdin)\nprint(json.dumps({'twice': x['n'] * 2}))\n"
ECHO = "import json, sys\nprint(json.dumps({'got': json.load(sys.stdin)}))\n"


class FakeSandbox:
    """Records what would run; answers like the echo script."""

    def __init__(self):
        self.runs = []

    def run(self, code, stdin, *, network, timeout):
        self.runs.append({"code": code, "stdin": stdin, "network": network})
        return Result(0, '{"ok": true}', "")


def run(plan, tmp_path, approver=None, sandbox=None, policy=POLICY):
    approver = approver or ScriptedApprover()
    result = Interpreter(policy=policy, store=MemoryStore(ITEMS), reader=ManifestReader(), drafter=LeakyDrafter(),
                         outbox=RecordingOutbox(), approver=approver, now=NOW,
                         memory=State(tmp_path / "state.sqlite"), skills=Skills(tmp_path / "skills"),
                         sandbox=sandbox or SubprocessSandbox()).run(plan)
    return result, approver


def save(name="double", script=DOUBLE, **extra):
    args = {"name": {"lit": name}, "description": {"lit": "doubles a number"},
            "instructions": {"lit": 'Input: {"n": <number>}.'}}
    if script is not None:
        args["script"] = {"lit": script}
    args.update({k: {"lit": v} for k, v in extra.items()})
    return {"act": {"save_skill": args}}


def use(name="double", value=None, sid="out"):
    return {"id": sid, "skill": {"name": {"lit": name}, "input": value or {"lit": {"n": 21}}}}


EMAIL_LOOP = [{"id": "mails", "fetch": {"limit": 1}}]


# ------------------------------------------------------------ saving and approving


def test_a_script_runs_only_after_the_owner_approves_it(tmp_path):
    result, approver = run({"steps": [save(), use(), {"report": ["out.twice"]}]}, tmp_path, ScriptedApprover(ONCE))
    (q,) = approver.requests
    assert q.action == "approve_script" and "script.py:" in q.preview and "x['n'] * 2" in q.preview
    assert result.reports[0]["text"] == "42" and result.reports[0]["label"]["sources"] == []
    assert "skill        double: script approved" in "\n".join(summary_lines(result, RecordingOutbox(), full=True))


def test_a_rejected_script_does_not_run(tmp_path):
    sandbox = FakeSandbox()
    result, _ = run({"steps": [save(), use()]}, tmp_path, ScriptedApprover(REJECT), sandbox)
    assert sandbox.runs == [] and "not approved" in [e for e in result.events if e["type"] == "aborted"][0]["reason"]
    assert (tmp_path / "skills" / "double" / "script.py").is_file()  # saved, waiting for approval


def test_approve_always_is_only_this_code(tmp_path):
    run({"steps": [save()]}, tmp_path, ScriptedApprover(ALWAYS))
    skills = Skills(tmp_path / "skills")
    assert skills.approved(skills.load("double"))
    (tmp_path / "skills" / "double" / "script.py").write_text(DOUBLE + "print('more')\n", encoding="utf-8")
    assert not skills.approved(skills.load("double"))  # changed: approve again
    sandbox = FakeSandbox()
    result, _ = run({"steps": [use()]}, tmp_path, sandbox=sandbox)
    assert sandbox.runs == [] and "changed since" in result.events[-1]["reason"]


def test_new_permissions_need_a_new_approval(tmp_path):
    run({"steps": [save()]}, tmp_path, ScriptedApprover(ONCE))
    _, approver = run({"steps": [save()]}, tmp_path, ScriptedApprover(ONCE))
    assert approver.requests == []  # the same code and permissions: still approved
    _, approver = run({"steps": [save(network=["api.example.com"])]}, tmp_path, ScriptedApprover(REJECT))
    skills = Skills(tmp_path / "skills")
    assert len(approver.requests) == 1 and not skills.approved(skills.load("double"))


def test_a_skill_without_a_script_is_instructions_for_the_planner(cfg):  # noqa: F811
    skills = Skills(cfg["_base"] / "skills")
    skills.save(make_skill("morning", "my morning routine", "What came in since yesterday, and my reminders."))
    text = planner_context(cfg)
    assert "[morning] my morning routine (no script: instructions only)" in text
    assert "What came in since yesterday" in text
    assert "morning: my morning routine (instructions only)" in skills_text(cfg)


def test_skills_only_from_the_owners_words(tmp_path):
    with pytest.raises(PlanError, match="only constants"):
        validate_plan({"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [
            {"act": {"save_skill": {"name": {"lit": "x"}, "description": "m.subject"}}}]}]})
    plan = {"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [save(script=None)]}]}
    result, approver = run(plan, tmp_path, ScriptedApprover(ONCE))
    (e,) = result.acts()
    assert e["verdict"] == "deny" and "owner's own words" in e["reason"] and approver.requests == []
    assert Skills(tmp_path / "skills").own_names() == []


@pytest.mark.parametrize("bad", [dict(name="Bad Name"), dict(network=["http://x.com/a"]), dict(timeout=999)])
def test_bad_skills_are_refused(bad):
    args = {"name": "ok", "description": "d", **bad}
    with pytest.raises(SkillError):
        make_skill(**args)


def test_delete_a_skill(tmp_path):
    run({"steps": [save()]}, tmp_path, ScriptedApprover(ONCE))
    result, _ = run({"steps": [{"act": {"delete_skill": {"name": {"lit": "double"}}}}]}, tmp_path)
    assert result.acts()[0]["sent"] and Skills(tmp_path / "skills").own_names() == []


# ------------------------------------------------------------ labels and routing


def test_the_answer_keeps_the_label_of_the_input(tmp_path):
    run({"steps": [save(script=ECHO)]}, tmp_path, ScriptedApprover(ONCE))
    plan = {"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [
        use(value="m.subject"), {"report": ["out"]}]}]}
    result, _ = run(plan, tmp_path)
    (r,) = result.reports
    assert r["label"]["sources"] and r["label"]["senders"]  # still the email's, after the script


def test_a_network_skill_sending_email_data_is_routed(tmp_path):
    run({"steps": [save(script=ECHO, network=["api.example.com"])]}, tmp_path, ScriptedApprover(ONCE))
    sandbox = FakeSandbox()
    plan = {"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [use(value="m.subject")]}]}
    result, approver = run(plan, tmp_path, ScriptedApprover(REJECT), sandbox)
    (q,) = approver.requests
    assert q.action == "run_skill" and q.targets == ("api.example.com",) and sandbox.runs == []
    result, approver = run(plan, tmp_path, ScriptedApprover(ONCE), sandbox)
    assert len(sandbox.runs) == 1 and sandbox.runs[0]["network"]


def test_a_network_answer_is_untrusted(tmp_path):
    run({"steps": [save(script=ECHO, network=["api.example.com"])]}, tmp_path, ScriptedApprover(ONCE))
    result, approver = run({"steps": [use(), {"report": ["out"]}]}, tmp_path, sandbox=FakeSandbox())
    assert approver.requests == []  # the owner's own input: nothing to ask
    assert result.reports[0]["label"]["sources"] == ["web:double"]


def test_approve_always_makes_a_host_rule(tmp_path):
    run({"steps": [save(script=ECHO, network=["api.example.com"])]}, tmp_path, ScriptedApprover(ONCE))
    plan = {"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [use(value="m.subject")]}]}
    result, _ = run(plan, tmp_path, ScriptedApprover(ALWAYS), FakeSandbox())
    rule = [r for r in result.policy.rules if r.id.startswith("always-run-skill")][0]
    assert rule.host == ("api.example.com",)
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "r.yaml").write_text("default: ask\nrules:\n  - id: x\n    allow: {action: run_skill, host: a.example.com}\n",
                                  encoding="utf-8")
    assert load_policy(rules).rules[0].host == ("a.example.com",)


# ------------------------------------------------------------ the sandbox


def test_the_subprocess_sandbox_has_no_secrets(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-secret")
    code = "import os, json\nprint(json.dumps(sorted(k for k in os.environ if 'KEY' in k or 'TOKEN' in k)))\n"
    r = SubprocessSandbox().run(code, "null", network=False, timeout=20)
    assert r.exit == 0 and r.stdout.strip() == "[]"


def test_a_slow_script_is_stopped():
    r = SubprocessSandbox().run("import time\ntime.sleep(10)\n", "null", network=False, timeout=1)
    assert r.exit == 124


def test_a_failing_script_stops_the_run(tmp_path):
    run({"steps": [save(script="raise SystemExit('boom')\n")]}, tmp_path, ScriptedApprover(ONCE))
    result, _ = run({"steps": [use()]}, tmp_path)
    assert "boom" in [e for e in result.events if e["type"] == "aborted"][0]["reason"]


# ------------------------------------------------------------ approving in Telegram and by hand


def test_telegram_shows_all_of_a_long_script_and_no_always(tmp_path):
    long_script = DOUBLE + "".join(f"# line {i}\n" for i in range(400))
    assert len(long_script) > PREVIEW_CHARS

    class Api(ChatBot):
        def __call__(self, method, params):
            if method == "sendMessage" and "reply_markup" in params:
                self.markup = params["reply_markup"]
                self.updates.append({"update_id": 99, "callback_query": {
                    "id": "c", "from": {"id": OWNER}, "message": {"chat": {"id": OWNER}},
                    "data": params["reply_markup"]["inline_keyboard"][0][0]["callback_data"]}})
            return super().__call__(method, params)

    api = Api([])
    run({"steps": [save(script=long_script)]}, tmp_path, TelegramApprover(call=api, chat_id=OWNER))
    shown = "".join(api.said[:-1])
    assert "# line 399" in shown  # the whole code, before the question
    assert [b[0]["text"] for b in api.markup["inline_keyboard"]] == ["Approve once", "Reject"]
    skills = Skills(tmp_path / "skills")
    assert skills.approved(skills.load("double"))


def test_approve_by_hand(cfg, capsys):  # noqa: F811
    skills = Skills(cfg["_base"] / "skills")
    skills.save(make_skill("double", "doubles", script=DOUBLE))
    assert skills_command(cfg, "approve", "double", ask=lambda _: "n") == 1
    assert skills_command(cfg, "approve", "double", ask=lambda _: "y") == 0
    assert "x['n'] * 2" in capsys.readouterr().out and skills.approved(skills.load("double"))


def test_the_console_shows_all_of_a_script(tmp_path, monkeypatch, capsys):
    from agent.app import ConsoleApprover
    long_script = DOUBLE + "".join(f"# line {i}\n" for i in range(400))
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    run({"steps": [save(script=long_script)]}, tmp_path, ConsoleApprover())
    assert "# line 399" in capsys.readouterr().out
    skills = Skills(tmp_path / "skills")
    assert skills.approved(skills.load("double"))


# ------------------------------------------------------------ built-in skills

BUILTIN = ["attachments", "calculator", "dates", "exchange-rates", "inbox-cleanup", "mail-search", "morning-routine",
           "person-summary", "receipts", "reply-drafts", "sent-followups", "shabbat-times", "site-check",
           "skill-creator", "weather", "wikipedia"]


def test_built_in_skills_load_and_are_approved(tmp_path):
    skills = Skills(tmp_path / "skills")
    good, bad = skills.all()
    assert bad == [] and [s.name for s in good] == BUILTIN
    for s in good:
        assert s.builtin and (s.script is None or skills.approved(s))
        if s.script:
            compile(s.script, s.name, "exec")
    assert "[weather]" in skills.context() and "built in, reaches geocoding-api.open-meteo.com" in skills.context()


def test_built_in_skills_can_be_turned_off(cfg):  # noqa: F811
    from agent.app import skills_for
    assert "weather" in skills_for(cfg).names()
    cfg["skills"] = {"builtin": False}
    assert skills_for(cfg).names() == []


def test_a_built_in_skill_cant_be_replaced_or_removed(tmp_path):
    result, approver = run({"steps": [save(name="weather")]}, tmp_path, ScriptedApprover(ONCE))
    assert result.acts()[0]["verdict"] == "deny" and "built-in" in result.acts()[0]["reason"]
    assert approver.requests == []
    with pytest.raises(SkillError):
        Skills(tmp_path / "skills").remove("weather")


@pytest.mark.parametrize("name, given, expected", [
    ("calculator", {"expr": "340 * 15 / 100"}, {"result": 51}),
    ("calculator", {"expr": "1,280 / 4"}, {"result": 320}),
    ("dates", {"from": "2026-12-02", "to": "2027-03-15"}, {"days": 103}),
    ("dates", {"date": "2026-12-02", "add_days": 45}, {"date": "2027-01-16", "weekday": "Saturday"}),
])
def test_local_built_in_skills(tmp_path, name, given, expected):
    result, _ = run({"steps": [use(name, {"lit": given}), {"report": ["out"]}]}, tmp_path)
    (r,) = result.reports
    for k, v in expected.items():
        assert f'"{k}": {json.dumps(v)}' in r["text"] or f"{k}: {v}" in r["text"] or str(v) in r["text"]
    assert r["label"]["sources"] == []  # no network: the owner's own numbers stay the owner's


def test_the_calculator_runs_no_code(tmp_path):
    result, _ = run({"steps": [use("calculator", {"lit": {"expr": "__import__('os').system('x')"}})]}, tmp_path)
    assert "can't calculate" in [e for e in result.events if e["type"] == "aborted"][0]["reason"]


def test_hebrew_goes_through_the_sandbox():
    r = SubprocessSandbox().run("import json,sys\nprint(json.dumps(json.load(sys.stdin), ensure_ascii=False))\n",
                                '{"city": "חיפה"}', network=False, timeout=20)
    assert r.exit == 0 and "חיפה" in r.stdout


# ------------------------------------------------------------ any website (a ping)


def test_any_website_is_one_declaration():
    s = make_skill("ping", "ping a site", script=ECHO, network=["*", "a.com"])
    assert s.network == ("*",) and "It may reach: ANY website" in s.review_text()


def test_the_review_warns_when_code_uses_the_network_without_declaring_it():
    s = make_skill("ping", "ping a site", script="import urllib.request\n")
    assert "uses the network but declares none" in s.review_text()
    assert "declares none" not in make_skill("ping", "p", script="import urllib.request\n", network=["*"]).review_text()


def test_changing_a_skill_says_so(tmp_path):
    run({"steps": [save(script=ECHO)]}, tmp_path, ScriptedApprover(ONCE))
    _, approver = run({"steps": [save(script=ECHO, network=["*"])]}, tmp_path, ScriptedApprover(REJECT))
    (q,) = approver.requests
    assert "CHANGES the existing skill double: what it may reach (it could reach: nothing" in q.preview
    skills = Skills(tmp_path / "skills")
    assert not skills.approved(skills.load("double"))  # the new permissions were not approved


def test_any_website_with_email_data_is_asked(tmp_path):
    run({"steps": [save(script=ECHO, network=["*"])]}, tmp_path, ScriptedApprover(ONCE))
    plan = {"steps": [*EMAIL_LOOP, {"for_each": "mails", "as": "m", "do": [use(value="m.subject")]}]}
    sandbox = FakeSandbox()
    _, approver = run(plan, tmp_path, ScriptedApprover(REJECT), sandbox)
    (q,) = approver.requests
    assert q.targets == ("*",) and "sends this to ANY website" in q.preview and sandbox.runs == []
    _, approver = run({"steps": [use(value={"lit": {"url": "example.com"}})]}, tmp_path, sandbox=sandbox)
    assert approver.requests == [] and sandbox.runs[0]["network"]  # the owner's own site: just runs


def test_site_check_refuses_private_addresses():
    s = Skills(Path("unused")).load("site-check")
    r = SubprocessSandbox().run(s.script, json.dumps({"url": ["localhost:8080", "127.0.0.1", "169.254.169.254"]}),
                                network=True, timeout=40)
    results = json.loads(r.stdout)["results"]
    assert r.exit == 0 and all(not x["up"] and "private address" in x["error"] for x in results)
