"""Save outgoing mail as drafts in the mailbox instead of sending it.

The owner reads each draft in their own mail app and presses Send. Nothing
leaves without that click, so this is the safest way to start using the
agent on a real mailbox. Routing still applies in full: a draft is checked as
if it were being sent, because once the owner presses Send, it is.

Drafts are written with IMAP APPEND and the \\Draft flag. With in_reply_to,
the draft carries In-Reply-To / References, so it sits in the same thread.
"""

from __future__ import annotations

import imaplib
import os
import time
from dataclasses import dataclass, field

from .imap import AUTO, find_special
from .smtp import build_message


@dataclass
class DraftsConfig:
    host: str
    user: str
    password_env: str
    sender: str  # From address on the drafts
    mailbox: str = "auto"  # auto: the folder the server marks \Drafts (any provider, any language)
    port: int = 993


@dataclass
class DraftsOutbox:
    cfg: DraftsConfig
    connect: object = imaplib.IMAP4_SSL
    sent: list[dict] = field(default_factory=list)
    kind: str = "draft"  # the run summary says "saved as draft", not "sent"

    def send_email(self, to: tuple[str, ...], subject: str, body: str, in_reply_to: str | None = None) -> None:
        password = os.environ.get(self.cfg.password_env)
        if not password:
            raise RuntimeError(f"set the {self.cfg.password_env} environment variable")
        msg = build_message(self.cfg.sender, to, subject, body, in_reply_to)
        conn = self.connect(self.cfg.host, self.cfg.port)
        try:
            conn.login(self.cfg.user, password)
            folder = self.cfg.mailbox
            if folder == AUTO:
                folder = find_special(conn, r"\Drafts") or "Drafts"
            status, data = conn.append(_quote(folder), r"(\Draft)",
                                       imaplib.Time2Internaldate(time.time()), msg.as_bytes())
            if status != "OK":
                raise RuntimeError(f"could not save the draft in {folder}: {data!r}")
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        self.sent.append({"action": "send_email", "to": to, "subject": subject, "body": body,
                          "in_reply_to": in_reply_to, "draft": True})

    def write_app(self, app: str, data: str) -> None:
        # No apps exist yet; record so the run summary shows it.
        self.sent.append({"action": "write_app", "app": app, "data": data})


def _quote(mailbox: str) -> str:
    """IMAP mailbox names with spaces or brackets must be quoted."""
    if mailbox.startswith('"'):
        return mailbox
    return '"' + mailbox.replace("\\", "\\\\").replace('"', '\\"') + '"'
