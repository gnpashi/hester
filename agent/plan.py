"""The plan language: what a plan may contain, checked before anything runs.

A plan comes from the planner, which never sees email content. This check is
static: known step types and actions, every reference defined, and the
fields that must be constants (from the owner's request) really are
constants. See SPEC.md, the plan language.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .files import FileError, check_path
from .skills import SkillError, check_name
from .schemas import DRAFT_KINDS, MAX_QUESTION_CHARS, SCHEMAS
from .store import FOLDERS, MAX_SEARCH, QUERY_KEYS


class PlanError(ValueError):
    """The plan is malformed. Nothing runs."""


@dataclass
class Limits:
    max_steps: int = 2000
    max_actions: int = 50
    max_fetch: int = 200
    max_depth: int = 8


_NAME = r"[a-z_][a-z0-9_]*"


_REF = re.compile(rf"^{_NAME}(\.{_NAME})*$")


_STEP_KINDS = ("fetch", "extract", "draft", "read", "find", "skill", "if", "for_each", "act", "report", "suggest")


# find: records from one collection of the owner's store (agent/records.py).
# Everything in it is a constant from the owner's request, so an email can't
# steer which records are read.
FIND_KEYS = {"collection", "text", "since", "until", "where", "limit"}


MAX_SUGGESTION_CHARS = 300


_ACT_FIELDS = {"send_email": {"to", "body", "subject", "in_reply_to"}, "write_app": {"app", "data"},
               "archive": {"email"}, "mark_read": {"email"}, "trash": {"email"}, "label": {"email", "tag"},
               "run_command": {"command"}, "server_task": {"task"},
               "remind": {"at", "text", "every"}, "write_file": {"path", "data", "mode"},
               "save": {"collection", "data"},
               "remember": {"fact"}, "forget": {"fact"}, "schedule": {"request", "at", "every"},
               "cancel": {"reminder"},
               "add_instruction": {"text"}, "remove_instruction": {"instruction"},
               "add_rule": {"effect", "action", "destination", "categories", "collections"}, "remove_rule": {"rule"},
               "save_skill": {"name", "description", "instructions", "script", "network", "timeout"},
               "approve_skill": {"name"}, "delete_skill": {"name"}}


_ACT_REQUIRED = {"send_email": {"to", "body"}, "write_app": {"app", "data"},
                 "archive": {"email"}, "mark_read": {"email"}, "trash": {"email"}, "label": {"email", "tag"},
                 "run_command": {"command"}, "server_task": {"task"},
                 "remind": {"at", "text"}, "write_file": {"path", "data"}, "save": {"collection", "data"},
                 "remember": {"fact"}, "forget": {"fact"}, "schedule": {"request", "at"},
                 "cancel": {"reminder"},
                 "add_instruction": {"text"}, "remove_instruction": {"instruction"},
                 "add_rule": {"effect", "action"}, "remove_rule": {"rule"},
                 "save_skill": {"name", "description"}, "approve_skill": {"name"}, "delete_skill": {"name"}}


MAX_COMMAND_CHARS = 2000


_SERVER_ACTIONS = frozenset({"run_command", "server_task"})


# A server command is the most powerful action there is, so three locks:
#   1. the plan must write it as a constant ({"lit": ...}): no reference, so no
#      email data can be put into it, not even by a planner that was fooled;
#   2. if anything around it came from an email (inside a loop over emails,
#      or an "if" on what an email said), it is refused;
#   3. it is always asked, whatever the rules say, and "approve always" counts
#      as once: no rule ever lets a command run by itself.
# Reminders and files stay with the owner. A reminder goes only to the owner's
# chat, like a report, so the router is not asked; its time is a constant from
# the owner's request. A file is written only to the agent's own folder, by a
# constant name, and keeps the label of what was written (agent/files.py);
# writing email data to a file is routed like any other action.
REPEAT_EVERY = ("day", "week")


MAX_REMINDER_DAYS = 400


# Memory and scheduled tasks are instructions to the agent itself: the planner
# reads the memory on every request, and a scheduled request runs later as if
# the owner had typed it. So both take only the owner's own words: a constant
# in the plan (never a reference), and not inside a loop or an "if" over
# emails. Otherwise an email could plant a lasting instruction.
_OWNER_ONLY = {"remember": "fact", "schedule": "request", "add_instruction": "text"}


# Rules change what may leave without asking, so a rule from the chat is
# all constants, only from the owner's own words, and is shown to the owner
# to approve before it counts (agent/owner_actions.py). Only these actions,
# and an allow rule always names its destinations: never "anyone".
RULE_ACTIONS = ("send_email", "write_app", "run_skill", "share")
RULE_DEST = {"send_email": "to", "write_app": "app", "run_skill": "host", "share": "client"}
_RULE_CHANGES = ("add_rule", "remove_rule")
MAX_RULE_ITEMS = 10


def _lit_list(v: Any) -> list[str] | None:
    """{"lit": "x"} or {"lit": ["x", "y"]} -> a list of non-empty strings."""
    if not (isinstance(v, dict) and set(v) == {"lit"}):
        return None
    x = v["lit"]
    x = [x] if isinstance(x, str) else x
    if (not isinstance(x, list) or not 1 <= len(x) <= MAX_RULE_ITEMS
            or not all(isinstance(s, str) and s.strip() for s in x)):
        return None
    return [s.strip() for s in x]


def _instruction_id(x: Any) -> int | None:
    """"i3", "3" or 3 -> 3."""
    if isinstance(x, str):
        x = x.strip().removeprefix("i")
    return _fact_id(x)


# Skills are the same kind of thing (instructions and code the agent follows
# later), so every field of these is a constant, and they are refused under
# an email-dependent loop or "if". A script also needs the owner to read and
# approve the exact code (agent/skills.py).
_SKILL_ACTIONS = ("save_skill", "approve_skill", "delete_skill")


MAX_SKILL_RUNS = 20


MAX_REQUEST_CHARS = 1000


def _lit_str(args: dict, key: str) -> str | None:
    v = args.get(key)
    if isinstance(v, dict) and set(v) == {"lit"} and isinstance(v["lit"], str) and v["lit"].strip():
        return v["lit"]
    return None


def _reminder_id(x: Any) -> int | None:
    """"r3", "3" or 3 -> 3."""
    if isinstance(x, str):
        x = x.strip().removeprefix("r")
    return _fact_id(x)


def _fact_id(x: Any) -> int | None:
    """"m3", "3" or 3 -> 3."""
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x if x > 0 else None
    if isinstance(x, str) and re.fullmatch(r"m?\d{1,9}", x.strip()):
        return int(x.strip().lstrip("m")) or None
    return None


def validate_plan(plan: Any, limits: Limits | None = None) -> None:
    """Static check before anything runs: known step types, known schemas,
    every reference defined in scope, no name reused."""
    limits = limits or Limits()
    if not isinstance(plan, dict) or set(plan) != {"steps"} or not isinstance(plan["steps"], list):
        raise PlanError('a plan is {"steps": [...]}')
    _check_block(plan["steps"], set(), 0, limits)


def _check_block(steps: Any, scope: set[str], depth: int, limits: Limits) -> None:
    if depth > limits.max_depth:
        raise PlanError("plan is nested too deeply")
    if not isinstance(steps, list):
        raise PlanError("a block must be a list of steps")
    scope = set(scope)  # names defined here do not leak out
    for step in steps:
        if not isinstance(step, dict):
            raise PlanError(f"step must be an object: {step!r}")
        kinds = [k for k in _STEP_KINDS if k in step]
        if len(kinds) != 1:
            raise PlanError(f"step must have exactly one of {_STEP_KINDS}: {step!r}")
        kind = kinds[0]
        allowed = {kind, "id"} | {"if": {"then", "else"}, "for_each": {"as", "do"}}.get(kind, set())
        if set(step) - allowed:
            raise PlanError(f"{kind}: unexpected keys {sorted(set(step) - allowed)}")

        produces = kind in ("fetch", "extract", "draft", "read", "find", "skill")
        if produces:
            sid = step.get("id")
            if not isinstance(sid, str) or not re.fullmatch(_NAME, sid):
                raise PlanError(f"{kind} needs an id that is a simple name")
            if sid in scope:
                raise PlanError(f"name already defined: {sid}")
        elif "id" in step:
            raise PlanError(f"{kind} does not take an id")

        body = step[kind]
        if kind == "fetch":
            if not isinstance(body, dict) or set(body) - QUERY_KEYS:
                raise PlanError(f"fetch keys must be among {sorted(QUERY_KEYS)}")
            ids = body.get("ids")
            if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
                raise PlanError("fetch ids must be a list of email ids")
            search = body.get("search")
            if search is not None and (not isinstance(search, str) or not search.strip()
                                       or len(search) > MAX_SEARCH):
                raise PlanError(f'fetch "search" is Gmail search text up to {MAX_SEARCH} characters')
            if body.get("folder", "inbox") not in FOLDERS:
                raise PlanError(f'fetch "folder" is one of {list(FOLDERS)}')
        elif kind == "skill":
            if not isinstance(body, dict) or set(body) - {"name", "input"} or _lit_str(body, "name") is None:
                raise PlanError('skill takes a fixed name and an optional input: '
                                '{"name": {"lit": "weather"}, "input": "<value>"}')
            try:
                check_name(body["name"]["lit"])
            except SkillError as e:
                raise PlanError(str(e)) from None
            if "input" in body:
                _check_operand(body["input"], scope)
        elif kind == "read":
            if not isinstance(body, dict) or set(body) != {"path"} or _lit_str(body, "path") is None:
                raise PlanError('read takes a fixed file name: {"path": {"lit": "contacts.json"}}')
            try:
                check_path(body["path"]["lit"])
            except FileError as e:
                raise PlanError(str(e)) from None
        elif kind == "find":
            if not isinstance(body, dict) or set(body) - FIND_KEYS or _lit_str(body, "collection") is None:
                raise PlanError('find takes a fixed collection and optional text, since, until, where, limit: '
                                '{"collection": {"lit": "receipts"}, "since": {"lit": "2027-03-01"}}')
            for key in ("collection", "text", "since", "until"):
                if key in body and _lit_str(body, key) is None:
                    raise PlanError(f'find "{key}" is fixed text: {{"lit": "..."}}')
            where = body.get("where")
            if where is not None and not (isinstance(where, dict) and set(where) == {"lit"}
                                          and isinstance(where["lit"], dict)
                                          and all(isinstance(v, (str, int, float, bool)) for v in where["lit"].values())):
                raise PlanError('find "where" is fixed field values: {"lit": {"vendor": "shufersal"}}')
            if "limit" in body and not (isinstance(body["limit"], int) and 1 <= body["limit"] <= 200):
                raise PlanError("find limit is a number from 1 to 200")
        elif kind == "extract":
            if not isinstance(body, dict) or not {"from", "schema"} <= set(body) <= {"from", "schema", "question"}:
                raise PlanError("extract takes 'from', 'schema' and optional 'question'")
            _check_ref(body["from"], scope)
            if body["schema"] not in SCHEMAS:
                raise PlanError(f"unknown schema: {body['schema']}")
            q = body.get("question")
            if q is not None and (not isinstance(q, str) or not q.strip() or len(q) > MAX_QUESTION_CHARS):
                raise PlanError(f"extract question must be text up to {MAX_QUESTION_CHARS} chars")
            if (q is None) != (body["schema"] != "answer_v1"):
                raise PlanError("schema answer_v1 needs a 'question'; other schemas take none")
        elif kind == "draft":
            if not isinstance(body, dict) or set(body) - {"kind", "inputs", "instructions"}:
                raise PlanError("draft takes 'kind', 'inputs' and optional 'instructions'")
            if body.get("kind") not in DRAFT_KINDS:
                raise PlanError(f"draft kind must be one of {sorted(DRAFT_KINDS)}")
            inputs = body.get("inputs")
            if not isinstance(inputs, list) or not inputs:
                raise PlanError("draft needs a non-empty list of inputs")
            for ref in inputs:
                _check_operand(ref, scope)
            if not isinstance(body.get("instructions", ""), str):
                raise PlanError("draft instructions must be text")
        elif kind == "if":
            _check_condition(body, scope)
            if "then" not in step:
                raise PlanError("if needs 'then'")
            _check_block(step["then"], scope, depth + 1, limits)
            _check_block(step.get("else", []), scope, depth + 1, limits)
        elif kind == "for_each":
            _check_ref(body, scope)
            name = step.get("as")
            if not isinstance(name, str) or not re.fullmatch(_NAME, name) or name in scope:
                raise PlanError("for_each needs 'as' with a new simple name")
            if "do" not in step:
                raise PlanError("for_each needs 'do'")
            _check_block(step["do"], scope | {name}, depth + 1, limits)
        elif kind == "act":
            if not isinstance(body, dict) or len(body) != 1:
                raise PlanError("act takes exactly one action")
            (action, args), = body.items()
            if action not in _ACT_FIELDS:
                raise PlanError(f"unknown action: {action}")
            if not isinstance(args, dict) or set(args) - _ACT_FIELDS[action] or _ACT_REQUIRED[action] - set(args):
                raise PlanError(f"{action} takes {sorted(_ACT_FIELDS[action])}, requires {sorted(_ACT_REQUIRED[action])}")
            if action in _SERVER_ACTIONS:
                field_name = "command" if action == "run_command" else "task"
                cmd = args[field_name]
                if not (isinstance(cmd, dict) and set(cmd) == {"lit"} and isinstance(cmd["lit"], str)
                        and cmd["lit"].strip() and len(cmd["lit"]) <= MAX_COMMAND_CHARS):
                    raise PlanError(f'{action} takes fixed text: {{"{field_name}": {{"lit": "..."}}}}')
            if action in ("remind", "schedule"):
                if _lit_str(args, "at") is None:
                    raise PlanError(f'{action} takes a fixed time: {{"at": {{"lit": "tomorrow 09:00"}}}}')
                if "every" in args and _lit_str(args, "every") not in REPEAT_EVERY:
                    raise PlanError(f'{action} "every" is {{"lit": "day"}} or {{"lit": "week"}}')
            if action in _OWNER_ONLY and _lit_str(args, _OWNER_ONLY[action]) is None:
                raise PlanError(f'{action} takes the owner\'s words as a constant: '
                                f'{{"{_OWNER_ONLY[action]}": {{"lit": "..."}}}}')
            if action in _SKILL_ACTIONS:
                for key, v in args.items():
                    if not (isinstance(v, dict) and set(v) == {"lit"}):
                        raise PlanError(f'{action} takes only constants: {{"{key}": {{"lit": ...}}}}')
                try:
                    check_name(args["name"]["lit"])
                except SkillError as e:
                    raise PlanError(str(e)) from None
            if action == "cancel":
                r = args["reminder"]
                if not (isinstance(r, dict) and set(r) == {"lit"} and _reminder_id(r["lit"]) is not None):
                    raise PlanError('cancel takes a reminder id: {"reminder": {"lit": "r3"}}')
            if action == "forget":
                f = args["fact"]
                if not (isinstance(f, dict) and set(f) == {"lit"} and _fact_id(f["lit"]) is not None):
                    raise PlanError('forget takes a memory id: {"fact": {"lit": "m3"}}')
            if action == "remove_instruction":
                f = args["instruction"]
                if not (isinstance(f, dict) and set(f) == {"lit"} and _instruction_id(f["lit"]) is not None):
                    raise PlanError('remove_instruction takes an instruction id: {"instruction": {"lit": "i3"}}')
            if action in _RULE_CHANGES:
                for key, v in args.items():
                    if not (isinstance(v, dict) and set(v) == {"lit"}):
                        raise PlanError(f'{action} takes only constants: {{"{key}": {{"lit": ...}}}}')
            if action == "remove_rule" and _lit_str(args, "rule") is None:
                raise PlanError('remove_rule takes a rule id: {"rule": {"lit": "<id>"}}')
            if action == "add_rule":
                check_rule_args(args)
            if action == "save" and _lit_str(args, "collection") is None:
                raise PlanError('save takes a fixed collection: {"collection": {"lit": "receipts"}, "data": ...}')
            if action == "write_file":
                if _lit_str(args, "path") is None:
                    raise PlanError('write_file takes a fixed file name: {"path": {"lit": "contacts.json"}}')
                try:
                    check_path(args["path"]["lit"])
                except FileError as e:
                    raise PlanError(str(e)) from None
                if "mode" in args and _lit_str(args, "mode") not in ("replace", "append"):
                    raise PlanError('write_file "mode" is {"lit": "replace"} or {"lit": "append"}')
            for operand in args.values():
                _check_operand(operand, scope)
        elif kind == "report":
            if not isinstance(body, list) or not body:
                raise PlanError("report takes a non-empty list")
            for operand in body:
                _check_operand(operand, scope)
        elif kind == "suggest":
            if (_lit_str({"x": body}, "x") is None) or len(body["lit"]) > MAX_SUGGESTION_CHARS:
                raise PlanError(f'suggest takes fixed text up to {MAX_SUGGESTION_CHARS} characters: '
                                '{"suggest": {"lit": "..."}}')

        if produces:
            scope.add(step["id"])


def check_rule_args(args: dict) -> tuple[str, str, list[str] | None, list[str] | None, list[str] | None]:
    """An add_rule's fields: (effect, action, destinations, categories, collections)."""
    effect, action = _lit_str(args, "effect"), _lit_str(args, "action")
    if effect not in ("allow", "deny"):
        raise PlanError('add_rule "effect" is {"lit": "allow"} or {"lit": "deny"}')
    if action not in RULE_ACTIONS:
        raise PlanError(f'add_rule "action" is one of {list(RULE_ACTIONS)}')
    dest = cats = None
    if "destination" in args:
        dest = _lit_list(args["destination"])
        if dest is None or any("*" in d for d in dest):
            raise PlanError(f'add_rule "destination" is one to {MAX_RULE_ITEMS} exact '
                            'addresses, app names or hosts (no "*")')
    elif effect == "allow":
        raise PlanError('an allow rule names its destination: {"destination": {"lit": ["dana@x.com"]}}')
    if "categories" in args:
        cats = _lit_list(args["categories"])
        if cats is None:
            raise PlanError('add_rule "categories" is a list like {"lit": ["own", "work"]}')
    cols = None
    if "collections" in args:
        if action != "share":
            raise PlanError('add_rule "collections" is only for share')
        cols = _lit_list(args["collections"])
        if cols is None or any("*" in c for c in cols):
            raise PlanError('add_rule "collections" is a list like {"lit": ["contacts", "mail"]}')
    elif action == "share" and effect == "allow":
        raise PlanError('a share rule names what the app may see: {"collections": {"lit": ["contacts"]}}')
    return effect, action, dest, cats, cols


