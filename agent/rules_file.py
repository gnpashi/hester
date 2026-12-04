"""Load the rules (one file, or a folder of files) and edit them in place.

A folder splits the rules by topic (general.yaml, protect.yaml, ...). All files
are loaded together: rule ids must be unique across them, at most one file
sets `default`, and deny still wins wherever it is written. The website writes
apps.yaml (agent/app_rules.py); the other files are the owner's.

Kept apart from router.py so the router itself has no dependencies.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from .router import Policy, Rule, RuleError, parse_policy, rule_to_dict


def rule_files(path: str | Path) -> list[Path]:
    """The files that make up the rules: the file itself, or every *.yaml in the folder."""
    p = Path(path)
    if not p.is_dir():
        return [p]
    files = sorted(f for f in p.iterdir() if f.is_file() and f.suffix in (".yaml", ".yml"))
    if not files:
        raise RuleError(f"{p}: no rule files in the folder")
    return files


def load_policy(path: str | Path) -> Policy:
    p = Path(path)
    if not p.is_dir():
        return _parse_text(p.read_text(encoding="utf-8"), str(p))
    default, default_from, rules, where = None, None, [], {}
    own_data, own_from = None, None
    for f in rule_files(p):
        text = f.read_text(encoding="utf-8")
        part = _parse_text(text, f.name)
        keys = yaml.safe_load(text) or {}
        if "default" in keys:
            if default_from is not None:
                raise RuleError(f"{f.name}: 'default' is already set in {default_from}; set it in one file")
            default, default_from = part.default, f.name
        if "own_data" in keys:
            if own_from is not None:
                raise RuleError(f"{f.name}: 'own_data' is already set in {own_from}; set it in one file")
            own_data, own_from = part.own_data, f.name
        for rule in part.rules:
            if rule.id in where:
                raise RuleError(f"rule id {rule.id} is in both {where[rule.id]} and {f.name}")
            where[rule.id] = f.name
            rules.append(rule)
    return Policy(default=default or Policy().default, rules=tuple(rules), own_data=own_data or Policy().own_data)


def _parse_text(text: str, where: str) -> Policy:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise RuleError(f"{where}: not valid YAML: {e}") from e
    return parse_policy(data)


# ------------------------------------------------------------ editing the files in place
#
# Files are edited as text, not re-dumped, so the user's comments and layout
# survive. Every edit is checked by parsing the result before it is written:
# the edit must change exactly the rules it means to, or nothing is written.


def remove_rule(path: str | Path, rule_id: str) -> Rule:
    """Delete one rule, with the comment lines directly above it. Returns the rule."""
    f = file_of_rule(path, rule_id)
    text = f.read_text(encoding="utf-8")
    target = next(r for r in _parse_text(text, f.name).rules if r.id == rule_id)
    f.write_text(_remove_text(text, rule_id, f.name), encoding="utf-8")
    return target


def _remove_text(text: str, rule_id: str, where: str) -> str:
    before = _parse_text(text, where)
    if not any(r.id == rule_id for r in before.rules):
        raise RuleError(f"no rule with id: {rule_id}")

    lines = text.splitlines(keepends=True)
    head = re.compile(rf"^(\s*)-\s+id:\s*['\"]?{re.escape(rule_id)}['\"]?\s*$")
    start = next((i for i, l in enumerate(lines) if head.match(l.rstrip("\r\n"))), None)
    if start is None:
        raise RuleError(f"rule {rule_id} is not written as '- id: {rule_id}'; remove it by hand")
    indent = len(head.match(lines[start].rstrip("\r\n")).group(1))

    end = start + 1
    while end < len(lines):
        line = lines[end].rstrip("\r\n")
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            this_indent = len(line) - len(line.lstrip())
            if this_indent <= indent:
                break
        end += 1
    # Comments and blank lines at the end belong to whatever follows.
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].strip().startswith("#")):
        end -= 1
    # Comment lines directly above (no blank line between) belong to this rule.
    while start > 0 and lines[start - 1].strip().startswith("#"):
        start -= 1
    # Drop one blank line so rules stay evenly spaced.
    if start > 0 and not lines[start - 1].strip():
        start -= 1

    new_text = "".join(lines[:start] + lines[end:])
    after = _parse_text(new_text, where)
    if after.rules != tuple(r for r in before.rules if r.id != rule_id) or after.default != before.default:
        raise RuleError(f"could not remove {rule_id} safely; edit the file by hand")
    return new_text


def file_of_rule(path: str | Path, rule_id: str) -> Path:
    """The file that has this rule."""
    for f in rule_files(path):
        if any(r.id == rule_id for r in _parse_text(f.read_text(encoding="utf-8"), f.name).rules):
            return f
    raise RuleError(f"no rule with id: {rule_id}")


def replace_rule(path: str | Path, new: Rule) -> None:
    """Write `new` in place of the rule with its id, in whichever file has it.
    Only that rule's own lines change; the comments around it stay."""
    f = file_of_rule(path, new.id)
    text = f.read_text(encoding="utf-8")
    before = _parse_text(text, f.name)
    lines = text.splitlines(keepends=True)
    head = re.compile(rf"^(\s*)-\s+id:\s*['\"]?{re.escape(new.id)}['\"]?\s*$")
    start = next((i for i, l in enumerate(lines) if head.match(l.rstrip("\r\n"))), None)
    if start is None:
        raise RuleError(f"rule {new.id} is not written as '- id: {new.id}'; change it by hand")
    indent = len(head.match(lines[start].rstrip("\r\n")).group(1))
    end = start + 1
    while end < len(lines):
        line = lines[end].rstrip("\r\n")
        if line.strip() and not line.strip().startswith("#") and len(line) - len(line.lstrip()) <= indent:
            break
        end += 1
    # Comments and blank lines at the end belong to whatever follows.
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].strip().startswith("#")):
        end -= 1
    newline = "\r\n" if lines[start].endswith("\r\n") else "\n"
    dumped = yaml.safe_dump([rule_to_dict(new)], sort_keys=False, allow_unicode=True).splitlines()
    block = "".join(" " * indent + l + newline for l in dumped)
    new_text = "".join(lines[:start]) + block + "".join(lines[end:])
    after = _parse_text(new_text, f.name)
    want = tuple(new if r.id == new.id else r for r in before.rules)
    if after.rules != want or after.default != before.default or after.own_data != before.own_data:
        raise RuleError(f"could not change {new.id} safely; edit {f.name} by hand")
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(new_text, encoding="utf-8", newline="")
    tmp.replace(f)


# ------------------------------------------------------------ merging similar rules
#
# Only allow rules that are identical except for their list of destinations
# are merged, so the merged rule allows exactly what the separate rules did:
# never a wildcard, never a wider set of categories.


