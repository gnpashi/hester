"""The home page: a checklist until Hester is set up, then what needs the owner and what apps got today."""

import re

from agent.categories import put, read_raw, write_raw
from agent.labels import Label
from tests.test_web import NOW, home, set_up  # noqa: F401  (home is a fixture)


def steps(body):
    """The checklist's steps that still have a button."""
    return re.findall(r'<a class="btn go" href="[^"]*">([^<]+)</a>', body)


def test_a_new_site_shows_what_is_left_to_do(home):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.get("/")
    assert "Welcome to Hester" in body and "1 of\n" in body.replace("                ", "")
    assert steps(body) == ["Set it", "Connect", "Sort"]  # the mailbox is done


def test_the_checklist_goes_when_everything_is_done(home):  # noqa: F811
    b = set_up(home)
    home.access.set_password("correct horse battery")
    b.post("/apps", {"name": "hermes"})
    _, body, _ = b.get("/")
    assert steps(body) == ["Connect", "Sort"] and "not connected yet" in body
    home.gate.call("hermes", "find", {"collection": "contacts"})  # it connected
    data = read_raw(home.categories_path())
    put(data, "work", "acme.co.il")
    write_raw(home.categories_path(), data)
    _, body, _ = b.get("/")
    assert "Welcome to Hester" not in body and "Your data, your rules" in body
    assert "not connected yet" not in body


def test_unsorted_senders_need_you(home, monkeypatch):  # noqa: F811
    b = set_up(home)
    monkeypatch.setattr(home, "recent_senders", lambda days=30: [{"address": f"a{i}@x.co.il"} for i in range(3)])
    _, body, _ = b.get("/")
    assert "<b>3 senders</b> wrote in" in body and 'href="/categories">Sort them' in body
    assert '<h2>Needs you <span class="badge">1</span>' in body


def test_a_mailbox_that_fails_still_shows_home(home, monkeypatch):  # noqa: F811
    b = set_up(home)

    def broken(days=30):
        raise OSError("imap down")
    monkeypatch.setattr(home, "recent_senders", broken)
    status, body, _ = b.get("/")
    assert status == 200 and "Sort them" not in body


def test_today_counts_what_each_app_got_and_what_was_held_back(home):  # noqa: F811
    b = set_up(home)
    b.post("/apps", {"name": "hermes"})
    r = home.records()
    r.save("contacts", {"name": "Dana"}, Label.empty(), NOW)
    r.close()
    home.gate.call("hermes", "find", {"collection": "contacts"})  # nothing allowed: held back
    b.post("/apps/hermes", {"c_contacts": "read"})
    home.gate.call("hermes", "find", {"collection": "contacts"})
    _, body, _ = b.get("/")
    today = body.split("<h2>Today</h2>")[1].split("</h2>")[0]
    assert "<b>2</b> calls" in today and "<b>1</b> given" in today and "<b>1</b> held back" in today


def test_connecting_an_app_shows_ready_text_to_copy(home):  # noqa: F811
    b = set_up(home)
    status, body, _ = b.post("/apps", {"name": "hermes"})
    token = re.search(r"pa_[A-Za-z0-9_\-]+", body)[0]
    assert status == 200 and "Connect hermes" in body and home.clients.who(token) == "hermes"
    assert "Add an MCP server named hester." in body and f"Authorization: Bearer {token}" in body
    assert "claude mcp add --transport http" in body and body.count('data-copy="cp-') == 5
    assert "hermes sees nothing yet" in body


def test_settings_holds_the_mailbox_and_signing_in(home):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.get("/settings")
    assert "me@gmail.com" in body and "Sign out everywhere" in body and "/mcp" in body
    _, body, _ = b.get("/security")
    assert '<a href="/settings" aria-current=page>' in body  # Signing in lives under Settings
    _, body, _ = b.get("/")
    assert "Sign out everywhere" not in body


def test_activity_comes_in_pages_newest_first(home):  # noqa: F811
    from agent.log import write_share
    b = set_up(home)
    log = home.folder / "flows.jsonl"
    for i in range(250):
        write_share(log, {"type": "share", "client": "hermes", "tool": f"t{i}", "given": i, "withheld": 0}, NOW)
    _, body, _ = b.get("/activity")
    tools = re.findall(r"<td>(t\d+)</td>", body)
    assert tools[0] == "t249" and len(tools) == 100 and "Older" in body
    older = re.search(r'href="/activity\?before=(\d+)"', body)[1]
    _, body, _ = b.get("/activity", {"before": [older]})
    tools = re.findall(r"<td>(t\d+)</td>", body)
    assert tools[0] == "t149" and tools[-1] == "t50"
    older = re.search(r'href="/activity\?before=(\d+)"', body)[1]
    _, body, _ = b.get("/activity", {"before": [older]})
    tools = re.findall(r"<td>(t\d+)</td>", body)
    assert tools == [f"t{i}" for i in range(49, -1, -1)] and "Older" not in body and "Newest" in body


def test_home_reads_only_what_was_added_to_the_log(home, monkeypatch):  # noqa: F811
    from agent import log as flowlog
    b = set_up(home)
    b.post("/apps", {"name": "hermes"})
    home.gate.call("hermes", "find", {"collection": "contacts"})
    b.get("/")
    offsets = []
    real = flowlog.read_from
    monkeypatch.setattr(flowlog, "read_from", lambda p, off: offsets.append(off) or real(p, off))
    home.gate.call("hermes", "find", {"collection": "contacts"})
    _, body, _ = b.get("/")
    assert offsets and offsets[0] > 0  # from where it stopped, not from the start
    assert "<b>2</b> calls" in body.split("<h2>Today</h2>")[1]


def test_the_connect_page_points_to_what_the_app_may_see(home):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.post("/apps", {"name": "hermes"})
    assert "sees nothing yet" in body and '<a href="/apps/hermes">Choose what it may see</a>' in body


def test_after_a_password_there_is_a_way_back_home(home):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.get("/security", {"done": ["password"]})
    assert 'Saved. Sign in with it from now on. <a href="/">Back to Home</a>' in body
