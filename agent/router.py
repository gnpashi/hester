"""Router: decides whether labeled data may leave through an action.

This is the security-critical code. It is deterministic, has no external
dependencies and never calls a model. Evaluation, per destination:

  0. Data with no origin (a constant the plan wrote) -> allow.
  1. Any matching `deny` rule -> deny. Deny always wins. The only ways past a
     deny rule are written in the rule itself: its `unless` clause (a reply
     to the sender of the one email the data came from) and its `except`
     list (named apps the owner let have some of its categories, for share
     and app_write). Allow rules cannot override a deny.
  2. Keep only `allow` rules that match this action AND this destination and
     whose conditions hold. If every category on the data is covered by one
     of them -> allow.
  3. Otherwise -> the policy default (`ask` or `deny`).

Data from an origin with no category counts as the category "uncategorized",
so a rule must name it (or omit `categories`) to let such data out.

Mailbox actions (archive, mark_read, label, trash) act on one email. Their
label is the email's own label joined with everything that led to the
decision, so `categories` matches the email acted on and `data_from: $origin`
means "decided from that email alone". Nothing leaves the mailbox here; what
the rules guard is integrity: one email must not be able to get *another*
email archived or deleted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from .labels import Label, normalize_address

ALLOW = "allow"
ASK = "ask"
DENY = "deny"
_SEVERITY = {ALLOW: 0, ASK: 1, DENY: 2}

UNCATEGORIZED = "uncategorized"
ORIGIN_SENDER = "$origin.sender"
ORIGIN = "$origin"

# action kind -> the rule field that names its destination. Apps use only
# share and app_write; the other kinds came from the earlier chat agent and are
# still accepted, so rules files written for it keep loading.
DESTINATION_FIELD = {
    "send_email": "to",
    "write_app": "app",
    "http_request": "host",
    "label": "tag",  # optional in rules: no `tag` = any tag
    "run_command": None,  # a command on the owner's server
    "server_task": None,  # a task for the server agent: each of its commands is asked
    "write_file": None,  # a file in the agent's own folder; the name is a constant from the owner
    "save": None,  # a record in the owner's store; it keeps the label of what was saved
    # A client app (over MCP) gets records or mail. The target is
    # "<client>/<collection>"; rules name the client, and may name collections.
    "share": "client",
    # A client app saves, changes or deletes records in one collection. Same
    # target; the label is the app's own (what it writes is never the owner's).
    "app_write": "client",
    "run_skill": "host",  # a skill script that may send its input to these hosts
    "archive": None,  # the destination is the email itself
    "mark_read": None,
    "trash": None,
}
MAILBOX_ACTIONS = frozenset({"label", "archive", "mark_read", "trash"})
_REQUIRED_DEST = frozenset({"to", "app", "host", "client"})
KNOWN_ACTIONS = frozenset(DESTINATION_FIELD)

_RULE_KEYS = {"id", "allow", "deny", "require", "unless", "except", "created"}
_EXCEPT_KEYS = {"client", "categories"}
_UNLESS_KEYS = {"to", "data_from", "require"}
_BODY_KEYS = {"action", "to", "app", "host", "tag", "client", "collection", "categories", "data_from"}
_REQUIRE_KEYS = {"sender_verified"}
_POLICY_KEYS = {"default", "rules", "own_data"}
# Data with no source is the owner's own words. With `own_data: ask` (the
# default for new installs) sending it to people or apps is asked about too,
# until a rule allows it; rules name it as the category "own".
OWN = "own"
OWN_DATA_ASKS = frozenset({"send_email", "write_app", "http_request", "share"})


class RuleError(ValueError):
    """The rules file is malformed. Loading fails rather than guessing."""


@dataclass(frozen=True)
class Unless:
    """The one exception a deny rule may carry: a reply to whoever sent the
    email, using only that email. Fixed shape on purpose; only the deny rule
    itself can narrow itself, never an allow rule."""

    require_sender_verified: bool = True


@dataclass(frozen=True)
class Rule:
    id: str
    effect: str  # ALLOW or DENY
    actions: frozenset[str]
    to: tuple[str, ...] | str | None = None  # addresses, ORIGIN_SENDER, or None = any
    app: tuple[str, ...] | None = None
    host: tuple[str, ...] | None = None
    tag: tuple[str, ...] | None = None
    client: tuple[str, ...] | None = None  # share: client app names
    collection: tuple[str, ...] | None = None  # share: None = every collection (and mail)
    categories: frozenset[str] | None = None  # None = all categories
    data_from: str | None = None  # ORIGIN = all data from a single source
    require_sender_verified: bool = False
    unless: Unless | None = None  # deny rules only
    # deny rules for apps only: (client, categories) pairs this rule lets
    # through to that one app. The owner turns them on per app on the website.
    exceptions: tuple[tuple[str, frozenset[str]], ...] = ()
    created: str | None = None


@dataclass(frozen=True)
class Policy:
    default: str = DENY
    rules: tuple[Rule, ...] = ()
    own_data: str = ALLOW  # ask: the owner's own words are asked about too, see OWN

    def with_rule(self, rule: Rule) -> "Policy":
        if any(r.id == rule.id for r in self.rules):
            raise RuleError(f"duplicate rule id: {rule.id}")
        return replace(self, rules=self.rules + (rule,))

    def without_rule(self, rule_id: str) -> "Policy":
        if not any(r.id == rule_id for r in self.rules):
            raise RuleError(f"no rule with id: {rule_id}")
        return replace(self, rules=tuple(r for r in self.rules if r.id != rule_id))


@dataclass(frozen=True)
class Action:
    kind: str  # one of KNOWN_ACTIONS
    targets: tuple[str, ...]  # recipients, app names or hosts

    def __post_init__(self) -> None:
        if self.kind not in KNOWN_ACTIONS:
            raise ValueError(f"unknown action: {self.kind!r}")
        if not self.targets:
            raise ValueError("action has no destination")
        object.__setattr__(
            self, "targets", tuple(_normalize_target(self.kind, t) for t in self.targets)
        )


@dataclass(frozen=True)
class Decision:
    verdict: str  # ALLOW, ASK or DENY
    rule_ids: tuple[str, ...] = ()  # the rules that decided; empty = default / no data
    reason: str = ""
    target: str | None = None  # for multi-target actions: the deciding target
    uncovered: frozenset[str] = field(default_factory=frozenset)


# ---------------------------------------------------------------- evaluation


def decide(policy: Policy, action: Action, label: Label) -> Decision:
    """Decide for every target; the strictest verdict wins."""
    decisions = [_decide_one(policy, action.kind, t, label) for t in action.targets]
    return max(decisions, key=lambda d: _SEVERITY[d.verdict])


def effective_categories(label: Label) -> frozenset[str]:
    cats: set[str] = set()
    for origin in label.origins:
        cats |= origin.categories or {UNCATEGORIZED}
    return frozenset(cats)


def _decide_one(policy: Policy, kind: str, target: str, label: Label) -> Decision:
    # An app gets even the owner's own words only by a rule: own_data: allow
    # is about what the owner sends, not what every connected app may read.
    if label.is_empty and kind not in ("share", "app_write") and (policy.own_data != ASK or kind not in OWN_DATA_ASKS):
        return Decision(ALLOW, (), "data has no source", target)

    cats = effective_categories(label) or frozenset({OWN})

    for rule in policy.rules:
        if rule.effect != DENY or kind not in rule.actions:
            continue
        if not _destination_matches(rule, kind, target, label):
            continue
        if rule.categories is None or rule.categories & cats:
            if rule.unless and _unless_holds(rule.unless, kind, target, label):
                continue  # the rule's own exception; allow rules must still cover it
            if rule.exceptions and _excepted(rule, kind, target, cats):
                continue  # the owner let this app have these categories; allow rules must still cover it
            return Decision(DENY, (rule.id,), f"denied by rule {rule.id}", target)

    if kind == "save":
        # Nothing leaves: the record stays in the owner's store and keeps this
        # label, so whatever reads it later is routed as the email itself.
        return Decision(ALLOW, (), "stays in your store, with where it came from", target)

    applicable = [
        r
        for r in policy.rules
        if r.effect == ALLOW
        and kind in r.actions
        and _destination_matches(r, kind, target, label)
        and _conditions_hold(r, label)
    ]

    used: list[str] = []
    uncovered: set[str] = set()
    for cat in sorted(cats):
        coverer = next(
            (r for r in applicable if r.categories is None or cat in r.categories), None
        )
        if coverer is None:
            uncovered.add(cat)
        elif coverer.id not in used:
            used.append(coverer.id)

    if not uncovered:
        return Decision(ALLOW, tuple(used), "allowed by " + ", ".join(used), target)

    reason = (f"you approve everything that goes out (own_data: ask); no rule allows it to {target}"
              if uncovered == {OWN} else f"no rule allows {', '.join(sorted(uncovered))} to {target}")
    return Decision(policy.default, (), reason, target, frozenset(uncovered))


def _destination_matches(rule: Rule, kind: str, target: str, label: Label) -> bool:
    if DESTINATION_FIELD[kind] is None:
        return True
    if kind in ("share", "app_write"):
        client, _, collection = target.partition("/")
        return ((rule.client is None or client in rule.client)
                and (rule.collection is None or collection in rule.collection))
    allowed = getattr(rule, DESTINATION_FIELD[kind])
    if allowed is None:
        return True
    if allowed == ORIGIN_SENDER:
        # Every piece of data must come from an email this target sent.
        return bool(label.origins) and all(o.sender == target for o in label.origins)
    return target in allowed


def _unless_holds(unless: Unless, kind: str, target: str, label: Label) -> bool:
    """A reply to the sender of the one email the data came from."""
    if kind != "send_email" or len(label.sources) != 1:
        return False
    if not all(o.sender == target for o in label.origins):
        return False
    return label.all_senders_verified or not unless.require_sender_verified


def _excepted(rule: Rule, kind: str, target: str, cats: frozenset[str]) -> bool:
    """Every category this deny rule caught is one the owner let this app have."""
    if kind not in ("share", "app_write") or rule.categories is None:
        return False
    client = target.partition("/")[0]
    caught = rule.categories & cats
    return any(c == client and caught <= allowed for c, allowed in rule.exceptions)


def _conditions_hold(rule: Rule, label: Label) -> bool:
    if rule.data_from == ORIGIN and len(label.sources) != 1:
        return False
    if rule.require_sender_verified and not label.all_senders_verified:
        return False
    return True


def _normalize_target(kind: str, target: str) -> str:
    if not isinstance(target, str) or not target.strip():
        raise ValueError(f"bad destination: {target!r}")
    if kind == "send_email":
        return normalize_address(target)
    if DESTINATION_FIELD[kind] is None:
        return target.strip()  # an email id: kept exactly
    return target.strip().lower()


# ------------------------------------------------------------------- parsing


def parse_policy(data: object) -> Policy:
    """Build a Policy from the parsed YAML document. Strict: any unknown key or
    unexpected value is an error, so a typo never silently widens a rule."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise RuleError("rules file must be a mapping with 'default' and 'rules'")
    unknown = set(data) - _POLICY_KEYS
    if unknown:
        raise RuleError(f"unknown top-level keys: {sorted(unknown)}")

    default = data.get("default", DENY)
    if default not in (ASK, DENY):
        raise RuleError(f"default must be 'ask' or 'deny', got {default!r}")
    own_data = data.get("own_data", ALLOW)
    if own_data not in (ALLOW, ASK):
        raise RuleError(f"own_data must be 'allow' or 'ask', got {own_data!r}")

    raw_rules = data.get("rules") or []
    if not isinstance(raw_rules, list):
        raise RuleError("'rules' must be a list")

    policy = Policy(default=default, own_data=own_data)
    for raw in raw_rules:
        policy = policy.with_rule(parse_rule(raw))
    return policy


