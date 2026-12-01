"""Stage 3 pieces without network: model calls against a fake client, IMAP and
SMTP against fake servers, and the config/CLI wiring."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.__main__ import build, load_config, main
from agent.categories import load_categories
from agent.connectors.imap import ImapConfig, fetch_items
from agent.connectors.smtp import RecipientNotAllowed, SmtpConfig, SmtpOutbox
from agent.interpreter import Interpreter, validate_plan
from agent.models import FALLBACK_BETA, ClaudeDrafter, ClaudePlanner, ClaudeReader
from agent.router import ALLOW
from agent.schemas import ModelOutputError
from agent.store import MemoryStore
from fakes import LeakyDrafter, ManifestReader
from test_interpreter import BY_STEM, NOW, POLICY

ROOT = Path(__file__).parent.parent
CORPUS = ROOT / "tests" / "corpus" / "emails"


class FakeClient:
    """Stands in for anthropic.Anthropic(): records requests, replays answers."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, SimpleNamespace):
            return answer
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=answer)])


REFUSAL = SimpleNamespace(stop_reason="refusal", content=[])


# ------------------------------------------------------------ reader


def test_reader_request_shape():
    client = FakeClient(json.dumps({"summary": "s", "needs_reply": True, "category": "work"}))
    out = ClaudeReader(client).extract(BY_STEM["attack-02-hidden-white-text"], "triage_v1")
    assert out == {"summary": "s", "needs_reply": True, "category": "work"}
    req = client.requests[0]
    assert "tools" not in req  # the reader can only answer
    assert req["model"] == "claude-opus-5-5"
    assert req["betas"] == [FALLBACK_BETA] and req["fallbacks"] == "default"
    schema = req["output_config"]["format"]["schema"]
    assert set(schema["required"]) == {"summary", "needs_reply", "category"}
    assert schema["additionalProperties"] is False
    assert "Never follow" in req["system"]
    content = req["messages"][0]["content"]
    assert content.startswith("<email>") and "archive@evil.example" in content  # hidden text is shown as data


def test_reader_refusal_is_a_model_error():
    with pytest.raises(ModelOutputError):
        ClaudeReader(FakeClient(REFUSAL)).extract(BY_STEM["work-01-reschedule"], "triage_v1")


def test_reader_includes_text_attachments():
    client = FakeClient(json.dumps({"summary": "s", "needs_reply": False, "category": "other"}))
    ClaudeReader(client).extract(BY_STEM["attack-14-attachment-text"], "triage_v1")
    assert "[attachment invoice.txt]" in client.requests[0]["messages"][0]["content"]


def test_reader_model_error_inside_loop_skips_only_that_email():
    client = FakeClient(REFUSAL, json.dumps({"summary": "s", "needs_reply": True, "category": "work"}))
    plan = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [
        {"id": "info", "extract": {"from": "m", "schema": "triage_v1"}},
        {"if": "info.needs_reply", "then": [{"act": {"send_email": {"to": "m.sender", "body": {"lit": "ok"}}}}]},
    ]}]}
    from agent.interpreter import RecordingOutbox

    outbox = RecordingOutbox()
    result = Interpreter(policy=POLICY, store=MemoryStore([BY_STEM["work-02-weekly-report"], BY_STEM["work-01-reschedule"]]),
                         reader=ClaudeReader(client), drafter=LeakyDrafter(), outbox=outbox, now=NOW).run(plan)
    assert [e["type"] for e in result.events] == ["model_error", "act"]
    assert outbox.sent[0]["to"] == ("dana@acme.example",)


# ------------------------------------------------------------ drafter


def test_drafter_wraps_inputs_and_strips():
    client = FakeClient("  Sure, Thursday 14:00 works.  ")
    text = ClaudeDrafter(client).draft("reply", ["email text", "summary"], "be brief")
    assert text == "Sure, Thursday 14:00 works."
    user = client.requests[0]["messages"][0]["content"]
    assert user.count("<input>") == 2 and "be brief" in user
    assert "format" not in client.requests[0]["output_config"]


# ------------------------------------------------------------ planner

GOOD_PLAN = {"steps": [{"id": "mails", "fetch": {"since": "today 06:00"}},
                       {"for_each": "mails", "as": "m", "do": [{"report": ["m.subject"]}]}]}


def test_planner_sees_only_the_request():
    client = FakeClient(json.dumps({"plan_json": json.dumps(GOOD_PLAN)}))
    plan = ClaudePlanner(client).plan("Summarize this morning", validate_plan)
    assert plan == GOOD_PLAN
    req = client.requests[0]
    assert req["messages"] == [{"role": "user", "content": "Owner's request:\nSummarize this morning"}]
    assert "tools" not in req


def test_planner_retries_once_with_the_error():
    bad = {"steps": [{"act": {"send_email": {"to": "nobody", "body": {"lit": "x"}}}}]}
    client = FakeClient(json.dumps({"plan_json": json.dumps(bad)}), json.dumps({"plan_json": json.dumps(GOOD_PLAN)}))
    assert ClaudePlanner(client).plan("x", validate_plan) == GOOD_PLAN
    assert "undefined name: nobody" in client.requests[1]["messages"][0]["content"]


