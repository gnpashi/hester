"""The plain HTTP API: every address is the same Gate call as /mcp, with the
same key, the same rules and the same answer."""

import io
import json
import re
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from agent.labels import Label
from agent.mcp import handle
from agent.rest import api_call
from agent.web import make_server_handler
from tests.test_web import BANK, NOW, SHOP, home, set_up  # noqa: F401  (home is a fixture)


def app(home, name="hermes"):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.post("/apps", {"name": name})
    return b, re.search(r"pa_[A-Za-z0-9_\-]+", body)[0]


def call(home, token, method, path, body=None, **headers):  # noqa: F811
    data = json.dumps(body).encode() if body is not None else b""
    h = {"Authorization": f"Bearer {token}", **headers}
    if body is not None:
        h.setdefault("Content-Type", "application/json")
        h["Content-Length"] = str(len(data))
    return api_call(home.gate, home.clients, method, path, h, io.BytesIO(data))


def mcp(home, client, tool, args):  # noqa: F811
    return handle(home.gate, client, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}})["result"]["structuredContent"]


def stock(home):  # noqa: F811
    r = home.records()
    r.save("receipts", {"vendor": "Shop", "amount": 1}, Label.of(SHOP), NOW)
    r.save("receipts", {"vendor": "Bank fee", "amount": 2}, Label.of(BANK), NOW)
    r.save("contacts", {"name": "Dana"}, Label.empty(), NOW)
    r.close()


def test_the_api_answers_exactly_what_mcp_answers(home):  # noqa: F811
    b, token = app(home)
    stock(home)
    b.post("/apps/hermes", {"c_receipts": "read", "mail": "some", "m_shopping": "1"})
    status, got, _ = call(home, token, "GET", "/api/records/receipts?text=fee")
    assert status == 200 and got == mcp(home, "hermes", "find", {"collection": "receipts", "text": "fee"})
    status, got, _ = call(home, token, "GET", "/api/records/receipts?limit=5")
    assert [i["vendor"] for i in got["items"]] == ["Shop"] and got["withheld"] == 1  # bank is sensitive
    rid = got["items"][0]["id"]
    assert call(home, token, "GET", f"/api/record/{rid}")[1] == mcp(home, "hermes", "get", {"id": rid})
    assert call(home, token, "GET", "/api/collections")[1] == mcp(home, "hermes", "collections", {})
    assert call(home, token, "GET", "/api/mail?days=7")[1] == mcp(home, "hermes", "mail_search", {"days": 7})


def test_nothing_the_app_page_doesnt_allow(home):  # noqa: F811
    _, token = app(home)
    stock(home)
    status, got, _ = call(home, token, "GET", "/api/records/contacts")
    assert status == 200 and got["items"] == [] and got["withheld"] == 1
    _, body, _ = set_up(home).get("/")
    assert "hermes</b> asked for" in body  # waits for the owner, like an MCP call
    status, got, _ = call(home, token, "POST", "/api/records/contacts", {"name": "Eve"})
    assert status == 200 and got["done"] is False
    status, got, _ = call(home, token, "POST", "/api/drafts", {"to": ["a@b.co"], "body": "hi"})
    assert got["done"] is False and "drafts" in got["reason"]


def test_writing_through_the_api(home):  # noqa: F811
    b, token = app(home)
    b.post("/apps/hermes", {"c_contacts": "write"})
    status, got, _ = call(home, token, "POST", "/api/records/contacts", {"name": "Dana", "notes": "050"})
    assert status == 200 and got["done"]
    rid = got["item"]["id"]
    status, got, _ = call(home, token, "PATCH", f"/api/record/{rid}", {"notes": None})
    assert got["done"]
    item = call(home, token, "GET", f"/api/record/{rid}")[1]["item"]
    assert item["name"] == "Dana" and not item.get("notes") and "hermes" in json.dumps(item["from"])
    status, got, _ = call(home, token, "POST", "/api/records/contacts", {"colour": "red"})
    assert status == 400 and "unknown fields" in got["error"]
    assert call(home, token, "DELETE", f"/api/record/{rid}")[1]["done"]
    assert call(home, token, "GET", f"/api/record/{rid}")[0] == 400  # gone


def test_the_key_the_browser_and_bad_requests(home):  # noqa: F811
    _, token = app(home)
    assert call(home, "pa_wrong", "GET", "/api/collections")[0] == 401
    assert call(home, token, "GET", "/api/collections", Origin="https://evil.example")[0] == 403
    assert call(home, token, "GET", "/api/nothing")[0] == 404
    status, _, extra = call(home, token, "PUT", "/api/records/contacts")
    assert status == 405 and extra["Allow"] == "GET, POST"
    status, got, _ = call(home, token, "GET", "/api/records/contacts?colour=red")
    assert status == 400 and "unknown parameter" in got["error"]
    assert call(home, token, "GET", "/api/records/contacts?limit=many")[0] == 400
    assert call(home, token, "GET", "/api/records/contacts?limit=500")[0] == 400  # the tool's own check
    assert call(home, token, "POST", "/api/records/contacts", {"name": "x"}, **{"Content-Type": "text/plain"})[0] == 415
    status, got, _ = call(home, token, "GET", "/api/records/nope")
    assert status == 400 and got["error"]


def test_the_api_is_on_the_same_server_and_logged(home):  # noqa: F811
    b, token = app(home)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_server_handler(home))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        req = urllib.request.Request(base + "/api/collections", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req) as r:
            assert r.headers["Content-Type"].startswith("application/json") and "collections" in json.loads(r.read())
        req = urllib.request.Request(base + "/api/record/r1", method="DELETE",
                                     headers={"Authorization": f"Bearer {token}"})
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        assert err.value.code == 400 and "error" in json.loads(err.value.read())  # no such record
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(base + "/api/collections")
        assert err.value.code == 401
    finally:
        httpd.shutdown()
    _, body, _ = b.get("/activity")
    assert body.count("<td>collections</td>") == 1


def test_the_connect_page_shows_the_api_too(home):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.post("/apps", {"name": "hermes"})
    assert "/api/collections -H &quot;Authorization: Bearer pa_" in body
