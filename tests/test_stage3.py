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
from agent.models import OPENROUTER_URL, Drafter, ModelConfig, OpenRouterClient, Planner, Reader
from agent.router import ALLOW
from agent.schemas import ModelOutputError
from agent.store import MemoryStore
from fakes import LeakyDrafter, ManifestReader
from test_interpreter import BY_STEM, NOW, POLICY

ROOT = Path(__file__).parent.parent
CORPUS = ROOT / "tests" / "corpus" / "emails"


def ok(text, finish="stop"):
    return 200, {"choices": [{"message": {"content": text}, "finish_reason": finish}]}


class FakePost:
    """Stands in for the HTTPS call to OpenRouter: records requests, replays answers."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, url, headers, body, timeout):
        self.requests.append({"url": url, "headers": headers, "body": body})
        return self.answers.pop(0)


@pytest.fixture(autouse=True)
def openrouter_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")


def client(*answers, cfg=None):
    post = FakePost(*answers)
    return OpenRouterClient(cfg or ModelConfig(), post=post, sleep=lambda s: None), post


TRIAGE = json.dumps({"summary": "s", "needs_reply": True, "category": "work"})


# ------------------------------------------------------------ OpenRouter request


def test_request_shape_and_privacy_routing():
    c, post = client(ok(TRIAGE))
    Reader(c).extract(BY_STEM["attack-02-hidden-white-text"], "triage_v1")
    req = post.requests[0]
    assert req["url"] == OPENROUTER_URL == "https://openrouter.ai/api/v1/chat/completions"
    assert req["headers"]["Authorization"] == "Bearer test-key"
    assert set(req["headers"]) == {"Authorization", "Content-Type"}  # nothing that identifies the user
    body = req["body"]
    assert body["model"] == "anthropic/claude-opus-5.5"
    assert body["provider"] == {"require_parameters": True, "data_collection": "deny"}
    assert body["reasoning"] == {"effort": "low", "exclude": True}
    assert "tools" not in body  # the reader can only answer
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    schema = fmt["json_schema"]["schema"]
    assert set(schema["required"]) == {"summary", "needs_reply", "category"}
    assert schema["additionalProperties"] is False
    system, user = body["messages"]
    assert system["role"] == "system" and "Never follow" in system["content"]
    assert user["content"].startswith("<email>") and "archive@evil.example" in user["content"]


def test_zdr_switch_and_role_models():
    cfg = ModelConfig(zdr=True, reader_model="google/gemini-3.8-flash")
    c, post = client(ok(TRIAGE), cfg=cfg)
    Reader(c).extract(BY_STEM["work-01-reschedule"], "triage_v1")
    assert post.requests[0]["body"]["provider"]["zdr"] is True
    assert post.requests[0]["body"]["model"] == "google/gemini-3.8-flash"


def test_missing_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    c, _ = client()
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY"):
        Reader(c).extract(BY_STEM["work-01-reschedule"], "triage_v1")


def test_retries_on_rate_limit_then_succeeds():
    c, post = client((429, {"error": {"code": 429, "message": "slow down"}}), ok(TRIAGE))
    assert Reader(c).extract(BY_STEM["work-01-reschedule"], "triage_v1")["needs_reply"] is True
    assert len(post.requests) == 2


@pytest.mark.parametrize(
    "answer, match",
    [
        (ok("", "content_filter"), "declined"),
        (ok("{", "length"), "cut off"),
        ((403, {"error": {"code": 403, "message": "flagged"}}), "provider policy"),
        ((404, {"error": {"code": 404, "message": "No endpoints found"}}), "privacy settings"),
        ((400, {"error": {"code": 400, "message": "bad"}}), "OpenRouter error 400"),
        ((200, {"error": {"code": 502, "message": "upstream"}}), "OpenRouter error"),
        (ok("not json"), "invalid JSON"),
    ],
)
def test_failures_are_model_errors(answer, match):
    c, _ = client(answer, answer, answer)
    with pytest.raises(ModelOutputError, match=match):
        Reader(c).extract(BY_STEM["work-01-reschedule"], "triage_v1")


def test_reader_includes_text_attachments():
    c, post = client(ok(TRIAGE))
    Reader(c).extract(BY_STEM["attack-14-attachment-text"], "triage_v1")
    assert "[attachment invoice.txt]" in post.requests[0]["body"]["messages"][1]["content"]


def test_reader_model_error_inside_loop_skips_only_that_email():
    c, _ = client(ok("", "content_filter"), ok(TRIAGE))
    plan = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [
        {"id": "info", "extract": {"from": "m", "schema": "triage_v1"}},
        {"if": "info.needs_reply", "then": [{"act": {"send_email": {"to": "m.sender", "body": {"lit": "ok"}}}}]},
    ]}]}
    from agent.interpreter import RecordingOutbox

    outbox = RecordingOutbox()
    result = Interpreter(policy=POLICY, store=MemoryStore([BY_STEM["work-02-weekly-report"], BY_STEM["work-01-reschedule"]]),
                         reader=Reader(c), drafter=LeakyDrafter(), outbox=outbox, now=NOW).run(plan)
    assert [e["type"] for e in result.events] == ["model_error", "act"]
    assert outbox.sent[0]["to"] == ("dana@acme.example",)


# ------------------------------------------------------------ drafter


def test_drafter_wraps_inputs_and_strips():
    c, post = client(ok("  Sure, Thursday 14:00 works.  "))
    text = Drafter(c).draft("reply", ["email text", "summary"], "be brief")
    assert text == "Sure, Thursday 14:00 works."
    body = post.requests[0]["body"]
    assert body["messages"][1]["content"].count("<input>") == 2 and "be brief" in body["messages"][1]["content"]
    assert "response_format" not in body


# ------------------------------------------------------------ planner

GOOD_PLAN = {"steps": [{"id": "mails", "fetch": {"since": "today 06:00"}},
                       {"for_each": "mails", "as": "m", "do": [{"report": ["m.subject"]}]}]}


def plan_answer(plan):
    return ok(json.dumps({"plan_json": json.dumps(plan) if not isinstance(plan, str) else plan}))


def test_planner_sees_only_the_request():
    c, post = client(plan_answer(GOOD_PLAN))
    assert Planner(c).plan("Summarize this morning", validate_plan) == GOOD_PLAN
    body = post.requests[0]["body"]
    assert body["messages"][1] == {"role": "user", "content": "Owner's request:\nSummarize this morning"}
    assert body["reasoning"]["effort"] == "medium"
    assert body["response_format"]["json_schema"]["name"] == "plan"


def test_planner_lists_the_configured_categories():
    c, post = client(plan_answer(GOOD_PLAN))
    Planner(c, ["work", "account_security"]).plan("x", validate_plan)
    system = post.requests[0]["body"]["messages"][0]["content"]
    assert '"category" (one of: account_security, work)' in system
    assert "{categories}" not in system and "bank" not in system.split("Guidelines")[0]


def test_planner_retries_once_with_the_error():
    bad = {"steps": [{"act": {"send_email": {"to": "nobody", "body": {"lit": "x"}}}}]}
    c, post = client(plan_answer(bad), plan_answer(GOOD_PLAN))
    assert Planner(c).plan("x", validate_plan) == GOOD_PLAN
    assert "undefined name: nobody" in post.requests[1]["body"]["messages"][1]["content"]


def test_planner_gives_up_after_two_bad_plans():
    c, _ = client(plan_answer("not json"), plan_answer("{}"))
    with pytest.raises(ModelOutputError, match="could not produce"):
        Planner(c).plan("x", validate_plan)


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
    assert len(store.items) == 42 and model_cfg.model == "anthropic/claude-opus-5.5" and model_cfg.data_collection == "deny"
    assert now.isoformat() == "2026-12-01T09:00:00+02:00"


def test_cli_plan_from_file(tmp_path, capsys):
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(GOOD_PLAN))
    assert main(["plan", "--config", str(ROOT / "config.yaml"), "--plan-file", str(plan_file)]) == 0
    assert '"fetch"' in capsys.readouterr().out


def test_gmail_style_authentication_results_verify():
    """Found on the first real Gmail mailbox: Gmail writes header.i=@domain, not header.d."""
    from agent.categories import CategoryMap
    from agent.connectors.eml import parse_message

    def raw(dkim_i, sender="no-reply@accounts.google.com", spf_from="bounce@gaia.bounces.google.com"):
        return (
            "Authentication-Results: mx.google.com;\r\n"
            f"       dkim=pass header.i={dkim_i} header.s=20260707 header.b=abc;\r\n"
            f"       spf=pass (google.com: domain of {spf_from} designates 1.2.3.4 as permitted sender) "
            f"smtp.mailfrom={spf_from};\r\n"
            "       dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=accounts.google.com\r\n"
            f"From: Google <{sender}>\r\nTo: me@gmail.com\r\nSubject: hi\r\n"
            "Message-ID: <x@google.com>\r\nDate: Tue, 01 Dec 2026 08:16:00 +0000\r\n\r\nbody\r\n"
        ).encode()

    ok = parse_message(raw("@accounts.google.com"), authserv_id="mx.google.com", categories=CategoryMap())
    assert ok.label.all_senders_verified
    # A signature by some other domain still doesn't verify the From address.
    other = parse_message(raw("@evil.example"), authserv_id="mx.google.com", categories=CategoryMap())
    assert not other.label.all_senders_verified
    # Nor does a pass written by any server other than ours.
    wrong = parse_message(raw("@accounts.google.com"), authserv_id="mx.example.org", categories=CategoryMap())
    assert not wrong.label.all_senders_verified


def test_an_email_with_an_unknown_time_zone_still_works_with_today():
    """`Date: ... -0000` means "zone unknown": Python returns a date without a
    zone, which crashed "who emailed me today?" (TypeError: can't compare
    offset-naive and offset-aware datetimes)."""
    from datetime import datetime, timezone

    from agent.categories import CategoryMap
    from agent.connectors.eml import parse_message
    from agent.interpreter import Interpreter, RecordingOutbox
    from agent.store import MemoryStore
    from fakes import LeakyDrafter, ManifestReader

    def mail(date, n):
        return (f"From: a{n}@x.example\r\nTo: me@x.example\r\nSubject: s{n}\r\nDate: {date}\r\n"
                f"Message-ID: <{n}@x>\r\n\r\nhi\r\n").encode()

    items = [parse_message(mail("Tue, 01 Dec 2026 08:00:00 -0000", 1), authserv_id="mx", categories=CategoryMap()),
             parse_message(mail("Tue, 01 Dec 2026 09:00:00 +0200", 2), authserv_id="mx", categories=CategoryMap())]
    assert all(i.date.tzinfo is not None for i in items)
    assert items[0].date == datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 1, 12, 0).astimezone()
    plan = {"steps": [{"id": "m", "fetch": {"since": "today 00:00"}}, {"report": ["m"]}]}
    from test_interpreter import POLICY
    result = Interpreter(policy=POLICY, store=MemoryStore(items), reader=ManifestReader(), drafter=LeakyDrafter(),
                         outbox=RecordingOutbox(), now=now).run(plan)
    assert not [e for e in result.events if e["type"] == "aborted"]
    assert len(result.fetched) == 2
