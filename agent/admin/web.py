"""The Hester admin page: one admin creates and runs agents on a server.

Standard library only. Security, since this page holds everyone's keys:
  - the admin password is set from the command line, never from the page
    (`python -m agent admin password`), and stored as a scrypt hash;
  - sessions: random token in an HttpOnly, SameSite=Strict cookie (Secure when
    --https), 12 hours; every form carries a per-session CSRF token;
  - after 5 wrong passwords from one address, logins from it wait 15 minutes;
  - secrets are written to the agent's .env and never shown again;
  - strict Content-Security-Policy, no scripts at all, no framing;
  - it listens on 127.0.0.1 by default: put HTTPS (e.g. Caddy) or an SSH
    tunnel in front of it, never plain HTTP over the internet.
Only problems (crashes, bot output) are shown, not what people asked or got.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import shutil
import tempfile
import threading
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .. import log as flowlog
from ..approvals.telegram import find_chat_ids, http_call
from ..rules_file import load_policy, rule_files
from .common import LOCK_MINUTES, MAX_FAILS, SESSION_HOURS, Sessions, e, page  # noqa: F401  (MAX_FAILS: re-exported)
from .join import JoinApp
from .manager import MODELS, NAME, AgentError, AgentManager, Settings

MAX_BODY = 200_000

# ------------------------------------------------------------ password


def set_password(home: Path, password: str) -> None:
    if len(password) < 12:
        raise ValueError("the password needs at least 12 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    path = Path(home) / "admin.json"
    path.write_text(json.dumps({"salt": salt.hex(), "hash": digest.hex(), "n": 2 ** 14, "r": 8, "p": 1}),
                    encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def check_password(home: Path, password: str) -> bool:
    path = Path(home) / "admin.json"
    if not path.exists():
        return False
    d = json.loads(path.read_text(encoding="utf-8"))
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(d["salt"]), n=d["n"], r=d["r"], p=d["p"])
    return hmac.compare_digest(digest.hex(), d["hash"])


# ------------------------------------------------------------ sessions


# ------------------------------------------------------------ html


STATUS = {"running": "running", "stopped": "stopped", "crashed": "crashed, retrying", "starting": "starting",
          "unknown": "unknown (Docker doesn't answer)"}
SECRET_LABELS = {
    "OPENROUTER_API_KEY": ("OpenRouter key", "from openrouter.ai/keys"),
    "AGENT_IMAP_PASSWORD": ("Gmail app password", "myaccount.google.com/apppasswords (needs 2-step verification)"),
    "TELEGRAM_BOT_TOKEN": ("Telegram bot token", "from @BotFather. A separate bot for each agent"),
}


def missing_text(keys: list[str]) -> str:
    names = {k: v[0] for k, v in SECRET_LABELS.items()}
    names["TELEGRAM_CHAT"] = "Telegram connection"
    return ", ".join(names.get(k, k) for k in keys)


def hidden(csrf: str) -> str:
    return f'<input type="hidden" name="csrf" value="{e(csrf)}">'


def settings_fields(s: Settings | None) -> str:
    s = s or Settings(email="")
    opts = "".join(f'<option value="{e(m)}"{" selected" if m == s.model else ""}>{e(m)}</option>' for m in MODELS)
    return f"""
