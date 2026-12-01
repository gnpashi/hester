"""Keeping the rules tidy, from the flow log. Plain code, no model, and it
never changes a rule by itself: it only suggests, and the owner decides.

  * stale_rules: rules added by "approve always" (they carry `created`) that
    have not decided anything for 30 days. Suggested for removal.
  * always_suggestions: the same thing approved "once" 3 times. Suggested as
    a permanent rule, the same narrow rule "always" would have added.
  * merging similar rules lives in rules_file.merge_suggestions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .labels import Label, Origin
from .router import ASK, UNCATEGORIZED, Action, Policy, Rule, decide

STALE_DAYS = 30
SUGGEST_AFTER = 3


def last_used(entries: list[dict]) -> dict[str, str]:
    """rule id -> the last day (YYYY-MM-DD) it decided an action."""
    out: dict[str, str] = {}
    for e in entries:
        if e.get("type") == "act":
            day = e["ts"][:10]
            for rule_id in e.get("rule_ids", []):
                out[rule_id] = max(out.get(rule_id, day), day)
    return out


def stale_rules(policy: Policy, entries: list[dict], today: date, days: int = STALE_DAYS) -> list[tuple[Rule, str]]:
    """Auto-added rules unused for `days` days, with the day they were last used (or added)."""
    used = last_used(entries)
    stale = []
    for rule in policy.rules:
        if not rule.created:
            continue  # written by hand: the owner's own decision, never suggested for removal
        last = max(rule.created, used.get(rule.id, rule.created))
        try:
            age = (today - date.fromisoformat(last[:10])).days
        except ValueError:
            continue
        if age >= days:
            stale.append((rule, last[:10]))
    return stale


@dataclass(frozen=True)
class Suggestion:
    action: str
    target: str
    categories: frozenset[str]
    times: int

    def command(self) -> str:
        cats = " ".join(f"--category {c}" for c in sorted(self.categories))
        return f"python -m agent rules allow {self.action} {self.target} {cats}".rstrip()


def always_suggestions(policy: Policy, entries: list[dict], times: int = SUGGEST_AFTER) -> list[Suggestion]:
    """Single-destination actions approved "once" at least `times` times that
    the rules would still ask about."""
    counts: dict[tuple[str, str, frozenset[str]], int] = {}
    for e in entries:
        if e.get("type") != "act" or e.get("approval") != "once" or len(e.get("targets", [])) != 1:
            continue
        cats = frozenset(e.get("label", {}).get("categories") or [UNCATEGORIZED])
        key = (e["action"], e["targets"][0], cats)
        counts[key] = counts.get(key, 0) + 1
    out = []
    for (action, target, cats), n in counts.items():
        if n >= times and _still_asks(policy, action, target, cats):
            out.append(Suggestion(action, target, cats, n))
    return sorted(out, key=lambda s: (-s.times, s.action, s.target))


def _still_asks(policy: Policy, action: str, target: str, cats: frozenset[str]) -> bool:
    real = cats - {UNCATEGORIZED}
    label = Label.of(Origin("suggestion", None, False, real))
    try:
        return decide(policy, Action(action, (target,)), label).verdict == ASK
    except ValueError:
        return False
