"""Load rules.yaml, and a small CLI to check it.

    python -m agent.rules_file check rules.yaml
    python -m agent.rules_file try rules.yaml send_email someone@x.com \
        --category bank --sender bank@bank.com --verified

Kept apart from router.py so the router itself has no dependencies.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

from .labels import Label, Origin
from .router import Action, Policy, Rule, RuleError, decide, parse_policy, rule_to_dict


def load_policy(path: str | Path) -> Policy:
    return _parse_text(Path(path).read_text(encoding="utf-8"), str(path))


def _parse_text(text: str, where: str) -> Policy:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise RuleError(f"{where}: not valid YAML: {e}") from e
    return parse_policy(data)


# ------------------------------------------------------------ editing the file in place
#
# The file is edited as text, not re-dumped, so the user's comments and layout
# survive. Every edit is checked by parsing the result before it is written:
# the edit must change exactly the one rule it means to, or nothing is written.


def append_rule(path: str | Path, rule: Rule, note: str = "") -> None:
    """Add a rule at the end of the `rules:` list (which must be the last key)."""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    before = _parse_text(text, str(p))
    if any(r.id == rule.id for r in before.rules):
        raise RuleError(f"rule id already exists: {rule.id}")
    block = yaml.safe_dump([rule_to_dict(rule)], sort_keys=False, default_flow_style=None,
                           allow_unicode=True, width=10_000)
    lines = [f"  # {note}"] if note else []
    lines += ["  " + line for line in block.rstrip("\n").splitlines()]
    new_text = text.rstrip("\n") + "\n\n" + "\n".join(lines) + "\n"
    after = _parse_text(new_text, str(p))
    if after.rules != before.rules + (rule,):
        raise RuleError("could not append the rule safely: is 'rules:' the last key in the file?")
    p.write_text(new_text, encoding="utf-8")


def remove_rule(path: str | Path, rule_id: str) -> Rule:
    """Delete one rule, with the comment lines directly above it. Returns the rule."""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    before = _parse_text(text, str(p))
    target = next((r for r in before.rules if r.id == rule_id), None)
    if target is None:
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
    after = _parse_text(new_text, str(p))
    if after.rules != tuple(r for r in before.rules if r.id != rule_id) or after.default != before.default:
        raise RuleError(f"could not remove {rule_id} safely; edit the file by hand")
    p.write_text(new_text, encoding="utf-8")
    return target


def _describe(policy: Policy) -> str:
    lines = [f"default: {policy.default}", f"{len(policy.rules)} rules:"]
    for rule in policy.rules:
        body = rule_to_dict(rule)
        lines.append(f"  - {yaml.safe_dump(body, sort_keys=False, default_flow_style=True, width=10_000).strip()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent.rules_file")
    sub = parser.add_subparsers(dest="cmd", required=True)

    check = sub.add_parser("check", help="validate a rules file and list its rules")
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