def _check_ref(ref: Any, scope: set[str]) -> None:
    if not isinstance(ref, str) or not _REF.match(ref):
        raise PlanError(f"bad reference: {ref!r}")
    if ref.split(".")[0] not in scope:
        raise PlanError(f"undefined name: {ref.split('.')[0]}")


def _check_operand(operand: Any, scope: set[str]) -> None:
    if isinstance(operand, dict):
        if set(operand) != {"lit"}:
            raise PlanError(f"a constant is written {{\"lit\": ...}}: {operand!r}")
        if not _json_constant(operand["lit"], 0):
            raise PlanError(f"bad constant: {operand!r}")
        return
    _check_ref(operand, scope)


def _json_constant(x: Any, depth: int) -> bool:
    """Text, a number, yes/no, or lists and objects of those (for JSON files)."""
    if depth > 6:
        return False
    if isinstance(x, (str, bool, int, float)):
        return True
    if isinstance(x, list):
        return len(x) <= 200 and all(_json_constant(v, depth + 1) for v in x)
    if isinstance(x, dict):
        return len(x) <= 100 and all(isinstance(k, str) and _json_constant(v, depth + 1) for k, v in x.items())
    return False


def _check_condition(cond: Any, scope: set[str]) -> None:
    if isinstance(cond, str):
        _check_ref(cond, scope)
        return
    if isinstance(cond, dict) and set(cond) == {"eq"}:
        pair = cond["eq"]
        if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[1], (str, bool, int)):
            _check_ref(pair[0], scope)
            return
    raise PlanError(f'condition must be a reference or {{"eq": [ref, constant]}}: {cond!r}')
