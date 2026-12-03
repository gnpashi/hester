"""Searching the whole mailbox: Gmail search on Gmail, a small local version on the corpus."""

import re
from pathlib import Path

from agent.categories import load_categories
from agent.connectors.eml import load_folder
from agent.connectors.imap import ImapConfig, search_items
from agent.store import MemoryStore

ROOT = Path(__file__).parent.parent
CORPUS = ROOT / "tests" / "corpus" / "emails"
ITEMS = load_folder(CORPUS, authserv_id="mx.inbox.example", categories=load_categories(ROOT / "tests" / "categories.yaml"))


def fetch(query, store=None):
    items = (store or MemoryStore(ITEMS)).query(**query)
    return [i.sender for i in items], items


def test_search_by_sender_and_words():
    senders, _ = fetch({"search": "from:dana@acme.example"})
    assert senders and set(senders) == {"dana@acme.example"}
    senders, _ = fetch({"search": "from:statements@bank.example -nothing-like-this"})
    assert set(senders) == {"statements@bank.example"}
    assert fetch({"search": "zzzz-not-anywhere"})[0] == []


def test_search_results_keep_their_labels():
    _, items = fetch({"search": "from:statements@bank.example"})
    assert items and all(i.label.origins and i.label.categories == frozenset({"bank"}) for i in items)


def test_sent_folder_without_imap_is_empty():
    assert fetch({"folder": "sent"})[0] == []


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
        out = []
        for n, uid in enumerate(args[0].split(b","), 1):  # one request for all of them
            raw = self.messages[uid]
            if "HEADER" in args[1]:
                raw = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0] + b"\r\n\r\n"
            out += [(f"{n} (UID {uid.decode()} FLAGS (\\Seen) BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        return "OK", out

    def logout(self):
        pass


def test_imap_search_uses_gmail_syntax_and_finds_the_sent_folder(monkeypatch):
    monkeypatch.setenv("TEST_IMAP_PW", "secret")
    raws = {b"7": (CORPUS / "work-01-reschedule.eml").read_bytes(), b"12": (CORPUS / "bank-01-statement.eml").read_bytes(),
            b"9": (CORPUS / "home-01-rent.eml").read_bytes()}
    fake = GmailImap(raws)
    cfg = ImapConfig(host="imap.test", user="u", password_env="TEST_IMAP_PW", authserv_id="mx.inbox.example")
    items, _ = search_items(cfg, load_categories(ROOT / "tests" / "categories.yaml"), search="חשבונית has:attachment",
                            folder="sent", limit=2, connect=fake)
    assert ("select", '"[Gmail]/דואר יוצא"', True) in fake.calls  # found by its \Sent flag, read-only
    search = [c for c in fake.calls if c[:2] == ("uid", "SEARCH")][0]
    assert search[2:] == ("CHARSET", "UTF-8", "X-GM-RAW", "חשבונית has:attachment".encode())
    assert len(items) == 2
    fetched = [c[2] for c in fake.calls if c[:2] == ("uid", "FETCH")]
    assert fetched == [b"9,12"]  # the newest two, in one request
    assert all("PEEK" in c[3] for c in fake.calls if c[:2] == ("uid", "FETCH"))


def test_headers_only_lists_who_wrote_without_the_bodies(monkeypatch):
    monkeypatch.setenv("TEST_IMAP_PW", "secret")
    raws = {b"7": (CORPUS / "work-01-reschedule.eml").read_bytes(), b"12": (CORPUS / "bank-01-statement.eml").read_bytes()}
    fake = GmailImap(raws)
    cfg = ImapConfig(host="imap.test", user="u", password_env="TEST_IMAP_PW", authserv_id="mx.inbox.example")
    items, seen = search_items(cfg, load_categories(ROOT / "tests" / "categories.yaml"), limit=10,
                               headers_only=True, connect=fake)
    (call,) = [c for c in fake.calls if c[:2] == ("uid", "FETCH")]
    assert call[2] == b"7,12" and "BODY.PEEK[HEADER]" in call[3]
    full = {i.id: i for i in ITEMS}
    assert len(items) == 2
    for it in items:  # the same sender, check and category as from the whole message, but no body
        assert it.sender == full[it.id].sender and it.subject == full[it.id].subject
        assert it.label == full[it.id].label and not it.body.strip()
    assert len(seen) == 2  # flags read from the one answer


def test_or_and_parentheses_in_local_search():
    senders, _ = fetch({"search": "from:statements@bank.example (zzz-nothing OR statement OR yyy) newer_than:2d"})
    assert set(senders) == {"statements@bank.example"}
    assert fetch({"search": "from:statements@bank.example (zzz-nothing OR yyy-nothing)"})[0] == []
    assert set(fetch({"search": "from:dana@acme.example OR from:statements@bank.example"})[0]) == {
        "dana@acme.example", "statements@bank.example"}
