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


STATUS = {"running": "רץ", "stopped": "עצור", "crashed": "קרס, מנסה שוב", "starting": "מתחיל",
          "unknown": "לא ידוע (Docker לא עונה)"}
SECRET_LABELS = {
    "OPENROUTER_API_KEY": ("מפתח OpenRouter", "מ-openrouter.ai/keys"),
    "AGENT_IMAP_PASSWORD": ("סיסמת אפליקציה של Gmail", "myaccount.google.com/apppasswords (צריך אימות דו-שלבי)"),
    "TELEGRAM_BOT_TOKEN": ("טוקן של בוט טלגרם", "מ-@BotFather. בוט נפרד לכל סוכן"),
}


def missing_text(keys: list[str]) -> str:
    names = {k: v[0] for k, v in SECRET_LABELS.items()}
    names["TELEGRAM_CHAT"] = "חיבור טלגרם"
    return ", ".join(names.get(k, k) for k in keys)


def hidden(csrf: str) -> str:
    return f'<input type="hidden" name="csrf" value="{e(csrf)}">'


def settings_fields(s: Settings | None) -> str:
    s = s or Settings(email="")
    opts = "".join(f'<option value="{e(m)}"{" selected" if m == s.model else ""}>{e(m)}</option>' for m in MODELS)
    return f"""
<label>כתובת Gmail</label><input name="email" type="email" class="ltr" value="{e(s.email)}" required>
<div class="grid">
<div><label>מודל</label><select name="model" class="ltr">{opts}</select></div>
<div><label>כמה ימים אחורה לקרוא</label><input name="days" type="number" min="1" max="60" value="{s.days}"></div>
<div><label>כמה זמן לחכות לאישור (שניות)</label><input name="timeout_seconds" type="number" min="30" max="3600" value="{s.timeout_seconds}"></div>
<div><label>מקסימום שאלות בשעה</label><input name="max_per_hour" type="number" min="1" max="100" value="{s.max_per_hour}"></div>
</div>
<label><input type="checkbox" name="mailbox_actions"{" checked" if s.mailbox_actions else ""}> סידור התיבה (ארכוב, תוויות, סימון כנקרא, אשפה)</label>
<div class="hint">תשובות נשמרות תמיד כטיוטות: המשתמש לוחץ שלח בעצמו.</div>"""


def secret_fields(have: dict[str, bool] | None) -> str:
    out = []
    for key, (label, hint) in SECRET_LABELS.items():
        is_set = bool(have and have.get(key))
        note = "מוגדר. השאר ריק כדי לא לשנות" if is_set else hint
        if key == "AGENT_IMAP_PASSWORD" and not is_set:
            note += ". אפשר להשאיר ריק: המשתמש ימלא בעצמו בקישור ההזמנה"
        out.append(f'<label>{e(label)}</label><input name="{key}" type="password" autocomplete="off" class="ltr">'
                   f'<div class="hint">{e(note)}</div>')
    return "".join(out)


