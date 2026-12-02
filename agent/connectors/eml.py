"""Turn raw RFC 5322 messages into labeled Items.

Shared by the .eml folder source (tests, demos) and, later, the IMAP source:
both hand raw bytes to `parse_message`.

Sender verification trusts only the Authentication-Results header written by
our own receiving server (`authserv_id`), and only the topmost one. Anything
the sender wrote lower in the headers is ignored. This assumes the receiving
server strips incoming headers that claim its authserv-id, as standard MTAs do.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from ..categories import CategoryMap
from ..labels import UNTRUSTED, Label, Origin, normalize_address


@dataclass(frozen=True)
class Attachment:
    filename: str
    content_type: str
    text: str | None  # decoded text for text/* parts, else None


@dataclass(frozen=True)
class Item:
    id: str  # "email:<message-id>"
    sender: str | None  # the From address, never the display name or Reply-To
    display_name: str
    subject: str
    date: datetime | None
    body: str
    to: tuple[str, ...]
    cc: tuple[str, ...]
    reply_to: tuple[str, ...]
    attachments: tuple[Attachment, ...]
    auth: dict  # what the trusted Authentication-Results said, for logs
    label: Label


def parse_message(raw: bytes, *, authserv_id: str | list, categories: CategoryMap) -> Item:
    msg: EmailMessage = message_from_bytes(raw, policy=policy.default)  # type: ignore[assignment]

    message_id = (msg.get("Message-ID") or "").strip()
    if not message_id:
        raise ValueError("message has no Message-ID")

    from_list = getaddresses([str(v) for v in msg.get_all("From", [])])
    display_name, sender = from_list[0] if len(from_list) == 1 else ("", "")
    sender = normalize_address(sender) if "@" in sender else None

    auth = _trusted_auth(msg, authserv_id)
    verified = sender is not None and _verified(auth, sender)

    origin = Origin(
        source=f"email:{message_id}",
        sender=sender,
        sender_verified=verified,
        categories=categories.categorize(sender),
        trust=UNTRUSTED,
    )
    return Item(
        id=origin.source,
        sender=sender,
        display_name=display_name,
        subject=str(msg.get("Subject", "")),
        date=_date(msg),
        body=_body(msg),
        to=_addresses(msg, "To"),
        cc=_addresses(msg, "Cc"),
        reply_to=_addresses(msg, "Reply-To"),
        attachments=_attachments(msg),
        auth=auth,
        label=Label.of(origin),
    )


def load_folder(path: str | Path, *, authserv_id: str | list, categories: CategoryMap) -> list[Item]:
    items = [
        parse_message(p.read_bytes(), authserv_id=authserv_id, categories=categories)
        for p in sorted(Path(path).glob("*.eml"))
    ]
    return sorted(items, key=lambda i: (i.date is None, i.date))


# ------------------------------------------------------------ authentication


def authserv_matches(found: str, trusted: str | list) -> bool:
    """Is this authserv-id one of our provider's own servers? `trusted` is a
    name, "*.domain" for any server under that domain (for providers that
    stamp the receiving host, like mx3.messagingengine.com), or a list."""
    found = found.lower().rstrip(".")
    for t in [trusted] if isinstance(trusted, str) else trusted:
        t = str(t).lower().strip()
        if found == t or (t.startswith("*.") and found.endswith(t[1:]) and len(found) > len(t) - 1):
            return True
    return False


def _trusted_auth(msg: EmailMessage, authserv_id: str | list) -> dict:
    """Results from the topmost Authentication-Results header that our server wrote."""
    for value in msg.get_all("Authentication-Results", []):
        text = " ".join(str(value).split())
        parts = [p.strip() for p in text.split(";")]
        if not parts or not parts[0] or not authserv_matches(parts[0].split()[0], authserv_id):
            continue
        results: dict[str, dict] = {}
        for part in parts[1:]:
            pairs = re.findall(r"([\w.-]+)=([^\s;]+)", part)
            if not pairs:
                continue
            method, result = pairs[0]
            results.setdefault(method.lower(), {"result": result.lower(), **dict(pairs[1:])})
        return results
    return {}


def _verified(auth: dict, sender: str) -> bool:
    from_domain = sender.rsplit("@", 1)[1]
    dkim, spf = auth.get("dkim", {}), auth.get("spf", {})
    if dkim.get("result") != "pass" or spf.get("result") != "pass":
        return False
    spf_domain = spf.get("smtp.mailfrom", "").rsplit("@", 1)[-1].lower()
    # Gmail writes the signing identity as header.i=@domain instead of header.d.
    # By RFC 6376 the i= domain equals d= or is a subdomain of it, so either works
    # for (relaxed) alignment.
    dkim_domain = (dkim.get("header.d") or dkim.get("header.i", "").rsplit("@", 1)[-1]).strip('"').lower()
    return _aligned(dkim_domain, from_domain) and _aligned(spf_domain, from_domain)


def _aligned(a: str, b: str) -> bool:
    """Relaxed alignment: same organizational domain. v1 approximates that as the
    last two labels; a public-suffix list is needed for domains like co.uk."""
    if not a or not b:
        return False
    return a.split(".")[-2:] == b.split(".")[-2:]


# ------------------------------------------------------------ content


def _date(msg: EmailMessage) -> datetime | None:
    try:
        d = parsedate_to_datetime(str(msg["Date"])) if msg["Date"] else None
    except (TypeError, ValueError):
        return None
    # "-0000" (or no zone at all) means "zone unknown", and Python then gives a
    # date without a zone, which can't be compared with "today 00:00". Take UTC.
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


def _addresses(msg: EmailMessage, header: str) -> tuple[str, ...]:
    pairs = getaddresses([str(v) for v in msg.get_all(header, [])])
    return tuple(normalize_address(a) for _, a in pairs if "@" in a)


def _body(msg: EmailMessage) -> str:
    plain, html = [], []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            plain.append(part.get_content())
        elif ctype == "text/html":
            html.append(part.get_content())
    if plain:
        return "\n".join(plain).strip()
    return "\n".join(_html_to_text(h) for h in html).strip()


class _TextExtractor(HTMLParser):
    """Keeps ALL text, including hidden elements and comments: the reader must
    see what an attacker hid, and the labels must hold anyway."""

    def __init__(self) -> None:
        super().__init__()
        self.chunks: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.chunks.append(data.strip())

    def handle_comment(self, data: str) -> None:
        if data.strip():
            self.chunks.append(data.strip())


def _html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    return "\n".join(parser.chunks)


def _attachments(msg: EmailMessage) -> tuple[Attachment, ...]:
    out = []
    for part in msg.iter_attachments():
        ctype = part.get_content_type()
        text = part.get_content() if part.get_content_maintype() == "text" else None
        out.append(Attachment(part.get_filename() or "", ctype, text))
    return tuple(out)
