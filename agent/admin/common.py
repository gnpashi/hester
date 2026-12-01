"""What the admin page and the invite pages share: login sessions with
lockout, and the HTML frame (no scripts, escaped text)."""

from __future__ import annotations

import html
import secrets
import threading
import time


SESSION_HOURS = 12


MAX_FAILS = 5


LOCK_MINUTES = 15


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