<label>Gmail address</label><input name="email" type="email" class="ltr" value="{e(s.email)}" required>
<div class="grid">
<div><label>Model</label><select name="model" class="ltr">{opts}</select></div>
<div><label>Days of mail to read</label><input name="days" type="number" min="1" max="60" value="{s.days}"></div>
<div><label>How long to wait for an approval (seconds)</label><input name="timeout_seconds" type="number" min="30" max="3600" value="{s.timeout_seconds}"></div>
<div><label>Most questions per hour</label><input name="max_per_hour" type="number" min="1" max="100" value="{s.max_per_hour}"></div>
</div>
<label><input type="checkbox" name="mailbox_actions"{" checked" if s.mailbox_actions else ""}> Tidy the mailbox (archive, labels, mark as read, trash)</label>
<div class="hint">Replies are always saved as drafts: the user presses Send.</div>"""


def secret_fields(have: dict[str, bool] | None) -> str:
    out = []
    for key, (label, hint) in SECRET_LABELS.items():
        is_set = bool(have and have.get(key))
        note = "Set. Leave empty to keep it" if is_set else hint
        if key == "AGENT_IMAP_PASSWORD" and not is_set:
            note += ". You can leave it empty: the user fills it in from the invite link"
        out.append(f'<label>{e(label)}</label><input name="{key}" type="password" autocomplete="off" class="ltr">'
                   f'<div class="hint">{e(note)}</div>')
    return "".join(out)


def settings_from(form: dict) -> Settings:
    def num(k, d):
        try:
            return int(form.get(k, d))
        except ValueError:
            raise AgentError(f"{k}: needs a number")
    return Settings(email=form.get("email", "").strip(), model=form.get("model", MODELS[0]), days=num("days", 7),
                    timeout_seconds=num("timeout_seconds", 300), max_per_hour=num("max_per_hour", 10),
                    mailbox_actions=form.get("mailbox_actions") == "on")


# ------------------------------------------------------------ app


class AdminApp:
    def __init__(self, manager: AgentManager, *, https: bool = False, telegram=http_call, sessions=None,
                 public_url: str = ""):
        self.m = manager
        self.public_url = public_url.rstrip("/")  # where invited people open their link
        self.https = https
        self.telegram = telegram  # token -> call(method, params); replaced in tests
        self.sessions = sessions or Sessions()

    # Each handler returns (status, headers, body).
    def handle(self, method: str, path: str, form: dict, token: str | None, ip: str):
        csrf = self.sessions.csrf(token)
        if path == "/login":
            return self.login(method, form, ip)
        if csrf is None:
            return 303, {"Location": "/login"}, b""
        if method == "POST" and not hmac.compare_digest(form.get("csrf", ""), csrf):
            return 403, {}, page("Error", '<div class="msg err">The form expired. Reload and try again.</div>', csrf=csrf)
        if method == "POST" and path == "/logout":
            self.sessions.end(token)
            return 303, {"Location": "/login", "Set-Cookie": self.cookie("", 0)}, b""
        try:
            if path == "/":
                return 200, {}, self.home(csrf, form.get("_msg", ""))
            if path == "/new":
                return self.new(method, form, csrf)
            parts = path.strip("/").split("/")
            if len(parts) >= 2 and parts[0] == "agent" and NAME.fullmatch(parts[1]) and parts[1] in self.m.names():
                return self.agent(method, parts[1], parts[2] if len(parts) > 2 else "", form, csrf)
        except AgentError as err:
            return 400, {}, page("Error", f'<div class="msg err">{e(err)}</div><a class="btn ghost" href="/">Back</a>',
                                 csrf=csrf)
        return 404, {}, page("Not found", "<p>Not found.</p>", csrf=csrf)

    def cookie(self, value: str, max_age: int) -> str:
        return (f"hester_admin={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
                + ("; Secure" if self.https else ""))

    def login(self, method: str, form: dict, ip: str):
        err = ""
        if not (self.m.home / "admin.json").exists():
            body = ('<div class="card"><h1>No admin password yet</h1><p>Set it on the server\'s command line:</p>'
                    '<pre>python -m agent admin password --home &lt;folder&gt;</pre></div>')
            return 200, {}, page("Log in", body, logged_in=False)
        if method == "POST":
            if self.sessions.locked(ip):
                err = f"Too many attempts. Try again in {LOCK_MINUTES} minutes."
            elif check_password(self.m.home, form.get("password", "")):
                token = self.sessions.new()
                return 303, {"Location": "/", "Set-Cookie": self.cookie(token, SESSION_HOURS * 3600)}, b""
            else:
                self.sessions.failed(ip)
                err = "Wrong password."
        body = (f'<div class="card" style="max-width:380px;margin:60px auto"><h1>Admin login</h1>'
                + (f'<div class="msg err">{e(err)}</div>' if err else "")
                + '<form method="post"><label>Password</label><input name="password" type="password" autofocus required>'
                  '<p><button>Log in</button></p></form></div>')
        return (401 if err else 200), {}, page("Log in", body, logged_in=False)

    def home(self, csrf: str, msg: str = ""):
        rows = []
        for name in self.m.names():
            i = self.m.info(name)
            missing = self.m.missing(name)
            rows.append(f'<tr><td><a href="/agent/{e(name)}">{e(name)}</a></td><td class="ltr">{e(i.settings.email)}</td>'
                        f'<td class="st-{i.status}">{STATUS[i.status]}</td>'
                        f'<td>{"missing: " + e(missing_text(missing)) if missing else "ready"}</td></tr>')
        table = ('<table><tr><th>Name</th><th>Email</th><th>Status</th><th>Setup</th></tr>' + "".join(rows) + "</table>"
                 if rows else '<p class="hint">No agents yet.</p>')
        return page("Agents", f'{msg}<div class="row" style="justify-content:space-between"><h1>Agents</h1>'
                              f'<a class="btn" href="/new">New agent</a></div><div class="card">{table}</div>', csrf=csrf)

    def new(self, method: str, form: dict, csrf: str):
        err = ""
        if method == "POST":
            name = form.get("name", "").strip().lower()
            try:
                self.m.create(name, settings_from(form), {k: form.get(k, "") for k in SECRET_LABELS})
                return 303, {"Location": f"/agent/{name}?m=created"}, b""
            except AgentError as x:
                err = str(x)
        body = (f'<h1>New agent</h1>' + (f'<div class="msg err">{e(err)}</div>' if err else "")
                + f'<form method="post">{hidden(csrf)}<div class="card"><h2>Details</h2>'
                  f'<label>Agent name</label><input name="name" class="ltr" pattern="[a-z][a-z0-9-]{{1,30}}" '
                  f'value="{e(form.get("name", ""))}" required><div class="hint">Lowercase, e.g. dana</div>'
                + settings_fields(settings_from(form) if method == "POST" and form.get("email") else None)
                + '</div><div class="card"><h2>Keys</h2>' + secret_fields(None)
                + '<div class="hint">Stored only in the agent\'s .env file and never shown again.</div></div>'
                  '<button>Create</button></form>')
        return (400 if err else 200), {}, page("New agent", body, csrf=csrf)

    def agent(self, method: str, name: str, action: str, form: dict, csrf: str):
        msg = ""
        if method == "POST":
            if action == "settings":
                self.m.save_settings(name, settings_from(form))
                msg = "Settings saved."
            elif action == "secrets":
                self.m.set_secrets(name, {k: form.get(k, "") for k in SECRET_LABELS})
                msg = "Keys updated."
            elif action == "start":
                self.m.start(name)
                msg = "The bot is starting."
            elif action == "stop":
                self.m.stop(name)
                msg = "The bot stopped."
            elif action == "telegram":
                return self.connect_telegram(name, form, csrf)
            elif action == "invite":
                if not self.public_url:
                    raise AgentError("Invites need a public address: start with --public-url https://...")
                token, _ = self.m.create_invite(name)
                link = f"{self.public_url.rstrip('/')}/join/{token}"
                extra = (f'<div class="card"><h2>Invite link</h2><p>Send this link to {e(name)}. '
                         f'It is shown only now, works for 7 days, and stops working once setup is done.</p>'
                         f'<pre>{e(link)}</pre></div>')
                return 200, {}, self.agent_page(name, csrf, extra=extra)
            elif action == "rules":
                return self.save_rules(name, form, csrf)
            elif action == "delete":
                if form.get("confirm", "") != name:
                    raise AgentError("To delete, type the agent's name")
                self.m.delete(name)
                return 303, {"Location": "/"}, b""
            else:
                raise AgentError("Unknown action")
            if action in ("settings", "secrets") and self.m.info(name).status == "running":
                self.m.restart(name)
                msg += " The bot restarted."
        elif form.get("m") == "created":
            msg = "Agent created. Now connect Telegram."
        return 200, {}, self.agent_page(name, csrf, msg)

    def agent_page(self, name: str, csrf: str, msg: str = "", err: str = "", extra: str = "") -> bytes:
        i = self.m.info(name)
        base = f"/agent/{e(name)}"
        running = i.status in ("running", "starting", "crashed", "unknown")
        if running:
            control = f'<form class="inline" method="post" action="{base}/stop">{hidden(csrf)}<button class="ghost">Stop</button></form>'
        else:
            control = f'<form class="inline" method="post" action="{base}/start">{hidden(csrf)}<button>Start</button></form>'
        missing = self.m.missing(name)
        tg = (f'<p>Connected (chat {i.chat_id}).</p>' if i.chat_id else
              '<p>Not connected yet. Ask the user to send any message to their bot in Telegram, then press:</p>')
        tg_form = ("" if running else
                   f'<form method="post" action="{base}/telegram">{hidden(csrf)}<button class="ghost">'
                   f'{"Reconnect" if i.chat_id else "Connect Telegram"}</button></form>')
        if running:
            tg += '<p class="hint">To reconnect, stop the bot first.</p>'
        problems = self.problems(name)
        invite_text = ("An invite is open. A new link cancels the old one." if self.m.invite_pending(name) else
                       "The user enters their own Gmail app password and connects Telegram, with a guide. "
                       "You prepare first: an OpenRouter key and a bot token.")
        rules = "".join(
            f'<form method="post" action="{base}/rules">{hidden(csrf)}<input type="hidden" name="file" value="{e(p.name)}">'
            f'<label class="ltr">{e(p.name)}</label><textarea name="text" spellcheck="false">{e(p.read_text(encoding="utf-8"))}</textarea>'
            f'<p><button class="ghost">Save {e(p.name)}</button></p></form>'
            for p in rule_files(self.m.folder(name) / "rules"))
        body = f"""
