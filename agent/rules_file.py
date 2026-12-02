"""Load the rules (one file, or a folder of files), edit them in place, and a
small CLI to check them.

A folder splits the rules by topic (general.yaml, finance.yaml, ...). All files
are loaded together: rule ids must be unique across them, at most one file
sets `default`, and deny still wins wherever it is written. Rules added by
"approve always" go to auto.yaml in the folder.

    python -m agent.rules_file check rules/
    python -m agent.rules_file try rules/ send_email someone@x.com \
        --category bank --sender bank@bank.com --verified

Kept apart from router.py so the router itself has no dependencies.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import replace
from pathlib import Path

import yaml

from .labels import Label, Origin
from .router import DESTINATION_FIELD, Action, Policy, Rule, RuleError, decide, parse_policy, rule_to_dict

AUTO_FILE = "auto.yaml"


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


def file_of_rule(path: str | Path, rule_id: str) -> Path:
    for f in rule_files(path):
        if any(r.id == rule_id for r in _parse_text(f.read_text(encoding="utf-8"), f.name).rules):
            return f
    raise RuleError(f"no rule with id: {rule_id}")


def auto_file(path: str | Path) -> Path:
    """Where "approve always" rules are written."""
    p = Path(path)
    if not p.is_dir():
        return p
    f = p / AUTO_FILE
    if not f.exists():
        f.write_text('# Rules added by "approve always". Remove one with: python -m agent rules rm <id>\nrules:\n',
                     encoding="utf-8")
    return f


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


def append_rule(path: str | Path, rule: Rule, note: str = "") -> Path:
    """Add a rule at the end of the `rules:` list (which must be the last key).
    In a folder it goes to auto.yaml. Returns the file written."""
    if any(r.id == rule.id for r in load_policy(path).rules):
        raise RuleError(f"rule id already exists: {rule.id}")
    f = auto_file(path)
    f.write_text(_append_text(f.read_text(encoding="utf-8"), rule, note, f.name), encoding="utf-8")
    return f


def remove_rule(path: str | Path, rule_id: str) -> Rule:
    """Delete one rule, with the comment lines directly above it. Returns the rule."""
    f = file_of_rule(path, rule_id)
    text = f.read_text(encoding="utf-8")
    target = next(r for r in _parse_text(text, f.name).rules if r.id == rule_id)
    f.write_text(_remove_text(text, rule_id, f.name), encoding="utf-8")
    return target


def _append_text(text: str, rule: Rule, note: str, where: str) -> str:
    before = _parse_text(text, where)
    if any(r.id == rule.id for r in before.rules):
        raise RuleError(f"rule id already exists: {rule.id}")
    block = yaml.safe_dump([rule_to_dict(rule)], sort_keys=False, default_flow_style=None,
                           allow_unicode=True, width=10_000)
    lines = [f"  # {note}"] if note else []
    lines += ["  " + line for line in block.rstrip("\n").splitlines()]
    new_text = text.rstrip("\n") + "\n\n" + "\n".join(lines) + "\n"
    after = _parse_text(new_text, where)
    if after.rules != before.rules + (rule,) or after.default != before.default:
        raise RuleError("could not append the rule safely: is 'rules:' the last key in the file?")
    return new_text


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


# ------------------------------------------------------------ merging similar rules
#
# Only allow rules that are identical except for their list of destinations
# are merged, so the merged rule allows exactly what the separate rules did:
# never a wildcard, never a wider set of categories.


def _merge_key(rule: Rule) -> str | None:
    if rule.effect != "allow" or len(rule.actions) != 1:
        return None
    (kind,) = rule.actions
    dest_field = DESTINATION_FIELD[kind]
    if dest_field is None or not isinstance(getattr(rule, dest_field), tuple):  # any destination, or $origin.sender
        return None
    body = rule_to_dict(replace(rule, id="", created=None, **{dest_field: ()}))
    return yaml.safe_dump(body, sort_keys=True)


def merge_suggestions(path: str | Path) -> list[list[str]]:
    """Groups of rule ids (each group within one file) that can become one rule."""
    groups = []
    for f in rule_files(path):
        by_key: dict[str, list[str]] = {}
        for rule in _parse_text(f.read_text(encoding="utf-8"), f.name).rules:
            key = _merge_key(rule)
            if key is not None:
                by_key.setdefault(key, []).append(rule.id)
        groups += [ids for ids in by_key.values() if len(ids) > 1]
    return groups


def merge_rules(path: str | Path, rule_ids: list[str], created: str) -> Rule:
    """Replace several rules with one that lists all their destinations. The
    merged rule keeps the first rule's id and is written in the same file."""
    if len(set(rule_ids)) != len(rule_ids) or len(rule_ids) < 2:
        raise RuleError("give at least two different rule ids to merge")
    files = {file_of_rule(path, i) for i in rule_ids}
    if len(files) != 1:
        raise RuleError("the rules are in different files; merge only rules from one file")
    (f,) = files
    text = f.read_text(encoding="utf-8")
    by_id = {r.id: r for r in _parse_text(text, f.name).rules}
    rules = [by_id[i] for i in rule_ids]
    keys = {_merge_key(r) for r in rules}
    if None in keys or len(keys) != 1:
        raise RuleError("these rules differ in more than their destinations; they can't be merged safely")
    (kind,) = rules[0].actions
    dest_field = DESTINATION_FIELD[kind]
    dests: list[str] = []
    for r in rules:
        dests += [d for d in getattr(r, dest_field) if d not in dests]
    merged = replace(rules[0], created=created, **{dest_field: tuple(dests)})
    for i in rule_ids:
        text = _remove_text(text, i, f.name)
    text = _append_text(text, merged, f"merged from {', '.join(rule_ids)} on {created}", f.name)
    f.write_text(text, encoding="utf-8")
    return merged


def _describe(policy: Policy) -> str:
    lines = [f"default: {policy.default}", f"{len(policy.rules)} rules:"]
    for rule in policy.rules:
        body = rule_to_dict(rule)
        lines.append(f"  - {yaml.safe_dump(body, sort_keys=False, default_flow_style=True, width=10_000).strip()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent.rules_file")
    sub = parser.add_subparsers(dest="cmd", required=True)

    check = sub.add_parser("check", help="validate the rules and list them")
    check.add_argument("path")

    trial = sub.add_parser("try", help="ask the router about one hypothetical action")
    trial.add_argument("path")
    trial.add_argument("action", help="send_email | write_app | http_request")
    trial.add_argument("targets", nargs="+")
    trial.add_argument("--source", default="email:example")
    trial.add_argument("--sender")
    trial.add_argument("--verified", action="store_true")
    trial.add_argument("--category", action="append", default=[])

    args = parser.parse_args(argv)
    try:
        policy = load_policy(args.path)
    except (RuleError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    if args.cmd == "check":
        print(_describe(policy))
        return 0

    origin = Origin(
        source=args.source,
        sender=args.sender,
        sender_verified=args.verified,
        categories=frozenset(args.category),
    )
    d = decide(policy, Action(args.action, tuple(args.targets)), Label.of(origin))
    print(f"{d.verdict.upper()}: {d.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
