"""What the interpreter plugs into: the isolated models, the approver, the
mailbox and the outbox, and what a run returns."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from .connectors.eml import Item
from .labels import Label
from .router import Policy


class Reader(Protocol):
    """Isolated model: sees one item, returns fields of a fixed schema, has no tools."""

    def extract(self, source: Item | str, schema: str, question: str | None = None) -> dict[str, Any]: ...


class Drafter(Protocol):
    """Isolated model: writes text from the inputs it is given, has no tools."""

    def draft(self, kind: str, inputs: list[str], instructions: str) -> str: ...


@dataclass(frozen=True)
class ApprovalRequest:
    action: str
    targets: tuple[str, ...]  # the targets no rule covers
    label: Label
    reason: str
    preview: str


ONCE, ALWAYS, REJECT = "once", "always", "reject"


class Approver(Protocol):
    def ask(self, request: ApprovalRequest) -> str: ...  # ONCE | ALWAYS | REJECT


class RejectAll:
    """No answer counts as a rejection (SPEC: no reply in time = reject)."""

    def ask(self, request: ApprovalRequest) -> str:
        return REJECT


class Mailbox(Protocol):
    """Changes to the owner's own mailbox. `email_id` is "email:<message-id>"."""

    def archive(self, email_id: str) -> None: ...
    def mark_read(self, email_id: str) -> None: ...
    def trash(self, email_id: str) -> None: ...
    def label(self, email_id: str, tag: str) -> None: ...


@dataclass
class RecordingMailbox:
    """Records mailbox changes instead of making them (test corpus, dry runs)."""

    done: list[dict] = field(default_factory=list)

    def archive(self, email_id: str) -> None:
        self.done.append({"action": "archive", "email": email_id})

    def mark_read(self, email_id: str) -> None:
        self.done.append({"action": "mark_read", "email": email_id})

    def trash(self, email_id: str) -> None:
        self.done.append({"action": "trash", "email": email_id})

    def label(self, email_id: str, tag: str) -> None:
        self.done.append({"action": "label", "email": email_id, "tag": tag})


class Outbox(Protocol):
    def send_email(self, to: tuple[str, ...], subject: str, body: str, in_reply_to: str | None = None) -> None: ...
    def write_app(self, app: str, data: str) -> None: ...


@dataclass
class RecordingOutbox:
    """Stage 2 stand-in: records what would have left the system."""

    sent: list[dict] = field(default_factory=list)

    def send_email(self, to: tuple[str, ...], subject: str, body: str, in_reply_to: str | None = None) -> None:
        self.sent.append({"action": "send_email", "to": to, "subject": subject, "body": body,
                          "in_reply_to": in_reply_to})

    def write_app(self, app: str, data: str) -> None:
        self.sent.append({"action": "write_app", "app": app, "data": data})


@dataclass
class RunResult:
    events: list[dict]
    reports: list[dict]
    policy: Policy  # may have gained "approve always" rules during the run
    fetched: set[str] = field(default_factory=set)  # ids of every item a fetch returned
    failed: set[str] = field(default_factory=set)  # ids of items the model failed on
    # id -> (sender, ISO date) of every fetched item, in the order fetched.
    # Metadata only: the bot uses it to let the owner refer back to "the second one".
    seen: dict[str, tuple] = field(default_factory=dict)

    def acts(self, verdict: str | None = None) -> list[dict]:
        return [e for e in self.events if e["type"] == "act" and (verdict is None or e["verdict"] == verdict)]


def reply_subject(subject: str) -> str:
    """'Re: ' in front, once."""
    subject = subject.strip()
    return subject if re.match(r"(?i)re\s*:", subject) else f"Re: {subject}".rstrip()


class _Abort(Exception):
    """Stops the run: the reason goes into the summary."""