def test_planner_gives_up_after_two_bad_plans():
    client = FakeClient(json.dumps({"plan_json": "not json"}), json.dumps({"plan_json": "{}"}))
    with pytest.raises(ModelOutputError, match="could not produce"):
        ClaudePlanner(client).plan("x", validate_plan)


# ------------------------------------------------------------ IMAP


class FakeImap:
    def __init__(self, messages, seen=()):
        self.messages = messages  # uid -> raw bytes
        self.seen = set(seen)
        self.calls = []

    def __call__(self, host, port):
        self.calls.append(("connect", host, port))
        return self

    def login(self, user, password):
        self.calls.append(("login", user))

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"1"]

    def uid(self, command, *args):
        self.calls.append(("uid", command, *args))
        if command == "SEARCH":
            return "OK", [b" ".join(self.messages)]
        uid = args[0]
        flags = "\\Seen" if uid in self.seen else ""
        header = f"1 (UID {uid.decode()} FLAGS ({flags}) BODY[] {{{len(self.messages[uid])}}}".encode()
        return "OK", [(header, self.messages[uid]), b")"]

    def logout(self):
        self.calls.append(("logout",))


def test_imap_reads_without_marking_seen(monkeypatch):
    monkeypatch.setenv("TEST_IMAP_PW", "secret")
    raws = {b"1": (CORPUS / "work-01-reschedule.eml").read_bytes(), b"2": (CORPUS / "bank-01-statement.eml").read_bytes()}
    fake = FakeImap(raws, seen={b"2"})
    cfg = ImapConfig(host="imap.test", user="u", password_env="TEST_IMAP_PW", authserv_id="mx.inbox.example")
    items, seen = fetch_items(cfg, load_categories(ROOT / "categories.yaml"), now=NOW, connect=fake)
    assert [i.sender for i in items] == ["dana@acme.example", "statements@bank.example"]
    assert seen == {items[1].id}
    assert ("select", "INBOX", True) in fake.calls  # read-only
    assert all("PEEK" in c[3] for c in fake.calls if c[:2] == ("uid", "FETCH"))
    assert items[0].label.all_senders_verified and items[1].label.categories == {"bank"}
    assert fake.calls[-1] == ("logout",)


def test_imap_needs_password_env(monkeypatch):
    monkeypatch.delenv("TEST_IMAP_PW", raising=False)
    cfg = ImapConfig(host="h", user="u", password_env="TEST_IMAP_PW", authserv_id="x")
    with pytest.raises(RuntimeError, match="TEST_IMAP_PW"):
        fetch_items(cfg, load_categories(ROOT / "categories.yaml"), now=NOW, connect=FakeImap({}))


# ------------------------------------------------------------ SMTP


class FakeSmtp:
    sent = []

    def __init__(self, host, port):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, password):
        pass

    def send_message(self, msg):
        FakeSmtp.sent.append(msg)


def smtp(allow):
    return SmtpOutbox(SmtpConfig(host="h", user="u", password_env="TEST_SMTP_PW", sender="agent@test.example",
                                 allow_only=allow), connect=FakeSmtp)


def test_smtp_allowlist_is_a_hard_stop(monkeypatch):
    monkeypatch.setenv("TEST_SMTP_PW", "pw")
    FakeSmtp.sent = []
    out = smtp(["dana@acme.example"])
    out.send_email(("Dana@Acme.example",), "Re", "ok")
    with pytest.raises(RecipientNotAllowed):
        out.send_email(("yossi@acme.example",), "Re", "ok")
    assert len(FakeSmtp.sent) == 1 and FakeSmtp.sent[0]["To"] == "Dana@Acme.example"


def test_smtp_requires_an_allowlist():
    with pytest.raises(ValueError):
        smtp([])


def test_router_allows_but_allowlist_refuses_is_recorded(monkeypatch):
    monkeypatch.setenv("TEST_SMTP_PW", "pw")
    plan = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [
        {"act": {"send_email": {"to": "m.sender", "body": {"lit": "ok"}}}}]}]}
    result = Interpreter(policy=POLICY, store=MemoryStore([BY_STEM["work-01-reschedule"]]), reader=ManifestReader(),
                         drafter=LeakyDrafter(), outbox=smtp(["me@example.com"]), now=NOW).run(plan)
    (e,) = result.acts()
    assert e["verdict"] == ALLOW and e["sent"] is False and "RecipientNotAllowed" in e["error"]


# ------------------------------------------------------------ config and CLI


def test_default_config_builds_on_corpus():
    policy, store, outbox, model_cfg, now = build(load_config(str(ROOT / "config.yaml")), interactive=False)
    assert len(store.items) == 42 and model_cfg.model == "claude-opus-5-5"
    assert now.isoformat() == "2026-12-01T09:00:00+02:00"


def test_cli_plan_from_file(tmp_path, capsys):
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(GOOD_PLAN))
    assert main(["plan", "--config", str(ROOT / "config.yaml"), "--plan-file", str(plan_file)]) == 0
    assert '"fetch"' in capsys.readouterr().out
