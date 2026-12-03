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
import json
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

    def categories_path(self) -> Path:
        cfg = self.cfg() or {}
        return self.folder / cfg.get("categories", "categories.yaml")

    def categories(self) -> list[str]:
        from .categories import load_categories
        p = self.categories_path()
        return load_categories(p).names() if p.is_file() else []

    def recent_senders(self, days: int = 30) -> list[dict]:
        """Who wrote lately and is in no category, most mail first. Reads the mailbox."""
        from datetime import timedelta
        seen: dict[str, dict] = {}
        for it in self._mail_search(since=self.now() - timedelta(days=days), limit=300):
            if not it.sender or any(o.categories for o in it.label.origins):
                continue
            s = seen.setdefault(it.sender, {"address": it.sender, "name": it.display_name, "n": 0,
                                            "verified": all(o.sender_verified for o in it.label.origins),
                                            "subject": it.subject})
            s["n"] += 1
        return sorted(seen.values(), key=lambda s: -s["n"])[:60]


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
        if path in ("/login", "/login/passkey", "/login/passkey/options"):
            if method == "POST" and not same_origin:
                return 403, page("Refused", "<h1>Refused</h1><p>That form didn't come from this site.</p>",
                                 nav=False), {}
            return self._login(method, path, query, form, now)
        if not self.home.access.session_ok(cookie, now):
            if path == "/signed-out":
                return 200, self._sign_in_page(), {}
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

    def _signed_in(self, token: str) -> tuple[int, str, dict]:
        cookie = (f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={30 * 86400}"
                  + ("; Secure" if self.https else ""))
        return 303, "", {"Location": "/", "Set-Cookie": cookie}

    def passkey_site(self) -> tuple[str, str] | None:
        """(rp id, origin) when passkeys can work: the site has an https address of its own."""
        if not self.public_url.startswith("https://"):
            return None
        return urlparse(self.public_url).hostname or None, self.public_url

    def _sign_in_page(self, message: str = "") -> str:
        acc = self.home.access
        parts = ["<h1>Sign in</h1>"]
        if message:
            parts.append(f'<p class="warn">{e(message)}</p>')
        if acc.has_password():
            parts.append("""<div class="card"><form method="post" action="/login">
                <label for="pw">Password</label>
                <input type="password" id="pw" name="password" autocomplete="current-password" autofocus required>
                <p><button>Sign in</button></p></form></div>""")
        if self.passkey_site() and acc.passkeys():
            parts.append("""<div class="card"><button type="button" id="pk">Sign in with a passkey</button>
                <span id="pkmsg" class="muted"></span>
                <form id="pkf" method="post" action="/login/passkey" hidden>
                <input name="cred"><input name="client"><input name="auth"><input name="sig"></form></div>"""
                         + PASSKEY_SIGN_IN_JS)
        parts.append("""<div class="card"><p class="muted">Or, on the server, get a one-time link:</p>
            <pre>./hester link</pre></div>""")
        return page("Sign in", "".join(parts), nav=False)

    def _login(self, method, path, query, form, now):
        acc = self.home.access
        site = self.passkey_site()
        if path == "/login/passkey/options":
            if not site or method != "GET":
                return 404, "", {}
            return 200, json.dumps({"challenge": acc.new_challenge("login", now), "rp": site[0]}), _JSON
        if path == "/login/passkey":
            if not site or method != "POST":
                return 404, "", {}
            from .passkeys import PasskeyError, challenge_of, check_assertion, unb64u
            try:
                client = unb64u(form.get("client", ""))
                if not acc.use_challenge(challenge_of(client), "login", now):
                    raise PasskeyError("too old: try again")
                stored = acc.passkey(form.get("cred", ""))
                if stored is None:
                    raise PasskeyError("this passkey isn't on this site (it may have been removed)")
                count = check_assertion(cose=stored[0], stored_count=stored[1], client_data_json=client,
                                        authenticator_data=unb64u(form.get("auth", "")),
                                        signature=unb64u(form.get("sig", "")), rp_id=site[0], origin=site[1])
            except PasskeyError as err:
                return 200, self._sign_in_page(f"That passkey didn't work: {err}."), {}
            acc.passkey_used(form["cred"], count, now)
            return self._signed_in(acc.new_session(now))
        if method == "GET":
            code = (query.get("code") or [""])[0]
            if not code:
                return 303, "", {"Location": "/signed-out"}
            return 200, page("Sign in", f"""<h1>Sign in</h1><div class="card">
                <p>This link works once. Press the button to sign in on this device.</p>
                <form method="post" action="/login"><input type="hidden" name="code" value="{e(code)}">
                <button>Sign in</button></form></div>""", nav=False), {}
        if "password" in form:
            if acc.locked(now):
                return 200, self._sign_in_page("Too many wrong passwords. Wait 15 minutes, or get a link "
                                               "on the server."), {}
            if not acc.password_ok(form["password"], now):
                return 200, self._sign_in_page("Wrong password."), {}
            return self._signed_in(acc.new_session(now))
        token = acc.use_code(form.get("code", ""), now)
        if token is None:
            return 200, page("Sign in", """<h1>This link doesn't work</h1><div class="card">
                <p>It was already used, or it is older than 15 minutes. On the server, get a new one:</p>
                <pre>./hester link</pre><p class="muted">If you never opened it, someone else did: get a new
                link, sign in, and press "Sign out everywhere" on the home page.</p></div>""", nav=False), {}
        return self._signed_in(token)

    # ---------------------------------------------------------- password and passkeys

    def _security(self, method, path, form):
        acc, now = self.home.access, self.home.now()
        site = self.passkey_site()
        msg = ""
        if path == "/security/passkey/options" and method == "GET":
            if not site:
                return 404, "", {}
            return 200, json.dumps({"challenge": acc.new_challenge("register", now), "rp": site[0],
                                    "user": "aGVzdGVyLW93bmVy", "name": f"owner@{site[0]}",
                                    "exclude": [k["id"] for k in acc.passkeys()]}), _JSON
        if method == "POST":
            def current_ok() -> bool:  # only where a password is asked for: wrong ones count
                return not acc.has_password() or acc.password_ok(form.get("current", ""), now)
            if path == "/security/password":
                new = form.get("new", "")
                if not current_ok():
                    msg = "Your current password is wrong."
                elif new != form.get("again", ""):
                    msg = "The two new passwords aren't the same."
                else:
                    try:
                        acc.set_password(new)
                        return 303, "", {"Location": "/security?done=password"}
                    except ValueError as err:
                        msg = str(err)
            elif path == "/security/password/remove":
                if not current_ok():
                    msg = "Your current password is wrong."
                else:
                    acc.remove_password()
                    return 303, "", {"Location": "/security?done=removed"}
            elif path == "/security/passkey" and site:
                from .passkeys import PasskeyError, challenge_of, check_registration, unb64u
                try:
                    client = unb64u(form.get("client", ""))
                    if not acc.use_challenge(challenge_of(client), "register", now):
                        raise PasskeyError("too old: try again")
                    key = check_registration(raw_id=form.get("cred", ""), client_data_json=client,
                                             attestation_object=unb64u(form.get("att", "")),
                                             rp_id=site[0], origin=site[1])
                    acc.add_passkey(key.id, form.get("name", "").strip(), key.cose, key.sign_count, now)
                    return 303, "", {"Location": "/security?done=passkey"}
                except (PasskeyError, ValueError) as err:
                    msg = f"No passkey was added: {err}"
            elif path == "/security/passkey/remove":
                acc.remove_passkey(form.get("id", ""))
                return 303, "", {"Location": "/security"}
        return 200, self._security_page(msg), {}

    def _security_page(self, msg: str) -> str:
        acc = self.home.access
        site = self.passkey_site()
        has = acc.has_password()
        parts = ["<h1>Signing in</h1>"]
        if msg:
            parts.append(f'<p class="warn">{e(msg)}</p>')
        current = ('<label for="cur">Current password</label><input type="password" id="cur" name="current" '
                   'autocomplete="current-password" required>') if has else ""
        parts.append(f"""<h2>Password</h2><div class="card">
            <p class="muted">{'A password is set.' if has else 'No password yet: you sign in with a link from the server.'}
            At least 12 characters. After 10 wrong tries, password sign-in waits 15 minutes.</p>
            <form method="post" action="/security/password">{{csrf}}{current}
            <label for="new">New password</label><input type="password" id="new" name="new" autocomplete="new-password" required minlength="12">
            <label for="again">Again</label><input type="password" id="again" name="again" autocomplete="new-password" required minlength="12">
            <p><button>{'Change the password' if has else 'Set a password'}</button></p></form>""")
        if has:
            parts.append("""<form method="post" action="/security/password/remove">{csrf}
                <label for="cur2">To remove the password, your current one</label>
                <input type="password" id="cur2" name="current" autocomplete="current-password" required>
                <p><button class="danger">Remove the password</button></p></form>""")
        parts.append("</div>")
        keys = acc.passkeys()
        rows = "".join(
            f"""<div class="row"><span><b>{e(k['name'])}</b> <span class="muted">added {e(k['created'][:10])}
            {('· last used ' + e(k['used'][:10])) if k['used'] else '· not used yet'}</span></span>
            <form class="inline" method="post" action="/security/passkey/remove">{{csrf}}
            <input type="hidden" name="id" value="{e(k['id'])}"><button class="plain">Remove</button></form></div>"""
            for k in keys) or '<p class="muted">No passkeys yet.</p>'
        if site:
            add = ("""<form id="pkf" method="post" action="/security/passkey" class="row" style="margin-top:12px">{csrf}
                <input type="text" name="name" placeholder="name, e.g. my phone" style="flex:1" maxlength="60">
                <input type="hidden" name="cred"><input type="hidden" name="client"><input type="hidden" name="att">
                <button type="button" id="addpk">Add a passkey</button></form><p id="pkmsg" class="warn"></p>"""
                   + PASSKEY_ADD_JS)
        else:
            add = (f'<p class="muted">Passkeys need the site on HTTPS. On the server: '
                   f'<code>./hester open cloudflare</code> or <code>./hester open https</code>.</p>')
        parts.append(f"""<h2>Passkeys</h2><div class="card"><p class="muted">Sign in with your fingerprint,
            face or your device's PIN. Nothing to remember or to steal, and it doesn't work on a fake site.</p>
            {rows}{add}</div>""")
        parts.append("""<p class="muted">A link from the server (<code>./hester link</code>) always works too.
            Lost your password or a device? On the server, <code>./hester reset-login</code> removes the
            password, the passkeys and every session, and gives you a link.</p>""")
        return page("Signing in", "".join(parts))

    # ---------------------------------------------------------- routes

    def _route(self, method, path, query, form, cookie):
        h = self.home
        if path == "/logout" and method == "POST":
            h.access.end_session(cookie)
            return 303, "", {"Location": "/signed-out", "Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/"}
        if path == "/logout-all" and method == "POST":
            h.access.end_all_sessions()
            return 303, "", {"Location": "/signed-out", "Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/"}
        if path == "/security" and method == "GET":
            done = {"password": "Saved. Sign in with it from now on.", "removed": "The password is removed.",
                    "passkey": "The passkey is added."}.get((query.get("done") or [""])[0], "")
            body = self._security_page("")
            if done:
                body = body.replace("<h1>Signing in</h1>", f'<h1>Signing in</h1><p class="ok">{e(done)}</p>', 1)
            return 200, body, {}
        if path.startswith("/security/"):
            return self._security(method, path, form)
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
        if path == "/categories":
            return self._categories(method, form, query)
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
                f"""<div class="row"><span><b>{e(r['client'])}</b> asked {e(_what(r['collection']))}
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
            <div class="row"><span>Mail categories: who counts as bank, work, shopping...</span><a href="/categories">Change</a></div>
            <div class="row"><span>Signing in: {e(self._sign_in_summary())}</span><a href="/security">Change</a></div>
            <div class="row"><span class="muted">Bank and medical data never goes to any app, and neither
            does mail from senders you haven't put in a category.</span></div>
            </div><form method="post" action="/logout-all">{{csrf}}<button class="danger">Sign out everywhere</button></form>""")
        return page("Home", "".join(parts))

    # ---------------------------------------------------------- mail categories

    def _categories(self, method, form, query):
        from .categories import (PROTECTED, add_category, put, read_raw, remove_category, take_out,
                                 write_raw)
        h = self.home
        path = h.categories_path()
        data = read_raw(path)
        msg = ""
        if method == "POST":
            do = form.get("do", "")
            try:
                if do == "put":
                    value = form.get("value", "")
                    from .categories import SHARED_DOMAINS
                    domain = value.rsplit("@", 1)[-1].strip().lower()
                    if form.get("scope") == "domain" and "@" in value and domain not in SHARED_DOMAINS:
                        value = domain  # a shared provider (gmail.com) always goes by the address
                    added = put(data, form.get("category", ""), value)
                    write_raw(path, data)
                    return 303, "", {"Location": "/categories?done=" + quote(f"{added} is in {form['category']}")}
                if do == "out":
                    take_out(data, form.get("category", ""), form.get("value", ""))
                elif do == "add":
                    add_category(data, form.get("name", ""))
                elif do == "remove":
                    remove_category(data, form.get("category", ""))
                else:
                    raise ValueError("unknown action")
                write_raw(path, data)
                return 303, "", {"Location": "/categories"}
            except ValueError as err:
                msg = str(err)
        names = sorted(data, key=lambda c: (c not in PROTECTED, c))
        options = "".join(f'<option value="{e(c)}">{e(c)}</option>' for c in names)
        parts = ["<h1>Mail categories</h1>"]
        done = (query.get("done") or [""])[0]
        if done:
            parts.append(f'<p class="ok">{e(done)}.</p>')
        if msg:
            parts.append(f'<p class="warn">{e(msg)}</p>')
        parts.append("""<p class="muted">Who sent a message decides its category, never what the message says.
            Apps get mail only from categories you allowed them, never bank or medical, and never from a
            sender in no category.</p>""")

        # senders waiting to be sorted
        try:
            senders = h.recent_senders()
            err = ""
        except Exception as ex:  # noqa: BLE001: the mailbox may be unreachable; the rest of the page still works
            senders, err = [], f"Couldn't read the mailbox ({type(ex).__name__})."
        from .categories import SHARED_DOMAINS
        rows = []
        for s in senders:
            domain = s["address"].rsplit("@", 1)[1]
            scope = ("" if domain in SHARED_DOMAINS else
                     f"""<select name="scope" style="width:auto"><option value="address">this address</option>
                     <option value="domain">all of {e(domain)}</option></select>""")
            rows.append(f"""<form method="post" action="/categories" style="border-bottom:1px solid var(--line);padding:8px 0">{{csrf}}
                <div><b>{e(s['name'] or s['address'])}</b> <span class="muted">{e(s['address'])} · {e(s['n'])}
                message{'s' if s['n'] != 1 else ''}{'' if s['verified'] else ' · <span class="warn">not verified</span>'}</span></div>
                <div class="muted" style="font-size:14px">{e((s['subject'] or '')[:90])}</div>
                <div class="row" style="justify-content:flex-start;gap:8px;margin-top:4px">
                <input type="hidden" name="do" value="put"><input type="hidden" name="value" value="{e(s['address'])}">
                {scope}<select name="category" style="width:auto" required>
                <option value="" selected disabled>choose a category</option>{options}</select>
                <button>Put it there</button></div></form>""")
        waiting = "".join(rows) or f'<p class="muted">{e(err) if err else "Every sender from the last 30 days is sorted."}</p>'
        parts.append(f"""<h2>Senders to sort</h2><div class="card"><p class="muted">From the last 30 days, in no
            category yet. Their mail goes to no app until you put them somewhere.</p>{waiting}</div>""")

        # the categories themselves
        blocks = []
        for c in names:
            entries = [(v, "") for v in data[c].get("domains", [])] + [(v, "") for v in data[c].get("addresses", [])]
            items = "".join(
                f"""<form class="inline" method="post" action="/categories">{{csrf}}
                <input type="hidden" name="do" value="out"><input type="hidden" name="category" value="{e(c)}">
                <input type="hidden" name="value" value="{e(v)}"><code>{e(v)}</code>
                <button class="plain" title="Take it out" aria-label="Take {e(v)} out of {e(c)}">×</button></form> """
                for v, _ in entries) or '<span class="muted">nobody yet</span>'
            note = ' <span class="warn">· never to any app</span>' if c in PROTECTED else ""
            remove = "" if c in PROTECTED else f"""<form class="inline" method="post" action="/categories">{{csrf}}
                <input type="hidden" name="do" value="remove"><input type="hidden" name="category" value="{e(c)}">
                <button class="plain">Remove the category</button></form>"""
            blocks.append(f"""<div style="border-bottom:1px solid var(--line);padding:10px 0">
                <div class="row"><b>{e(c)}{note}</b>{remove}</div><div>{items}</div>
                <form method="post" action="/categories" class="row" style="margin-top:6px;justify-content:flex-start;gap:8px">{{csrf}}
                <input type="hidden" name="do" value="put"><input type="hidden" name="category" value="{e(c)}">
                <input type="text" name="value" placeholder="a domain (bank.co.il) or an address" style="flex:1;min-width:200px">
                <button class="plain">Add</button></form></div>""")
        parts.append(f"""<h2>Categories</h2><div class="card">{''.join(blocks)}
            <form method="post" action="/categories" class="row" style="margin-top:12px">{{csrf}}
            <input type="hidden" name="do" value="add">
            <input type="text" name="name" placeholder="a new category, e.g. school" style="flex:1" required>
            <button>Add a category</button></form></div>""")
        parts.append("""<p class="muted">A domain covers its subdomains too (bank.co.il covers mail.bank.co.il).
            Shared providers like gmail.com go by exact address. Apps can't change any of this.</p>""")
        return 200, page("Mail categories", "".join(parts)), {}

    def _sign_in_summary(self) -> str:
        acc = self.home.access
        n = len(acc.passkeys())
        ways = (["password"] if acc.has_password() else []) + ([f"{n} passkey{'s' if n != 1 else ''}"] if n else [])
        return ", ".join(ways + ["a link from the server"])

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
            cols = [c.name for c in collections if form.get(f"c_{c.name}") in ("read", "write")]
            write = [c.name for c in collections if form.get(f"c_{c.name}") == "write"]
            mail_mode = form.get("mail", "none")
            mail = None if mail_mode == "none" else [] if mail_mode == "all" else [
                c for c in h.categories() if form.get(f"m_{c}")]
            if mail_mode == "some" and not mail:
                mail = None
            set_permissions(h.rules_dir(), name, cols, mail, h.now().date().isoformat(), write)
            for c in cols + [f"write:{w}" for w in write] + ([MAIL] if mail is not None else []):
                h.access.clear_request(name, c)
            return 303, "", {"Location": f"/apps/{name}?saved=1"}
        p = permissions(h.rules_dir()).get(name, {"collections": [], "write": [], "mail": None})

        def level(c):
            return "write" if c in p["write"] else "read" if c in p["collections"] else "none"

        def choice(c):
            return "".join(
                f"""<label class="check"><input type="radio" name="c_{e(c.name)}" value="{v}"
                {'checked' if level(c.name) == v else ''}> {t}</label>"""
                for v, t in (("none", "No"), ("read", "Read"), ("write", "Read and write")))

        boxes = "".join(
            f"""<div style="border-bottom:1px solid var(--line);padding:8px 0">
            <div><b>{e(c.name)}</b> <span class="muted">· {e(c.description)}</span></div>
            <div style="display:flex;gap:18px;flex-wrap:wrap">{choice(c)}</div></div>"""
            for c in collections)
        mode = "none" if p["mail"] is None else "all" if p["mail"] == [] else "some"
        cats = "".join(
            f"""<label class="check"><input type="checkbox" name="m_{e(c)}" value="1"
            {'checked' if p['mail'] and c in p['mail'] else ''}> {e(c)}</label>"""
            for c in h.categories() if c not in ("bank", "medical"))
        radios = "".join(
            f"""<label class="check"><input type="radio" name="mail" value="{v}" {'checked' if mode == v else ''}> {t}</label>"""
            for v, t in (("none", "No mail"), ("all", "All sorted mail (not bank, not medical, not unsorted senders)"),
                         ("some", "Only these kinds:")))
        asked = [r for r in h.access.requests(name)]
        asked_html = "".join(f"<li>{e(_what(r['collection']))} ({e(r['n'])})</li>" for r in asked)
        body = f"""<h1>{e(name)}</h1>
            {'<p class="ok">Saved. It counts from the next call.</p>' if 'saved' in query else ''}
            {f'<div class="card"><b>It asked for, and didn&#39;t get:</b><ul>{asked_html}</ul></div>' if asked else ''}
            <form method="post" action="/apps/{e(name)}" class="card">{{csrf}}
            <h2 style="margin-top:0">What {e(name)} may see and change</h2>
            <p class="muted">"Read and write": it may also save new records there, and change or delete
            the ones it can see. What it writes is marked as written by {e(name)}.</p>{boxes}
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
        if client in h.clients.names() and re.fullmatch(r"(write:)?[a-z][a-z0-9_]{0,40}", collection):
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
    if collection.startswith("write:"):
        return f"to write to your {collection.removeprefix('write:')}"
    return "for your mail" if collection == MAIL else f"for your {collection}"


def _summary(p: dict | None) -> str:
    if not p or (not p["collections"] and p["mail"] is None):
        return "sees nothing"
    parts = [c + (" (writes)" if c in p.get("write", ()) else "") for c in p["collections"]]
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


_JSON = {"Content-Type": "application/json"}

# The browser half of passkeys. Plain strings (not f-strings): the braces are JavaScript.
_B64 = """const b=s=>Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));
const u=a=>btoa(String.fromCharCode(...new Uint8Array(a))).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');"""

