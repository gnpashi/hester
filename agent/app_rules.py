"""What each app may see: the share rules the website writes, in rules/apps.yaml.

One allow rule per app for its collections ("app-hermes"), and one for mail
("app-hermes-mail"), optionally only some categories of mail. They are plain
router rules, so every deny rule in the other files still wins over them
(bank and medical never go to apps). The site writes only this file.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from .mcp import MAIL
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
    """client -> {"collections": [...], "mail": None | [] (all mail) | [categories]}"""
    out: dict[str, dict] = {}
    for raw in _load(rules_dir):
        rule = parse_rule(raw)
        if rule.effect != "allow" or rule.actions != frozenset({"share"}) or not rule.client:
            continue
        for client in rule.client:
            p = out.setdefault(client, {"collections": [], "mail": None})
            for c in rule.collection or ():
                if c == MAIL:
                    p["mail"] = sorted(rule.categories) if rule.categories else []
                elif c not in p["collections"]:
                    p["collections"].append(c)
    return out


def set_permissions(rules_dir, client: str, collections: list[str], mail: list[str] | None, created: str) -> None:
    """Replace what `client` may see. mail: None = no mail, [] = all mail, [..] = those categories."""
    rules = [r for r in _load(rules_dir) if r.get("id") not in (f"app-{client}", f"app-{client}-mail")]
    cols = sorted({c for c in collections if c != MAIL})
    if cols:
        rules.append({"id": f"app-{client}", "allow": {"action": "share", "client": [client], "collection": cols},
                      "created": created})
    if mail is not None:
        body = {"action": "share", "client": [client], "collection": [MAIL]}
        if mail:
            body["categories"] = sorted(set(mail))
        rules.append({"id": f"app-{client}-mail", "allow": body, "created": created})
    _save(rules_dir, rules)


def allow_one(rules_dir, client: str, collection: str, created: str) -> None:
    """The "Allow" button on a request: add this collection (mail: all of it)."""
    p = permissions(rules_dir).get(client, {"collections": [], "mail": None})
    if collection == MAIL:
        set_permissions(rules_dir, client, p["collections"], [], created)
    else:
        set_permissions(rules_dir, client, p["collections"] + [collection], p["mail"], created)


def remove_app(rules_dir, client: str) -> None:
    set_permissions(rules_dir, client, [], None, "")
