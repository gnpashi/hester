"""The website: the only place the owner sets Hester up and decides what apps see."""

import json
import re
import threading
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from io import BytesIO

import pytest
import yaml

from agent.labels import Label, Origin
from agent.web import Home, Site, login_link, make_server_handler

NOW = datetime(2026, 12, 3, 9, 0, tzinfo=timezone(timedelta(hours=2)))
PASSWORD = "abcdabcdabcdabcd"
SHOP = Origin("email:<s1@shop.example>", "orders@shop.example", True, frozenset({"shopping"}))
BANK = Origin("email:<b1@bank.example>", "alerts@bank.example", True, frozenset({"bank"}))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_IMAP_PASSWORD", raising=False)
    checks = {"gmail": lambda e, p: None if p == PASSWORD else "Gmail said no.",
              "openrouter": lambda k: None if k == "sk-or-good" else "bad key",
              "authserv": lambda *a: None}
    clock = {"now": NOW}
    h = Home(tmp_path / "data", checks=checks, now=lambda: clock["now"])
    h.clock = clock
    monkeypatch.setattr(h, "_mail_search", lambda **q: [])  # an empty mailbox, never the network
    monkeypatch.setattr(h.gate, "mail_search", lambda **q: [])  # the gate kept the real one
    return h


class Browser:
    def __init__(self, home):
        self.site = Site(home)
        self.home = home
        self.cookie = None

    def sign_in(self):
        code = login_link(self.home, "http://x").split("code=")[1]
        status, _, extra = self.site.respond("POST", "/login", {}, {"code": code}, None, True)
        assert status == 303
        self.cookie = extra["Set-Cookie"].split(";")[0].split("=", 1)[1]
        return self

    def get(self, path, query=None):
        return self.site.respond("GET", path, query or {}, {}, self.cookie, True)

    def post(self, path, form, same_origin=True, csrf=True):
        form = dict(form)
        if csrf:
            form["csrf"] = self.site.csrf(self.cookie)
        return self.site.respond("POST", path, {}, form, self.cookie, same_origin)


def set_up(home):
    b = Browser(home).sign_in()
    status, _, extra = b.post("/setup/mail", {"email": "me@gmail.com", "password": "abcd abcd abcd abcd",
                                              "timezone": "Asia/Jerusalem"})
    assert status == 303 and extra["Location"] == "/setup/ai"
    return b


def test_nothing_without_signing_in(home):
    site = Site(home)
    for path in ("/", "/setup/mail", "/data", "/export.zip"):
        status, _, extra = site.respond("GET", path, {}, {}, None, True)
        assert status == 303 and extra["Location"] == "/signed-out"
    status, body, _ = site.respond("GET", "/signed-out", {}, {}, None, True)
    assert status == 200 and "./hester link" in body
    status, _, _ = site.respond("GET", "/", {}, {}, "made-up-session", True)
    assert status == 303


def test_a_login_link_works_once_and_expires(home):
    code = login_link(home, "http://100.1.2.3:8765").split("code=")[1]
    site = Site(home)
    status, body, _ = site.respond("GET", "/login", {"code": [code]}, {}, None, True)
    assert status == 200 and "Sign in" in body  # opening it (or a link preview) doesn't spend it
    assert site.respond("POST", "/login", {}, {"code": code}, None, True)[0] == 303
    status, body, _ = site.respond("POST", "/login", {}, {"code": code}, None, True)
    assert "doesn't work" in body
    old = login_link(home, "http://x").split("code=")[1]
    home.clock["now"] = NOW + timedelta(minutes=16)
    assert "doesn't work" in site.respond("POST", "/login", {}, {"code": old}, None, True)[1]


