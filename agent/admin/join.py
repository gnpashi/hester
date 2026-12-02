"""The public invite pages: an invited person connects their Gmail and
Telegram to the agent the admin made for them. No admin powers here; it is
the only part that faces the internet (see docker-compose.yml)."""

from __future__ import annotations

import re

from ..approvals.telegram import http_call
from .common import Sessions, e, page
from .manager import AgentManager, check_gmail, find_start_chat


GMAIL_GUIDE = """
<ol>
<li>Make sure your Google account has <b>2-Step Verification</b>:
<a class="ltr" href="https://myaccount.google.com/signinoptions/two-step-verification" rel="noreferrer" target="_blank">myaccount.google.com/signinoptions/two-step-verification</a>.
Without it, Google doesn't let you create an app password.</li>
<li>Open <a class="ltr" href="https://myaccount.google.com/apppasswords" rel="noreferrer" target="_blank">myaccount.google.com/apppasswords</a>
(sign in as <span class="ltr">{email}</span>).</li>
<li>Name the app <b>Hester</b> and press <b>Create</b>.</li>
<li>Google shows a 16-letter password. Copy it here (spaces are fine).</li>
</ol>
<p class="hint">It isn't your regular password, and it gives access to mail only. You can revoke it any time on
the same page, and Hester stops at once. If you don't see this option, your account may belong to an organization that
blocks it: tell whoever sent you the link.</p>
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
            return 404, {}, self.page("Not found", "<p>Not found.</p>")
        if self.sessions.locked(ip):
            return 429, {}, self.page("Try later", "<p>Too many attempts. Try again later.</p>")
        name = self.m.invite_for(parts[1])
        if name is None:
            self.sessions.failed(ip)
            return 404, {}, self.page("Link not valid", '<div class="card"><h1>This link isn\'t valid</h1>'
                                      '<p>It may have expired, or setup is already done. Ask whoever sent it for a new one.</p></div>')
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
            return 404, {}, self.page("Not found", "<p>Not found.</p>")
        return (400 if err else 200), {}, self.join_page(name, base, err)

    def page(self, title: str, body: str) -> bytes:
        return page(title, body, logged_in=False, header="<span>Hester</span>")

    def save_gmail(self, name: str, form: dict) -> str:
        if form.get("consent") != "on":
            return "Please confirm that you read where your mail goes."
        password = "".join((form.get("password") or "").split())
        if not re.fullmatch(r"[A-Za-z]{16}", password):
            return "An app password is 16 letters. Copy it again from Google."
        problem = self.gmail_check(self.m.settings(name).email, password)
        if problem:
            return problem
        self.m.set_secrets(name, {"AGENT_IMAP_PASSWORD": password})
        return ""

    def connect(self, name: str) -> str:
        token = self.m.secret(name, "TELEGRAM_BOT_TOKEN")
        code = self.m.invite_code(name)
        if not token or not code:
            return "The bot isn't ready yet. Tell whoever sent you the link."
        try:
            found = find_start_chat(self.telegram(token), code)
        except Exception as x:
            return f"Telegram didn't answer ({type(x).__name__}). Try again in a minute."
        if not found:
            return "I haven't seen your message yet. Open the bot link, press Start in Telegram, then come back here."
        self.m.set_chat_id(name, found[0])
        if not self.m.missing(name):
            self.m.end_invite(name)  # the link is used up
            self.m.start(name)
        return ""

    def join_page(self, name: str, base: str, err: str = "") -> bytes:
        s = self.m.settings(name)
        have = self.m.secrets_set(name)
        who = f" ({e(self.admin_name)}'s)" if self.admin_name else ""
        intro = (f'<h1>Set up Hester for <span class="ltr">{e(s.email)}</span></h1>'
                 f'<p>Hester is an email assistant you talk to on Telegram. Two short steps and you\'re in.</p>')
        error = f'<div class="msg err">{e(err)}</div>' if err else ""
        if have["AGENT_IMAP_PASSWORD"]:
            step1 = '<div class="card"><h2>1. Gmail access ✓</h2><p class="hint">Saved and checked.</p></div>'
        else:
            step1 = (f'<div class="card"><h2>1. Gmail access</h2>{GMAIL_GUIDE.format(email=e(s.email))}'
                     f'<form method="post" action="{base}/gmail">'
                     f'<label>App password</label><input name="password" class="ltr" autocomplete="off" '
                     f'placeholder="xxxx xxxx xxxx xxxx" required>'
                     f'<label><input type="checkbox" name="consent" required> I understand: my mail is read on the server{who} '
                     f'and sent to an AI model through <span class="ltr">OpenRouter</span> to be read. Hester doesn\'t send mail as me: she saves drafts, '
                     f'and asks me on Telegram before anything the rules don\'t allow.</label>'
                     f'<p><button>Check and save</button></p></form>'
                     f'<p class="hint">The password is checked with Gmail before it is saved, and never shown to anyone again.</p></div>')
        if self.m.chat_id(name):
            step2 = '<div class="card"><h2>2. Telegram ✓</h2></div>'
        elif not have["AGENT_IMAP_PASSWORD"]:
            step2 = '<div class="card"><h2>2. Telegram</h2><p class="hint">After the first step.</p></div>'
        else:
            link = self.bot_link(name)
            step2 = (f'<div class="card"><h2>2. Telegram</h2><ol>'
                     f'<li>If you don\'t have Telegram, install it on your phone.</li>'
                     f'<li>Open your bot: {link}</li>'
                     f'<li>In Telegram, press <b>Start</b>.</li>'
                     f'<li>Come back here and press:</li></ol>'
                     f'<form method="post" action="{base}/telegram"><button>I pressed Start</button></form></div>')
        if self.m.chat_id(name) and have["AGENT_IMAP_PASSWORD"]:
            body = ('<div class="card"><h1>All set ✓</h1><p>Hester is working. Write to her on Telegram, for example:</p>'
                    '<ul><li>What came in today?</li><li>Answer the new emails</li><li>What\'s the security code from Facebook?</li></ul>'
                    '<p class="hint">Replies are saved as drafts in your Gmail, and you press Send. This link no longer works.</p></div>')
            return self.page("Ready", body)
        return self.page("Setup", intro + error + step1 + step2)

    def bot_link(self, name: str) -> str:
        code = self.m.invite_code(name)
        try:
            bot = self.telegram(self.m.secret(name, "TELEGRAM_BOT_TOKEN"))("getMe", {}).get("username", "")
        except Exception:
            bot = ""
        if not bot or not code:
            return "(the bot isn't ready yet: tell whoever sent you the link)"
        url = f"https://t.me/{bot}?start={code}"
        return f'<a class="ltr" href="{e(url)}" rel="noreferrer" target="_blank">@{e(bot)}</a>'
