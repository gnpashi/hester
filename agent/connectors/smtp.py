"""Send mail over SMTP, behind a hard recipient allowlist.

The router already decides what may leave. This allowlist is a second, dumb
safety net for the test phase (SPEC stage 3: "sending only to your own
addresses"): a recipient that is not on it is never contacted, whatever the
router said.
"""

from __future__ import annotations

import os
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage


class RecipientNotAllowed(RuntimeError):
    pass


def build_message(sender: str, to: tuple[str, ...], subject: str, body: str,
                  in_reply_to: str | None = None) -> EmailMessage:
    """A plain-text email. With in_reply_to (a Message-ID), mail clients put it
    in the same thread as the email it answers."""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject or "(no subject)"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    return msg


@dataclass
class SmtpConfig:
    host: str
    user: str
    password_env: str
    sender: str  # From address
    allow_only: list[str]  # never empty: there is no "send to anyone" mode yet
    port: int = 465


@dataclass
class SmtpOutbox:
    cfg: SmtpConfig
    connect: object = smtplib.SMTP_SSL
    sent: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.cfg.allow_only:
            raise ValueError("smtp.allow_only must list at least one address")
        self._allowed = {a.strip().lower() for a in self.cfg.allow_only}

    def send_email(self, to: tuple[str, ...], subject: str, body: str, in_reply_to: str | None = None) -> None:
        bad = [t for t in to if t.strip().lower() not in self._allowed]
        if bad:
            raise RecipientNotAllowed(f"not on smtp.allow_only: {', '.join(bad)}")
        password = os.environ.get(self.cfg.password_env)
        if not password:
            raise RuntimeError(f"set the {self.cfg.password_env} environment variable")
        msg = build_message(self.cfg.sender, to, subject, body, in_reply_to)
        with self.connect(self.cfg.host, self.cfg.port) as smtp:
            smtp.login(self.cfg.user, password)
            smtp.send_message(msg)
        self.sent.append({"action": "send_email", "to": to, "subject": subject, "body": body,
                          "in_reply_to": in_reply_to})

    def write_app(self, app: str, data: str) -> None:
        # No apps exist yet; record so the run summary shows it.
        self.sent.append({"action": "write_app", "app": app, "data": data})
