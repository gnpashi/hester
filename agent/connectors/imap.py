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
    authserv_id: str | list  # "mx.google.com" (Gmail), "*.messagingengine.com" (Fastmail), or a list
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


# ------------------------------------------------------------------ search

FOLDERS = ("inbox", "sent", "all")
MAX_SEARCH = 300
_SPECIAL = {"sent": "\\Sent", "all": "\\All"}


AUTO = "auto"  # a folder setting that means: find it by its special-use flag


def find_special(conn, *flags: str) -> str | None:
    """The name of the folder marked with one of these special-use flags
    (RFC 6154: \\Sent \\Drafts \\Trash \\All \\Archive \\Junk), in the order
    given. Providers name and translate these folders differently
    ("[Gmail]/Sent Mail", "[Gmail]/דואר יוצא", "Sent Items"), but the flag is
    the same everywhere. Returned unquoted; None if no folder has them."""
    try:
        status, rows = conn.list()
    except Exception:  # a server (or test double) that doesn't answer LIST
        return None
    if status != "OK":
        return None
    found: dict[str, str] = {}
    for row in rows or []:
        if isinstance(row, tuple):  # a name sent as a literal
            row = b"".join(x if isinstance(x, bytes) else str(x).encode() for x in row)
        line = row.decode("utf-8", "replace") if isinstance(row, bytes) else str(row)
        m = re.match(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line)
        if not m:
            continue
        name = m["name"].strip()
        if len(name) >= 2 and name[0] == name[-1] == '"':
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        for flag in m["flags"].lower().split():
            found.setdefault(flag, name)
    return next((found[f.lower()] for f in flags if f.lower() in found), None)


def _folder_name(conn, folder: str, inbox: str) -> str:
    """The real name of the inbox, sent or all-mail folder."""
    if folder == "inbox":
        return inbox
    name = find_special(conn, _SPECIAL[folder])
    if name is None:
        raise RuntimeError(f"this mailbox has no {folder} folder")
    return name


def _quoted(name: str) -> str:
    return name if name.startswith('"') else '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def search_items(cfg: ImapConfig, categories: CategoryMap, *, search: str | None = None, folder: str = "inbox",
                 since: datetime | None = None, until: datetime | None = None, limit: int = 50,
                 connect=imaplib.IMAP4_SSL) -> tuple[list[Item], set[str]]:
    """Search the whole mailbox, not only the last few days: Gmail's own search
    syntax ("from:dana has:attachment older_than:1y") on Gmail, plain text
    search elsewhere. The newest `limit` matches. Read-only, like fetch_items.

    The search text comes from the plan, which comes from the owner's words.
    Searching by content is safe for the labels: whatever is done with the
    results carries their labels (and, in a loop or an "if", the pc label)."""
    if folder not in FOLDERS:
        raise ValueError(f"folder must be one of {FOLDERS}")
    if search is not None and (not isinstance(search, str) or len(search) > MAX_SEARCH):
        raise ValueError(f"search is text up to {MAX_SEARCH} characters")
    password = os.environ.get(cfg.password_env)
    if not password:
        raise RuntimeError(f"set the {cfg.password_env} environment variable to the mailbox password")
    conn = connect(cfg.host, cfg.port)
    try:
        conn.login(cfg.user, password)
        name = _folder_name(conn, folder, cfg.mailbox)
        status, _ = conn.select(_quoted(name), readonly=True)
        if status != "OK":
            raise RuntimeError(f"cannot open mailbox {name}")
        criteria: list[str] = []
        if since:
            criteria += ["SINCE", since.strftime("%d-%b-%Y")]
        if until:
            criteria += ["BEFORE", until.strftime("%d-%b-%Y")]
        text = (search or "").strip()
        if text:
            gmail = b"X-GM-EXT-1" in b" ".join(c if isinstance(c, bytes) else str(c).encode()
                                                for c in (getattr(conn, "capabilities", ()) or ()))
            conn.literal = text.encode("utf-8")  # a literal: any language, no quoting problems
            status, data = conn.uid("SEARCH", "CHARSET", "UTF-8", *criteria, "X-GM-RAW" if gmail else "TEXT")
        else:
            status, data = conn.uid("SEARCH", *(criteria or ["ALL"]))
        if status != "OK":
            raise RuntimeError("IMAP search failed")
        uids = data[0].split() if data and data[0] else []
        uids = sorted(uids, key=int)[-max(1, min(limit, 200)):]  # the newest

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
                continue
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
