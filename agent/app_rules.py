"""What each app may see: the share rules the website writes, in rules/apps.yaml.

One allow rule per app for the collections it may read ("app-hermes"), one
for those it may also write to ("app-hermes-write": save, change, delete), and
one for mail ("app-hermes-mail"), optionally only some categories of mail,
one for the calendar ("app-hermes-calendar") and one for saving drafts in
the mailbox ("app-hermes-drafts": it never sends; the owner does).
Writing always comes with reading: an app changes only what it can see. They are plain
router rules, so every deny rule in the other files still wins over them
(bank and medical go to no app).

The one exception the owner can make on the website: let one app have bank
or medical data. That is written into the deny rule itself (its `except`
list, see router.py), never as an allow rule, so it names the app and the
category and nothing wider. It is the only change the site makes outside
this file.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from .mcp import CALENDAR, DRAFTS, MAIL
from .router import parse_rule, rule_to_dict

SENSITIVE_RULE = "bank-and-medical-not-to-apps"
SENSITIVE = ("bank", "medical")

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


def sensitive(rules_dir) -> dict[str, list[str]] | None:
    """client -> the sensitive categories the owner let it have. None: there
    is no bank-and-medical rule (the owner removed it), so nothing to allow."""
    from .rules_file import load_policy
    rule = next((r for r in load_policy(rules_dir).rules if r.id == SENSITIVE_RULE), None)
    if rule is None or rule.effect != "deny":
        return None
    return {c: sorted(cats) for c, cats in rule.exceptions}


def set_sensitive(rules_dir, client: str, categories) -> None:
    """Let `client` have these of bank and medical (empty: neither). Changes
    only the bank-and-medical rule's own `except` list."""
    from dataclasses import replace

    from .rules_file import load_policy, replace_rule
    rule = next((r for r in load_policy(rules_dir).rules if r.id == SENSITIVE_RULE), None)
    if rule is None:
        return
    client = client.strip().lower()
    cats = frozenset(c for c in categories if c in SENSITIVE) & (rule.categories or frozenset())
    keep = tuple((c, x) for c, x in rule.exceptions if c != client)
    new = keep + (((client, cats),) if cats else ())
    new = tuple(sorted(new, key=lambda x: x[0]))
    if new != rule.exceptions:
        replace_rule(rules_dir, replace(rule, exceptions=new))


def remove_app(rules_dir, client: str) -> None:
    set_permissions(rules_dir, client, [], None, "")
    set_sensitive(rules_dir, client, ())
