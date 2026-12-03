"""Hester's website: the only place the owner sets things up and decides.

There is no chat. The owner opens this site (on the server's private or
Tailscale address), connects the mailbox and the AI, adds the apps that may
connect over MCP, and says what each one may see. When an app asks for
something no rule allows, it shows up here with an Allow button.

Signing in: `./hester link` on the server prints a one-time link (15
minutes). Opening it shows a button; pressing it spends the code and sets a
session cookie (HttpOnly, SameSite=Strict, 30 days). Whoever can run a
command on the server is the owner, nobody else. Every form carries a token
tied to the session, and a POST from another site is refused.

Served by the same process as /mcp (see `serve`). Plain HTML, no scripts
except one line that fills in the browser's time zone.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import io
import os
import re
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlparse

from .access import Access
from .mcp import MAIL, MAX_BODY, Clients, Gate, ToolError, mcp_post

COOKIE = "hester_session"
MAX_FORM = 20_000


# ------------------------------------------------------------------ the owner's folder


class Home:
    """The data folder, read fresh on every request: setup changes it while running."""

    def __init__(self, folder: str | Path, *, checks: dict | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now().astimezone()) -> None:
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.access = Access(self.folder / "access.sqlite")
        self.clients = Clients(self.folder)
        self.now = now
        from .folder import check_gmail, check_imap, detect_authserv
        from .wizard import check_anthropic, check_openai, check_openrouter
        self.checks = {"gmail": check_gmail, "imap": check_imap, "authserv": detect_authserv,
                       "openrouter": check_openrouter, "anthropic": check_anthropic, "openai": check_openai,
                       **(checks or {})}
        self.gate = Gate(policy=self._policy, records=self.records, mail_search=self._mail_search,
                         reader=_LazyReader(self), on_ask=lambda c, col, n: self.access.asked(c, col, n, self.now()),
                         log=self._log, now=self.now)

    def cfg(self) -> dict | None:
        if not (self.folder / "config.yaml").is_file():
            return None
        from .app import load_config
        from . import dotenv
        dotenv.load(self.folder / ".env")
        return load_config(str(self.folder / "config.yaml"))

    def ready(self) -> bool:
        return self.cfg() is not None and _env_set(self.folder, "AGENT_IMAP_PASSWORD")

    def _need(self) -> dict:
        cfg = self.cfg()
        if cfg is None:
            raise ToolError("Hester isn't set up yet")
        return cfg

    def _policy(self):
        from .app import rules_path
        from .rules_file import load_policy
        return load_policy(rules_path(self._need()))

    def records(self):
        from .app import records_for
        return records_for(self._need())

    def rules_dir(self) -> Path:
        from .app import rules_path
        return rules_path(self._need())

    def _mail_search(self, search=None, since=None, limit=200, folder="inbox"):
        from .app import build
        _, store, *_ = build(self._need(), interactive=False, fetch_mail=False)
        if store.searcher is not None:
            items, _ = store.searcher(search=search, folder=folder, since=since, until=None, limit=limit)
            return items
        return store.query(search=search, since=since, limit=limit)

    def _log(self, entry: dict) -> None:
        from .app import log_path
        from .log import write_share
        write_share(log_path(self._need()), entry, self.now())

    def categories(self) -> list[str]:
        from .categories import load_categories
        p = self.folder / "categories.yaml"
        return load_categories(p).names() if p.is_file() else []


class _LazyReader:
    """The quarantined reader, made when mail_read is called (the key may come later)."""

    def __init__(self, home: Home) -> None:
        self.home = home

    def extract(self, item, schema, question=None):
        from .models import ModelConfig, Reader, make_client
        cfg = self.home._need()
        try:
            client = make_client(ModelConfig(**cfg.get("models", {})))
        except Exception:
            raise ToolError("mail_read needs an AI key: add one on Hester's website") from None
        return Reader(client).extract(item, schema, question)


def _env_set(folder: Path, key: str) -> bool:
    p = folder / ".env"
    if not p.is_file():
        return False
    return any(line.split("=", 1)[0].strip() == key and line.split("=", 1)[1].strip()
               for line in p.read_text(encoding="utf-8").splitlines() if "=" in line and not line.startswith("#"))


# ------------------------------------------------------------------ pages

CSS = """
:root{--bg:#fbfaf8;--fg:#1d1b19;--muted:#6b6560;--line:#e4dfd9;--card:#fff;--accent:#7a3fa0;--warn:#a33}
@media (prefers-color-scheme:dark){:root{--bg:#171517;--fg:#eee9e4;--muted:#a39b94;--line:#35302f;
 --card:#211e21;--accent:#c79ae6;--warn:#f08a8a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
 font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
a{color:var(--accent)}main{max-width:760px;margin:0 auto;padding:24px 16px 64px}
header{display:flex;align-items:center;justify-content:space-between;gap:8px 16px;margin-bottom:8px;flex-wrap:wrap}
a.brand{color:var(--fg);text-decoration:none;font-weight:700;font-size:20px}
nav{display:flex;align-items:center;gap:14px;flex-wrap:wrap;font-size:15px}
nav a{color:var(--muted);text-decoration:none}nav a:hover{color:var(--fg)}
nav button.plain{padding:4px 10px}
h1{font-size:24px;margin:24px 0 8px}h2{font-size:18px;margin:28px 0 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:12px 0}
.muted{color:var(--muted)}.warn{color:var(--warn)}.ok{color:#2e7d4f}
label{display:block;margin:10px 0 4px;font-weight:600}
input[type=text],input[type=password],input[type=email],select{width:100%;padding:9px 10px;font:inherit;
 border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg)}
.check{display:flex;gap:8px;align-items:center;font-weight:400;margin:6px 0}
button{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid var(--accent);background:var(--accent);
 color:#fff;cursor:pointer}button.plain{background:transparent;color:var(--accent)}
button.danger{background:transparent;border-color:var(--warn);color:var(--warn)}
form.inline{display:inline}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{text-align:left;padding:6px 8px;
 border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600}
code,pre{font:13px ui-monospace,Consolas,monospace;background:var(--bg);border:1px solid var(--line);
 border-radius:6px}code{padding:1px 5px}pre{padding:10px;overflow-x:auto;white-space:pre-wrap;word-break:break-all}
.row{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
"""


def e(x: Any) -> str:
    # Braces too: "{csrf}" in someone's data must not become a form token.
    return html.escape("" if x is None else str(x), quote=True).replace("{", "&#123;").replace("}", "&#125;")


def page(title: str, body: str, *, nav: bool = True) -> str:
    links = ('<nav><a href="/">Home</a><a href="/data">Your data</a><a href="/activity">Activity</a>'
             '<form class="inline" method="post" action="/logout">{csrf}<button class="plain">Sign out</button>'
             '</form></nav>') if nav else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(title)} · Hester</title><style>{CSS}</style></head><body><main>'
            f'<header><a class="brand" href="/">Hester</a>{links}</header>{body}</main></body></html>')


# ------------------------------------------------------------------ the site


class Site:
    def __init__(self, home: Home) -> None:
        self.home = home
        self.host = ""  # the Host the owner reached the site by (for the MCP URL shown)
        self.https = False
        # The address `./hester open` chose (https://hester.example.com), if any: it
        # decides the MCP URL shown and that the cookie is Secure.
        self.public_url = os.environ.get("HESTER_URL", "").strip().rstrip("/")

    # ---------------------------------------------------------- auth

    def base(self) -> str:
        """Where apps reach this site: the chosen public address, else what the browser used."""
        if self.public_url:
            return self.public_url
        ok = re.fullmatch(r"[A-Za-z0-9.\-\[\]:]{1,100}", self.host or "")
        return f"{'https' if self.https else 'http'}://{self.host}" if ok else ""

    def csrf(self, token: str) -> str:
        return hmac.new(token.encode(), b"csrf", hashlib.sha256).hexdigest()

    def hidden(self, token: str) -> str:
        return f'<input type="hidden" name="csrf" value="{self.csrf(token)}">'

    def respond(self, method: str, path: str, query: dict, form: dict, cookie: str | None,
                same_origin: bool, host: str = "", https: bool = False) -> tuple[int, str, dict]:
        """(status, html, extra headers). The handler is a thin layer over this, so tests call it directly."""
        now = self.home.now()
        self.host, self.https = host, https or self.public_url.startswith("https://")
        if path == "/login":
            return self._login(method, query, form, now)
        if not self.home.access.session_ok(cookie, now):
            if path == "/signed-out":
                return 200, page("Signed out", """<h1>Hester</h1><div class="card">
                    <p>To sign in, run this on the server and open the link it gives:</p>
                    <pre>./hester link</pre></div>""", nav=False), {}
            return 303, "", {"Location": "/signed-out"}
        if path == "/signed-out":
            return 303, "", {"Location": "/"}
        if method == "POST":
            if not same_origin or not hmac.compare_digest(form.get("csrf", ""), self.csrf(cookie)):
                return 403, page("Refused", "<h1>Refused</h1><p>That form didn't come from this site.</p>",
                                 nav=False), {}
        try:
            status, body, extra = self._route(method, path, query, form, cookie)
        except _Show as s:
            status, body, extra = 200, s.html, {}
        if isinstance(body, str):
            body = body.replace("{csrf}", self.hidden(cookie))
        return status, body, extra

    def _login(self, method, query, form, now):
        if method == "GET":
            code = (query.get("code") or [""])[0]
            return 200, page("Sign in", f"""<h1>Sign in</h1><div class="card">
                <p>This link works once. Press the button to sign in on this device.</p>
                <form method="post" action="/login"><input type="hidden" name="code" value="{e(code)}">
                <button>Sign in</button></form></div>""", nav=False), {}
        token = self.home.access.use_code(form.get("code", ""), now)
        if token is None:
            return 200, page("Sign in", """<h1>This link doesn't work</h1><div class="card">
                <p>It was already used, or it is older than 15 minutes. On the server, get a new one:</p>
                <pre>./hester link</pre><p class="muted">If you never opened it, someone else did: get a new
                link, sign in, and press "Sign out everywhere" on the home page.</p></div>""", nav=False), {}
        cookie = (f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={30 * 86400}"
                  + ("; Secure" if self.https else ""))
        return 303, "", {"Location": "/", "Set-Cookie": cookie}

    # ---------------------------------------------------------- routes

    def _route(self, method, path, query, form, cookie):
        h = self.home
        if path == "/logout" and method == "POST":
            h.access.end_session(cookie)
            return 303, "", {"Location": "/signed-out", "Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/"}
        if path == "/logout-all" and method == "POST":
            h.access.end_all_sessions()
            return 303, "", {"Location": "/signed-out", "Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/"}
        if path == "/setup/mail":
            return self._mail_setup(method, form)
        if path == "/setup/ai":
            return self._ai_setup(method, form)
        if not h.ready():
            return 303, "", {"Location": "/setup/mail"}
        if path == "/" and method == "GET":
            return 200, self._home(), {}
        if path == "/apps" and method == "POST":
            return self._add_app(form, self.base())
        m = re.fullmatch(r"/apps/([a-z][a-z0-9_-]{0,30})(/remove)?", path)
        if m and m[1] in h.clients.names():
            if m[2] and method == "POST":
                from .app_rules import remove_app
                h.clients.remove(m[1])
                remove_app(h.rules_dir(), m[1])
                h.access.clear_request(m[1])
                return 303, "", {"Location": "/"}
            return self._app(m[1], method, form, query)
        if path == "/requests" and method == "POST":
            return self._request(form)
        if path == "/activity":
            return 200, self._activity(), {}
        if path == "/data":
            return 200, self._data(), {}
        m = re.fullmatch(r"/data/([a-z][a-z0-9_]{0,40})", path)
        if m:
            return 200, self._collection(m[1]), {}
        if path == "/export.zip":
            return self._export()
        return 404, page("Not found", "<h1>Not found</h1>"), {}

    # ---------------------------------------------------------- setup

    def _mail_setup(self, method, form):
        from .folder import Folder
        from .setup import MAIL_PROVIDERS, UNSUPPORTED_DOMAINS, init_folder, provider_for
        h = self.home
        cfg = h.cfg()
        error = ""
        if method == "POST":
            email = form.get("email", "").strip()
            password = "".join(form.get("password", "").split())
            host = form.get("host", "").strip() or None
            tz = form.get("timezone", "").strip()
            provider = provider_for(email) or ("other" if host else None)
            if "@" not in email:
                error = "That doesn't look like an email address."
            elif email.rsplit("@", 1)[-1].lower() in UNSUPPORTED_DOMAINS:
                error = "Outlook and Hotmail need OAuth for IMAP, which Hester can't do yet."
            elif provider is None:
                error = "Hester doesn't know this provider: fill in its IMAP server too."
            elif not password:
                error = "The app password is missing."
            else:
                imap_host = host or MAIL_PROVIDERS[provider]["host"]
                problem = (h.checks["gmail"](email, password) if provider == "gmail"
                           else h.checks["imap"](imap_host, email, password))
                if problem:
                    error = problem
                else:
                    self._save_mail(email, password, provider, host, tz)
                    return 303, "", {"Location": "/setup/ai" if not self._ai_set() else "/"}
        email_now = (cfg or {}).get("source", {}).get("user", "") if cfg else ""
        body = f"""<h1>Your mailbox</h1>
            <p class="muted">Hester reads it for the apps you allow, as fields (sender, subject, date), never
            handing over the text of an email. She needs an <b>app password</b>, not your real password:
            for Gmail, turn on 2-step verification, then make one at
            <a href="https://myaccount.google.com/apppasswords" target="_blank" rel="noreferrer">myaccount.google.com/apppasswords</a>.</p>
            {f'<p class="warn">{e(error)}</p>' if error else ''}
            <form method="post" action="/setup/mail" class="card">{{csrf}}
            <label for="email">Email address</label>
            <input type="email" id="email" name="email" value="{e(form.get('email') or email_now)}" required>
            <label for="password">App password</label>
            <input type="password" id="password" name="password" autocomplete="off" required>
            <label for="host">IMAP server <span class="muted">(only if not Gmail, Fastmail, iCloud or Yahoo)</span></label>
            <input type="text" id="host" name="host" placeholder="imap.example.com" value="{e(form.get('host'))}">
            <label for="timezone">Time zone</label>
            <input type="text" id="timezone" name="timezone" value="{e(form.get('timezone') or (cfg or {}).get('timezone', ''))}">
            <script>var t=document.getElementById('timezone');if(!t.value)t.value=Intl.DateTimeFormat().resolvedOptions().timeZone</script>
            <p><button>Check and save</button></p></form>"""
        return 200, page("Mailbox", body), {}

    def _save_mail(self, email, password, provider, host, tz) -> None:
        from .folder import Folder
        from .setup import MAIL_PROVIDERS, init_folder
        from .wizard import _set_authserv, _set_mail_server
        h = self.home
        one = Folder(h.folder)
        if not (h.folder / "config.yaml").exists():
            init_folder(h.folder, email, provider, host)
        else:
            s = one.settings()
            s.email = email
            one.save_settings(s)
            _set_mail_server(one, provider, host)
        one.set_secrets({"AGENT_IMAP_PASSWORD": password})
        os.environ["AGENT_IMAP_PASSWORD"] = password
        if not MAIL_PROVIDERS[provider]["authserv"]:
            _set_authserv(one, h.checks["authserv"](host or MAIL_PROVIDERS[provider]["host"], email, password),
                          lambda *a: None)
        if tz:
            try:
                from zoneinfo import ZoneInfo
                ZoneInfo(tz)
                cfg = one.config()
                cfg["timezone"] = tz
                one.write_config(cfg)
            except Exception:
                pass  # an unknown zone: keep the server's

    def _ai_set(self) -> bool:
        f = self.home.folder
        return any(_env_set(f, k) for k in ("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"))

    def _ai_setup(self, method, form):
        from .folder import MODELS, Folder
        h = self.home
        if h.cfg() is None:
            return 303, "", {"Location": "/setup/mail"}
        error = ""
        keys = {"openrouter": "OPENROUTER_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
        if method == "POST":
            if form.get("skip"):
                return 303, "", {"Location": "/"}
            provider, key = form.get("provider", "openrouter"), form.get("key", "").strip()
            if provider not in keys:
                error = "Choose a provider."
            elif not key:
                error = "The key is missing."
            else:
                problem = h.checks[provider](key)
                if problem:
                    error = problem
                else:
                    one = Folder(h.folder)
                    one.set_secrets({keys[provider]: key})
                    os.environ[keys[provider]] = key
                    s = one.settings()
                    s.provider, s.base_url = provider, None
                    s.model = {"openrouter": MODELS[2], "anthropic": "claude-haiku-5-5",
                               "openai": s.model}[provider]
                    one.save_settings(s)
                    return 303, "", {"Location": "/"}
        body = f"""<h1>An AI key <span class="muted">(optional)</span></h1>
            <p class="muted">Only for <code>mail_read</code>: an app asks one email a question, and a separate
            model with no tools reads the email and answers. Everything else works without it.
            A cheap model is enough.</p>
            {f'<p class="warn">{e(error)}</p>' if error else ''}
            <form method="post" action="/setup/ai" class="card">{{csrf}}
            <label for="provider">Provider</label>
            <select id="provider" name="provider"><option value="openrouter">OpenRouter</option>
            <option value="anthropic">Anthropic</option><option value="openai">OpenAI</option></select>
            <label for="key">Key</label><input type="password" id="key" name="key" autocomplete="off">
            <p><button>Check and save</button>
            <button class="plain" name="skip" value="1" formnovalidate>Skip for now</button></p></form>"""
        return 200, page("AI", body), {}

    # ---------------------------------------------------------- home

    def _home(self) -> str:
        from .app_rules import permissions
        h = self.home
        cfg = h.cfg()
        perms = permissions(h.rules_dir())
        apps = h.clients.names()
        reqs = h.access.requests()
        parts = ["<h1>Your data, your rules</h1>"]
        if reqs:
            rows = "".join(
                f"""<div class="row"><span><b>{e(r['client'])}</b> asked for {e(_what(r['collection']))}
                <span class="muted">({e(r['n'])} item{'s' if r['n'] != 1 else ''}, last {e(r['last'][:16].replace('T', ' '))})</span></span>
                <span><form class="inline" method="post" action="/requests">{{csrf}}
                <input type="hidden" name="client" value="{e(r['client'])}"><input type="hidden" name="collection" value="{e(r['collection'])}">
                <button name="do" value="allow">Allow</button> <button class="plain" name="do" value="dismiss">Dismiss</button></form></span></div>"""
                for r in reqs if r["client"] in apps)
            if rows:
                parts.append(f'<h2>Waiting for you</h2><div class="card">{rows}</div>')
        app_rows = "".join(
            f"""<div class="row"><span><a href="/apps/{e(n)}"><b>{e(n)}</b></a>
            <span class="muted"> · {e(_summary(perms.get(n)))}</span></span>
            <a href="/apps/{e(n)}">Change</a></div>""" for n in apps) or '<p class="muted">No apps yet.</p>'
        parts.append(f"""<h2>Apps</h2><div class="card">{app_rows}
            <form method="post" action="/apps" class="row" style="margin-top:12px">{{csrf}}
            <input type="text" name="name" placeholder="name, e.g. hermes" style="flex:1" required>
            <button>Add an app</button></form></div>""")
        src = cfg.get("source", {})
        ai = "set" if self._ai_set() else "not set (mail_read is off)"
        parts.append(f"""<h2>Settings</h2><div class="card">
            <div class="row"><span>Mailbox: <b>{e(src.get('user'))}</b></span><a href="/setup/mail">Change</a></div>
            <div class="row"><span>AI key: {e(ai)}</span><a href="/setup/ai">Change</a></div>
            <div class="row"><span class="muted">Bank and medical data never goes to any app.</span></div>
            </div><form method="post" action="/logout-all">{{csrf}}<button class="danger">Sign out everywhere</button></form>""")
        return page("Home", "".join(parts))

    def _add_app(self, form, host=""):
        h = self.home
        name = form.get("name", "").strip().lower()
        try:
            token = h.clients.add(name, h.now())
        except ValueError as err:
            raise _Show(page("Apps", f'<h1>Apps</h1><p class="warn">{e(err)}</p><p><a href="/">Back</a></p>'))
        return 200, page(name, f"""<h1>{e(name)} is added</h1>
            <div class="card"><p><b>Its token, shown only now.</b> Put it in {e(name)}'s MCP settings:</p>
            <pre>{e(token)}</pre>
            <p>Server URL: <code>{e(_mcp_url(host))}</code><br>
            Header: <code>Authorization: Bearer &lt;the token&gt;</code></p>
            <p class="muted">For example, in an MCP config file:</p>
            <pre>{e(_snippet(token, host))}</pre></div>
            <p>It can see <b>nothing</b> yet. <a href="/apps/{e(name)}">Choose what {e(name)} may see</a>.</p>"""), {}

    def _app(self, name, method, form, query):
        from .app_rules import permissions, set_permissions
        h = self.home
        recs = h.records()
        try:
            collections = list(recs.collections.values())
        finally:
            recs.close()
        if method == "POST":
            cols = [c.name for c in collections if form.get(f"c_{c.name}")]
            mail_mode = form.get("mail", "none")
            mail = None if mail_mode == "none" else [] if mail_mode == "all" else [
                c for c in h.categories() if form.get(f"m_{c}")]
            if mail_mode == "some" and not mail:
                mail = None
            set_permissions(h.rules_dir(), name, cols, mail, h.now().date().isoformat())
            for c in cols + ([MAIL] if mail is not None else []):
                h.access.clear_request(name, c)
            return 303, "", {"Location": f"/apps/{name}?saved=1"}
        p = permissions(h.rules_dir()).get(name, {"collections": [], "mail": None})
        boxes = "".join(
            f"""<label class="check"><input type="checkbox" name="c_{e(c.name)}" value="1"
            {'checked' if c.name in p['collections'] else ''}> {e(c.name)} <span class="muted">· {e(c.description)}</span></label>"""
            for c in collections)
        mode = "none" if p["mail"] is None else "all" if p["mail"] == [] else "some"
        cats = "".join(
            f"""<label class="check"><input type="checkbox" name="m_{e(c)}" value="1"
            {'checked' if p['mail'] and c in p['mail'] else ''}> {e(c)}</label>"""
            for c in h.categories() if c not in ("bank", "medical"))
        radios = "".join(
            f"""<label class="check"><input type="radio" name="mail" value="{v}" {'checked' if mode == v else ''}> {t}</label>"""
            for v, t in (("none", "No mail"), ("all", "All mail (except bank and medical)"),
                         ("some", "Only these kinds:")))
        asked = [r for r in h.access.requests(name)]
        asked_html = "".join(f"<li>{e(_what(r['collection']))} ({e(r['n'])})</li>" for r in asked)
        body = f"""<h1>{e(name)}</h1>
            {'<p class="ok">Saved. It counts from the next call.</p>' if 'saved' in query else ''}
            {f'<div class="card"><b>It asked for, and didn&#39;t get:</b><ul>{asked_html}</ul></div>' if asked else ''}
            <form method="post" action="/apps/{e(name)}" class="card">{{csrf}}
            <h2 style="margin-top:0">What {e(name)} may see</h2>{boxes}
            <h2>Mail</h2><p class="muted">As fields only: sender, verified or not, subject, date. Never the text.</p>
            {radios}<div style="margin-left:24px">{cats}</div>
            <p><button>Save</button></p></form>
            <form method="post" action="/apps/{e(name)}/remove">{{csrf}}
            <button class="danger">Remove {e(name)} (its token stops working)</button></form>"""
        return 200, page(name, body), {}

    def _request(self, form):
        from .app_rules import allow_one
        h = self.home
        client, collection = form.get("client", ""), form.get("collection", "")
        if client in h.clients.names() and re.fullmatch(r"[a-z][a-z0-9_]{0,40}", collection):
            if form.get("do") == "allow":
                allow_one(h.rules_dir(), client, collection, h.now().date().isoformat())
            h.access.clear_request(client, collection)
        return 303, "", {"Location": "/"}

    # ---------------------------------------------------------- activity and data

    def _activity(self) -> str:
        from . import log as flowlog
        from .app import log_path
        entries = [x for x in flowlog.read(log_path(self.home.cfg())) if x.get("type") == "share"][-100:][::-1]
        rows = "".join(
            f"<tr><td>{e(x['ts'][:16].replace('T', ' '))}</td><td>{e(x['client'])}</td><td>{e(x['tool'])}</td>"
            f"<td>{e(x.get('given', 0))}</td><td>{e(x.get('withheld', 0))}</td></tr>" for x in entries)
        table = (f"<table><tr><th>When</th><th>App</th><th>Asked</th><th>Got</th><th>Held back</th></tr>{rows}</table>"
                 if rows else '<p class="muted">No app has asked for anything yet.</p>')
        return page("Activity", f"<h1>Activity</h1><div class='card'>{table}</div>")

    def _data(self) -> str:
        recs = self.home.records()
        try:
            counts = recs.counts()
        finally:
            recs.close()
        rows = "".join(f'<div class="row"><a href="/data/{e(n)}">{e(n)}</a><span class="muted">{c}</span></div>'
                       for n, c in counts.items())
        return page("Your data", f"""<h1>Your data</h1><div class="card">{rows}</div>
            <p><a href="/export.zip">Download everything</a> <span class="muted">(JSON, contacts as vCard,
            events and tasks as iCal)</span></p>""")

    def _collection(self, name) -> str:
        from .mcp import origin_of
        from .records import RecordError
        recs = self.home.records()
        try:
            found = recs.query(name, limit=50)
            fields = list(recs.collection(name).fields)
        except RecordError:
            return page("Not found", "<h1>Not found</h1>")
        finally:
            recs.close()
        head = "".join(f"<th>{e(f)}</th>" for f in fields) + "<th>From</th>"
        rows = "".join(
            "<tr>" + "".join(f"<td>{e(', '.join(r.data[f]) if isinstance(r.data.get(f), list) else r.data.get(f, ''))}</td>"
                             for f in fields)
            + f"<td class='muted'>{e(_from_text(origin_of(r.label)))}</td></tr>" for r in found)
        table = f"<table><tr>{head}</tr>{rows}</table>" if rows else '<p class="muted">Empty.</p>'
        return page(name, f"<h1>{e(name)}</h1><div class='card' style='overflow-x:auto'>{table}</div>")

    def _export(self):
        from .export import export
        h = self.home
        buf = io.BytesIO()
        recs = h.records()
        try:
            export(recs, buf, h.now(), h.folder / h.cfg().get("files", "files"))
        finally:
            recs.close()
        name = f"hester-export-{h.now().strftime('%Y%m%d-%H%M')}.zip"
        return 200, buf.getvalue(), {"Content-Type": "application/zip",
                                     "Content-Disposition": f'attachment; filename="{name}"'}


class _Show(Exception):
    def __init__(self, html_text: str) -> None:
        self.html = html_text


def _what(collection: str) -> str:
    return "your mail" if collection == MAIL else f"your {collection}"


def _summary(p: dict | None) -> str:
    if not p or (not p["collections"] and p["mail"] is None):
        return "sees nothing"
    parts = list(p["collections"])
    if p["mail"] == []:
        parts.append("mail")
    elif p["mail"]:
        parts.append("mail (" + ", ".join(p["mail"]) + ")")
    return "sees " + ", ".join(parts)


def _from_text(o: dict) -> str:
    if o["by"] == "owner":
        return "you"
    who = ", ".join(o.get("senders", [])) or o["by"]
    return who + ("" if o.get("sender_verified", True) else " (not verified)")


def _mcp_url(base: str) -> str:
    return f"{base or 'http://<this site address>'}/mcp"


def _snippet(token: str, base: str) -> str:
    import json
    return json.dumps({"mcpServers": {"hester": {"type": "http", "url": _mcp_url(base),
                                                 "headers": {"Authorization": f"Bearer {token}"}}}}, indent=2)


# ------------------------------------------------------------------ HTTP


SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    # same-origin, not no-referrer: with no-referrer browsers send "Origin: null" on
    # this site's own forms. Other sites still get no referrer (and no login code).
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


def make_server_handler(home: Home, allowed_origins: tuple[str, ...] = ()):
    site = Site(home)

    class Handler(BaseHTTPRequestHandler):
        server_version = "hester"

        def log_message(self, *a):
            pass

        def _send(self, status: int, body, extra: dict) -> None:
            data = body if isinstance(body, bytes) else body.encode() if body else b""
            self.send_response(status)
            headers = {**SECURITY_HEADERS, **extra}
            headers.setdefault("Content-Type", "text/html; charset=utf-8")
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _cookie(self) -> str | None:
            c = SimpleCookie()
            try:
                c.load(self.headers.get("Cookie", ""))
            except Exception:
                return None
            return c[COOKIE].value if COOKIE in c else None

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            host = self.headers.get("Host", "")
            if origin is None:
                return True  # SameSite=Strict already keeps the cookie off other sites' forms
            return urlparse(origin).netloc == host

        def _https(self) -> bool:
            # Set by the proxy in front (Caddy, cloudflared). Sent directly it can only
            # mark the cookie Secure or change the URL shown, so it needs no trust.
            return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

        def _site(self, method: str) -> None:
            url = urlparse(self.path)
            form: dict = {}
            if method == "POST":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = -1
                if not 0 <= n <= MAX_FORM:
                    return self._send(413, "too large", {})
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
            status, body, extra = site.respond(method, url.path, parse_qs(url.query), form, self._cookie(),
                                               self._same_origin(), self.headers.get("Host", ""),
                                               self._https())
            self._send(status, body, extra)

        def do_GET(self):
            if self.path.split("?")[0] == "/mcp":
                return self._send(405, "", {"Allow": "POST"})
            self._site("GET")

        def do_POST(self):
            if self.path.split("?")[0] == "/mcp":
                status, body, extra = mcp_post(home.gate, home.clients, allowed_origins, self.headers, self.rfile)
                import json
                return self._send(status, json.dumps(body).encode() if body is not None else b"",
                                  {"Content-Type": "application/json", **extra})
            self._site("POST")

    return Handler


def serve(home: Home, host: str, port: int) -> None:
    httpd = ThreadingHTTPServer((host, port), make_server_handler(home))
    print(f"Hester on http://{host}:{port}  (the site, and /mcp for apps)", flush=True)
    httpd.serve_forever()


def login_link(home: Home, base_url: str) -> str:
    return f"{base_url.rstrip('/')}/login?code={quote(home.access.new_code(home.now()))}"
