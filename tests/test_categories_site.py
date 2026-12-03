"""Mail categories: nothing sorted at the start, sorted only by the owner, on the website."""

import re
from datetime import timedelta

import pytest

from agent.categories import load_categories, put, read_raw, sender_key
from agent.connectors.eml import Item
from agent.labels import Label, Origin
from tests.test_web import NOW, home, set_up  # noqa: F401  (home is a fixture)


def item(sender, subject, cats=(), verified=True):
    o = Origin(f"email:<{subject}@x>", sender, verified, frozenset(cats))
    return Item(o.source, sender, sender.split("@")[0].title(), subject, NOW - timedelta(days=1),
                "body", (), (), (), (), {}, Label.of(o))


MAILBOX = [item("alerts@bank.co.il", "Your balance"), item("alerts@bank.co.il", "Card charge"),
           item("dana@gmail.com", "Dinner?"), item("boss@acme.co", "Report", cats={"work"}),
           item("x@phish.example", "Verify now", verified=False)]


@pytest.fixture
def b(home, monkeypatch):  # noqa: F811
    browser = set_up(home)
    fake = lambda **q: list(MAILBOX)  # noqa: E731
    monkeypatch.setattr(home, "_mail_search", fake)
    home.gate.mail_search = fake
    return browser


def test_a_new_install_has_categories_but_nobody_in_them(b, home):  # noqa: F811
    m = load_categories(home.categories_path())
    assert {"bank", "medical", "work", "shopping"} <= set(m.names())
    assert m.domains == {} and m.addresses == {}


def test_mail_from_unsorted_senders_goes_to_no_app(b, home):  # noqa: F811
    b.post("/apps", {"name": "hermes"})
    b.post("/apps/hermes", {"mail": "all"})
    got = home.gate.call("hermes", "mail_search", {})
    assert [i["from_address"] for i in got["items"]] == ["boss@acme.co"] and got["withheld"] == 4


def test_the_page_lists_unsorted_senders_and_sorts_them(b, home):  # noqa: F811
    _, body, _ = b.get("/categories")
    assert "alerts@bank.co.il" in body and re.search(r"2\s+messages", body)
    assert "boss@acme.co" not in body.split("<h2>Categories")[0]  # already sorted
    assert "all of bank.co.il" in body
    assert "all of gmail.com" not in body  # shared domain: by address only
    assert "not verified" in body

    status, _, extra = b.post("/categories", {"do": "put", "value": "alerts@bank.co.il", "scope": "domain",
                                              "category": "bank"})
    assert status == 303 and "bank.co.il%20is%20in%20bank" in extra["Location"]
    b.post("/categories", {"do": "put", "value": "dana@gmail.com", "scope": "domain", "category": "personal"})
    m = load_categories(home.categories_path())
    assert m.categorize("alerts@bank.co.il") == {"bank"} and m.categorize("other@mail.bank.co.il") == {"bank"}
    assert m.categorize("dana@gmail.com") == {"personal"}  # the address, not all of gmail
    assert m.categorize("someone@gmail.com") == frozenset()


def test_editing_categories(b, home):  # noqa: F811
    b.post("/categories", {"do": "add", "name": "school"})
    b.post("/categories", {"do": "put", "category": "school", "value": "kita.example.org"})
    # moving a sender takes it out of the other category
    b.post("/categories", {"do": "put", "category": "work", "value": "kita.example.org"})
    data = read_raw(home.categories_path())
    assert data["school"]["domains"] == [] and data["work"]["domains"] == ["kita.example.org"]
    b.post("/categories", {"do": "out", "category": "work", "value": "kita.example.org"})
    assert read_raw(home.categories_path())["work"]["domains"] == []
    b.post("/categories", {"do": "remove", "category": "school"})
    assert "school" not in read_raw(home.categories_path())

    _, body, _ = b.post("/categories", {"do": "remove", "category": "bank"})
    assert "can&#x27;t be removed" in body and "bank" in read_raw(home.categories_path())
    for bad in ("gmail.com", "com", "not a domain", "a@b"):
        _, body, _ = b.post("/categories", {"do": "put", "category": "work", "value": bad})
        assert 'class="warn"' in body
    _, body, _ = b.post("/categories", {"do": "add", "name": "uncategorized"})
    assert 'class="warn"' in body


def test_categories_change_only_from_the_site(b, home):  # noqa: F811
    _, _, _ = b.post("/categories", {"do": "put", "category": "work", "value": "acme.co"}, csrf=False)
    assert read_raw(home.categories_path())["work"]["domains"] == []
    from agent.mcp import TOOLS
    assert not any("categor" in t["name"] for t in TOOLS)


def test_a_mailbox_that_cant_be_read_still_shows_the_page(b, home, monkeypatch):  # noqa: F811
    def broken(**q):
        raise OSError("no network")
    monkeypatch.setattr(home, "_mail_search", broken)
    status, body, _ = b.get("/categories")
    assert status == 200 and "read the mailbox (OSError)" in body.replace("Couldn&#x27;t ", "")


def test_sender_keys():
    assert sender_key("Bank.co.il") == ("domains", "bank.co.il")
    assert sender_key("@bank.co.il") == ("domains", "bank.co.il")
    assert sender_key("Dana@Gmail.com") == ("addresses", "dana@gmail.com")
    data = {"a": {"domains": [], "addresses": []}}
    with pytest.raises(ValueError):
        put(data, "nope", "x.com")
    assert not re.search("x", str(data["a"]))


def test_the_mailbox_is_read_once_and_sorting_shows_at_once(b, home, monkeypatch):  # noqa: F811
    calls = []

    def counting(**q):
        calls.append(q)
        return list(MAILBOX)
    monkeypatch.setattr(home, "_mail_search", counting)
    home._senders = None
    _, body, _ = b.get("/categories")
    assert len(calls) == 1 and calls[0]["headers_only"] is True  # who wrote: headers only
    assert "dana@gmail.com" in body.split("<h2>Categories")[0] and "Check again" in body
    b.post("/categories", {"do": "put", "category": "personal", "value": "dana@gmail.com"})
    _, body, _ = b.get("/categories")
    b.get("/")
    assert len(calls) == 1  # not read again: the list is filtered by the categories file
    assert "dana@gmail.com" not in body.split("<h2>Categories")[0]
    b.get("/categories", {"fresh": ["1"]})
    assert len(calls) == 2  # "Check again" reads it again
