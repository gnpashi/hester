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