def settings_from(form: dict) -> Settings:
    def num(k, d):
        try:
            return int(form.get(k, d))
        except ValueError:
            raise AgentError(f"{k}: צריך מספר")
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
            return 403, {}, page("שגיאה", '<div class="msg err">הטופס פג תוקף. רענן ונסה שוב.</div>', csrf=csrf)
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
            return 400, {}, page("שגיאה", f'<div class="msg err">{e(err)}</div><a class="btn ghost" href="/">חזרה</a>',
                                 csrf=csrf)
        return 404, {}, page("לא נמצא", "<p>לא נמצא.</p>", csrf=csrf)

    def cookie(self, value: str, max_age: int) -> str:
        return (f"hester_admin={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
                + ("; Secure" if self.https else ""))

    def login(self, method: str, form: dict, ip: str):
        err = ""
        if not (self.m.home / "admin.json").exists():
            body = ('<div class="card"><h1>אין עדיין סיסמת מנהל</h1><p>קבע אותה בשורת הפקודה בשרת:</p>'
                    '<pre>python -m agent admin password --home &lt;תיקייה&gt;</pre></div>')
            return 200, {}, page("כניסה", body, logged_in=False)
        if method == "POST":
            if self.sessions.locked(ip):
                err = f"יותר מדי ניסיונות. נסה שוב בעוד {LOCK_MINUTES} דקות."
            elif check_password(self.m.home, form.get("password", "")):
                token = self.sessions.new()
                return 303, {"Location": "/", "Set-Cookie": self.cookie(token, SESSION_HOURS * 3600)}, b""
            else:
                self.sessions.failed(ip)
                err = "סיסמה שגויה."
        body = (f'<div class="card" style="max-width:380px;margin:60px auto"><h1>כניסת מנהל</h1>'
                + (f'<div class="msg err">{e(err)}</div>' if err else "")
                + '<form method="post"><label>סיסמה</label><input name="password" type="password" autofocus required>'
                  '<p><button>כניסה</button></p></form></div>')
        return (401 if err else 200), {}, page("כניסה", body, logged_in=False)

    def home(self, csrf: str, msg: str = ""):
        rows = []
        for name in self.m.names():
            i = self.m.info(name)
            missing = self.m.missing(name)
            rows.append(f'<tr><td><a href="/agent/{e(name)}">{e(name)}</a></td><td class="ltr">{e(i.settings.email)}</td>'
                        f'<td class="st-{i.status}">{STATUS[i.status]}</td>'
                        f'<td>{"חסר: " + e(missing_text(missing)) if missing else "מוכן"}</td></tr>')
        table = ('<table><tr><th>שם</th><th>מייל</th><th>מצב</th><th>הקמה</th></tr>' + "".join(rows) + "</table>"
                 if rows else '<p class="hint">אין עדיין סוכנים.</p>')
        return page("סוכנים", f'{msg}<div class="row" style="justify-content:space-between"><h1>סוכנים</h1>'
                              f'<a class="btn" href="/new">סוכן חדש</a></div><div class="card">{table}</div>', csrf=csrf)

    def new(self, method: str, form: dict, csrf: str):
        err = ""
        if method == "POST":
            name = form.get("name", "").strip().lower()
            try:
                self.m.create(name, settings_from(form), {k: form.get(k, "") for k in SECRET_LABELS})
                return 303, {"Location": f"/agent/{name}?m=created"}, b""
            except AgentError as x:
                err = str(x)
        body = (f'<h1>סוכן חדש</h1>' + (f'<div class="msg err">{e(err)}</div>' if err else "")
                + f'<form method="post">{hidden(csrf)}<div class="card"><h2>פרטים</h2>'
                  f'<label>שם הסוכן</label><input name="name" class="ltr" pattern="[a-z][a-z0-9-]{{1,30}}" '
                  f'value="{e(form.get("name", ""))}" required><div class="hint">באנגלית, למשל dana</div>'
                + settings_fields(settings_from(form) if method == "POST" and form.get("email") else None)
                + '</div><div class="card"><h2>מפתחות</h2>' + secret_fields(None)
                + '<div class="hint">נשמרים רק בקובץ ‎.env‏ של הסוכן ולא מוצגים שוב.</div></div>'
                  '<button>יצירה</button></form>')
        return (400 if err else 200), {}, page("סוכן חדש", body, csrf=csrf)

    def agent(self, method: str, name: str, action: str, form: dict, csrf: str):
        msg = ""
        if method == "POST":
            if action == "settings":
                self.m.save_settings(name, settings_from(form))
                msg = "ההגדרות נשמרו."
            elif action == "secrets":
                self.m.set_secrets(name, {k: form.get(k, "") for k in SECRET_LABELS})
                msg = "המפתחות עודכנו."
            elif action == "start":
                self.m.start(name)
                msg = "הבוט מופעל."
            elif action == "stop":
                self.m.stop(name)
                msg = "הבוט נעצר."
            elif action == "telegram":
                return self.connect_telegram(name, form, csrf)
            elif action == "invite":
                if not self.public_url:
                    raise AgentError("כדי לשלוח הזמנות צריך כתובת ציבורית: הפעל עם --public-url https://...")
                token, _ = self.m.create_invite(name)
                link = f"{self.public_url.rstrip('/')}/join/{token}"
                extra = (f'<div class="card"><h2>קישור ההזמנה</h2><p>שלח את הקישור הזה ל-{e(name)}. '
                         f'הוא מוצג רק עכשיו, תקף 7 ימים, ומפסיק לעבוד כשההקמה מסתיימת.</p>'
                         f'<pre>{e(link)}</pre></div>')
                return 200, {}, self.agent_page(name, csrf, extra=extra)
            elif action == "rules":
                return self.save_rules(name, form, csrf)
            elif action == "delete":
                if form.get("confirm", "") != name:
                    raise AgentError("כדי למחוק, הקלד את שם הסוכן")
                self.m.delete(name)
                return 303, {"Location": "/"}, b""
            else:
                raise AgentError("פעולה לא מוכרת")
            if action in ("settings", "secrets") and self.m.info(name).status == "running":
                self.m.restart(name)
                msg += " הבוט הופעל מחדש."
        elif form.get("m") == "created":
            msg = "הסוכן נוצר. עכשיו חבר את הטלגרם."
        return 200, {}, self.agent_page(name, csrf, msg)

    def agent_page(self, name: str, csrf: str, msg: str = "", err: str = "", extra: str = "") -> bytes:
        i = self.m.info(name)
        base = f"/agent/{e(name)}"
        running = i.status in ("running", "starting", "crashed", "unknown")
        if running:
            control = f'<form class="inline" method="post" action="{base}/stop">{hidden(csrf)}<button class="ghost">עצירה</button></form>'
        else:
            control = f'<form class="inline" method="post" action="{base}/start">{hidden(csrf)}<button>הפעלה</button></form>'
        missing = self.m.missing(name)
        tg = (f'<p>מחובר (chat {i.chat_id}).</p>' if i.chat_id else
              '<p>עוד לא מחובר. בקש מהמשתמש לשלוח הודעה כלשהי לבוט שלו בטלגרם, ואז לחץ:</p>')
        tg_form = ("" if running else
                   f'<form method="post" action="{base}/telegram">{hidden(csrf)}<button class="ghost">'
                   f'{"חבר מחדש" if i.chat_id else "חבר טלגרם"}</button></form>')
        if running:
            tg += '<p class="hint">כדי לחבר מחדש, עצור קודם את הבוט.</p>'
        problems = self.problems(name)
        invite_text = ("יש הזמנה פתוחה. קישור חדש מבטל את הקודם." if self.m.invite_pending(name) else
                       "המשתמש ממלא בעצמו את סיסמת האפליקציה של Gmail ומחבר את הטלגרם, לפי מדריך. "
                       "אתה מכין קודם: מפתח OpenRouter וטוקן בוט.")
        rules = "".join(
            f'<form method="post" action="{base}/rules">{hidden(csrf)}<input type="hidden" name="file" value="{e(p.name)}">'
            f'<label class="ltr">{e(p.name)}</label><textarea name="text" spellcheck="false">{e(p.read_text(encoding="utf-8"))}</textarea>'
            f'<p><button class="ghost">שמירת {e(p.name)}</button></p></form>'
            for p in rule_files(self.m.folder(name) / "rules"))
        body = f"""
<div class="row" style="justify-content:space-between"><h1>{e(name)}</h1>
<div class="row"><span class="st-{i.status}">{STATUS[i.status]}</span>{control}</div></div>
{f'<div class="msg ok">{e(msg)}</div>' if msg else ""}{f'<div class="msg err">{e(err)}</div>' if err else ""}
{f'<div class="msg err">חסר להפעלה: {e(missing_text(missing))}</div>' if missing else ""}
{extra}
<div class="card"><h2>הזמנה</h2><p>{invite_text}</p>
<form method="post" action="{base}/invite">{hidden(csrf)}<button class="ghost">{"קישור חדש" if self.m.invite_pending(name) else "צור קישור הזמנה"}</button></form></div>
<div class="card"><h2>טלגרם</h2>{tg}{tg_form}</div>
<div class="card"><h2>הגדרות</h2><form method="post" action="{base}/settings">{hidden(csrf)}{settings_fields(i.settings)}
<p><button>שמירה</button></p></form></div>
<div class="card"><h2>מפתחות</h2><form method="post" action="{base}/secrets">{hidden(csrf)}{secret_fields(i.secrets_set)}
<p><button>עדכון</button></p></form></div>
<div class="card"><h2>בעיות אחרונות</h2>{problems}</div>
<div class="card"><h2>כללים</h2><p class="hint">כל שמירה נבדקת לפני שהיא נכתבת. הבוט קורא כללים מחדש בכל בקשה.</p>{rules}</div>
<div class="card"><h2>מחיקה</h2><form method="post" action="{base}/delete">{hidden(csrf)}
<label>הקלד <span class="ltr">{e(name)}</span> כדי למחוק את הסוכן, הזיכרון והמפתחות שלו</label>
<div class="row"><input name="confirm" class="ltr" style="max-width:240px"><button class="danger">מחיקה</button></div></form></div>"""
        return page(name, body, csrf=csrf)

    def problems(self, name: str) -> str:
        """Crashes and the bot's own output: what's needed to fix things,
        without the owner's requests and answers."""
        folder = self.m.folder(name)
        crashes = [f"{x.get('ts', '')}  crashed while {x.get('stage', '?')}: {x.get('error', '')}"  # not the request
                   for x in flowlog.read(folder / "flows.jsonl") if x.get("type") == "error"][-10:]
        out = self.m.output_tail(name)
        if not crashes and not out:
            return '<p class="hint">אין.</p>'
        return ((f"<pre>{e(chr(10).join(crashes))}</pre>" if crashes else "")
                + (f'<p class="hint">פלט הבוט:</p><pre>{e(out)}</pre>' if out else ""))

    def connect_telegram(self, name: str, form: dict, csrf: str):
        if self.m.info(name).status in ("running", "starting", "crashed", "unknown"):
            raise AgentError("עצור את הבוט לפני חיבור הטלגרם")
        token = self.m.secret(name, "TELEGRAM_BOT_TOKEN")
        if not token:
            raise AgentError("חסר טוקן של בוט טלגרם")
        try:
            call = self.telegram(token)
            bot = call("getMe", {}).get("username", "")
            chats = find_chat_ids(call)
        except Exception as x:
            return 200, {}, self.agent_page(name, csrf, err=f"טלגרם לא ענה: {type(x).__name__}. בדוק את הטוקן.")
        chosen = form.get("chat_id")
        if chosen:
            if not any(str(c) == chosen for c, _ in chats):
                raise AgentError("הצ'אט הזה כבר לא ברשימה. נסה שוב.")
            self.m.set_chat_id(name, int(chosen))
            return 200, {}, self.agent_page(name, csrf, msg="טלגרם מחובר. אפשר להפעיל.")
        if not chats:
            return 200, {}, self.agent_page(
                name, csrf, err=f"עוד אין הודעות ל-@{bot}. בקש מהמשתמש לשלוח לו הודעה ונסה שוב.")
        if len(chats) == 1:
            self.m.set_chat_id(name, chats[0][0])
            return 200, {}, self.agent_page(name, csrf, msg=f"טלגרם מחובר ל-{chats[0][1] or chats[0][0]} דרך @{bot}.")
        choices = "".join(
            f'<form class="inline" method="post" action="/agent/{e(name)}/telegram">{hidden(csrf)}'
            f'<input type="hidden" name="chat_id" value="{c}"><button class="ghost">{e(n or c)}</button></form> '
            for c, n in chats)
        return 200, {}, self.agent_page(name, csrf, extra=f'<div class="card"><h2>כמה אנשים כתבו ל-@{e(bot)}. מי הבעלים?</h2>'
                                                         f'<div class="row">{choices}</div></div>')

    def save_rules(self, name: str, form: dict, csrf: str):
        folder = self.m.folder(name) / "rules"
        files = {p.name: p for p in rule_files(folder)}
        fname = form.get("file", "")
        if fname not in files:
            raise AgentError("קובץ כללים לא מוכר")
        text = form.get("text", "").replace("\r\n", "\n")
        with tempfile.TemporaryDirectory() as tmp:
            trial = Path(tmp) / "rules"
            shutil.copytree(folder, trial)
            (trial / fname).write_text(text, encoding="utf-8")
            try:
                load_policy(trial)
            except Exception as x:
                return 400, {}, self.agent_page(name, csrf, err=f"{fname} לא נשמר: {x}")
        files[fname].write_text(text, encoding="utf-8")
        return 200, {}, self.agent_page(name, csrf, msg=f"{fname} נשמר.")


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
