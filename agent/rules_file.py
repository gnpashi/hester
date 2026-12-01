"""Load rules.yaml, and a small CLI to check it.

    python -m agent.rules_file check rules.yaml
    python -m agent.rules_file try rules.yaml send_email someone@x.com \
        --category bank --sender bank@bank.com --verified

Kept apart from router.py so the router itself has no dependencies.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from .labels import Label, Origin
from .router import Action, Policy, RuleError, decide, parse_policy, rule_to_dict


def load_policy(path: str | Path) -> Policy:
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise RuleError(f"{path}: not valid YAML: {e}") from e
    return parse_policy(data)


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