def test_setup_from_the_website(home):
    b = Browser(home).sign_in()
    assert b.get("/")[2]["Location"] == "/setup/mail"  # nothing else until the mailbox works
    status, body, _ = b.post("/setup/mail", {"email": "me@gmail.com", "password": "wrong"})
    assert "Gmail said no." in body and not (home.folder / "config.yaml").exists()
    status, body, _ = b.post("/setup/mail", {"email": "me@outlook.com", "password": "x"})
    assert "OAuth" in body
    b = set_up(home)
    cfg = yaml.safe_load((home.folder / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["source"]["user"] == "me@gmail.com" and cfg["timezone"] == "Asia/Jerusalem"
    env = (home.folder / ".env").read_text(encoding="utf-8")
    assert f"AGENT_IMAP_PASSWORD={PASSWORD}" in env
    status, body, _ = b.post("/setup/ai", {"provider": "openrouter", "key": "sk-or-bad"})
    assert "bad key" in body
    status, _, extra = b.post("/setup/ai", {"provider": "openrouter", "key": "sk-or-good"})
    assert status == 303 and "OPENROUTER_API_KEY=sk-or-good" in (home.folder / ".env").read_text(encoding="utf-8")
    status, body, _ = b.get("/")
    assert status == 200 and "Welcome to Hester" in body  # the first-run checklist
    status, body, _ = b.get("/settings")
    assert status == 200 and "me@gmail.com" in body and PASSWORD not in body and "sk-or-good" not in body


def test_forms_need_this_sites_token(home):
    b = set_up(home)
    assert b.post("/apps", {"name": "hermes"}, csrf=False)[0] == 403
    assert b.post("/apps", {"name": "hermes"}, same_origin=False)[0] == 403
    assert home.clients.names() == {}


def test_an_app_sees_only_what_is_ticked(home):
    b = set_up(home)
    status, body, _ = b.post("/apps", {"name": "hermes"})
    token = re.search(r"pa_[A-Za-z0-9_\-]+", body)[0]
    assert "nothing" in body and home.clients.who(token) == "hermes"
    r = home.records()
    r.save("contacts", {"name": "Dana"}, Label.empty(), NOW)
    r.save("receipts", {"vendor": "Shop", "amount": 40}, Label.of(SHOP), NOW)
    r.save("receipts", {"vendor": "Bank fee", "amount": 5}, Label.of(BANK), NOW)
    r.close()

    # nothing ticked: nothing given, and the website shows the request
    assert home.gate.call("hermes", "find", {"collection": "receipts"})["items"] == []
    status, body, _ = b.get("/")
    assert "hermes</b> asked for your receipts" in body
    b.post("/requests", {"client": "hermes", "collection": "receipts", "do": "allow"})
    got = home.gate.call("hermes", "find", {"collection": "receipts"})
    assert [i["vendor"] for i in got["items"]] == ["Shop"] and got["withheld"] == 1  # the bank's: never
    assert "asked for" not in b.get("/")[1]

    # the permissions page: tick contacts and some mail, untick receipts
    status, body, _ = b.get("/apps/hermes")
    assert re.search(r'name="c_receipts" value="read"\s+checked', body)  # allowed from the request
    assert re.search(r'name="c_contacts" value="none"\s+checked', body)
    b.post("/apps/hermes", {"c_contacts": "read", "mail": "some", "m_work": "1"})
    assert home.gate.call("hermes", "find", {"collection": "receipts"})["items"] == []
    assert [i["name"] for i in home.gate.call("hermes", "find", {"collection": "contacts"})["items"]] == ["Dana"]
    rules = yaml.safe_load((home.rules_dir() / "apps.yaml").read_text(encoding="utf-8"))["rules"]
    assert {r["id"] for r in rules} == {"app-hermes", "app-hermes-mail"}
    assert rules[1]["allow"]["categories"] == ["work"]
    assert all(t in b.get("/")[1] for t in ("contacts · read", "mail · work"))

    # removed: the token stops, the rules go
    b.post("/apps/hermes/remove", {})
    assert home.clients.who(token) is None
    assert yaml.safe_load((home.rules_dir() / "apps.yaml").read_text(encoding="utf-8"))["rules"] == []


def test_data_pages_and_export(home):
    b = set_up(home)
    r = home.records()
    r.save("contacts", {"name": "<script>alert(1)</script> {csrf}"}, Label.of(SHOP), NOW)
    r.close()
    status, body, _ = b.get("/data/contacts")
    assert "<script>alert" not in body and "&lt;script&gt;" in body
    assert 'name="csrf"' not in body.split("<table>")[1]  # data can't plant a form token
    assert "orders@shop.example" in body
    status, data, extra = b.get("/export.zip")
    assert extra["Content-Type"] == "application/zip"
    with zipfile.ZipFile(BytesIO(data)) as z:
        assert json.loads(z.read("contacts.json"))[0]["name"].startswith("<script>")


def test_sign_out_everywhere(home):
    b = set_up(home)
    other = Browser(home).sign_in()
    b.post("/logout-all", {})
    assert b.get("/")[0] == 303 and other.get("/")[0] == 303


def test_one_server_for_the_site_and_mcp(home):
    b = set_up(home)
    _, body, _ = b.post("/apps", {"name": "hermes"})
    token = re.search(r"pa_[A-Za-z0-9_\-]+", body)[0]
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_server_handler(home))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        no_redirect = urllib.request.build_opener(type("N", (urllib.request.HTTPRedirectHandler,),
                                                       {"redirect_request": lambda *a, **k: None}))
        with pytest.raises(urllib.error.HTTPError) as err:
            no_redirect.open(base + "/")
        assert err.value.code == 303 and err.value.headers["Location"] == "/signed-out"
        with urllib.request.urlopen(base + "/signed-out") as r:
            assert r.headers["Content-Security-Policy"].startswith("default-src 'none'")
            assert r.headers["X-Frame-Options"] == "DENY"
        req = urllib.request.Request(base + "/mcp", method="POST", data=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            assert len(json.loads(r.read())["result"]["tools"]) == 10
    finally:
        httpd.shutdown()


def test_behind_https_the_cookie_is_secure_and_apps_get_the_https_address(home, monkeypatch):
    # Plain http (local, Tailscale): no Secure flag, the address the browser used.
    code = login_link(home, "http://x").split("code=")[1]
    _, _, extra = Site(home).respond("POST", "/login", {}, {"code": code}, None, True, "100.1.2.3:8765")
    assert "Secure" not in extra["Set-Cookie"]
    b = set_up(home)
    _, body, _ = b.site.respond("POST", "/apps", {}, {"name": "hermes", "csrf": b.site.csrf(b.cookie)},
                                b.cookie, True, "100.1.2.3:8765")
    assert "http://100.1.2.3:8765/mcp" in body

    # Behind a proxy that says https (Caddy, cloudflared): Secure, and https.
    site = Site(home)
    code = login_link(home, "http://x").split("code=")[1]
    _, _, extra = site.respond("POST", "/login", {}, {"code": code}, None, True, "h.example.com", https=True)
    assert "; Secure" in extra["Set-Cookie"]
    cookie = extra["Set-Cookie"].split(";")[0].split("=", 1)[1]
    _, body, _ = site.respond("POST", "/apps", {}, {"name": "claude", "csrf": site.csrf(cookie)},
                              cookie, True, "h.example.com", https=True)
    assert "https://h.example.com/mcp" in body

    # The address ./hester open chose wins over a Host header someone made up.
    monkeypatch.setenv("HESTER_URL", "https://hester.example.com")
    site = Site(home)
    code = login_link(home, "http://x").split("code=")[1]
    _, _, extra = site.respond("POST", "/login", {}, {"code": code}, None, True, "evil.example")
    assert "; Secure" in extra["Set-Cookie"]
    cookie = extra["Set-Cookie"].split(";")[0].split("=", 1)[1]
    _, body, _ = site.respond("POST", "/apps", {}, {"name": "openclaw", "csrf": site.csrf(cookie)},
                              cookie, True, "evil.example")
    assert "https://hester.example.com/mcp" in body and "evil.example" not in body


def test_read_or_read_and_write_per_collection(home):
    b = set_up(home)
    b.post("/apps", {"name": "hermes"})
    b.post("/apps/hermes", {"c_tasks": "write", "c_contacts": "read", "mail": "none"})
    from agent.app_rules import permissions
    p = permissions(home.rules_dir())["hermes"]
    assert p["collections"] == ["contacts", "tasks"] and p["write"] == ["tasks"]
    assert home.gate.call("hermes", "save", {"collection": "tasks", "data": {"text": "x"}})["done"]
    assert not home.gate.call("hermes", "save", {"collection": "contacts", "data": {"name": "x"}})["done"]
    _, body, _ = b.get("/")
    assert "tasks · read and write" in body and "hermes</b> asked to write to your contacts" in body
    b.post("/requests", {"client": "hermes", "collection": "write:contacts", "do": "allow"})
    assert permissions(home.rules_dir())["hermes"]["write"] == ["contacts", "tasks"]
    assert home.gate.call("hermes", "save", {"collection": "contacts", "data": {"name": "x"}})["done"]
    _, body, _ = b.get("/apps/hermes")
    assert re.search(r'name="c_contacts" value="write"\s+checked', body)
    # back to read only
    b.post("/apps/hermes", {"c_tasks": "read", "c_contacts": "read", "mail": "none"})
    assert permissions(home.rules_dir())["hermes"]["write"] == []
    assert not home.gate.call("hermes", "save", {"collection": "tasks", "data": {"text": "y"}})["done"]
