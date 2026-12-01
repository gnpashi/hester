"""Category assignment by sender domain or exact address. No model involved,
so an email's text can never change its own category.

Categories are assigned whether or not the sender is verified: a spoofed
"bank" email gets the bank label, which only makes it harder to send out.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .labels import normalize_address


class CategoryError(ValueError):
    pass


@dataclass(frozen=True)
class CategoryMap:
    domains: dict[str, frozenset[str]] = field(default_factory=dict)  # matches subdomains too
    addresses: dict[str, frozenset[str]] = field(default_factory=dict)

    def names(self) -> list[str]:
        cats: set[str] = set()
        for v in (*self.domains.values(), *self.addresses.values()):
            cats |= v
        return sorted(cats)

    def categorize(self, address: str | None) -> frozenset[str]:
        if not address or "@" not in address:
            return frozenset()
        address = normalize_address(address)
        cats = set(self.addresses.get(address, ()))
        domain = address.rsplit("@", 1)[1]
        for mapped, mapped_cats in self.domains.items():
            if domain == mapped or domain.endswith("." + mapped):
                cats |= mapped_cats
        return frozenset(cats)


def parse_categories(data: object) -> CategoryMap:
    """`data` is {category: {domains: [...], addresses: [...]}}."""
    if data is None:
        return CategoryMap()
    if not isinstance(data, dict):
        raise CategoryError("categories file must map category -> {domains, addresses}")
    domains: dict[str, set[str]] = {}
    addresses: dict[str, set[str]] = {}
    for cat, body in data.items():
        if not isinstance(cat, str) or not cat.strip():
            raise CategoryError(f"bad category name: {cat!r}")
        cat = cat.strip().lower()
        if not isinstance(body, dict) or set(body) - {"domains", "addresses"}:
            raise CategoryError(f"category {cat}: only 'domains' and 'addresses' are allowed")
        for d in _str_list(body.get("domains"), cat):
            d = d.lower().lstrip("@.")
            if "." not in d:
                raise CategoryError(f"category {cat}: '{d}' is too broad to be a domain")
            domains.setdefault(d, set()).add(cat)
        for a in _str_list(body.get("addresses"), cat):
            if "@" not in a:
                raise CategoryError(f"category {cat}: '{a}' is not an address")
            addresses.setdefault(normalize_address(a), set()).add(cat)
    return CategoryMap(
        {k: frozenset(v) for k, v in domains.items()},
        {k: frozenset(v) for k, v in addresses.items()},
    )


def load_categories(path: str | Path) -> CategoryMap:
    import yaml  # kept out of module import so the core has no dependencies

    return parse_categories(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def _str_list(value: object, cat: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise CategoryError(f"category {cat}: expected a list of strings")
    return [v.strip() for v in value]
