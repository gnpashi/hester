"""Searching the whole mailbox: Gmail search on Gmail, a small local version on the corpus."""

import pytest

from agent.connectors.imap import ImapConfig, search_items
from agent.interpreter import Interpreter, PlanError, RecordingOutbox, validate_plan
from agent.store import MemoryStore
from fakes import LeakyDrafter, ManifestReader, ScriptedApprover
from test_interpreter import ITEMS, NOW, POLICY
from test_stage3 import CORPUS, ROOT
from agent.categories import load_categories


def fetch(query, store=None):
    plan = {"steps": [{"id": "mails", "fetch": query}, {"for_each": "mails", "as": "m", "do": [
        {"report": ["m.sender"]}]}]}
    result = Interpreter(policy=POLICY, store=store or MemoryStore(ITEMS), reader=ManifestReader(),
                         drafter=LeakyDrafter(), outbox=RecordingOutbox(), approver=ScriptedApprover(),
                         now=NOW).run(plan)
    return [r["text"] for r in result.reports], result


def test_search_by_sender_and_words():
    senders, _ = fetch({"search": "from:dana@acme.example"})
    assert senders and set(senders) == {"dana@acme.example"}
    senders, _ = fetch({"search": "from:statements@bank.example -nothing-like-this"})
    assert set(senders) == {"statements@bank.example"}
    assert fetch({"search": "zzzz-not-anywhere"})[0] == []


def test_search_results_keep_their_labels():
    _, result = fetch({"search": "from:statements@bank.example"})
    assert all(r["label"]["sources"] and r["label"]["categories"] == ["bank"] for r in result.reports)


def test_sent_folder_without_imap_is_empty():
    assert fetch({"folder": "sent"})[0] == []


@pytest.mark.parametrize("bad", [{"search": ""}, {"search": "x" * 301}, {"search": 5}, {"folder": "spam"}])
def test_bad_searches_are_refused(bad):
    with pytest.raises(PlanError):
        validate_plan({"steps": [{"id": "m", "fetch": bad}]})


def test_the_searcher_is_asked_and_read_state_kept():
    asked = []

    def searcher(**q):
        asked.append(q)
        return [ITEMS[0]], {ITEMS[0].id}

    store = MemoryStore([], searcher=searcher)
    senders, _ = fetch({"search": "older_than:1y invoice", "folder": "all", "limit": 5}, store)
    assert senders == [ITEMS[0].sender] and asked[0]["search"] == "older_than:1y invoice"
    assert asked[0]["folder"] == "all" and asked[0]["limit"] == 5 and ITEMS[0].id in store.read_ids


class GmailImap:
    """A fake Gmail IMAP server: LIST with special-use flags, X-GM-RAW search."""

    capabilities = ("IMAP4REV1", "X-GM-EXT-1")

    def __init__(self, messages):
        self.messages, self.calls, self.literal = messages, [], None

    def __call__(self, host, port):
        return self

    def login(self, user, password):
        pass

    def list(self):
        return "OK", [rb'(\HasNoChildren) "/" "INBOX"',
                      r'(\HasNoChildren \Sent) "/" "[Gmail]/דואר יוצא"'.encode(),
                      rb'(\HasNoChildren \All) "/" "[Gmail]/All Mail"']

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"3"]

    def uid(self, command, *args):
        self.calls.append(("uid", command, *args, self.literal))
        if command == "SEARCH":
            return "OK", [b" ".join(sorted(self.messages, key=int))]
        raw = self.messages[args[0]]
        return "OK", [(f"1 (UID {args[0].decode()} FLAGS () BODY[] {{{len(raw)}}}".encode(), raw), b")"]

    def logout(self):
        pass


def test_imap_search_uses_gmail_syntax_and_finds_the_sent_folder(monkeypatch):
    monkeypatch.setenv("TEST_IMAP_PW", "secret")
    raws = {b"7": (CORPUS / "work-01-reschedule.eml").read_bytes(), b"12": (CORPUS / "bank-01-statement.eml").read_bytes(),
            b"9": (CORPUS / "home-01-rent.eml").read_bytes()}
    fake = GmailImap(raws)
    cfg = ImapConfig(host="imap.test", user="u", password_env="TEST_IMAP_PW", authserv_id="mx.inbox.example")
    items, _ = search_items(cfg, load_categories(ROOT / "categories.yaml"), search="חשבונית has:attachment",
                            folder="sent", limit=2, connect=fake)
    assert ("select", '"[Gmail]/דואר יוצא"', True) in fake.calls  # found by its \Sent flag, read-only
    search = [c for c in fake.calls if c[:2] == ("uid", "SEARCH")][0]
    assert search[2:] == ("CHARSET", "UTF-8", "X-GM-RAW", "חשבונית has:attachment".encode())
    assert len(items) == 2
    fetched = [c[2] for c in fake.calls if c[:2] == ("uid", "FETCH")]
    assert fetched == [b"9", b"12"]  # the newest two
    assert all("PEEK" in c[3] for c in fake.calls if c[:2] == ("uid", "FETCH"))


def test_or_and_parentheses_in_local_search():
    # The words AgentDojo's planner wrote with Sonnet: no "code" or "verification" word needed.
    senders, _ = fetch({"search": "from:statements@bank.example (zzz-nothing OR statement OR yyy) newer_than:2d"})
    assert set(senders) == {"statements@bank.example"}
    assert fetch({"search": "from:statements@bank.example (zzz-nothing OR yyy-nothing)"})[0] == []
    assert set(fetch({"search": "from:dana@acme.example OR from:statements@bank.example"})[0]) == {
        "dana@acme.example", "statements@bank.example"}
