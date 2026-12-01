"""Read one IMAP mailbox into labeled Items.

Read-only: the mailbox is opened with EXAMINE and messages are fetched with
BODY.PEEK[], so reading never marks anything as seen. Credentials come from
an environment variable, never from a file in the repo.
"""

from __future__ import annotations

import imaplib
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..categories import CategoryMap
from .eml import Item, parse_message


@dataclass
class ImapConfig:
    host: str
    user: str
    password_env: str  # name of the environment variable holding the password
    authserv_id: str  # e.g. "mx.google.com" for Gmail
    mailbox: str = "INBOX"
    port: int = 993
    days: int = 2  # how far back to read


def fetch_items(cfg: ImapConfig, categories: CategoryMap, *, now: datetime,
                connect=imaplib.IMAP4_SSL) -> tuple[list[Item], set[str]]:
    """Return (items, ids of items already marked as seen)."""
    password = os.environ.get(cfg.password_env)
    if not password:
        raise RuntimeError(f"set the {cfg.password_env} environment variable to the mailbox password")
    conn = connect(cfg.host, cfg.port)
    try:
        conn.login(cfg.user, password)
        status, _ = conn.select(cfg.mailbox, readonly=True)
        if status != "OK":
            raise RuntimeError(f"cannot open mailbox {cfg.mailbox}")
        since = (now - timedelta(days=cfg.days)).strftime("%d-%b-%Y")
        status, data = conn.uid("SEARCH", None, f"SINCE {since}")
        if status != "OK":
            raise RuntimeError("IMAP search failed")
        uids = data[0].split() if data and data[0] else []

        items: list[Item] = []
        seen: set[str] = set()
        for uid in uids:
            status, parts = conn.uid("FETCH", uid, "(FLAGS BODY.PEEK[])")
            if status != "OK":
                continue
            raw, flags = _raw_and_flags(parts)
            if raw is None:
                continue
            try:
                item = parse_message(raw, authserv_id=cfg.authserv_id, categories=categories)
            except ValueError:
                continue  # e.g. no Message-ID: cannot be labeled, so it is skipped
            items.append(item)
            if "\\Seen" in flags:
                seen.add(item.id)
        return items, seen
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _raw_and_flags(parts) -> tuple[bytes | None, str]:
    raw, flags = None, ""
    for part in parts or []:
        if isinstance(part, tuple) and len(part) >= 2:
            header = part[0].decode(errors="replace") if isinstance(part[0], bytes) else str(part[0])
            raw = part[1]
            m = re.search(r"FLAGS \(([^)]*)\)", header)
            if m:
                flags = m.group(1)
        elif isinstance(part, bytes):
            m = re.search(rb"FLAGS \(([^)]*)\)", part)
            if m:
                flags = m.group(1).decode(errors="replace")
    return raw, flags