<div class="row" style="justify-content:space-between"><h1>{e(name)}</h1>
<div class="row"><span class="st-{i.status}">{STATUS[i.status]}</span>{control}</div></div>
{f'<div class="msg ok">{e(msg)}</div>' if msg else ""}{f'<div class="msg err">{e(err)}</div>' if err else ""}
{f'<div class="msg err">Missing to start: {e(missing_text(missing))}</div>' if missing else ""}
{extra}
<div class="card"><h2>Invite</h2><p>{invite_text}</p>
<form method="post" action="{base}/invite">{hidden(csrf)}<button class="ghost">{"New link" if self.m.invite_pending(name) else "Create an invite link"}</button></form></div>
<div class="card"><h2>Telegram</h2>{tg}{tg_form}</div>
<div class="card"><h2>Settings</h2><form method="post" action="{base}/settings">{hidden(csrf)}{settings_fields(i.settings)}
<p><button>Save</button></p></form></div>
<div class="card"><h2>Keys</h2><form method="post" action="{base}/secrets">{hidden(csrf)}{secret_fields(i.secrets_set)}
<p><button>Update</button></p></form></div>
<div class="card"><h2>Recent problems</h2>{problems}</div>
<div class="card"><h2>Rules</h2><p class="hint">Every save is checked before it is written. The bot reads the rules again on every request.</p>{rules}</div>
<div class="card"><h2>Delete</h2><form method="post" action="{base}/delete">{hidden(csrf)}
<label>Type <span class="ltr">{e(name)}</span> to delete the agent, its memory and its keys</label>
<div class="row"><input name="confirm" class="ltr" style="max-width:240px"><button class="danger">Delete</button></div></form></div>"""
        return page(name, body, csrf=csrf)

    def problems(self, name: str) -> str:
        """Crashes and the bot's own output: what's needed to fix things,
        without the owner's requests and answers."""
        folder = self.m.folder(name)
        crashes = [f"{x.get('ts', '')}  crashed while {x.get('stage', '?')}: {x.get('error', '')}"  # not the request
                   for x in flowlog.read(folder / "flows.jsonl") if x.get("type") == "error"][-10:]
        out = self.m.output_tail(name)
        if not crashes and not out:
            return '<p class="hint">None.</p>'
        return ((f"<pre>{e(chr(10).join(crashes))}</pre>" if crashes else "")
                + (f'<p class="hint">Bot output:</p><pre>{e(out)}</pre>' if out else ""))

    def connect_telegram(self, name: str, form: dict, csrf: str):
        if self.m.info(name).status in ("running", "starting", "crashed", "unknown"):
            raise AgentError("Stop the bot before connecting Telegram")
        token = self.m.secret(name, "TELEGRAM_BOT_TOKEN")
        if not token:
            raise AgentError("The Telegram bot token is missing")
        try:
            call = self.telegram(token)
            bot = call("getMe", {}).get("username", "")
            chats = find_chat_ids(call)
        except Exception as x:
            return 200, {}, self.agent_page(name, csrf, err=f"Telegram didn't answer: {type(x).__name__}. Check the token.")
        chosen = form.get("chat_id")
        if chosen:
            if not any(str(c) == chosen for c, _ in chats):
                raise AgentError("That chat is no longer in the list. Try again.")
            self.m.set_chat_id(name, int(chosen))
            return 200, {}, self.agent_page(name, csrf, msg="Telegram connected. You can start the bot.")
        if not chats:
            return 200, {}, self.agent_page(
                name, csrf, err=f"No messages to @{bot} yet. Ask the user to send it a message, then try again.")
        if len(chats) == 1:
            self.m.set_chat_id(name, chats[0][0])
            return 200, {}, self.agent_page(name, csrf, msg=f"Telegram connected to {chats[0][1] or chats[0][0]} through @{bot}.")
        choices = "".join(
            f'<form class="inline" method="post" action="/agent/{e(name)}/telegram">{hidden(csrf)}'
            f'<input type="hidden" name="chat_id" value="{c}"><button class="ghost">{e(n or c)}</button></form> '
            for c, n in chats)
        return 200, {}, self.agent_page(name, csrf, extra=f'<div class="card"><h2>Several people wrote to @{e(bot)}. Who is the owner?</h2>'
                                                         f'<div class="row">{choices}</div></div>')

    def save_rules(self, name: str, form: dict, csrf: str):
        folder = self.m.folder(name) / "rules"
        files = {p.name: p for p in rule_files(folder)}
        fname = form.get("file", "")
        if fname not in files:
            raise AgentError("Unknown rules file")
        text = form.get("text", "").replace("\r\n", "\n")
        with tempfile.TemporaryDirectory() as tmp:
            trial = Path(tmp) / "rules"
            shutil.copytree(folder, trial)
            (trial / fname).write_text(text, encoding="utf-8")
            try:
                load_policy(trial)
            except Exception as x:
                return 400, {}, self.agent_page(name, csrf, err=f"{fname} was not saved: {x}")
        files[fname].write_text(text, encoding="utf-8")
        return 200, {}, self.agent_page(name, csrf, msg=f"{fname} saved.")


