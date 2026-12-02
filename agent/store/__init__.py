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


_TOKEN = re.compile(r'\s*(?:(\()|(\))|(-?)(?:(\w+):)?(?:"([^"]*)"|([^\s()"]+)))')


def _parse(search: str) -> list[list[tuple]]:
    """Gmail-like search into groups that must all match; within a group, any
    alternative may match. "a b" = [[a], [b]]; "a OR b" and "(a OR b)" =
    [[a, b]]. A term is (negated, key, value)."""
    groups: list[list[tuple]] = []
    pending_or, depth, current, had_or = False, 0, None, False

    def close_group(terms, any_of):
        # "(a OR b)" is one group of alternatives; "(a b)" means both, as in Gmail.
        if any_of:
            groups.append(terms)
        else:
            groups.extend([t] for t in terms)
    for m in _TOKEN.finditer(search):
        open_, close, neg, key, phrase, word = m.groups()
        if open_:
            depth += 1
            current = [] if not pending_or or not groups else groups.pop()
            had_or, pending_or = bool(current), False
            continue
        if close:
            depth = max(0, depth - 1)
            if current is not None and depth == 0:
                close_group(current, had_or)
                current = None
            continue
        value = (phrase if phrase is not None else word or "").lower()
        if not value:
            continue
        if not key and value == "or" and not neg:
            pending_or = True
            if current is not None:
                had_or = True
            continue
        term = (bool(neg), (key or "").lower(), value)
        if current is not None:  # inside parentheses
            current.append(term)
        elif pending_or and groups:
            groups[-1].append(term)
        else:
            groups.append([term])
        pending_or = False
    if current:
        close_group(current, had_or)
    return groups


def _hit(it: Item, text: str, term: tuple) -> bool | None:
    """Does the term match? None: a key this search doesn't model (ignored)."""
    neg, key, value = term
    if key == "from":
        hit = value in (it.sender or "") or value in it.display_name.lower()
    elif key == "to":
        hit = any(value in t for t in it.to + it.cc)
    elif key == "subject":
        hit = value in it.subject.lower()
    elif key == "has":
        hit = value != "attachment" or bool(it.attachments)
    elif key:  # newer_than:, in:, label: ... not modeled here
        return None
    else:
        hit = value in text
    return hit != neg


def local_search(items: list[Item], search: str) -> list[Item]:
    """A small part of Gmail's syntax, for the test corpus and benchmarks:
    from: to: subject: has:attachment, "phrases", -word, OR, parentheses, and
    plain words (all must match). Other operators (newer_than:, in:) are
    ignored: the fetch's since/until filters cover time."""
    groups = _parse(search)
    out = []
    for it in items:
        text = "\n".join((it.subject, it.body, it.sender or "", it.display_name)).lower()
        ok = True
        for group in groups:
            hits = [h for h in (_hit(it, text, t) for t in group) if h is not None]
            if hits and not any(hits):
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