PASSKEY_SIGN_IN_JS = """<script>""" + _B64 + """
document.getElementById('pk').onclick=async()=>{const m=document.getElementById('pkmsg');m.textContent='';
try{const o=await(await fetch('/login/passkey/options')).json();
const c=await navigator.credentials.get({publicKey:{challenge:b(o.challenge),rpId:o.rp,userVerification:'required',timeout:60000}});
const f=document.getElementById('pkf').elements;f.cred.value=u(c.rawId);f.client.value=u(c.response.clientDataJSON);
f.auth.value=u(c.response.authenticatorData);f.sig.value=u(c.response.signature);document.getElementById('pkf').submit();}
catch(err){m.textContent=' No passkey was used.';}};
</script>"""

PASSKEY_ADD_JS = """<script>""" + _B64 + """
document.getElementById('addpk').onclick=async()=>{const m=document.getElementById('pkmsg');m.textContent='';
try{const o=await(await fetch('/security/passkey/options')).json();
const c=await navigator.credentials.create({publicKey:{challenge:b(o.challenge),rp:{id:o.rp,name:'Hester'},
user:{id:b(o.user),name:o.name,displayName:o.name},
pubKeyCredParams:[{type:'public-key',alg:-7},{type:'public-key',alg:-8},{type:'public-key',alg:-257}],
authenticatorSelection:{residentKey:'required',userVerification:'required'},
excludeCredentials:o.exclude.map(i=>({type:'public-key',id:b(i)})),attestation:'none',timeout:120000}});
const f=document.getElementById('pkf').elements;f.cred.value=u(c.rawId);f.client.value=u(c.response.clientDataJSON);
f.att.value=u(c.response.attestationObject);document.getElementById('pkf').submit();}
catch(err){m.textContent='No passkey was added ('+err.name+').';}};
</script>"""


# ------------------------------------------------------------------ HTTP


SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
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