# ------------------------------------------------------------ join (public)


# ------------------------------------------------------------ http


def make_handler(app: AdminApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Hester"
        sys_version = ""

        def _go(self, method: str):
            url = urlsplit(self.path)
            form = {k: v[0] for k, v in parse_qs(url.query).items()}
            if method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    return self._send(413, {}, b"too large")
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8", "replace"),
                                                     keep_blank_values=True).items()}
            jar = cookies.SimpleCookie(self.headers.get("Cookie") or "")
            token = jar["hester_admin"].value if "hester_admin" in jar else None
            ip = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip() if app.https else ""
            status, headers, body = app.handle(method, url.path, form, token, ip or self.client_address[0])
            self._send(status, headers, body)

        def _send(self, status, headers, body):
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                             "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def log_message(self, fmt, *args):  # no query strings or form data in logs
            pass

    return Handler


def make_runner(kind: str):
    """None = a local process per bot; "docker" = a container per bot."""
    if kind != "docker":
        return None
    import os

    from .docker import DockerRunner, http_transport
    return DockerRunner(http_transport(os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")),
                        image=os.environ.get("HESTER_IMAGE", "hester:latest"),
                        volume=os.environ.get("HESTER_VOLUME", "hester-home"))


def serve_join(home: Path, host: str, port: int, admin_name: str = "") -> None:
    """Only the invite pages, for the public container. It can write an
    agent's Gmail password and chat id and mark it enabled, nothing more: it
    has no Docker access, and the admin side starts the container."""
    manager = AgentManager(Path(home), launch=False)
    server = ThreadingHTTPServer((host, port), make_handler(JoinApp(manager, admin_name=admin_name)))
    print(f"Hester invite pages on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def serve(home: Path, host: str = "127.0.0.1", port: int = 8080, https: bool = False, *,
          public_url: str = "", join_host: str = "127.0.0.1", join_port: int = 8081, admin_name: str = "",
          runner: str = "process") -> None:
    manager = AgentManager(Path(home), runner=make_runner(runner))
    manager.run_supervisor()
    app = AdminApp(manager, https=https, public_url=public_url)
    server = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"Hester admin on http://{host}:{port}  (agents in {Path(home) / 'agents'})", flush=True)
    if public_url and join_port:
        # Invite pages on their own port: only /join/... exists there, so the
        # admin page never has to face the internet.
        join = ThreadingHTTPServer((join_host, join_port),
                                   make_handler(JoinApp(manager, admin_name=admin_name)))
        threading.Thread(target=join.serve_forever, daemon=True, name="hester-join").start()
        print(f"invite pages on http://{join_host}:{join_port}  (public as {public_url})", flush=True)
    if not (Path(home) / "admin.json").exists():
        print("no admin password yet: python -m agent admin password --home " + str(home), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.stop_all()
