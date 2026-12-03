"""Category assignment by sender domain or exact address. No model involved,
so an email's text can never change its own category.

Categories are assigned whether or not the sender is verified: a spoofed
"bank" email gets the bank label, which only makes it harder to send out.

A new install starts with the category names and nothing in them: no sender
is in any category until the owner puts it there (on the website), and mail
from a sender in no category goes to no app (a starter deny rule).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .labels import normalize_address

# Many people share these domains, so a sender there is sorted by its exact
# address, never by the whole domain.
SHARED_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "ymail.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "pm.me",
    "gmx.com", "gmx.net", "mail.com", "zoho.com", "yandex.com", "fastmail.com", "hey.com",
    "walla.co.il", "walla.com", "012.net.il", "netvision.net.il", "bezeqint.net", "zahav.net.il",
})
# These keep their names and can't be removed: the starter deny rules name them.
PROTECTED = ("bank", "medical")
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,30}")


class CategoryError(ValueError):
    pass


@dataclass(frozen=True)
class CategoryMap:
    domains: dict[str, frozenset[str]] = field(default_factory=dict)  # matches subdomains too
    addresses: dict[str, frozenset[str]] = field(default_factory=dict)
    known: frozenset[str] = frozenset()  # every category in the file, empty ones too

    def names(self) -> list[str]:
        cats: set[str] = set(self.known)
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
        frozenset(str(c).strip().lower() for c in data),
    )


def load_categories(path: str | Path) -> CategoryMap:
    import yaml  # kept out of module import so the core has no dependencies

    return parse_categories(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


# ------------------------------------------------------------------ editing (the website)

HEADER = ("# Which senders belong to which category, by domain or by exact address.\n"
          "# Written by Hester's website: change it there. Mail from a sender in no\n"
          "# category goes to no app.\n")


def read_raw(path: str | Path) -> dict[str, dict[str, list[str]]]:
    import yaml
    p = Path(path)
    data = (yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else None) or {}
    parse_categories(data)
    out: dict[str, dict[str, list[str]]] = {}
    for cat, body in data.items():
        body = body or {}
        out[str(cat).strip().lower()] = {"domains": list(body.get("domains") or []),
                                         "addresses": list(body.get("addresses") or [])}
    return out


def write_raw(path: str | Path, data: dict) -> None:
    import yaml
    clean = {}
    for cat in sorted(data):
        body = {k: sorted(set(v)) for k, v in data[cat].items() if v}
        clean[cat] = body or {}
    parse_categories(clean)  # never write a file the loader would refuse
    p = Path(path)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(HEADER + yaml.safe_dump(clean, sort_keys=False, allow_unicode=True, default_flow_style=False),
                   encoding="utf-8")
    tmp.replace(p)


def sender_key(value: str) -> tuple[str, str]:
    """("domains", "bank.co.il") or ("addresses", "dana@gmail.com"), checked; ValueError if neither."""
    v = value.strip().lower().lstrip("@")
    if "@" in v:
        if not re.fullmatch(r"[^@\s]+@[a-z0-9.-]+\.[a-z]{2,}", v):
            raise ValueError(f"{value!r} is not an email address")
        return "addresses", normalize_address(v)
    if not re.fullmatch(r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}", v):
        raise ValueError(f"{value!r} is not a domain like bank.co.il or an address")
    if v in SHARED_DOMAINS:
        raise ValueError(f"{v} is shared by many people: add the exact address instead")
    return "domains", v


def add_category(data: dict, name: str) -> None:
    name = name.strip().lower()
    if not _NAME.fullmatch(name) or name == "uncategorized":
        raise ValueError("a category name is lowercase letters, digits, - and _, like school")
    data.setdefault(name, {"domains": [], "addresses": []})


def remove_category(data: dict, name: str) -> None:
    if name in PROTECTED:
        raise ValueError(f"{name} can't be removed: the rules that protect it name it")
    data.pop(name, None)


def put(data: dict, category: str, value: str) -> str:
    """Put a domain or address in `category` (and in no other). Returns what was added."""
    if category not in data:
        raise ValueError(f"no category {category!r}")
    kind, v = sender_key(value)
    for body in data.values():
        if v in body.get(kind, []):
            body[kind].remove(v)
    data[category].setdefault(kind, []).append(v)
    return v


def take_out(data: dict, category: str, value: str) -> None:
    body = data.get(category) or {}
    for kind in ("domains", "addresses"):
        if value in body.get(kind, []):
            body[kind].remove(value)


def _str_list(value: object, cat: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise CategoryError(f"category {cat}: expected a list of strings")
    return [v.strip() for v in value]
