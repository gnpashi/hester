"""A plain HTTP API for programs that aren't agents: the same tools as /mcp, as
REST addresses.

Every address is one Gate.call, the same one /mcp makes: the same app key, the
same rules from the app's page, the same limits, the same Activity log. Nothing
here decides what an app may see; it only turns a path and a query into a
tool's arguments and the tool's answer into JSON.

    GET    /api/collections
    GET    /api/records/<collection>?text=&since=&until=&limit=   find
    POST   /api/records/<collection>      {fields}                save
    GET    /api/record/<id>                                       get
    PATCH  /api/record/<id>               {fields, null clears}   update
    DELETE /api/record/<id>                                       delete
    GET    /api/mail?search=&days=&limit=                         mail_search
    POST   /api/mail/<id>/read            {"question": ...}       mail_read
    GET    /api/calendar?since=&until=&text=&limit=               calendar
    POST   /api/drafts                    {to, subject, body, reply_to}  mail_draft

No browser can call it: a request that carries an Origin is refused, so a key
can't be put to work from a web page.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, unquote

from .mcp import MAX_BODY, Gate, ToolError

_NUMBERS = {"limit", "days"}
_PART = r"([^/]+)"

# (method, path pattern, tool, query keys allowed, how the body is passed)
#   body: None = no body; "args" = the body is the arguments; "data" = the body
#   is the record's fields, sent as {"data": body}
ROUTES = [
    ("GET", r"/api/collections", "collections", set(), None),
    ("GET", rf"/api/records/{_PART}", "find", {"text", "since", "until", "limit"}, None),
    ("POST", rf"/api/records/{_PART}", "save", set(), "data"),
    ("GET", rf"/api/record/{_PART}", "get", set(), None),
    ("PATCH", rf"/api/record/{_PART}", "update", set(), "data"),
    ("DELETE", rf"/api/record/{_PART}", "delete", set(), None),
    ("GET", r"/api/mail", "mail_search", {"search", "days", "limit"}, None),
    ("POST", rf"/api/mail/{_PART}/read", "mail_read", set(), "args"),
    ("GET", r"/api/calendar", "calendar", {"since", "until", "text", "limit"}, None),
    ("POST", r"/api/drafts", "mail_draft", set(), "args"),
]
# the part in the path, by tool
_PATH_ARG = {"find": "collection", "save": "collection", "get": "id", "update": "id", "delete": "id",
             "mail_read": "id"}


class _Bad(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def is_api(path: str) -> bool:
    p = path.split("?")[0]
    return p == "/api" or p.startswith("/api/")


def api_call(gate: Gate, clients, method: str, path: str, headers, rfile) -> tuple[int, dict, dict]:
    """One request to /api/...: (status, JSON body, extra headers)."""
    if headers.get("Origin"):  # a web page in someone's browser: never
        return 403, {"error": "not from a browser"}, {}
    auth = headers.get("Authorization", "")
    client = clients.who(auth[7:].strip() if auth.lower().startswith("bearer ") else None)
    if client is None:
        return 401, {"error": "unknown key"}, {"WWW-Authenticate": "Bearer"}
    try:
        tool, args = _route(method, path, headers, rfile)
    except _Bad as e:
        extra = {"Allow": str(e)} if e.status == 405 else {}
        return e.status, {"error": "method not allowed" if e.status == 405 else str(e)}, extra
    try:
        return 200, gate.call(client, tool, args), {}
    except ToolError as e:
        msg = str(e)
        return (429 if msg.startswith("too many calls") else 400), {"error": msg}, {}
    except Exception as e:  # noqa: BLE001: the app gets a short error, the server keeps going
        return 500, {"error": f"failed: {type(e).__name__}"}, {}


def _route(method: str, path: str, headers, rfile) -> tuple[str, dict]:
    raw_path, _, raw_query = path.partition("?")
    allowed = []
    for m, pattern, tool, keys, body in ROUTES:
        hit = re.fullmatch(pattern, raw_path)
        if not hit:
            continue
        allowed.append(m)
        if m != method:
            continue
        args = _query(raw_query, keys)
        if hit.groups():
            args[_PATH_ARG[tool]] = unquote(hit.group(1))
        if body is not None:
            sent = _body(headers, rfile)
            if body == "data":
                args["data"] = sent
            else:
                args = {**sent, **args}  # the path's id wins over one in the body
        return tool, args
    if allowed:
        raise _Bad(405, ", ".join(allowed))
    raise _Bad(404, "no such address; see the README's 'A plain HTTP API'")


def _query(raw: str, keys: set) -> dict:
    out: dict[str, Any] = {}
    for k, vs in parse_qs(raw, keep_blank_values=True).items():
        if k not in keys:
            raise _Bad(400, f"unknown parameter {k!r}" + (f"; this address takes {', '.join(sorted(keys))}"
                                                           if keys else ""))
        if len(vs) > 1:
            raise _Bad(400, f"{k} given twice")
        v = vs[0]
        if k in _NUMBERS:
            if not v.isdigit():
                raise _Bad(400, f"{k} is a whole number")
            out[k] = int(v)
        else:
            out[k] = v
    return out


def _body(headers, rfile) -> dict:
    if "application/json" not in headers.get("Content-Type", ""):
        raise _Bad(415, "send JSON, with Content-Type: application/json")
    try:
        n = int(headers.get("Content-Length") or 0)
    except ValueError:
        n = -1
    if not 0 < n <= MAX_BODY:
        raise _Bad(413, f"a JSON body up to {MAX_BODY} bytes")
    try:
        sent = json.loads(rfile.read(n))
    except ValueError:
        raise _Bad(400, "the body isn't JSON") from None
    if not isinstance(sent, dict):
        raise _Bad(400, "the body is a JSON object")
    return sent
