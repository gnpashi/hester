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
import html
import json
import re
import secrets
import shutil
import tempfile
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .. import log as flowlog
from ..approvals.telegram import find_chat_ids, http_call
from ..rules_file import load_policy, rule_files
from .manager import MODELS, NAME, AgentError, AgentManager, Settings, check_gmail, find_start_chat

SESSION_HOURS = 12
MAX_FAILS = 5
LOCK_MINUTES = 15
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


class Sessions:
    def __init__(self, clock=time.time):
        self.clock = clock
        self._s: dict[str, tuple[float, str]] = {}
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def new(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._s[token] = (self.clock() + SESSION_HOURS * 3600, secrets.token_urlsafe(24))
        return token

    def csrf(self, token: str | None) -> str | None:
        with self._lock:
            entry = self._s.get(token or "")
            if not entry or entry[0] < self.clock():
                self._s.pop(token or "", None)
                return None
            return entry[1]

    def end(self, token: str | None) -> None:
        with self._lock:
            self._s.pop(token or "", None)

    def locked(self, ip: str) -> bool:
        with self._lock:
            recent = [t for t in self._fails.get(ip, []) if self.clock() - t < LOCK_MINUTES * 60]
            self._fails[ip] = recent
            return len(recent) >= MAX_FAILS

    def failed(self, ip: str) -> None:
        with self._lock:
            self._fails.setdefault(ip, []).append(self.clock())


# ------------------------------------------------------------ html

CSS = """
:root{--bg:#f7f6fb;--card:#fff;--ink:#22202b;--muted:#6b6780;--line:#e3e0ee;--brand:#8E7FB8;--brand-ink:#fff;
--ok:#2f7d4f;--bad:#b3261e;--warn:#8a5a00}
@media (prefers-color-scheme:dark){:root{--bg:#17161c;--card:#211f29;--ink:#ecebf2;--muted:#a19db5;--line:#34313f;
--ok:#6fcf97;--bad:#ff8a80;--warn:#f2c94c}}
a{color:var(--brand)}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}
header{display:flex;align-items:center;justify-content:space-between;padding:12px 20px;border-bottom:1px solid var(--line);background:var(--card)}
header a{color:var(--ink);text-decoration:none;font-weight:600;font-size:18px}
main{max-width:860px;margin:24px auto;padding:0 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin-bottom:16px}
h1{font-size:22px;margin:0 0 16px}h2{font-size:17px;margin:0 0 12px}
table{width:100%;border-collapse:collapse}td,th{padding:8px 6px;border-bottom:1px solid var(--line);text-align:start}
th{color:var(--muted);font-weight:500;font-size:13px}
label{display:block;margin:10px 0 4px;font-weight:500}.hint{color:var(--muted);font-size:13px;margin-top:2px}
input,select,textarea{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit}
textarea{font-family:ui-monospace,monospace;font-size:13px;direction:ltr;min-height:220px}
input[type=checkbox]{width:auto}
button,.btn{display:inline-block;padding:8px 14px;border-radius:8px;border:1px solid var(--brand);background:var(--brand);color:var(--brand-ink);font:inherit;cursor:pointer;text-decoration:none}
button.ghost,.btn.ghost{background:transparent;color:var(--ink);border-color:var(--line)}
button.danger{background:var(--bad);border-color:var(--bad)}
form.inline{display:inline}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 16px}@media (max-width:640px){.grid{grid-template-columns:1fr}}
.msg{padding:10px 14px;border-radius:8px;margin-bottom:16px;border:1px solid var(--line)}
.msg.err{border-color:var(--bad);color:var(--bad)}.msg.ok{border-color:var(--ok);color:var(--ok)}
.st-running{color:var(--ok)}.st-crashed{color:var(--bad)}.st-starting,.st-unknown{color:var(--warn)}.st-stopped{color:var(--muted)}
pre{white-space:pre-wrap;direction:ltr;text-align:left;background:var(--bg);padding:10px;border-radius:8px;font-size:12.5px;max-height:360px;overflow:auto}
.ltr{direction:ltr;unicode-bidi:embed}
"""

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


def e(x) -> str:
    return html.escape(str(x), quote=True)


def page(title: str, body: str, *, logged_in: bool = True, csrf: str = "",
         header: str = '<a href="/">Hester · ניהול</a>') -> bytes:
    logout = (f'<form class="inline" method="post" action="/logout"><input type="hidden" name="csrf" value="{e(csrf)}">'
              f'<button class="ghost">יציאה</button></form>') if logged_in else ""
    return f"""<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)} · Hester</title>
<style>{CSS}</style></head><body><header>{header}{logout}</header>
<main>{body}</main></body></html>""".encode()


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

GMAIL_GUIDE = """
<ol>
<li>ודא שיש לך <b>אימות דו-שלבי</b> בחשבון Google:
<a class="ltr" href="https://myaccount.google.com/signinoptions/two-step-verification" rel="noreferrer" target="_blank">myaccount.google.com/signinoptions/two-step-verification</a>.
בלי זה Google לא נותן ליצור סיסמת אפליקציה.</li>
<li>פתח <a class="ltr" href="https://myaccount.google.com/apppasswords" rel="noreferrer" target="_blank">myaccount.google.com/apppasswords</a>
(התחבר עם <span class="ltr">{email}</span>).</li>
<li>בשם האפליקציה כתוב <b>Hester</b> ולחץ <b>צור</b>.</li>
<li>Google מציג סיסמה של 16 אותיות. העתק אותה לכאן (אפשר עם הרווחים).</li>
</ol>
<p class="hint">זו לא הסיסמה הרגילה שלך, והיא נותנת גישה רק למייל. אפשר לבטל אותה בכל רגע באותו עמוד,
ואז Hester מפסיקה לעבוד מיד. אם אין לך את האפשרות הזו, ייתכן שהחשבון שייך לארגון שחוסם אותה: ספר למי ששלח לך את הקישור.</p>
"""


class JoinApp:
    """The page an invited person opens: no login, the link itself is the key.
    It can only fill in that one agent's Gmail app password and Telegram chat,
    and it stops working once the setup is done."""

    def __init__(self, manager: AgentManager, *, telegram=http_call, gmail_check=check_gmail, admin_name: str = ""):
        self.m = manager
        self.telegram = telegram
        self.gmail_check = gmail_check
        self.admin_name = admin_name
        self.https = True  # always behind an HTTPS proxy: the client address comes from it
        self.sessions = Sessions()  # only for counting bad links per address

    def handle(self, method: str, path: str, form: dict, token, ip: str):
        parts = path.strip("/").split("/")
        if len(parts) < 2 or parts[0] != "join":
            return 404, {}, self.page("לא נמצא", "<p>לא נמצא.</p>")
        if self.sessions.locked(ip):
            return 429, {}, self.page("נסה מאוחר יותר", "<p>יותר מדי ניסיונות. נסה שוב מאוחר יותר.</p>")
        name = self.m.invite_for(parts[1])
        if name is None:
            self.sessions.failed(ip)
            return 404, {}, self.page("הקישור לא תקף", '<div class="card"><h1>הקישור לא תקף</h1>'
                                      '<p>אולי פג תוקפו או שההקמה כבר הסתיימה. בקש קישור חדש ממי ששלח לך.</p></div>')
        base = f"/join/{parts[1]}"
        step = parts[2] if len(parts) > 2 else ""
        err = ""
        if method == "POST" and step == "gmail":
            err = self.save_gmail(name, form)
            if not err:
                return 303, {"Location": base}, b""
        elif method == "POST" and step == "telegram":
            err = self.connect(name)
            if not err and not self.m.invite_pending(name):
                return 200, {}, self.join_page(name, base)  # done: the link no longer opens
            if not err:
                return 303, {"Location": base}, b""
        elif method == "POST":
            return 404, {}, self.page("לא נמצא", "<p>לא נמצא.</p>")
        return (400 if err else 200), {}, self.join_page(name, base, err)

    def page(self, title: str, body: str) -> bytes:
        return page(title, body, logged_in=False, header="<span>Hester</span>")

    def save_gmail(self, name: str, form: dict) -> str:
        if form.get("consent") != "on":
            return "צריך לסמן שקראת והבנת לאן המיילים עוברים."
        password = "".join((form.get("password") or "").split())
        if not re.fullmatch(r"[A-Za-z]{16}", password):
            return "סיסמת אפליקציה היא 16 אותיות באנגלית. העתק אותה שוב מ-Google."
        problem = self.gmail_check(self.m.settings(name).email, password)
        if problem:
            return problem
        self.m.set_secrets(name, {"AGENT_IMAP_PASSWORD": password})
        return ""

    def connect(self, name: str) -> str:
        token = self.m.secret(name, "TELEGRAM_BOT_TOKEN")
        code = self.m.invite_code(name)
        if not token or not code:
            return "הבוט עוד לא מוכן. ספר למי ששלח לך את הקישור."
        try:
            found = find_start_chat(self.telegram(token), code)
        except Exception as x:
            return f"טלגרם לא ענה ({type(x).__name__}). נסה שוב בעוד דקה."
        if not found:
            return "עוד לא ראיתי את ההודעה. לחץ על הקישור לבוט, ואז על Start בטלגרם, וחזור לכאן."
        self.m.set_chat_id(name, found[0])
        if not self.m.missing(name):
            self.m.end_invite(name)  # the link is used up
            self.m.start(name)
        return ""

    def join_page(self, name: str, base: str, err: str = "") -> bytes:
        s = self.m.settings(name)
        have = self.m.secrets_set(name)
        who = f" של {e(self.admin_name)}" if self.admin_name else ""
        intro = (f'<h1>הקמת Hester עבור <span class="ltr">{e(s.email)}</span></h1>'
                 f'<p>Hester היא עוזרת למייל שעובדת דרך טלגרם. שני צעדים קצרים ואתה בפנים.</p>')
        error = f'<div class="msg err">{e(err)}</div>' if err else ""
        if have["AGENT_IMAP_PASSWORD"]:
            step1 = '<div class="card"><h2>1. גישה ל-Gmail ✓</h2><p class="hint">נשמר ונבדק.</p></div>'
        else:
            step1 = (f'<div class="card"><h2>1. גישה ל-Gmail</h2>{GMAIL_GUIDE.format(email=e(s.email))}'
                     f'<form method="post" action="{base}/gmail">'
                     f'<label>סיסמת אפליקציה</label><input name="password" class="ltr" autocomplete="off" '
                     f'placeholder="xxxx xxxx xxxx xxxx" required>'
                     f'<label><input type="checkbox" name="consent" required> הבנתי: המיילים שלי נקראים בשרת{who} '
                     f'ונשלחים לקריאה למודל בינה מלאכותית דרך <span class="ltr">OpenRouter</span>. Hester לא שולחת מייל בשמי: היא שומרת טיוטות, '
                     f'ושואלת אותי בטלגרם לפני כל דבר שהכללים לא מתירים.</label>'
                     f'<p><button>בדיקה ושמירה</button></p></form>'
                     f'<p class="hint">הסיסמה נבדקת מול Gmail לפני שהיא נשמרת, ולא מוצגת שוב לאף אחד.</p></div>')
        if self.m.chat_id(name):
            step2 = '<div class="card"><h2>2. טלגרם ✓</h2></div>'
        elif not have["AGENT_IMAP_PASSWORD"]:
            step2 = '<div class="card"><h2>2. טלגרם</h2><p class="hint">אחרי הצעד הראשון.</p></div>'
        else:
            link = self.bot_link(name)
            step2 = (f'<div class="card"><h2>2. טלגרם</h2><ol>'
                     f'<li>אם אין לך טלגרם, התקן אותו בטלפון.</li>'
                     f'<li>פתח את הבוט שלך: {link}</li>'
                     f'<li>בטלגרם לחץ <b>Start</b> (או <b>התחל</b>).</li>'
                     f'<li>חזור לכאן ולחץ:</li></ol>'
                     f'<form method="post" action="{base}/telegram"><button>לחצתי Start</button></form></div>')
        if self.m.chat_id(name) and have["AGENT_IMAP_PASSWORD"]:
            body = ('<div class="card"><h1>הכל מוכן ✓</h1><p>Hester עובדת. כתוב לה בטלגרם, למשל:</p>'
                    '<ul><li>מה הגיע היום?</li><li>תענה למיילים החדשים</li><li>מה קוד האבטחה מפייסבוק?</li></ul>'
                    '<p class="hint">תשובות נשמרות כטיוטות ב-Gmail שלך, ואתה לוחץ שלח. הקישור הזה כבר לא פעיל.</p></div>')
            return self.page("מוכן", body)
        return self.page("הקמה", intro + error + step1 + step2)

    def bot_link(self, name: str) -> str:
        code = self.m.invite_code(name)
        try:
            bot = self.telegram(self.m.secret(name, "TELEGRAM_BOT_TOKEN"))("getMe", {}).get("username", "")
        except Exception:
            bot = ""
        if not bot or not code:
            return "(הבוט עוד לא מוכן. ספר למי ששלח לך את הקישור)"
        url = f"https://t.me/{bot}?start={code}"
        return f'<a class="ltr" href="{e(url)}" rel="noreferrer" target="_blank">@{e(bot)}</a>'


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
