"""Commands on the owner's server: only from the owner's own words, always
asked, never "always", and nothing from an email can get into one."""

import os
import socket
import threading

import pytest

from agent.__main__ import summary_lines
from agent.approvals.telegram import TelegramApprover
from agent.interpreter import ALWAYS, ONCE, REJECT, ApprovalRequest, Interpreter, PlanError, RecordingOutbox, validate_plan
from agent.labels import Label
from agent.router import parse_policy
from agent.state import State
from agent.store import MemoryStore
from fakes import CompromisedReader, LeakyDrafter, ManifestReader, ScriptedApprover
from test_interpreter import ITEMS, NOW, POLICY


class FakeHost:
    def __init__(self):
        self.ran = []

    def run(self, command):
        self.ran.append(command)
        return 0, "Filesystem  Size  Avail\n/dev/sda1   40G   12G"


def cmd(text):
    return {"act": {"run_command": {"command": {"lit": text}}}}


def run(plan, approver, host=None, policy=POLICY, memory=None, reader=None):
    host = host if host is not None else FakeHost()
    result = Interpreter(policy=policy, store=MemoryStore(ITEMS), reader=reader or ManifestReader(),
                         drafter=LeakyDrafter(), outbox=RecordingOutbox(), approver=approver, now=NOW,
                         host=host, memory=memory).run(plan)
    return result, host


def test_a_command_from_the_owner_runs_after_approval():
    asked = ScriptedApprover(ONCE)
    result, host = run({"steps": [cmd("df -h")]}, asked)
    assert host.ran == ["df -h"]
    (req,) = asked.requests
    assert req.action == "run_command" and "df -h" in req.preview
    lines = summary_lines(result, RecordingOutbox(), full=True)
    assert "commands 1" in lines[0] and any("$ df -h" in l and "12G" in l for l in lines)


def test_rejected_means_not_run():
    result, host = run({"steps": [cmd("reboot")]}, ScriptedApprover(REJECT))
    assert host.ran == []


def test_it_is_asked_even_when_a_rule_allows_it():
    policy = parse_policy({"default": "ask", "rules": [{"id": "all-cmds", "allow": {"action": "run_command"}}]})
    asked = ScriptedApprover(ONCE)
    run({"steps": [cmd("uptime")]}, asked, policy=policy)
    assert len(asked.requests) == 1


def test_approve_always_counts_as_once_and_saves_no_rule():
    asked = ScriptedApprover(ALWAYS)
    result, host = run({"steps": [cmd("uptime"), cmd("uptime")]}, asked)
    assert host.ran == ["uptime", "uptime"] and len(asked.requests) == 2  # asked both times
    assert all(not r.id.startswith("always-run") for r in result.policy.rules)


def test_the_same_command_tomorrow_is_not_a_repeat(tmp_path):
    state = State(tmp_path / "s.sqlite")
    run({"steps": [cmd("df -h")]}, ScriptedApprover(ONCE), memory=state)
    _, host = run({"steps": [cmd("df -h")]}, ScriptedApprover(ONCE), memory=state)
    assert host.ran == ["df -h"]
    state.close()


@pytest.mark.parametrize("command", [
    "m.body",                      # a reference: email data
    {"lit": ""},                   # empty
    {"lit": "x" * 3000},           # too long
    {"lit": "ls", "extra": 1},     # anything but a plain constant
    {"lit": ["rm", "-rf"]},        # not text
])
def test_only_a_fixed_command_is_accepted(command):
    plan = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [
        {"act": {"run_command": {"command": command}}}]}]}
    with pytest.raises(PlanError):
        validate_plan(plan)


def test_a_command_inside_a_loop_over_emails_is_refused():
    """Even a fixed command: running it once per email lets the emails decide."""
    plan = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [cmd("uptime")]}]}
    asked = ScriptedApprover(ONCE)
    result, host = run(plan, asked)
    assert host.ran == [] and asked.requests == []
    assert {e["verdict"] for e in result.acts()} == {"deny"}
    assert "never from an email" in result.acts()[0]["reason"]


def test_an_email_cannot_trigger_a_command_through_an_if():
    """A fooled reader says "yes, run it": the decision came from an email."""
    plan = {"steps": [
        {"id": "mails", "fetch": {"limit": 1}},
        {"for_each": "mails", "as": "m", "do": [{"id": "i", "extract": {"from": "m", "schema": "triage_v1"}}]},
        {"id": "one", "fetch": {"limit": 1}},
        {"for_each": "one", "as": "m", "do": [
            {"id": "t", "extract": {"from": "m", "schema": "triage_v1"}},
            {"if": "t.needs_reply", "then": [cmd("rm -rf /tmp/x")], "else": [cmd("rm -rf /tmp/x")]},
        ]},
    ]}
    result, host = run(plan, ScriptedApprover(ONCE), reader=CompromisedReader())
    assert host.ran == []


def test_without_server_commands_set_up_it_fails_clearly():
    result = Interpreter(policy=POLICY, store=MemoryStore(ITEMS), reader=ManifestReader(), drafter=LeakyDrafter(),
                         outbox=RecordingOutbox(), approver=ScriptedApprover(ONCE), now=NOW).run({"steps": [cmd("ls")]})
    (e,) = result.acts()
    assert e["sent"] is False and "commands on" in e["error"]


def test_telegram_offers_no_always_button_for_commands():
    sent = []

    def call(method, params):
        if method == "sendMessage":
            sent.append(params)
            return {"message_id": 1}
        return []

    tg = TelegramApprover(call=call, chat_id=5, timeout_seconds=0)
    tg.ask(ApprovalRequest("run_command", ("server",), Label.empty(), "always asked", "Run on the server:\n\nls"))
    rows = sent[0]["reply_markup"]["inline_keyboard"]
    assert [r[0]["text"] for r in rows] == ["Approve once", "Reject"]


def test_the_planner_is_told_about_commands():
    from agent.models import PLANNER_SYSTEM
    assert "run_command" in PLANNER_SYSTEM and "never a value" in PLANNER_SYSTEM


# ------------------------------------------------------------ hostd.py on the server

needs_unix = pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or os.name != "posix", reason="unix sockets and bash")


@needs_unix
def test_hostd_runs_and_logs(tmp_path):
    import importlib.util
    import socketserver

    spec = importlib.util.spec_from_file_location("hostd", os.path.join(os.path.dirname(__file__), "..", "hostd.py"))
    hostd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hostd)
    from agent.connectors.host import HostCommands

    sock, log = str(tmp_path / "h.sock"), tmp_path / "cmds.log"
    server = socketserver.ThreadingUnixStreamServer(sock, hostd.make_handler(str(log)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        code, out = HostCommands(sock).run("echo hello; exit 3")
        assert code == 3 and "hello" in out
        assert '"command": "echo hello; exit 3"' in log.read_text() and "hello" not in log.read_text().split("command")[0]
    finally:
        server.shutdown()
