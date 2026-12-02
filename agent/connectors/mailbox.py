"""Change the owner's mailbox over IMAP: archive, mark as read, label, trash.

Reading stays read-only (connectors/imap.py). This is the only code that
writes to the mailbox, and it runs only after the router allowed the action
(or the owner approved it). Every action names one email by its Message-ID.

Nothing is ever expunged for good: "trash" moves the email to the trash
folder, where the provider keeps it (Gmail: 30 days) and the owner can
restore it.

Two label styles:
  * gmail: real Gmail labels (X-GM-LABELS).
  * keywords: IMAP keywords (flags), which most other servers support.
"""

from __future__ import annotations

import imaplib
import os
import re
from dataclasses import dataclass

from .imap import AUTO, find_special


class MailboxError(RuntimeError):
    pass


@dataclass
class MailboxConfig:
    host: str
    user: str
    password_env: str
    mailbox: str = "INBOX"  # where the emails are
    archive_to: str | None = None  # "auto": the server's All Mail or Archive folder; or a folder name
    trash_to: str = "Trash"  # "auto": the server's Trash folder, in any language; or a folder name
    labels: str = "keywords"  # "gmail" or "keywords"
    port: int = 993


@dataclass
class ImapMailbox:
    cfg: MailboxConfig
    connect: object = imaplib.IMAP4_SSL

    def __post_init__(self) -> None:
        if self.cfg.labels not in ("gmail", "keywords"):
            raise ValueError("mailbox_actions.labels must be 'gmail' or 'keywords'")
        self.done: list[dict] = []

    # ------------------------------------------------------------ actions

    def mark_read(self, email_id: str) -> None:
        self._with_uid(email_id, lambda conn, uid: _ok(conn.uid("STORE", uid, "+FLAGS", r"(\Seen)"), "mark as read"))
        self.done.append({"action": "mark_read", "email": email_id})

    def label(self, email_id: str, tag: str) -> None:
        if self.cfg.labels == "gmail":
            item, value = "+X-GM-LABELS", f"({_quote(tag)})"
        else:
            item, value = "+FLAGS", f"({_keyword(tag)})"
        self._with_uid(email_id, lambda conn, uid: _ok(conn.uid("STORE", uid, item, value), "label"))
        self.done.append({"action": "label", "email": email_id, "tag": tag})

    def archive(self, email_id: str) -> None:
        if not self.cfg.archive_to:
            raise MailboxError("set mailbox_actions.archive_to (Gmail: \"[Gmail]/All Mail\")")
        self._with_uid(email_id, lambda conn, uid: self._move(
            conn, uid, _folder(conn, self.cfg.archive_to, r"\All", r"\Archive")))
        self.done.append({"action": "archive", "email": email_id})

    def trash(self, email_id: str) -> None:
        self._with_uid(email_id, lambda conn, uid: self._move(conn, uid, _folder(conn, self.cfg.trash_to, r"\Trash")))
        self.done.append({"action": "trash", "email": email_id})

    # ------------------------------------------------------------ plumbing

    def _with_uid(self, email_id: str, do) -> None:
        message_id = email_id.removeprefix("email:")
        password = os.environ.get(self.cfg.password_env)
        if not password:
            raise MailboxError(f"set the {self.cfg.password_env} environment variable")
        conn = self.connect(self.cfg.host, self.cfg.port)
        try:
            conn.login(self.cfg.user, password)
            _ok(conn.select(_quote(self.cfg.mailbox)), f"open {self.cfg.mailbox}")
            status, data = conn.uid("SEARCH", None, "HEADER", "Message-ID", _quote(message_id))
            _ok((status, data), "search")
            uids = data[0].split() if data and data[0] else []
            if len(uids) != 1:
                # Zero: already moved, or not in this folder. Several: a duplicate
                # Message-ID, and we must not touch the wrong one.
                raise MailboxError(f"expected one email with Message-ID {message_id} in {self.cfg.mailbox}, "
                                   f"found {len(uids)}")
            do(conn, uids[0])
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def _move(self, conn, uid: bytes, folder: str) -> None:
        caps = _capabilities(conn)
        if "MOVE" in caps:
            _ok(conn.uid("MOVE", uid, _quote(folder)), f"move to {folder}")
            return
        # Without MOVE: copy, then flag the original deleted and expunge only it.
        if "UIDPLUS" not in caps:
            raise MailboxError("the server supports neither MOVE nor UIDPLUS; can't move one email safely")
        _ok(conn.uid("COPY", uid, _quote(folder)), f"copy to {folder}")
        _ok(conn.uid("STORE", uid, "+FLAGS", r"(\Deleted)"), "flag the moved original")
        _ok(conn.uid("EXPUNGE", uid), "remove the moved original")


def _folder(conn, setting: str, *flags: str) -> str:
    if setting != AUTO:
        return setting
    name = find_special(conn, *flags)
    if name is None:
        raise MailboxError(f"the server marks no folder as {' or '.join(flags)}: put the folder's name in the config")
    return name


def _capabilities(conn) -> set[str]:
    """Ask the server after login: many servers (Gmail among them) announce
    MOVE only once logged in, and imaplib keeps the list from before."""
    caps = {c.upper() if isinstance(c, str) else c.decode().upper() for c in getattr(conn, "capabilities", ())}
    try:
        status, data = conn.capability()
        if status == "OK" and data and data[0]:
            line = data[0].decode() if isinstance(data[0], bytes) else str(data[0])
            caps |= {c.upper() for c in line.split()}
    except Exception:
        pass  # keep what the greeting said
    return caps


def _ok(result, what: str):
    status, data = result
    if status != "OK":
        raise MailboxError(f"IMAP {what} failed: {data!r}")
    return data


def _quote(text: str) -> str:
    if any(c in text for c in "\r\n\0"):
        raise MailboxError("line breaks are not allowed in IMAP strings")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _keyword(tag: str) -> str:
    """An IMAP keyword is an atom: letters, digits and a few safe signs only."""
    word = re.sub(r"[^A-Za-z0-9_.-]+", "_", tag).strip("_")
    if not word:
        raise MailboxError(f"can't make an IMAP keyword from {tag!r}; use labels: gmail or an ASCII tag")
    return word
