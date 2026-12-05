"""What each app may see: the share rules the website writes, in rules/apps.yaml.

One allow rule per app for the collections it may read ("app-hermes"), one
for those it may also write to ("app-hermes-write": save, change, delete), and
one for mail ("app-hermes-mail"), optionally only some categories of mail,
one for the calendar ("app-hermes-calendar") and one for saving drafts in
the mailbox ("app-hermes-drafts": it never sends; the owner does).
Writing always comes with reading: an app changes only what it can see. They are plain
router rules, so every deny rule in the other files still wins over them
(sensitive categories go to no app).

Sensitive categories are a deny rule of their own in sensitive.yaml, also
written by the site. Letting one app have one of them is written into that
deny rule (its `except` list, see router.py), never as an allow rule, so it
names the app and the category and nothing wider.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from .mcp import CALENDAR, DRAFTS, MAIL
from .router import parse_rule, rule_to_dict

APPS_FILE = "apps.yaml"
HEADER = ("# What each app connected over MCP may see. Written by Hester's website:\n"
          "# change it there. Deny rules in the other files still win over these.\n")


def _path(rules_dir: str | Path) -> Path:
    p = Path(rules_dir)
    if not p.is_dir():
        raise ValueError("the rules must be a folder to manage apps from the website")
    return p / APPS_FILE


def _load(rules_dir) -> list[dict]:
    p = _path(rules_dir)
    if not p.is_file():
        return []
    return (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("rules") or []


def _save(rules_dir, rules: list[dict]) -> None:
    for r in rules:
        parse_rule(r)  # never write a rule the router would refuse
    p = _path(rules_dir)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(HEADER + yaml.safe_dump({"rules": rules}, sort_keys=False, allow_unicode=True), encoding="utf-8")
    tmp.replace(p)


def permissions(rules_dir) -> dict[str, dict]:
    """client -> {"collections": [...], "write": [...], "mail": None | [] (all mail) | [categories],
    "calendar": bool, "drafts": bool}"""
    out: dict[str, dict] = {}
    for raw in _load(rules_dir):
        rule = parse_rule(raw)
        if rule.effect != "allow" or not rule.client:
            continue
        if rule.actions == frozenset({"app_write"}):
            for client in rule.client:
                p = out.setdefault(client, empty())
                p["write"] += [c for c in rule.collection or () if c not in SPECIAL and c not in p["write"]]
                p["drafts"] = p["drafts"] or DRAFTS in (rule.collection or ())
            continue
        if rule.actions != frozenset({"share"}):
            continue
        for client in rule.client:
            p = out.setdefault(client, empty())
            for c in rule.collection or ():
                if c == MAIL:
                    p["mail"] = sorted(rule.categories) if rule.categories else []
                elif c == CALENDAR:
                    p["calendar"] = True
                elif c == DRAFTS:
                    continue
                elif c not in p["collections"]:
                    p["collections"].append(c)
    return out


SPECIAL = (MAIL, CALENDAR, DRAFTS)


def empty() -> dict:
    return {"collections": [], "write": [], "mail": None, "calendar": False, "drafts": False}


def set_permissions(rules_dir, client: str, collections: list[str], mail: list[str] | None, created: str,
                    write: list[str] = (), calendar: bool = False, drafts: bool = False) -> None:
    """Replace what `client` may see and write. mail: None = no mail, [] = all mail, [..] = those
    categories. write: collections it may also save to, change and delete from (it may read them too).
    calendar: it may read the calendar. drafts: it may save drafts in the mailbox."""
    ids = (f"app-{client}", f"app-{client}-write", f"app-{client}-mail", f"app-{client}-calendar",
           f"app-{client}-drafts")
    rules = [r for r in _load(rules_dir) if r.get("id") not in ids]
    wcols = sorted({c for c in write if c not in SPECIAL})
    cols = sorted({c for c in collections if c not in SPECIAL} | set(wcols))
    if cols:
        rules.append({"id": f"app-{client}", "allow": {"action": "share", "client": [client], "collection": cols},
                      "created": created})
    if wcols:
        rules.append({"id": f"app-{client}-write",
                      "allow": {"action": "app_write", "client": [client], "collection": wcols},
                      "created": created})
    if mail is not None:
        body = {"action": "share", "client": [client], "collection": [MAIL]}
        if mail:
            body["categories"] = sorted(set(mail))
        rules.append({"id": f"app-{client}-mail", "allow": body, "created": created})
    if calendar:
        rules.append({"id": f"app-{client}-calendar",
                      "allow": {"action": "share", "client": [client], "collection": [CALENDAR]},
                      "created": created})
    if drafts:
        rules.append({"id": f"app-{client}-drafts",
                      "allow": {"action": "app_write", "client": [client], "collection": [DRAFTS]},
                      "created": created})
    _save(rules_dir, rules)


WRITE = "write:"  # a request to write to a collection is noted as "write:<collection>"


def allow_one(rules_dir, client: str, collection: str, created: str) -> None:
    """The "Allow" button on a request: add this collection (mail: all of it; write:x: writing to x)."""
    p = permissions(rules_dir).get(client, empty())
    cols, mail, write, cal, drafts = p["collections"], p["mail"], p["write"], p["calendar"], p["drafts"]
    if collection == MAIL:
        mail = []
    elif collection == CALENDAR:
        cal = True
    elif collection == WRITE + DRAFTS:
        drafts = True
    elif collection.startswith(WRITE):
        write = write + [collection.removeprefix(WRITE)]
    else:
        cols = cols + [collection]
    set_permissions(rules_dir, client, cols, mail, created, write, cal, drafts)


# ------------------------------------------------------------------ sensitive categories
#
# One deny rule in its own file, written only by the website: data in these
# categories goes to no app, except to an app named in the rule's own
# `except` list for that category. Bank and medical start sensitive.

SENSITIVE_FILE = "sensitive.yaml"
SENSITIVE_RULE = "sensitive-not-to-apps"
LEGACY_RULE = "bank-and-medical-not-to-apps"  # what older folders had in their own files
DEFAULT_SENSITIVE = ("bank", "medical")
SENSITIVE_HEADER = ("# Sensitive categories: they go to no app, except to an app listed under\n"
                    "# `except` for that category. Written by Hester's website: change it there.\n")


def _sensitive_rule(rules_dir):
    p = Path(rules_dir) / SENSITIVE_FILE
    if not p.is_file():
        return None
    for raw in (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("rules") or []:
        rule = parse_rule(raw)
        if rule.id == SENSITIVE_RULE:
            return rule
    return None


def sensitive_categories(rules_dir) -> list[str]:
    rule = _sensitive_rule(rules_dir)
    return sorted(rule.categories or ()) if rule else []


def sensitive(rules_dir) -> dict[str, list[str]]:
    """client -> the sensitive categories the owner let it have."""
    rule = _sensitive_rule(rules_dir)
    return {c: sorted(cats) for c, cats in rule.exceptions} if rule else {}


def write_sensitive(rules_dir, categories, grants: dict) -> None:
    """Write the whole file: these categories are sensitive, and grants[client]
    are the ones that app may have (anything not sensitive is dropped)."""
    cats = sorted({c.strip().lower() for c in categories})
    rules = []
    if cats:
        raw = {"id": SENSITIVE_RULE, "deny": {"action": "share", "categories": cats}}
        ex = [{"client": c, "categories": sorted(set(g) & set(cats))} for c, g in sorted(grants.items())
              if set(g) & set(cats)]
        if ex:
            raw["except"] = ex
        parse_rule(raw)  # never write a rule the router would refuse
        rules.append(raw)
    p = Path(rules_dir) / SENSITIVE_FILE
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(SENSITIVE_HEADER + yaml.safe_dump({"rules": rules}, sort_keys=False, allow_unicode=True),
                   encoding="utf-8")
    tmp.replace(p)


def set_sensitive(rules_dir, client: str, categories) -> None:
    """Let `client` have these sensitive categories (empty: none of them)."""
    if _sensitive_rule(rules_dir) is None:
        return  # nothing is sensitive: nothing to let through
    grants = sensitive(rules_dir)
    grants[client.strip().lower()] = list(categories)
    write_sensitive(rules_dir, sensitive_categories(rules_dir), grants)


def mark_sensitive(rules_dir, category: str, on: bool) -> None:
    cats = set(sensitive_categories(rules_dir))
    cats = cats | {category} if on else cats - {category}
    write_sensitive(rules_dir, cats, sensitive(rules_dir))


def remove_app(rules_dir, client: str) -> None:
    set_permissions(rules_dir, client, [], None, "")
    set_sensitive(rules_dir, client, ())
