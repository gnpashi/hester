"""Labels: where a value came from and what kind of data it carries.

A Label is a set of Origins. Combining values unions their origins, so a
label only ever grows within a run: nothing here can remove or weaken one.

No external dependencies and no model calls, on purpose.
"""

from __future__ import annotations

from dataclasses import dataclass, field

UNTRUSTED = "untrusted"
TRUSTED = "trusted"
# Lower index = lower trust. The combined trust is the lowest present.
TRUST_LEVELS = (UNTRUSTED, TRUSTED)


def normalize_address(address: str) -> str:
    return address.strip().lower()


@dataclass(frozen=True)
class Origin:
    """One source item, e.g. a single email."""

    source: str  # e.g. "email:<message-id>"
    sender: str | None = None
    sender_verified: bool = False  # True only if DKIM and SPF passed and align
    categories: frozenset[str] = field(default_factory=frozenset)
    trust: str = UNTRUSTED

    def __post_init__(self) -> None:
        if self.trust not in TRUST_LEVELS:
            raise ValueError(f"unknown trust level: {self.trust!r}")
        if not isinstance(self.categories, frozenset):
            object.__setattr__(self, "categories", frozenset(self.categories))
        if self.sender is not None:
            object.__setattr__(self, "sender", normalize_address(self.sender))


@dataclass(frozen=True)
class Label:
    origins: frozenset[Origin] = field(default_factory=frozenset)

    @staticmethod
    def of(*origins: Origin) -> "Label":
        return Label(frozenset(origins))

    @staticmethod
    def empty() -> "Label":
        """Label of a constant the plan itself wrote: carries no source data."""
        return Label()

    @staticmethod
    def union(*labels: "Label") -> "Label":
        merged: frozenset[Origin] = frozenset()
        for label in labels:
            merged = merged | label.origins
        return Label(merged)

    def __or__(self, other: "Label") -> "Label":
        return Label.union(self, other)

    @property
    def is_empty(self) -> bool:
        return not self.origins

    @property
    def sources(self) -> frozenset[str]:
        return frozenset(o.source for o in self.origins)

    @property
    def senders(self) -> frozenset[str | None]:
        return frozenset(o.sender for o in self.origins)

    @property
    def categories(self) -> frozenset[str]:
        cats: frozenset[str] = frozenset()
        for o in self.origins:
            cats = cats | o.categories
        return cats

    @property
    def trust(self) -> str:
        if not self.origins:
            return TRUSTED
        return min((o.trust for o in self.origins), key=TRUST_LEVELS.index)

    @property
    def all_senders_verified(self) -> bool:
        return all(o.sender_verified for o in self.origins)

    def to_dict(self) -> dict:
        """Flat summary, for logs and approval prompts."""
        return {
            "sources": sorted(self.sources),
            "senders": sorted(s for s in self.senders if s is not None),
            "sender_verified": self.all_senders_verified,
            "unverified_senders": sorted({o.sender for o in self.origins
                                          if o.sender is not None and not o.sender_verified}),
            "categories": sorted(self.categories),
            "trust": self.trust,
        }
