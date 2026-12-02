"""Item store: the items of this run, in memory. What earlier runs saw is
remembered in agent/state.py.

Queries filter on metadata (date, read state, sender, category) and, with
`search`, on content too (Gmail's search on Gmail, see connectors/imap.py).
Content search does not let the planner learn what an email says: the only
way to use a result is to iterate over it, and everything done inside that
loop carries the email's label (the pc label), so the router sees it.
`folder` reaches sent mail and all mail, beyond the inbox window of the run.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from ..connectors.eml import Item

QUERY_KEYS = frozenset({"source", "since", "until", "unread", "new", "sender", "category", "limit", "ids",
                        "search", "folder"})
FOLDERS = ("inbox", "sent", "all")
MAX_SEARCH = 300


def local_search(items: list[Item], search: str) -> list[Item]:
    """A small part of Gmail's syntax, for the test corpus: from: to: subject:
    has:attachment, "phrases", -word, and plain words (all must match)."""
    out = []
    terms = re.findall(r'(-?)(?:(\w+):)?(?:"([^"]*)"|(\S+))', search)
    for it in items:
        text = "\n".join((it.subject, it.body, it.sender or "", it.display_name)).lower()
        ok = True
        for neg, key, phrase, word in terms:
            value = (phrase or word).lower()
            if not key and value == "or":
                continue
            if key == "from":
                hit = value in (it.sender or "") or value in it.display_name.lower()
            elif key == "to":
                hit = any(value in t for t in it.to + it.cc)
            elif key == "subject":
                hit = value in it.subject.lower()
            elif key == "has":
                hit = value != "attachment" or bool(it.attachments)
            elif key:  # newer_than:, in:, label: ... not modeled here
                continue
            else:
                hit = value in text
            if hit == bool(neg):
                ok = False
                break
        if ok:
            out.append(it)
    return out


@dataclass
class MemoryStore:
    items: list[Item]
    read_ids: set[str] = field(default_factory=set)
    seen_ids: set[str] = field(default_factory=set)  # fetched by an earlier run
    # (search=, folder=, since=, until=, limit=) -> (items, ids already read):
    # searches the real mailbox (IMAP). None: search only the items above.
    searcher: Callable | None = None

    def query(
        self,
        *,
        source: str = "email",
        since: datetime | None = None,
        until: datetime | None = None,
        unread: bool | None = None,
        new: bool | None = None,
        sender: str | None = None,
        category: str | None = None,
        limit: int = 200,
        ids: list[str] | None = None,
        search: str | None = None,
        folder: str = "inbox",
    ) -> list[Item]:
        if source != "email":
            raise ValueError(f"unknown source: {source}")
        if folder not in FOLDERS:
            raise ValueError(f"folder must be one of {FOLDERS}")
        candidates = self.items
        if search or folder != "inbox":
            if self.searcher is not None:
                candidates, read = self.searcher(search=search, folder=folder, since=since, until=until,
                                                 limit=limit)
                self.read_ids |= set(read)
            else:
                candidates = [] if folder == "sent" else local_search(self.items, search or "")
        out = []
        for it in sorted(candidates, key=lambda i: (i.date is None, i.date)):
            if since and (it.date is None or it.date < since):
                continue
            if until and (it.date is None or it.date >= until):
                continue
            if unread is not None and (it.id not in self.read_ids) != unread:
                continue
            if new is not None and (it.id not in self.seen_ids) != new:
                continue
            if sender and it.sender != sender.lower():
                continue
            if category and category not in it.label.categories:
                continue
            if ids is not None and it.id not in ids:
                continue
            out.append(it)
        return out[:limit]
