"""Item store: the items of this run, in memory. What earlier runs saw is
remembered in agent/state.py.

Queries filter only on metadata (date, read state, sender, category), never on
content, so the planner cannot use a fetch to probe what an email says.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..connectors.eml import Item

QUERY_KEYS = frozenset({"source", "since", "until", "unread", "new", "sender", "category", "limit", "ids"})


@dataclass
class MemoryStore:
    items: list[Item]
    read_ids: set[str] = field(default_factory=set)
    seen_ids: set[str] = field(default_factory=set)  # fetched by an earlier run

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
    ) -> list[Item]:
        if source != "email":
            raise ValueError(f"unknown source: {source}")
        out = []
        for it in sorted(self.items, key=lambda i: (i.date is None, i.date)):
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