def parse_rule(raw: object) -> Rule:
    if not isinstance(raw, dict):
        raise RuleError(f"each rule must be a mapping, got {raw!r}")
    rule_id = raw.get("id")
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise RuleError(f"rule without an id: {raw!r}")

    def fail(msg: str) -> RuleError:
        return RuleError(f"rule {rule_id}: {msg}")

    unknown = set(raw) - _RULE_KEYS
    if unknown:
        raise fail(f"unknown keys {sorted(unknown)}")
    if ("allow" in raw) == ("deny" in raw):
        raise fail("needs exactly one of 'allow' or 'deny'")
    effect = ALLOW if "allow" in raw else DENY
    body = raw[effect]
    if not isinstance(body, dict):
        raise fail(f"'{effect}' must be a mapping")
    unknown = set(body) - _BODY_KEYS
    if unknown:
        raise fail(f"unknown keys under '{effect}': {sorted(unknown)}")

    actions = _parse_str_list(body.get("action"), "action", fail)
    if not actions:
        raise fail("'action' is required")
    bad = set(actions) - KNOWN_ACTIONS
    if bad:
        raise fail(f"unknown actions {sorted(bad)}; known: {sorted(KNOWN_ACTIONS)}")
    actions_set = frozenset(actions)

    dests: dict[str, object] = {}
    for kind, dest_field in DESTINATION_FIELD.items():
        if dest_field is None:
            continue
        users = sorted(k for k, f in DESTINATION_FIELD.items() if f == dest_field)  # host: http_request, run_skill
        if dest_field not in body:
            if effect == ALLOW and kind in actions_set and dest_field in _REQUIRED_DEST:
                raise fail(f"an allow rule for {kind} must say '{dest_field}'")
            continue
        if not actions_set & set(users):
            raise fail(f"'{dest_field}' only applies to {' or '.join(users)}, which this rule does not list")
        if kind not in actions_set:
            continue
        value = body[dest_field]
        if value == ORIGIN_SENDER:
            if dest_field != "to":
                raise fail(f"{ORIGIN_SENDER} only works with 'to'")
            dests[dest_field] = ORIGIN_SENDER
        else:
            items = _parse_str_list(value, dest_field, fail)
            if not items:
                raise fail(f"'{dest_field}' is empty")
            dests[dest_field] = tuple(_normalize_target(kind, i) for i in items)

    collection = None
    if "collection" in body:
        if not actions_set & {"share", "app_write"}:
            raise fail("'collection' only applies to share and app_write")
        items = _parse_str_list(body["collection"], "collection", fail)
        if not items:
            raise fail("'collection' is empty; omit it to mean every collection")
        collection = tuple(i.strip().lower() for i in items)
    if isinstance(dests.get("client"), tuple) and any("/" in c for c in dests["client"]):
        raise fail("a client name has no '/'")

    categories = None
    if "categories" in body:
        cats = _parse_str_list(body["categories"], "categories", fail)
        if not cats:
            raise fail("'categories' is empty; omit it to mean all categories")
        categories = frozenset(c.strip().lower() for c in cats)

    data_from = body.get("data_from")
    if data_from is not None and data_from != ORIGIN:
        raise fail(f"data_from must be '{ORIGIN}'")
    if data_from is not None and effect == DENY:
        raise fail("data_from only applies to allow rules")

    require_verified = False
    if "require" in raw:
        if effect == DENY:
            raise fail("'require' only applies to allow rules")
        req = raw["require"]
        if not isinstance(req, dict) or set(req) - _REQUIRE_KEYS:
            raise fail(f"'require' supports only {sorted(_REQUIRE_KEYS)}")
        value = req.get("sender_verified", False)
        if not isinstance(value, bool):
            raise fail("require.sender_verified must be true or false")
        require_verified = value

    unless = None
    if "unless" in raw:
        if effect != DENY:
            raise fail("'unless' only applies to deny rules")
        u = raw["unless"]
        if not isinstance(u, dict) or set(u) - _UNLESS_KEYS:
            raise fail(f"'unless' supports only {sorted(_UNLESS_KEYS)}")
        if u.get("to") != ORIGIN_SENDER or u.get("data_from") != ORIGIN:
            raise fail(
                f"'unless' must say to: \"{ORIGIN_SENDER}\" and data_from: \"{ORIGIN}\" "
                "(the only exception is a reply to the sender with that email's own data)"
            )
        if "send_email" not in actions_set:
            raise fail("'unless' is a reply exception, so the rule must cover send_email")
        req = u.get("require", {"sender_verified": True})
        if not isinstance(req, dict) or set(req) != {"sender_verified"} or not isinstance(req["sender_verified"], bool):
            raise fail("unless.require supports only sender_verified: true/false")
        unless = Unless(require_sender_verified=req["sender_verified"])

    exceptions: list[tuple[str, frozenset[str]]] = []
    if "except" in raw:
        if effect != DENY:
            raise fail("'except' only applies to deny rules")
        if not actions_set <= {"share", "app_write"} or categories is None:
            raise fail("'except' needs a deny rule for share or app_write that names its categories")
        items = raw["except"] or []
        if not isinstance(items, list):
            raise fail("'except' must be a list of {client, categories}")
        for item in items:
            if not isinstance(item, dict) or set(item) != _EXCEPT_KEYS:
                raise fail("each 'except' entry needs exactly 'client' and 'categories'")
            client = item["client"]
            if not isinstance(client, str) or not client.strip() or "/" in client:
                raise fail(f"'except' client must be one app name, got {client!r}")
            client = client.strip().lower()
            cats = frozenset(c.strip().lower() for c in _parse_str_list(item["categories"], "categories", fail))
            if not cats or not cats <= categories:
                raise fail(f"'except' for {client} may only name this rule's categories {sorted(categories)}")
            if any(c == client for c, _ in exceptions):
                raise fail(f"'except' names {client} twice")
            exceptions.append((client, cats))

    created = raw.get("created")
    if created is not None:
        created = str(created)

    return Rule(
        id=rule_id.strip(),
        effect=effect,
        actions=actions_set,
        categories=categories,
        data_from=data_from,
        require_sender_verified=require_verified,
        unless=unless,
        exceptions=tuple(sorted(exceptions, key=lambda x: x[0])),
        created=created,
        collection=collection,
        **dests,
    )


