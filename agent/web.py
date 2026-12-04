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
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlparse

from .access import Access
from .mcp import CALENDAR, DRAFTS, MAIL, Clients, Gate, ToolError, mcp_post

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
        from .connectors.ical import fetch as fetch_calendar
        from .folder import (check_anthropic, check_gmail, check_imap, check_openai, check_openrouter,
                             detect_authserv)
        self.checks = {"gmail": check_gmail, "imap": check_imap, "authserv": detect_authserv,
                       "openrouter": check_openrouter, "anthropic": check_anthropic, "openai": check_openai,
                       "calendar": fetch_calendar, **(checks or {})}
        self._ics: tuple | None = None  # (monotonic, url, text): the calendar file, kept a few minutes
        self.gate = Gate(policy=self._policy, records=self.records, mail_search=self._mail_search,
                         reader=_LazyReader(self), on_ask=lambda c, col, n: self.access.asked(c, col, n, self.now()),
                         log=self._log, now=self.now, calendar=self.calendar_events, save_draft=self._save_draft)

    def cfg(self) -> dict | None:
        if not (self.folder / "config.yaml").is_file():
            return None
        from .config import load_config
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
        from .config import rules_path
        from .rules_file import load_policy
        return load_policy(rules_path(self._need()))

    def records(self):
        from .config import records_for
        return records_for(self._need())

    def rules_dir(self) -> Path:
        from .config import rules_path
        return rules_path(self._need())

    def _mail_search(self, search=None, since=None, limit=200, folder="inbox", headers_only=False):
        from .config import mail_store
        store = mail_store(self._need(), headers_only=headers_only)
        if store.searcher is not None:
            items, _ = store.searcher(search=search, folder=folder, since=since, until=None, limit=limit)
            return items
        return store.query(search=search, since=since, limit=limit)

    CALENDAR_FOR = 300  # seconds the calendar file is kept before it's fetched again

    def calendar_events(self, since, until, url: str | None = None) -> list:
        """The calendar's events in [since, until), labeled by who organized them."""
        import time
        from .categories import load_categories, parse_categories
        from .config import calendar_url, owner_address, owner_zone
        from .connectors.ical import CalendarError, parse
        cfg = self._need()
        url = url or calendar_url(cfg)
        if not url:
            raise ToolError("the calendar is not connected")
        hit = self._ics
        if not hit or hit[1] != url or time.monotonic() - hit[0] > self.CALENDAR_FOR:
            try:
                text = self.checks["calendar"](url)
            except CalendarError as e:
                raise ToolError(f"the calendar didn't answer: {e}") from None
            hit = self._ics = (time.monotonic(), url, text)
        p = self.categories_path()
        cats = load_categories(p) if p.is_file() else parse_categories({})
        return parse(hit[2], owner={owner_address(cfg) or ""}, categories=cats, since=since, until=until,
                     zone=owner_zone(cfg))

    def _save_draft(self, msg) -> str:
        from .config import save_draft
        return save_draft(self._need(), msg)

    def _log(self, entry: dict) -> None:
        from .config import log_path
        from .log import write_share
        write_share(log_path(self._need()), entry, self.now())
        if entry.get("client"):
            self.clients.mark_used(entry["client"], self.now())

    def categories_path(self) -> Path:
        cfg = self.cfg() or {}
        return self.folder / cfg.get("categories", "categories.yaml")

    def categories(self) -> list[str]:
        from .categories import load_categories
        p = self.categories_path()
        return load_categories(p).names() if p.is_file() else []

    SENDERS_FOR = 600  # seconds the list of who wrote is kept before the mailbox is read again

    def recent_senders(self, days: int = 30, fresh: bool = False) -> list[dict]:
        """Who wrote lately and is in no category, most mail first. Reading the
        mailbox is slow, so who wrote is kept for a while; whether they are
        sorted is checked against the categories file every time, so sorting
        someone takes them off the list at once."""
        import time
        from datetime import timedelta

        from .categories import load_categories
        hit = getattr(self, "_senders", None)
        if fresh or not hit or hit[1] != days or time.monotonic() - hit[0] > self.SENDERS_FOR:
            seen: dict[str, dict] = {}
            for it in self._mail_search(since=self.now() - timedelta(days=days), limit=300, headers_only=True):
                if not it.sender:
                    continue
                s = seen.setdefault(it.sender, {"address": it.sender, "name": it.display_name, "n": 0,
                                                "verified": all(o.sender_verified for o in it.label.origins),
                                                "subject": it.subject,
                                                "sorted": any(o.categories for o in it.label.origins)})
                s["n"] += 1
            hit = self._senders = (time.monotonic(), days, sorted(seen.values(), key=lambda s: -s["n"]), self.now())
        p = self.categories_path()
        cats = load_categories(p) if p.is_file() else None
        return [s for s in hit[2] if not s["sorted"] and not (cats and cats.categorize(s["address"]))][:60]

    def senders_checked(self):
        """When the mailbox was last read for the list of who wrote (None: not yet)."""
        hit = getattr(self, "_senders", None)
        return hit[3] if hit else None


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
:root{--bg:#f6f5f2;--side:#fbfaf8;--fg:#1b1a1f;--text:#4a4651;--muted:#5f5b66;--line:#e4e1da;--soft:#efece6;
 --card:#fff;--accent:#5a4a8f;--accent-ink:#fff;--accent-soft:#eeeaf6;--accent-text:#3d3070;--logo:#8e7fb8;
 --warn:#a3332c;--warn-soft:#fbe4e1;--wait:#7a4b00;--wait-soft:#fbebc8;--ok:#2f7a4d;--vault:#1f1d24;--vault-text:#cfcbd6}
@media (prefers-color-scheme:dark){:root{--bg:#151418;--side:#1a191e;--fg:#eeebf2;--text:#cfcbd6;--muted:#a7a2b0;
 --line:#2e2c34;--soft:#26242b;--card:#1e1c22;--accent:#a596d6;--accent-ink:#151418;--accent-soft:#2c2740;
 --accent-text:#d6ccf5;--warn:#f0938b;--warn-soft:#3a2220;--wait:#f3c46b;--wait-soft:#3a2e14;--ok:#7fd09b;
 --vault:#0e0d11;--vault-text:#b9b4c2}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--accent)}
.shell{min-height:100vh;display:flex;flex-wrap:wrap;align-items:stretch}
.side{flex:1 1 220px;max-width:100%;padding:24px 16px;border-right:1px solid var(--line);background:var(--side);
 display:flex;flex-direction:column;gap:22px}
.brand{display:flex;align-items:center;gap:10px;color:var(--fg);text-decoration:none}
.brand svg{width:40px;height:40px;flex:none}
.brand span{font:700 21px/1 "Space Grotesk",ui-rounded,system-ui,sans-serif;letter-spacing:-.01em}
.nav{display:flex;flex-direction:column;gap:2px}
.nav a{display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:10px;color:var(--text);text-decoration:none}
.nav a:hover{background:var(--soft);color:var(--fg)}
.nav a[aria-current=page]{background:var(--accent-soft);color:var(--accent-text);font-weight:600}
.nav svg{width:18px;height:18px;flex:none}
.side-foot{margin-top:auto}
.main{flex:999 1 560px;min-width:0;padding:40px 44px 72px}
.content{max-width:900px}
.solo{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:40px 16px}
.solo-in{width:100%;max-width:440px}
.solo .brand{justify-content:center;flex-direction:column;gap:12px;margin-bottom:8px}
.solo .brand svg{width:72px;height:72px}
.solo h1{text-align:center}
h1{font:600 34px/1.15 "Space Grotesk",ui-rounded,system-ui,sans-serif;letter-spacing:-.02em;margin:0 0 8px}
h2{font:600 19px/1.3 "Space Grotesk",ui-rounded,system-ui,sans-serif;margin:32px 0 10px;display:flex;align-items:center;gap:10px}
.lead{color:var(--text);margin:0 0 8px;max-width:640px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px 20px;margin:12px 0}
.card .row+.row{border-top:1px solid var(--soft);padding-top:10px;margin-top:10px}
.card.list{padding:0;overflow:hidden}
.item{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px 16px;padding:15px 20px}
.item+.item{border-top:1px solid var(--soft)}
.item.foot{background:var(--side)}
.name{font-weight:600;font-size:16px;color:var(--fg);text-decoration:none}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.chip{font-size:13px;padding:3px 10px;border-radius:999px;background:var(--soft);color:var(--text)}
.chip.w{background:var(--accent-soft);color:var(--accent-text)}
.badge{font:600 13px/1.6 Inter,system-ui,sans-serif;padding:0 9px;border-radius:999px;background:var(--wait-soft);color:var(--wait)}
.vault{display:flex;gap:14px;align-items:flex-start;padding:18px 20px;border-radius:16px;background:var(--vault);color:#f1eff4;margin:28px 0}
.vault p{margin:4px 0 0;color:var(--vault-text);font-size:14px}.vault svg{flex:none;margin-top:2px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
.tile{display:flex;flex-direction:column;gap:2px;padding:15px 18px;border-radius:14px;border:1px solid var(--line);
 background:var(--card);color:var(--fg);text-decoration:none}
.tile:hover{border-color:var(--accent)}.tile small{color:var(--muted);font-size:13px}.tile b{font-weight:600}
.muted{color:var(--muted)}.warn{color:var(--warn)}.ok{color:var(--ok)}
.steps{counter-reset:step}.step{display:flex;gap:14px;align-items:flex-start;padding:15px 20px}
.step+.step{border-top:1px solid var(--soft)}
.dot{flex:none;width:28px;height:28px;border-radius:50%;display:flex;align-items:center;justify-content:center;
 font-weight:700;font-size:14px;background:var(--accent-soft);color:var(--accent-text)}
.step.done .dot{background:var(--ok);color:#fff}.step.done .step-t{color:var(--muted)}
.step-b{flex:1;min-width:0}.step-t{font-weight:600}.step p{margin:2px 0 0;color:var(--text);font-size:14px}
.step .go{flex:none;align-self:center}
a.btn{display:inline-block;font-weight:600;font-size:14px;padding:9px 16px;border-radius:10px;
 background:var(--accent);color:var(--accent-ink);text-decoration:none;white-space:nowrap}
a.btn.plain{background:transparent;color:var(--accent);border:1px solid var(--line)}
.bar{height:6px;border-radius:99px;background:var(--soft);overflow:hidden;margin:8px 0 0}
.bar i{display:block;height:100%;background:var(--accent)}
.stats{display:flex;gap:22px;flex-wrap:wrap;font-size:14px;color:var(--text)}.stats b{color:var(--fg);font-size:18px}
label{display:block;margin:12px 0 4px;font-weight:600}
input[type=text],input[type=password],input[type=email],select{width:100%;padding:10px 12px;font:inherit;
 border:1px solid var(--line);border-radius:10px;background:var(--side);color:var(--fg)}
input:focus,select:focus,button:focus-visible,a:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.check{display:flex;gap:8px;align-items:center;font-weight:400;margin:6px 0}
input[type=radio],input[type=checkbox]{accent-color:var(--accent);width:17px;height:17px}
button{font:inherit;font-weight:600;font-size:14px;padding:9px 16px;border-radius:10px;border:1px solid var(--accent);
 background:var(--accent);color:var(--accent-ink);cursor:pointer}
button.plain{background:transparent;color:var(--accent);border-color:var(--line);font-weight:500}
button.danger{background:transparent;border-color:var(--warn);color:var(--warn);font-weight:500}
.side button.plain{width:100%;text-align:left;color:var(--text)}
form.inline{display:inline}
.seg{display:inline-flex;padding:3px;gap:2px;border-radius:12px;background:var(--soft)}
.seg label{margin:0;position:relative;padding:7px 14px;border-radius:9px;font-weight:500;font-size:14px;color:var(--text);cursor:pointer;white-space:nowrap}
.seg input{position:absolute;opacity:0;width:1px;height:1px}
.seg label:has(input:checked){background:var(--card);color:var(--fg);font-weight:600;box-shadow:0 1px 2px rgba(0,0,0,.08)}
.seg label.w:has(input:checked),.seg label.r:has(input:checked){background:var(--accent);color:var(--accent-ink)}
.seg label:has(input:focus-visible){outline:2px solid var(--accent)}
.coll{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px 16px;padding:13px 20px}
.coll+.coll{border-top:1px solid var(--soft)}
.cat{border-radius:14px;padding:14px 18px;margin:10px 0;border:1px solid var(--line);background:var(--card)}
.cat.locked{background:var(--vault);color:#f1eff4;border-color:var(--vault)}
.cat.locked code{background:#34313b;border-color:#34313b;color:#f1eff4}.cat.locked .muted{color:var(--vault-text)}
.cat.locked input[type=text]{background:#2a2730;border-color:#4a4651;color:#f1eff4}
.cat.locked button.plain{color:#e3dcf7;border-color:#4a4651}.cat button.plain{padding:5px 10px}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{text-align:left;padding:8px 10px;
 border-bottom:1px solid var(--soft);vertical-align:top}th{color:var(--muted);font-weight:600}
code,pre{font:13px ui-monospace,Consolas,monospace;background:var(--soft);border:1px solid var(--line);
 border-radius:6px}code{padding:1px 6px}pre{padding:10px 12px;overflow-x:auto;white-space:pre-wrap;word-break:break-all}
.row{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.or{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:13px;margin:16px 0}
.or:before,.or:after{content:"";flex:1;height:1px;background:var(--line)}
@media (max-width:820px){.side{flex-basis:100%;flex-direction:row;flex-wrap:wrap;align-items:center;gap:10px 12px;
  border-right:0;border-bottom:1px solid var(--line);padding:12px 16px 8px}
 .brand svg{width:30px;height:30px}.brand span{font-size:18px}
 .side-foot{margin:0 0 0 auto}.side button.plain{width:auto;padding:6px 10px}
 .nav{order:3;flex-basis:100%;flex-direction:row;flex-wrap:nowrap;overflow-x:auto;gap:4px;scrollbar-width:none}
 .nav::-webkit-scrollbar{display:none}.nav a{padding:7px 10px;white-space:nowrap;flex:none;font-size:14px}
 .main{padding:24px 16px 56px}h1{font-size:28px}}
"""

# Hester's logo (assets/logo.svg), inline: no extra request, and it takes the page's colors.
LOGO = (
    '<svg viewBox="332 72 360 360" aria-hidden="true"><defs>'
    '<path id="hl-hair" d="M372 315 A140 128 0 0 1 652 315 C590 312 530 296 512 252 C494 296 434 312 372 315 Z"/>'
    '<mask id="hl-gap" maskUnits="userSpaceOnUse" x="322" y="80" width="380" height="380">'
    '<rect x="322" y="80" width="380" height="380" fill="#fff"/>'
    '<use href="#hl-hair" fill="#000" stroke="#000" stroke-width="18" stroke-linejoin="round"/></mask></defs>'
    '<g fill="var(--logo)"><circle cx="512" cy="170" r="58" mask="url(#hl-gap)"/><use href="#hl-hair"/>'
    '<circle cx="450" cy="336" r="11"/><circle cx="575" cy="336" r="11"/></g>'
    '<g fill="none" stroke="var(--logo)" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M404 355 L496 355 A46 42 0 0 1 404 355 Z" stroke-width="9"/>'
    '<path d="M529 355 L621 355 A46 42 0 0 1 529 355 Z" stroke-width="9"/>'
    '<path d="M496 353 Q512 343 529 353" stroke-width="8"/></g></svg>')

_I = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
      'stroke-linejoin="round" aria-hidden="true">')
ICONS = {
    "home": _I + '<path d="M3 11l9-7 9 7v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/></svg>',
    "mail": _I + '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/></svg>',
    "data": _I + '<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"/></svg>',
    "activity": _I + '<path d="M3 12h4l3-8 4 16 3-8h4"/></svg>',
    "lock": _I + '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>',
    "gear": _I + '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>',
    "check": ('<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" '
              'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12l5 5 9-10"/></svg>'),
    "shield": ('<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#c9b8f2" stroke-width="2" '
               'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l8 3v6c0 4.5-3.4 '
               '8.3-8 9-4.6-.7-8-4.5-8-9V6z"/></svg>'),
}
NAV = (("/", "Home", "home", ()), ("/categories", "Mail categories", "mail", ()),
       ("/data", "Your data", "data", ()), ("/activity", "Activity", "activity", ()),
       ("/settings", "Settings", "gear", ("Signing in", "Mailbox", "AI", "Calendar")))



def e(x: Any) -> str:
    # Braces too: "{csrf}" in someone's data must not become a form token.
    return html.escape("" if x is None else str(x), quote=True).replace("{", "&#123;").replace("}", "&#125;")


def page(title: str, body: str, *, nav: bool = True) -> str:
    head = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(title)} · Hester</title><style>{CSS}</style></head><body>')
    if not nav:
        return (head + f'<main class="solo"><div class="solo-in"><div class="brand">{LOGO}<span>Hester</span></div>'
                f'{body}</div></main></body></html>')
    links = "".join(
        f'<a href="{href}"{" aria-current=page" if title == label or title in more else ""}>{ICONS[icon]}{label}</a>'
        for href, label, icon, more in NAV)
    return (head + f'<div class="shell"><aside class="side"><a class="brand" href="/">{LOGO}<span>Hester</span></a>'
            f'<nav class="nav" aria-label="Hester">{links}</nav>'
            '<form class="side-foot" method="post" action="/logout">{csrf}<button class="plain">Sign out</button></form>'
            f'</aside><main class="main"><div class="content">{body}</div></main></div></body></html>')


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
            parts.append(f'<p class="warn" style="text-align:center">{e(message)}</p>')
        inner = []
        if self.passkey_site() and acc.passkeys():
            inner.append("""<button type="button" id="pk" style="width:100%;padding:12px">Sign in with a passkey</button>
                <p id="pkmsg" class="muted" style="margin:6px 0 0"></p>
                <form id="pkf" method="post" action="/login/passkey" hidden>
                <input name="cred"><input name="client"><input name="auth"><input name="sig"></form>"""
                         + PASSKEY_SIGN_IN_JS)
        if acc.has_password():
            if inner:
                inner.append('<div class="or">or</div>')
            kind = "plain" if inner else ""
            inner.append(f"""<form method="post" action="/login" style="margin:0">
                <label for="pw" style="margin-top:0">Password</label>
                <input type="password" id="pw" name="password" autocomplete="current-password" autofocus required>
                <p style="margin:12px 0 0"><button class="{kind}" style="width:100%;padding:11px">Sign in</button></p></form>""")
        if inner:
            parts.append('<div class="card" style="padding:22px">' + "".join(inner) + "</div>")
        parts.append("""<div class="card" style="background:var(--soft)"><p class="muted" style="margin:0 0 8px">
            Or, on the server, get a one-time link:</p><pre style="margin:0;background:var(--card)">./hester link</pre></div>""")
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
                back = ' <a href="/">Back to Home</a>' if done != "The password is removed." else ""
                body = body.replace("<h1>Signing in</h1>", f'<h1>Signing in</h1><p class="ok">{e(done)}{back}</p>', 1)
            return 200, body, {}
        if path.startswith("/security/"):
            return self._security(method, path, form)
        if path == "/setup/mail":
            return self._mail_setup(method, form)
        if path == "/setup/ai":
            return self._ai_setup(method, form)
        if path == "/setup/calendar":
            return self._calendar_setup(method, form, query)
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
            return 200, self._activity(query), {}
        if path == "/settings":
            return 200, self._settings(), {}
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
        from .folder import set_authserv, set_mail_server
        h = self.home
        one = Folder(h.folder)
        if not (h.folder / "config.yaml").exists():
            init_folder(h.folder, email, provider, host)
        else:
            s = one.settings()
            s.email = email
            one.save_settings(s)
            set_mail_server(one, provider, host)
        one.set_secrets({"AGENT_IMAP_PASSWORD": password})
        os.environ["AGENT_IMAP_PASSWORD"] = password
        if not MAIL_PROVIDERS[provider]["authserv"]:
            set_authserv(one, h.checks["authserv"](host or MAIL_PROVIDERS[provider]["host"], email, password))
        if tz:
            try:
                from zoneinfo import ZoneInfo
                ZoneInfo(tz)
                cfg = one.config()
                cfg["timezone"] = tz
                one.write_config(cfg)
            except Exception:
                pass  # an unknown zone: keep the server's

    def _calendar_setup(self, method, form, query=None):
        from .config import CALENDAR_ENV
        from .connectors.ical import CalendarError, https_url
        from .folder import Folder
        h = self.home
        cfg = h.cfg()
        if cfg is None:
            return 303, "", {"Location": "/setup/mail"}
        on = bool(cfg.get("calendar")) and _env_set(h.folder, CALENDAR_ENV)
        error = msg = ""
        if method == "POST":
            one = Folder(h.folder)
            if form.get("remove"):
                one.set_secrets({}, remove=(CALENDAR_ENV,))
                os.environ.pop(CALENDAR_ENV, None)
                c = one.config()
                c.pop("calendar", None)
                one.write_config(c)
                return 303, "", {"Location": "/setup/calendar?removed=1"}
            try:
                url = https_url(form.get("url", ""))
                now = h.now()
                events = h.calendar_events(now - timedelta(days=1), now + timedelta(days=30), url=url)
            except (CalendarError, ToolError) as ex:
                error = str(ex).removeprefix("the calendar didn't answer: ")
            else:
                one.set_secrets({CALENDAR_ENV: url})
                os.environ[CALENDAR_ENV] = url
                c = one.config()
                c["calendar"] = {"url_env": CALENDAR_ENV}
                one.write_config(c)
                return 303, "", {"Location": f"/setup/calendar?found={len(events)}"}
        query = query or {}
        if "found" in query and on:
            n = (query["found"] or ["0"])[0]
            msg = (f"Connected. {n} events in the next 30 days. Choose on each app's page whether it "
                   "may read the calendar.") if n.isdigit() else ""
        elif "removed" in query:
            msg = "The calendar is disconnected, and its address is deleted."
        return 200, page("Calendar", self._calendar_page(on, error, msg)), {}

    def _calendar_page(self, on: bool, error: str, msg: str = "") -> str:
        return f"""<h1>Your calendar <span class="muted">(optional)</span></h1>
            {f'<p class="ok">{e(msg)}</p>' if msg else ''}
            <p class="lead">Apps you allow can read your events through Hester. She only reads it:
            nothing can change your calendar from here.</p>
            {f'<p class="warn">{e(error)}</p>' if error else ''}
            <div class="card"><b>Who sees what.</b> Your own events go to apps you allow, with their notes.
            An invitation from someone else goes only if you put its organizer in a mail category, and never
            with its text: anyone can send you an invitation, and its text could carry instructions.
            Bank and medical don't go, unless you let one app have them on its page.</div>
            <h2>{'Connected' if on else 'Connect it'}</h2>
            <form method="post" action="/setup/calendar" class="card">{{csrf}}
            <p class="muted" style="margin-top:0"><b>Google Calendar:</b> on a computer, open Google Calendar,
            then Settings (the gear), then your calendar under "Settings for my calendars", then
            <b>Integrate calendar</b>. Copy the <b>Secret address in iCal format</b>.
            Outlook, iCloud and Fastmail have one too (an address ending in .ics).</p>
            <p class="muted">Keep it private: anyone with it can read the calendar. Hester keeps it with
            your other secrets on the server.</p>
            <label for="url">{'A new address' if on else 'The secret address'}</label>
            <input type="password" id="url" name="url" autocomplete="off" placeholder="https://calendar.google.com/calendar/ical/...">
            <p><button>Check and save</button></p></form>
            {'<form method="post" action="/setup/calendar">{csrf}<input type="hidden" name="remove" value="1">'
             '<button class="danger">Disconnect the calendar</button></form>' if on else ''}"""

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

    def _steps(self, perms: dict, used: set[str]) -> list[tuple[bool, str, str, str, str]]:
        """The first-run checklist: (done, title, text, link, button)."""
        h = self.home
        acc = h.access
        apps = h.clients.names()
        sorted_any = False
        try:
            from .categories import read_raw
            sorted_any = any(v for body in read_raw(h.categories_path()).values() for v in body.values())
        except Exception:
            pass
        first = next(iter(apps), None)
        return [
            (True, "Connect your mailbox", "Hester reads it only when an app you allowed asks.", "/setup/mail", "Change"),
            (acc.has_password() or bool(acc.passkeys()), "Set a password",
             "So you can sign in without a link from the server. With HTTPS, add a passkey too.",
             "/security", "Set it"),
            (bool(used), "Connect your first app",
             "Hermes, Claude or any app that speaks MCP. It gets its own key and sees nothing until you allow it.",
             f"/apps/{first}" if first and not used else "#add", "Connect"),
            (sorted_any, "Sort your senders",
             "Mail goes to apps only from senders you put in a category. Bank and medical are held back.",
             "/categories", "Sort"),
        ]

    def _today(self) -> dict[str, dict]:
        """Per app, since midnight: calls, items given, items held back. The
        first time, read from the end of the log back to midnight only; then
        only the lines added since."""
        from . import log as flowlog
        from .config import log_path
        path = log_path(self.home._need())
        day = self.home.now().date().isoformat()
        st = getattr(self, "_logstate", None)
        if not st or st["path"] != path or st["day"] != day:
            size = path.stat().st_size if path.is_file() else 0
            today, _ = flowlog.read_back(path, limit=10**9, end=size,
                                         keep=lambda x: x.get("type") == "share",
                                         stop=lambda x: str(x.get("ts", ""))[:10] < day)
            st = self._logstate = {"path": path, "day": day, "offset": size, "today": {}}
            new = today[::-1]
        else:
            new, end = flowlog.read_from(path, st["offset"])
            if end < st["offset"]:  # the log was replaced: start again
                self._logstate = None
                return self._today()
            st["offset"] = end
        for x in new:
            if x.get("type") != "share" or not str(x.get("ts", "")).startswith(day):
                continue
            t = st["today"].setdefault(x["client"], {"calls": 0, "given": 0, "withheld": 0, "last": ""})
            t["calls"] += 1
            t["given"] += int(x.get("given") or 0)
            t["withheld"] += int(x.get("withheld") or 0)
            t["last"] = x["ts"]
        return st["today"]

    def _used(self) -> set[str]:
        """Apps that have called Hester at least once (noted at their first call)."""
        return self.home.clients.used()

    def _home(self) -> str:
        from .app_rules import permissions, sensitive
        h = self.home
        perms = permissions(h.rules_dir())
        exempt = sensitive(h.rules_dir()) or {}
        apps = h.clients.names()
        used = self._used()
        steps = self._steps(perms, used)
        parts = []
        if not all(done for done, *_ in steps):
            n_done = sum(done for done, *_ in steps)
            rows = "".join(
                f"""<div class="step{' done' if done else ''}"><div class="dot">{ICONS['check'] if done else i}</div>
                <div class="step-b"><div class="step-t">{e(title)}</div><p>{e(text)}</p></div>
                {'' if done else f'<a class="btn go" href="{e(link)}">{e(button)}</a>'}</div>"""
                for i, (done, title, text, link, button) in enumerate(steps, 1))
            parts.append(f"""<h1>Welcome to Hester</h1><p class="lead">Your data stays here. Apps get only what you
                allow, and you decide on this site, not in the app.</p>
                <div class="card list steps">{rows}<div class="item foot"><span class="muted">{n_done} of
                {len(steps)} done</span><div class="bar" style="flex:1 1 160px;margin:0"><i style="width:{100 * n_done // len(steps)}%"></i></div></div></div>""")
        else:
            parts.append("""<h1>Your data, your rules</h1><p class="lead">Apps reach your data only through Hester,
                and get only what you allow here.</p>""")

        # what needs you
        reqs = [r for r in h.access.requests() if r["client"] in apps]
        unsorted = self._unsorted_count()
        need = "".join(
            f"""<div class="item"><div><div><b>{e(r['client'])}</b> asked {e(_what(r['collection']))}</div>
            <div class="muted" style="font-size:13px">It got nothing · {e(r['n'])} time{'s' if r['n'] != 1 else ''}
            · last {e(r['last'][:16].replace('T', ' '))}</div></div>
            <form class="inline" method="post" action="/requests">{{csrf}}
            <input type="hidden" name="client" value="{e(r['client'])}"><input type="hidden" name="collection" value="{e(r['collection'])}">
            <button name="do" value="allow">Allow</button> <button class="plain" name="do" value="dismiss">Dismiss</button></form></div>"""
            for r in reqs)
        if unsorted:
            need += f"""<div class="item"><div><div><b>{unsorted} sender{'s' if unsorted != 1 else ''}</b> wrote in
                the last 30 days and {'aren&#39;t' if unsorted != 1 else 'isn&#39;t'} sorted</div>
                <div class="muted" style="font-size:13px">Their mail goes to no app until you put them in a category.</div></div>
                <a class="btn plain" href="/categories">Sort them</a></div>"""
        count = len(reqs) + (1 if unsorted else 0)
        if need:
            parts.append(f'<h2>Needs you <span class="badge">{count}</span></h2><div class="card list">{need}</div>')

        # today
        if used:
            today = self._today()
            rows = "".join(
                f"""<div class="item"><a class="name" href="/apps/{e(n)}">{e(n)}</a><div class="stats">
                <span><b>{t['calls']}</b> call{'s' if t['calls'] != 1 else ''}</span>
                <span><b>{t['given']}</b> given</span><span><b>{t['withheld']}</b> held back</span>
                <span class="muted">last {e(t['last'][11:16])}</span></div></div>"""
                for n, t in sorted(today.items()))
            parts.append(f"""<h2>Today</h2><div class="card list">{rows or '<div class="item muted">No app has asked for anything today.</div>'}
                <div class="item foot"><a href="/activity">See all activity</a></div></div>""")

        # apps
        app_rows = "".join(
            f"""<div class="item"><div><a class="name" href="/apps/{e(n)}">{e(n)}</a>
            {'' if n in used else '<span class="chip" style="margin-left:6px">not connected yet</span>'}
            <div class="chips">{_chips(perms.get(n), exempt.get(n))}</div></div>
            <a href="/apps/{e(n)}">Change</a></div>""" for n in apps) or \
            '<div class="item muted">No apps yet. Give each app its own name, like hermes or claude.</div>'
        parts.append(f"""<h2 id="add">Apps</h2><div class="card list">{app_rows}
            <form method="post" action="/apps" class="item foot">{{csrf}}
            <label for="newapp" style="position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)">App name</label>
            <input type="text" id="newapp" name="name" placeholder="A name for the app, e.g. hermes" style="flex:1 1 220px;width:auto" required>
            <button>Connect an app</button></form></div>""")
        parts.append(f"""<div class="vault">{ICONS['shield']}<div><b>Always held back</b><p>Bank and medical mail
            goes to no app unless you turn it on for that one app, and mail from a sender you haven't put in a
            category goes to none. Apps never see the text of an email.</p></div></div>""")
        return page("Home", "".join(parts))

    def _unsorted_count(self) -> int:
        try:
            return len(self.home.recent_senders())
        except Exception:  # the mailbox didn't answer: say nothing rather than fail the page
            return 0

    def _settings(self) -> str:
        h = self.home
        cfg = h.cfg() or {}
        src = cfg.get("source", {})
        ai = "Set" if self._ai_set() else "Not set · mail_read is off"
        cal = "Connected" if cfg.get("calendar") and _env_set(h.folder, "HESTER_CALENDAR_URL") else "Not connected"
        return page("Settings", f"""<h1>Settings</h1><div class="tiles">
            <a class="tile" href="/setup/mail"><small>Mailbox</small><b>{e(src.get('user'))}</b></a>
            <a class="tile" href="/setup/calendar"><small>Calendar</small><b>{e(cal)}</b></a>
            <a class="tile" href="/setup/ai"><small>AI key</small><b>{e(ai)}</b></a>
            <a class="tile" href="/categories"><small>Mail categories</small><b>Who counts as bank, work, shopping</b></a>
            <a class="tile" href="/security"><small>Signing in</small><b>{e(self._sign_in_summary())}</b></a>
            </div>
            <h2>The address for apps</h2><div class="card"><code>{e(_mcp_url(self.base()))}</code>
            <p class="muted" style="margin:8px 0 0">Each app also needs its own key, made when you connect it on the home page.</p></div>
            <h2>Sign out</h2><div class="card"><p class="muted" style="margin-top:0">Ends every session, on every
            device. Apps keep working: they use their own keys.</p>
            <form method="post" action="/logout-all">{{csrf}}<button class="danger">Sign out everywhere</button></form></div>""")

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
            Apps get mail only from categories you allowed them, never from a sender in no category, and
            bank or medical only if you turned it on for that one app (on the app's page).</p>""")

        # senders waiting to be sorted
        try:
            senders = h.recent_senders(fresh=bool(query.get("fresh")))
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
        checked = h.senders_checked()
        when = (f'<p class="muted" style="font-size:13px;margin:0">Checked at {e(checked.strftime("%H:%M"))} · '
                f'<a href="/categories?fresh=1">Check again</a></p>') if checked and not err else ""
        parts.append(f"""<h2>Senders to sort</h2>{when}<div class="card"><p class="muted">From the last 30 days, in no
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
            note = ' <span class="muted" style="font-weight:400">· held back from apps</span>' if c in PROTECTED else ""
            remove = "" if c in PROTECTED else f"""<form class="inline" method="post" action="/categories">{{csrf}}
                <input type="hidden" name="do" value="remove"><input type="hidden" name="category" value="{e(c)}">
                <button class="plain">Remove the category</button></form>"""
            lock = ICONS["lock"].replace("<svg ", '<svg width="16" height="16" style="vertical-align:-2px" ') + " " if c in PROTECTED else ""
            blocks.append(f"""<div class="cat{' locked' if c in PROTECTED else ''}">
                <div class="row"><b>{lock}{e(c)}{note}</b>{remove}</div><div>{items}</div>
                <form method="post" action="/categories" class="row" style="margin-top:6px;justify-content:flex-start;gap:8px">{{csrf}}
                <input type="hidden" name="do" value="put"><input type="hidden" name="category" value="{e(c)}">
                <input type="text" name="value" placeholder="a domain (bank.co.il) or an address" style="flex:1;min-width:200px">
                <button class="plain">Add</button></form></div>""")
        parts.append(f"""<h2>Categories</h2>{''.join(blocks)}
            <form method="post" action="/categories" class="row card" style="margin-top:12px">{{csrf}}
            <input type="hidden" name="do" value="add">
            <input type="text" name="name" placeholder="a new category, e.g. school" style="flex:1" required>
            <button>Add a category</button></form>""")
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
        url = _mcp_url(host)
        message = (f"Add an MCP server named hester.\nURL: {url}\nTransport: HTTP (streamable)\n"
                   f"Header: Authorization: Bearer {token}")
        return 200, page(name, f"""<h1>Connect {e(name)}</h1>
            <p class="lead">{e(name)} gets its own key. It's shown only now: copy it into {e(name)} before you leave
            this page. If you lose it, remove the app and connect it again.</p>
            <h2>The easy way: tell {e(name)}</h2><div class="card">
            <p class="muted" style="margin-top:0">If {e(name)} can change its own settings (Hermes can), paste this to it:</p>
            {_copy_block("msg", message)}</div>
            <h2>Or set it up yourself</h2><div class="card">
            <label style="margin-top:0">Address</label>{_copy_block("url", url)}
            <label>Key (a header: <code>Authorization: Bearer &lt;key&gt;</code>)</label>{_copy_block("tok", token)}
            <label>Claude Code</label>{_copy_block("cc", f'claude mcp add --transport http --scope user hester {url} --header "Authorization: Bearer {token}"')}
            <label>An MCP config file</label>{_copy_block("json", _snippet(token, host))}</div>
            <div class="card" style="background:var(--accent-soft);border-color:var(--accent-soft)">
            <b>{e(name)} sees nothing yet.</b> When it asks for your contacts, notes or other records, the request
            shows on the home page with an Allow button. Mail is different: it gets mail only from senders you've
            put in a category, and only the categories you pick for it. Choose now:
            <a href="/apps/{e(name)}">what {e(name)} may see</a>.</div>
            {COPY_JS}"""), {}

    def _app(self, name, method, form, query):
        from .app_rules import SENSITIVE, empty, permissions, sensitive, set_permissions, set_sensitive
        h = self.home
        recs = h.records()
        try:
            collections = list(recs.collections.values())
        finally:
            recs.close()
        if method == "POST":
            cols = [c.name for c in collections if form.get(f"c_{c.name}") in ("read", "write")]
            write = [c.name for c in collections if form.get(f"c_{c.name}") == "write"]
            opted = [c for c in SENSITIVE if form.get(f"s_{c}") == "1"] if sensitive(h.rules_dir()) is not None else []
            mail_mode = form.get("mail", "none")
            mail = None if mail_mode == "none" else [] if mail_mode == "all" else [
                c for c in h.categories() if c not in SENSITIVE and form.get(f"m_{c}")] + opted
            if mail_mode == "some" and not mail:
                mail = None
            calendar, drafts = form.get("calendar") == "yes", form.get("drafts") == "1"
            set_permissions(h.rules_dir(), name, cols, mail, h.now().date().isoformat(), write, calendar, drafts)
            set_sensitive(h.rules_dir(), name, opted)
            for c in (cols + [f"write:{w}" for w in write] + ([MAIL] if mail is not None else [])
                      + ([CALENDAR] if calendar else []) + ([f"write:{DRAFTS}"] if drafts else [])):
                h.access.clear_request(name, c)
            return 303, "", {"Location": f"/apps/{name}?saved=1"}
        p = permissions(h.rules_dir()).get(name, empty())

        def level(c):
            return "write" if c in p["write"] else "read" if c in p["collections"] else "none"

        def choice(c):
            return "".join(
                f"""<label class="{v[0]}"><input type="radio" name="c_{e(c.name)}" value="{v}"
                {'checked' if level(c.name) == v else ''}>{t}</label>"""
                for v, t in (("none", "No"), ("read", "Read"), ("write", "Read and write")))

        boxes = "".join(
            f"""<fieldset class="coll" style="margin:0;border:0">
            <legend style="float:left;padding:0"><b>{e(c.name)}</b><br><span class="muted" style="font-size:13px">{e(c.description)}</span></legend>
            <div class="seg">{choice(c)}</div></fieldset>"""
            for c in collections)
        mode = "none" if p["mail"] is None else "all" if p["mail"] == [] else "some"
        exempt = sensitive(h.rules_dir())  # None: no bank-and-medical rule
        mine = (exempt or {}).get(name, [])
        held = [c for c in SENSITIVE if exempt is not None and c not in mine]
        not_held = "".join(f", not {c}" for c in held)
        cats = "".join(
            f"""<label class="check"><input type="checkbox" name="m_{e(c)}" value="1"
            {'checked' if p['mail'] and c in p['mail'] else ''}> {e(c)}</label>"""
            for c in h.categories() if c not in SENSITIVE)
        radios = "".join(
            f"""<label class="check"><input type="radio" name="mail" value="{v}" {'checked' if mode == v else ''}> {t}</label>"""
            for v, t in (("none", "No mail"), ("all", f"All sorted mail (not unsorted senders{not_held})"),
                         ("some", "Only these kinds:")))
        sens_html = ""
        if exempt is not None:
            boxes_s = "".join(
                f"""<label class="check"><input type="checkbox" name="s_{c}" value="1" {'checked' if c in mine else ''}>
                <span><b>Let {e(name)} have {c} data.</b> {e(text)}</span></label>"""
                for c, text in (("bank", "Mail from senders in your bank category, and anything saved from it."),
                                ("medical", "Mail from senders in your medical category, and anything saved from it.")))
            sens_html = f"""<h2>Bank and medical</h2>
            <div class="card" style="border-color:var(--warn)"><b class="warn">Held back from every app unless you
            turn it on here.</b> If {e(name)} is ever
            tricked, for example by an email or a web page it reads somewhere else, what it has can leak.
            Bank and medical are what does the most harm. Turn one on only for an app you trust, and only if
            you need it. It counts for {e(name)} alone, and only together with what it may see above
            (mail, records, calendar).</div>{boxes_s}"""
        cal_on = bool((h.cfg() or {}).get("calendar"))
        cal_html = "".join(
            f"""<label class="check"><input type="radio" name="calendar" value="{v}"
            {'checked' if p['calendar'] == (v == 'yes') else ''}> {t}</label>"""
            for v, t in (("no", "No calendar"),
                         ("yes", "Your events, and invitations from people you've put in a category "
                                 f"(their time and place, never their text{not_held})")))
        if not cal_on:
            cal_html += ('<p class="muted" style="font-size:13px">The calendar is not connected yet: '
                         '<a href="/setup/calendar">connect it</a>.</p>')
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
            <h2>Drafts</h2>
            <label class="check"><input type="checkbox" name="drafts" value="1" {'checked' if p['drafts'] else ''}>
            <span><b>Save drafts in your mailbox.</b> {e(name)} may write an email or a reply and leave it in
            your Drafts folder. <b>Nothing is sent:</b> you read it in your mail app and send it yourself, or
            delete it. Check who it's going to before you send.</span></label>
            <h2>Calendar</h2>{cal_html}
            {sens_html}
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

    ACTIVITY_PAGE = 100

    def _activity(self, query=None) -> str:
        """The newest calls first, read from the end of the log, a page at a time."""
        from . import log as flowlog
        from .config import log_path
        try:
            before = int((query or {}).get("before", [""])[0])
        except ValueError:
            before = None
        entries, more = flowlog.read_back(log_path(self.home.cfg()), limit=self.ACTIVITY_PAGE, end=before,
                                          keep=lambda x: x.get("type") == "share")
        rows = "".join(
            f"<tr><td>{e(x['ts'][:16].replace('T', ' '))}</td><td>{e(x['client'])}</td><td>{e(x['tool'])}</td>"
            f"<td>{e(x.get('given', 0))}</td><td>{e(x.get('withheld', 0))}</td></tr>" for x in entries)
        table = (f"<table><tr><th>When</th><th>App</th><th>Asked</th><th>Got</th><th>Held back</th></tr>{rows}</table>"
                 if rows else '<p class="muted">No app has asked for anything yet.</p>')
        nav = []
        if before is not None:
            nav.append('<a href="/activity">Newest</a>')
        if more and len(entries) == self.ACTIVITY_PAGE:
            nav.append(f'<a href="/activity?before={more}">Older</a>')
        links = f'<p class="row" style="justify-content:flex-start;gap:16px">{" ".join(nav)}</p>' if nav else ""
        return page("Activity", f"<h1>Activity</h1><div class='card' style='overflow-x:auto'>{table}</div>{links}")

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
    if collection == f"write:{DRAFTS}":
        return "to save drafts in your mailbox"
    if collection == CALENDAR:
        return "for your calendar"
    if collection.startswith("write:"):
        return f"to write to your {collection.removeprefix('write:')}"
    return "for your mail" if collection == MAIL else f"for your {collection}"


def _chips(p: dict | None, sensitive: list[str] | None = None) -> str:
    if not p or (not p["collections"] and p["mail"] is None and not p.get("calendar") and not p.get("drafts")):
        return '<span class="chip">sees nothing yet</span>'
    out = [f'<span class="chip w">{e(c)} · read and write</span>' if c in p.get("write", ())
           else f'<span class="chip">{e(c)} · read</span>' for c in p["collections"]]
    if p["mail"] == []:
        out.append('<span class="chip">mail · all sorted</span>')
    elif p["mail"]:
        out.append(f'<span class="chip">mail · {e(", ".join(p["mail"]))}</span>')
    if p.get("calendar"):
        out.append('<span class="chip">calendar · read</span>')
    if p.get("drafts"):
        out.append('<span class="chip w">mail · saves drafts</span>')
    out += [f'<span class="chip w">{e(c)} · allowed</span>' for c in sensitive or ()]
    return "".join(out)


def _from_text(o: dict) -> str:
    if o["by"] == "owner":
        return "you"
    who = ", ".join(o.get("senders", [])) or o["by"]
    return who + ("" if o.get("sender_verified", True) else " (not verified)")


def _copy_block(key: str, text: str) -> str:
    return (f'<div style="position:relative"><pre id="cp-{key}" style="margin:4px 0 0;padding-right:70px">{e(text)}</pre>'
            f'<button type="button" class="plain" data-copy="cp-{key}" style="position:absolute;top:8px;right:8px;'
            f'padding:4px 10px;background:var(--card)">Copy</button></div>')


COPY_JS = """<script>document.querySelectorAll('[data-copy]').forEach(b=>b.onclick=async()=>{
const t=document.getElementById(b.dataset.copy).textContent;try{await navigator.clipboard.writeText(t);
b.textContent='Copied'}catch(e){const r=document.createRange();r.selectNodeContents(document.getElementById(b.dataset.copy));
const s=getSelection();s.removeAllRanges();s.addRange(r);b.textContent='Selected'}setTimeout(()=>b.textContent='Copy',1500)})</script>"""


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