def rule_to_dict(rule: Rule) -> dict:
    """Inverse of parse_rule, for writing rules back to the YAML file."""
    body: dict[str, object] = {}
    actions = sorted(rule.actions)
    body["action"] = actions[0] if len(actions) == 1 else actions
    for dest_field in ("to", "app", "host", "tag", "client", "collection"):
        value = getattr(rule, dest_field)
        if value is not None:
            body[dest_field] = value if isinstance(value, str) else list(value)
    if rule.data_from:
        body["data_from"] = rule.data_from
    if rule.categories is not None:
        body["categories"] = sorted(rule.categories)
    out: dict[str, object] = {"id": rule.id, rule.effect: body}
    if rule.require_sender_verified:
        out["require"] = {"sender_verified": True}
    if rule.unless:
        out["unless"] = {
            "to": ORIGIN_SENDER,
            "data_from": ORIGIN,
            "require": {"sender_verified": rule.unless.require_sender_verified},
        }
    if rule.exceptions:
        out["except"] = [{"client": c, "categories": sorted(cats)} for c, cats in rule.exceptions]
    if rule.created:
        out["created"] = rule.created
    return out


def _parse_str_list(value: object, name: str, fail) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise fail(f"'{name}' must be a string or a list of strings")
    return [v.strip() for v in value]
