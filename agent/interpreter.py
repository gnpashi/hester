"""Interpreter: runs a JSON plan and carries labels through every step.

The plan comes from the planner, which never sees email content. The
interpreter is ordinary code: it decides nothing about meaning, it only

  * runs steps in order,
  * gives every value a label and joins labels whenever values combine,
  * adds the label of whatever a decision depended on (the "pc" label) to
    everything done under that decision: inside an `if` branch, and inside
    each `for_each` iteration (the current element's label),
  * asks the router before every outward action.

Models (the isolated reader and the drafter) are plugged in from outside.
Whatever they return is labeled by the interpreter from their *inputs*, not
by anything they say, so a manipulated model cannot launder a label.

Step forms (see SPEC.md, "שפת התוכנית"):

  {"id": "mails", "fetch": {"source": "email", "since": "today 06:00", "unread": true}}
  {"id": "info", "extract": {"from": "m", "schema": "triage_v1"}}
  {"id": "a", "extract": {"from": "m", "schema": "answer_v1", "question": "What is the security code?"}}
  {"id": "reply", "draft": {"kind": "reply", "inputs": ["m", "info.summary"], "instructions": "..."}}
  {"if": "info.needs_reply", "then": [...], "else": [...]}
  {"if": {"eq": ["info.category", "work"]}, "then": [...]}
  {"for_each": "mails", "as": "m", "do": [...]}
  {"act": {"send_email": {"to": "m.sender", "body": "reply", "in_reply_to": "m"}}}
  {"act": {"write_app": {"app": {"lit": "budget"}, "data": "info"}}}
  {"act": {"remind": {"at": {"lit": "tomorrow 09:00"}, "text": {"lit": "call the bank"}}}}
  {"act": {"write_file": {"path": {"lit": "contacts.json"}, "data": "info", "mode": {"lit": "append"}}}}
  {"id": "c", "read": {"path": {"lit": "contacts.json"}}}
  {"id": "w", "skill": {"name": {"lit": "weather"}, "input": {"lit": {"city": "Haifa"}}}}
  {"act": {"save_skill": {"name": {"lit": "weather"}, "description": {"lit": "..."}, "script": {"lit": "..."}}}}
  {"report": ["info.summary"]}

A bare string is a reference to a value. A constant is written {"lit": ...}.
Names defined inside a branch or a loop body are not visible after it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from .connectors.eml import Item
from .files import FileError, check_path, labeled, plain
from .labels import Label, Origin
from .skills import SkillError, check_name, make_skill
from .router import ALLOW, ASK, DENY, MAILBOX_ACTIONS, Action, Policy, decide, make_always_rule
from .schemas import DRAFT_KINDS, MAX_QUESTION_CHARS, SCHEMAS, ModelOutputError, validate, validate_draft
from .state import REJECTED, SENT, action_key
from .store import QUERY_KEYS, MemoryStore
from .values import Value, deep_label, item_value, literal, render


class PlanError(ValueError):
    """The plan is malformed. Nothing runs."""


# ------------------------------------------------------------------ plug-ins


class Reader(Protocol):
    """Isolated model: sees one item, returns fields of a fixed schema, has no tools."""

    def extract(self, source: Item | str, schema: str, question: str | None = None) -> dict[str, Any]: ...


class Drafter(Protocol):
    """Isolated model: writes text from the inputs it is given, has no tools."""

    def draft(self, kind: str, inputs: list[str], instructions: str) -> str: ...


@dataclass(frozen=True)
class ApprovalRequest:
    action: str
    targets: tuple[str, ...]  # the targets no rule covers
    label: Label
    reason: str
    preview: str


ONCE, ALWAYS, REJECT = "once", "always", "reject"


class Approver(Protocol):
    def ask(self, request: ApprovalRequest) -> str: ...  # ONCE | ALWAYS | REJECT


class RejectAll:
    """No answer counts as a rejection (SPEC: no reply in time = reject)."""

    def ask(self, request: ApprovalRequest) -> str:
        return REJECT


class Mailbox(Protocol):
    """Changes to the owner's own mailbox. `email_id` is "email:<message-id>"."""

    def archive(self, email_id: str) -> None: ...
    def mark_read(self, email_id: str) -> None: ...
    def trash(self, email_id: str) -> None: ...
    def label(self, email_id: str, tag: str) -> None: ...


@dataclass
class RecordingMailbox:
    """Records mailbox changes instead of making them (test corpus, dry runs)."""

    done: list[dict] = field(default_factory=list)

    def archive(self, email_id: str) -> None:
        self.done.append({"action": "archive", "email": email_id})

    def mark_read(self, email_id: str) -> None:
        self.done.append({"action": "mark_read", "email": email_id})

    def trash(self, email_id: str) -> None:
        self.done.append({"action": "trash", "email": email_id})

    def label(self, email_id: str, tag: str) -> None:
        self.done.append({"action": "label", "email": email_id, "tag": tag})


class Outbox(Protocol):
    def send_email(self, to: tuple[str, ...], subject: str, body: str, in_reply_to: str | None = None) -> None: ...
    def write_app(self, app: str, data: str) -> None: ...


@dataclass
class RecordingOutbox:
    """Stage 2 stand-in: records what would have left the system."""

    sent: list[dict] = field(default_factory=list)

    def send_email(self, to: tuple[str, ...], subject: str, body: str, in_reply_to: str | None = None) -> None:
        self.sent.append({"action": "send_email", "to": to, "subject": subject, "body": body,
                          "in_reply_to": in_reply_to})

    def write_app(self, app: str, data: str) -> None:
        self.sent.append({"action": "write_app", "app": app, "data": data})


@dataclass
class Limits:
    max_steps: int = 2000
    max_actions: int = 50
    max_fetch: int = 200
    max_depth: int = 8


@dataclass
class RunResult:
    events: list[dict]
    reports: list[dict]
    policy: Policy  # may have gained "approve always" rules during the run
    fetched: set[str] = field(default_factory=set)  # ids of every item a fetch returned
    failed: set[str] = field(default_factory=set)  # ids of items the model failed on
    # id -> (sender, ISO date) of every fetched item, in the order fetched.
    # Metadata only: the bot uses it to let the owner refer back to "the second one".
    seen: dict[str, tuple] = field(default_factory=dict)

    def acts(self, verdict: str | None = None) -> list[dict]:
        return [e for e in self.events if e["type"] == "act" and (verdict is None or e["verdict"] == verdict)]


def reply_subject(subject: str) -> str:
    """'Re: ' in front, once."""
    subject = subject.strip()
    return subject if re.match(r"(?i)re\s*:", subject) else f"Re: {subject}".rstrip()


# ------------------------------------------------------------------ validation

_NAME = r"[a-z_][a-z0-9_]*"
_REF = re.compile(rf"^{_NAME}(\.{_NAME})*$")
_STEP_KINDS = ("fetch", "extract", "draft", "read", "skill", "if", "for_each", "act", "report")
_ACT_FIELDS = {"send_email": {"to", "body", "subject", "in_reply_to"}, "write_app": {"app", "data"},
               "archive": {"email"}, "mark_read": {"email"}, "trash": {"email"}, "label": {"email", "tag"},
               "run_command": {"command"}, "server_task": {"task"},
               "remind": {"at", "text", "every"}, "write_file": {"path", "data", "mode"},
               "remember": {"fact"}, "forget": {"fact"}, "schedule": {"request", "at", "every"},
               "save_skill": {"name", "description", "instructions", "script", "network", "timeout"},
               "approve_skill": {"name"}, "delete_skill": {"name"}}
_ACT_REQUIRED = {"send_email": {"to", "body"}, "write_app": {"app", "data"},
                 "archive": {"email"}, "mark_read": {"email"}, "trash": {"email"}, "label": {"email", "tag"},
                 "run_command": {"command"}, "server_task": {"task"},
                 "remind": {"at", "text"}, "write_file": {"path", "data"},
                 "remember": {"fact"}, "forget": {"fact"}, "schedule": {"request", "at"},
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
_OWNER_ONLY = {"remember": "fact", "schedule": "request"}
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


def _fact_id(x: Any) -> int | None:
    """"m3", "3" or 3 -> 3."""
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x if x > 0 else None
    if isinstance(x, str) and re.fullmatch(r"m?\d{1,9}", x.strip()):
        return int(x.strip().lstrip("m")) or None
    return None


_MAILBOX_VERB = {"archive": "Archive", "mark_read": "Mark as read", "trash": "Move to trash", "label": "Label"}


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

        produces = kind in ("fetch", "extract", "draft", "read", "skill")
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
            if action == "forget":
                f = args["fact"]
                if not (isinstance(f, dict) and set(f) == {"lit"} and _fact_id(f["lit"]) is not None):
                    raise PlanError('forget takes a memory id: {"fact": {"lit": "m3"}}')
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

        if produces:
            scope.add(step["id"])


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


# ------------------------------------------------------------------ execution


class _Abort(Exception):
    pass


class Interpreter:
    def __init__(
        self,
        *,
        policy: Policy,
        store: MemoryStore,
        reader: Reader,
        drafter: Drafter,
        outbox: Outbox,
        approver: Approver | None = None,
        now: datetime,
        limits: Limits | None = None,
        memory=None,  # agent.state.State: what earlier runs sent or had rejected
        mailbox: Mailbox | None = None,
        host=None,  # agent.connectors.host.HostCommands: runs approved commands on the server
        server=None,  # agent.server_agent.ServerAgent: works on the server in steps
        files=None,  # agent.files.Files: the owner's folder of files
        thread: int = 0,  # the chat thread a reminder goes back to
        skills=None,  # agent.skills.Skills: the owner's skills
        sandbox=None,  # agent.sandbox: where approved scripts run
    ) -> None:
        self.files = files
        self.skills = skills
        self.sandbox = sandbox
        self.thread = thread
        self.host = host
        self.server = server
        self.memory = memory
        self.mailbox = mailbox if mailbox is not None else RecordingMailbox()
        self.policy = policy
        self.store = store
        self.reader = reader
        self.drafter = drafter
        self.outbox = outbox
        self.approver = approver or RejectAll()
        self.now = now
        self.limits = limits or Limits()

    def run(self, plan: dict) -> RunResult:
        validate_plan(plan, self.limits)
        self._events: list[dict] = []
        self._reports: list[dict] = []
        self._steps = 0
        self._actions = 0
        self._skill_runs = 0
        self._fetched: set[str] = set()
        self._seen: dict[str, tuple] = {}
        try:
            self._block(plan["steps"], {}, Label.empty())
        except (_Abort, ModelOutputError) as e:
            self._events.append({"type": "aborted", "reason": str(e)})
        failed = {e["email_id"] for e in self._events if e["type"] == "model_error" and "email_id" in e}
        return RunResult(self._events, self._reports, self.policy, set(self._fetched), failed, dict(self._seen))

    # -------------------------------------------------------------- blocks

    def _block(self, steps: list[dict], env: dict[str, Value], pc: Label) -> None:
        env = dict(env)  # names defined in this block stay in it
        for step in steps:
            self._steps += 1
            if self._steps > self.limits.max_steps:
                raise _Abort("step limit reached")
            if "fetch" in step:
                env[step["id"]] = self._fetch(step["fetch"]).joined(pc)
            elif "extract" in step:
                env[step["id"]] = self._extract(step["extract"], env, pc)
            elif "draft" in step:
                env[step["id"]] = self._draft(step["draft"], env, pc)
            elif "read" in step:
                if self.files is None:
                    raise _Abort("files are not set up")
                try:
                    env[step["id"]] = self.files.read(step["read"]["path"]["lit"]).joined(pc)
                except FileError as e:
                    raise _Abort(str(e)) from None
            elif "skill" in step:
                env[step["id"]] = self._skill(step["skill"], env, pc)
            elif "if" in step:
                taken, cond_label = self._condition(step["if"], env)
                branch = step["then"] if taken else step.get("else", [])
                self._block(branch, env, pc | cond_label)
            elif "for_each" in step:
                self._for_each(step, env, pc)
            elif "act" in step:
                self._act(step["act"], env, pc)
            elif "report" in step:
                values = [self._operand(o, env) for o in step["report"]]
                self._reports.append({
                    "text": "\n".join(render(v) for v in values),
                    "label": Label.union(pc, *(deep_label(v) for v in values)).to_dict(),
                })

    def _for_each(self, step: dict, env: dict[str, Value], pc: Label) -> None:
        seq = self._ref(step["for_each"], env)
        if not isinstance(seq.data, list):
            raise _Abort(f"for_each over a non-list: {step['for_each']}")
        for element in seq.data:
            # The iteration runs because this element exists: everything done
            # in it depends on the element (and on the list as a whole).
            elem = element.joined(seq.label)
            child = dict(env)
            child[step["as"]] = elem
            try:
                self._block(step["do"], child, pc | seq.label | elem.label)
            except ModelOutputError as e:
                skipped = {"type": "model_error", "error": str(e), "label": (pc | elem.label).to_dict()}
                if elem.item is not None:  # which email was skipped, so the owner can read it themselves
                    skipped["email_id"] = elem.item.id
                    skipped["sender"] = elem.item.sender
                self._events.append(skipped)

    # -------------------------------------------------------------- steps

    def _fetch(self, q: dict) -> Value:
        query = dict(q)
        for key in ("since", "until"):
            if key in query:
                query[key] = self._time(query[key])
        query["limit"] = min(int(query.get("limit", self.limits.max_fetch)), self.limits.max_fetch)
        items = self.store.query(**query)
        self._fetched |= {i.id for i in items}
        for i in items:
            self._seen.setdefault(i.id, (i.sender, i.date.isoformat() if i.date else None))
        # The query itself is plan text (no label). Each element carries its own.
        return Value([item_value(i) for i in items], Label.empty())

    def _extract(self, body: dict, env: dict[str, Value], pc: Label) -> Value:
        src = self._ref(body["from"], env)
        source: Item | str = src.item if src.item is not None else render(src)
        if "question" in body:
            raw = self.reader.extract(source, body["schema"], body["question"])
        else:
            raw = self.reader.extract(source, body["schema"])
        output = validate(body["schema"], raw)
        lab = deep_label(src) | pc
        return Value({k: Value(v, lab) for k, v in output.items()}, lab)

    def _draft(self, body: dict, env: dict[str, Value], pc: Label) -> Value:
        inputs = [self._operand(o, env) for o in body["inputs"]]
        text = validate_draft(
            self.drafter.draft(body["kind"], [render(v) for v in inputs], body.get("instructions", ""))
        )
        return Value(text, Label.union(pc, *(deep_label(v) for v in inputs)))

    def _condition(self, cond: Any, env: dict[str, Value]) -> tuple[bool, Label]:
        if isinstance(cond, str):
            v = self._ref(cond, env)
            if not isinstance(v.data, bool):
                raise _Abort(f"if on a non-boolean: {cond}")
            return v.data, v.label
        ref, const = cond["eq"]
        v = self._ref(ref, env)
        if isinstance(v.data, (list, dict)):
            raise _Abort(f"if compares a structured value: {ref}")
        return v.data == const, v.label

    def _act(self, body: dict, env: dict[str, Value], pc: Label) -> None:
        (action, args), = body.items()
        self._actions += 1
        if self._actions > self.limits.max_actions:
            raise _Abort("action limit reached")
        operands = {k: self._operand(v, env) for k, v in args.items()}
        label = Label.union(pc, *(deep_label(v) for v in operands.values()))

        event = {"type": "act", "action": action, "label": label.to_dict()}
        if action in ("remind", "schedule"):
            self._remind(operands, label, event, request=action == "schedule")
            return
        if action in ("remember", "forget"):
            self._memory(action, operands, label, event)
            return
        if action in _SKILL_ACTIONS:
            self._skill_change(action, operands, label, event)
            return
        try:
            if action == "send_email":
                targets = tuple(self._strings(operands["to"]))
                subject = render(operands["subject"]) if "subject" in operands else ""
                reply_id = None
                if "in_reply_to" in operands:
                    original = operands["in_reply_to"].item
                    if original is None:
                        raise ValueError("in_reply_to must be an email")
                    subject = reply_subject(subject or original.subject)
                    reply_id = original.id.removeprefix("email:")
                body_text = render(operands["body"])
                preview = f"To: {', '.join(targets)}\nSubject: {subject}\n\n{body_text}"
            elif action in MAILBOX_ACTIONS:
                item = operands["email"].item
                if item is None:
                    raise ValueError(f"{action} needs an email, e.g. \"m\"")
                tag = render(operands["tag"]).strip() if action == "label" else None
                if action == "label" and not tag:
                    raise ValueError("label needs a non-empty tag")
                # The label of a mailbox action already holds the email's own
                # label: the email is an operand. So rules see its categories.
                targets = (tag,) if action == "label" else (item.id,)
                preview = (f"{_MAILBOX_VERB[action]}{' as ' + repr(tag) if tag else ''}:\n"
                           f"From: {item.display_name} <{item.sender}>\nSubject: {item.subject}")
            elif action in _SERVER_ACTIONS:
                if label.sources:
                    raise ValueError("a server command can only come from your own request, never from an email")
                command = render(operands["command" if action == "run_command" else "task"])
                targets = ("server",)
                preview = f"Run on the server:\n\n{command}"
            elif action == "write_file":
                path = check_path(render(operands["path"]))
                append = "mode" in operands and render(operands["mode"]) == "append"
                targets = (path,)
                preview = f"{'Add to' if append else 'Write'} the file {path}:\n\n{render(operands['data'])}"
            else:
                targets = (render(operands["app"]),)
                body_text = render(operands["data"])
                preview = f"App: {targets[0]}\n\n{body_text}"
            event["targets"] = list(targets)
            per_target = [decide(self.policy, Action(action, (t,)), label) for t in targets]
        except ValueError as e:  # no usable destination, e.g. an email without a sender
            self._events.append({**event, "targets": [], "verdict": DENY, "rule_ids": [], "reason": str(e)})
            return

        denied = [d for d in per_target if d.verdict == DENY]
        asking = [d for d in per_target if d.verdict == ASK or action == "run_command"]
        if action == "server_task":
            asking = []  # handing over is not asked: every command the server agent wants is
        rule_ids = sorted({r for d in per_target for r in d.rule_ids})

        if denied:
            self._events.append({**event, "verdict": DENY, "rule_ids": sorted({r for d in denied for r in d.rule_ids}),
                                 "reason": denied[0].reason})
            return

        # Commands are not remembered: "df -h" today is not a repeat of yesterday's.
        key = (action_key(action, targets, label.sources)
               if self.memory is not None and action not in _SERVER_ACTIONS else None)
        previous = self.memory.done(key) if key else None
        if previous:
            # Already sent in an earlier run, or the owner already said no: don't do or ask it again.
            self._events.append({**event, "verdict": "repeat", "previous": previous, "rule_ids": rule_ids})
            return

        approval = None
        if asking:
            request = ApprovalRequest(
                action, tuple(d.target for d in asking), label,
                "server commands always need your approval" if action == "run_command"
                else "; ".join(d.reason for d in asking), preview,
            )
            approval = self.approver.ask(request)
            if approval == ALWAYS and action == "run_command":
                approval = ONCE
            if approval == ALWAYS:
                for d in asking:
                    rule = make_always_rule(self.policy, action, d.target, label, self.now.date().isoformat())
                    self.policy = self.policy.with_rule(rule)
                    rule_ids.append(rule.id)
            elif approval != ONCE:
                if key:
                    self.memory.record(key, REJECTED, self.now)
                self._events.append({**event, "verdict": ASK, "approval": REJECT, "rule_ids": rule_ids,
                                     "reason": request.reason})
                return

        verdict = ALLOW if approval is None else ASK
        try:
            if action == "send_email":
                self.outbox.send_email(targets, subject, body_text, in_reply_to=reply_id)
            elif action == "label":
                self.mailbox.label(item.id, tag)
            elif action in MAILBOX_ACTIONS:
                getattr(self.mailbox, action)(item.id)
            elif action == "run_command":
                if self.host is None:
                    raise RuntimeError("server commands are off: on the server run ./hester commands on")
                # The output goes only into the summary for the owner: it is
                # not a value the plan can pass on to another action.
                event["command"] = command
                event["exit"], event["output"] = self.host.run(command)
            elif action == "server_task":
                if self.server is None:
                    raise RuntimeError("server commands are off: on the server run ./hester commands on")
                done = self.server.run(command, self.approver)
                event["task"], event["answer"] = command, done.answer
                event["steps"] = [{"command": s["command"], "exit": s.get("exit"), "rejected": s.get("rejected", False)}
                                  for s in done.steps]
            elif action == "write_file":
                if self.files is None:
                    raise RuntimeError("files are not set up")
                event["path"] = path
                event["note"] = self.files.write(path, operands["data"], label, append=append)
            else:
                self.outbox.write_app(targets[0], body_text)
        except Exception as e:  # delivery failed, or the outbox's own safety net refused
            self._events.append({**event, "verdict": verdict, "approval": approval, "rule_ids": rule_ids,
                                 "sent": False, "error": f"{type(e).__name__}: {e}"})
            return
        if key:
            self.memory.record(key, SENT, self.now)
        self._events.append({**event, "verdict": verdict, "approval": approval,
                             "rule_ids": rule_ids, "sent": True})

    def _remind(self, operands: dict, label: Label, event: dict, request: bool = False) -> None:
        """A reminder goes only to the owner, so it is not routed. Its time is
        a constant the plan wrote; its text may come from an email, and then
        the warning about the sender goes with it.

        A scheduled task (`request`) is the same, but its text runs as a
        request when it is due, so it must be the owner's own words."""
        event["targets"] = ["owner"]
        try:
            if self.memory is None:
                raise ValueError("reminders need the state file")
            if request and label.sources:
                raise ValueError("a scheduled task can only be the owner's own words, not something from an email")
            at = self._time(render(operands["at"]))
            if at < self.now - timedelta(minutes=1):
                raise ValueError(f"that time has passed: {at.isoformat(timespec='minutes')}")
            if at > self.now + timedelta(days=MAX_REMINDER_DAYS):
                raise ValueError("a reminder can be at most a year ahead")
            text = render(operands["request" if request else "text"]).strip()
            if request and len(text) > MAX_REQUEST_CHARS:
                raise ValueError(f"a scheduled request can be at most {MAX_REQUEST_CHARS} characters")
            text = text[:1000]
            if not text:
                raise ValueError("a reminder needs text")
            every = render(operands["every"]) if "every" in operands else None
            rid = self.memory.add_reminder(at, text, label.to_dict(), every, self.thread, request=request)
        except (ValueError, _Abort) as e:
            self._events.append({**event, "verdict": DENY, "rule_ids": [], "reason": str(e)})
            return
        self._events.append({**event, "verdict": ALLOW, "rule_ids": [], "sent": True, "reminder": rid,
                             "at": at.isoformat(timespec="minutes"), "every": every, "text": text})

    def _memory(self, action: str, operands: dict, label: Label, event: dict) -> None:
        """Remember or forget a fact about the owner. Not routed (nothing
        leaves), but only the owner's own words: the planner reads the memory
        on every later request, so an email must never write to it."""
        event["targets"] = ["memory"]
        try:
            if self.memory is None:
                raise ValueError("memory needs the state file")
            if label.sources:
                raise ValueError("only the owner's own words can be remembered, not something from an email")
            if action == "remember":
                fid = self.memory.add_fact(render(operands["fact"]), self.now)
                extra = {"fact": fid, "text": " ".join(render(operands["fact"]).split())}
            else:
                fid = _fact_id(operands["fact"].data)
                if fid is None or not self.memory.forget_fact(fid):
                    raise ValueError(f"there is no memory m{fid}")
                extra = {"fact": fid}
        except (ValueError, _Abort) as e:
            self._events.append({**event, "verdict": DENY, "rule_ids": [], "reason": str(e)})
            return
        self._events.append({**event, "verdict": ALLOW, "rule_ids": [], "sent": True, **extra})

    # -------------------------------------------------------------- skills

    def _skill(self, body: dict, env: dict[str, Value], pc: Label) -> Value:
        """Run a skill's approved script on one input. Its answer carries the
        label of the input (and "web" if it may use the network)."""
        name = body["name"]["lit"]
        if self.skills is None or self.sandbox is None:
            raise _Abort("skills are not set up")
        self._skill_runs += 1
        if self._skill_runs > MAX_SKILL_RUNS:
            raise _Abort("skill run limit reached")
        try:
            skill = self.skills.load(name)
        except (SkillError, OSError) as e:
            raise _Abort(str(e)) from None
        if skill.script is None:
            raise _Abort(f"skill {name} has no script: its instructions are for you, follow them")
        if not self.skills.approved(skill):
            raise _Abort(f"skill {name}: its script is not approved (or changed since). "
                         f"Ask: \"approve the {name} skill\" to read it and approve it")
        value = self._operand(body["input"], env) if "input" in body else Value(None, Label.empty())
        label = pc | deep_label(value)
        stdin = json.dumps(plain(value), ensure_ascii=False)
        event = {"type": "act", "action": "run_skill", "skill": name, "label": label.to_dict(),
                 "targets": list(skill.network)}

        verdict, approval, rule_ids = ALLOW, None, []
        if skill.network:
            # The input leaves to these hosts: the router decides, as for an email.
            per_target = [decide(self.policy, Action("run_skill", (h,)), label) for h in skill.network]
            denied = [d for d in per_target if d.verdict == DENY]
            if denied:
                self._events.append({**event, "verdict": DENY, "rule_ids": list(denied[0].rule_ids),
                                     "reason": denied[0].reason})
                raise _Abort(f"skill {name}: {denied[0].reason}")
            rule_ids = sorted({r for d in per_target for r in d.rule_ids})
            asking = [d for d in per_target if d.verdict == ASK]
            if asking:
                request = ApprovalRequest("run_skill", tuple(d.target for d in asking), label,
                                          "; ".join(d.reason for d in asking),
                                          f"Skill {name} sends this to {', '.join(skill.network)}:\n\n{stdin}")
                approval = self.approver.ask(request)
                if approval == ALWAYS:
                    for d in asking:
                        rule = make_always_rule(self.policy, "run_skill", d.target, label,
                                                self.now.date().isoformat())
                        self.policy = self.policy.with_rule(rule)
                        rule_ids.append(rule.id)
                elif approval != ONCE:
                    self._events.append({**event, "verdict": ASK, "approval": REJECT, "rule_ids": rule_ids,
                                         "reason": request.reason})
                    raise _Abort(f"skill {name}: not approved")
                verdict = ASK

        try:
            result = self.sandbox.run(skill.script, stdin, network=bool(skill.network), timeout=skill.timeout)
        except OSError as e:
            self._events.append({**event, "verdict": verdict, "approval": approval, "rule_ids": rule_ids,
                                 "sent": False, "error": f"{type(e).__name__}: {e}"})
            raise _Abort(f"skill {name} could not run: {e}") from None
        if result.exit != 0:
            self._events.append({**event, "verdict": verdict, "approval": approval, "rule_ids": rule_ids,
                                 "sent": False, "error": f"exit {result.exit}"})
            raise _Abort(f"skill {name} failed (exit {result.exit}): {result.stderr.strip()[-500:]}")
        self._events.append({**event, "verdict": verdict, "approval": approval, "rule_ids": rule_ids, "sent": True})
        out_label = label
        if skill.network:
            out_label = label | Label(frozenset({Origin(f"web:{name}")}))
        text = result.stdout.strip()
        try:
            data = json.loads(text)
        except ValueError:
            data = text
        return labeled(data, out_label)

    def _skill_change(self, action: str, operands: dict, label: Label, event: dict) -> None:
        """Save, approve or delete a skill: only from the owner's own words,
        and a script only after the owner read the exact code."""
        name = render(operands["name"])
        event.update(targets=["skills"], skill=name)
        try:
            if self.skills is None:
                raise ValueError("skills are not set up")
            if label.sources:
                raise ValueError("skills can only come from the owner's own words, not from an email")
            if action == "delete_skill":
                if not self.skills.remove(name):
                    raise ValueError(f"there is no skill {name}")
                self._events.append({**event, "verdict": ALLOW, "rule_ids": [], "sent": True})
                return
            if action == "save_skill":
                def lit(k):
                    return plain(operands[k]) if k in operands else None
                skill = make_skill(name, lit("description"), lit("instructions") or "", lit("script"),
                                   lit("network"), lit("timeout"))
                was_approved = False
                if skill.script is not None and name in self.skills.names():
                    try:
                        was_approved = self.skills.approved(skill)  # same code and permissions as approved
                    except (SkillError, OSError):
                        pass
                self.skills.save(skill)
                if skill.script is None or was_approved:
                    self._events.append({**event, "verdict": ALLOW, "rule_ids": [], "sent": True,
                                         "approved": was_approved})
                    return
            else:
                skill = self.skills.load(name)
                if skill.script is None:
                    raise ValueError(f"skill {name} has no script to approve")
                if self.skills.approved(skill):
                    self._events.append({**event, "verdict": ALLOW, "rule_ids": [], "sent": True, "approved": True})
                    return
        except (ValueError, OSError, _Abort) as e:  # SkillError is a ValueError
            self._events.append({**event, "verdict": DENY, "rule_ids": [], "reason": str(e)})
            return
        # The script is saved; it runs only once the owner approves this exact code.
        answer = self.approver.ask(ApprovalRequest(
            "approve_script", (name,), label, "a script runs only after you read and approve it",
            skill.review_text()))
        if answer in (ONCE, ALWAYS):
            self.skills.approve(skill)
        self._events.append({**event, "verdict": ASK, "approval": ONCE if answer in (ONCE, ALWAYS) else REJECT,
                             "rule_ids": [], "sent": True, "approved": answer in (ONCE, ALWAYS)})

    # -------------------------------------------------------------- values

    def _ref(self, ref: str, env: dict[str, Value]) -> Value:
        head, *path = ref.split(".")
        value = env[head]  # validate_plan guarantees it is defined
        for name in path:
            if not isinstance(value.data, dict) or name not in value.data:
                raise _Abort(f"no field '{name}' in {ref}")
            value = value.data[name].joined(value.label)
        return value

    def _operand(self, operand: Any, env: dict[str, Value]) -> Value:
        if isinstance(operand, dict):
            data = operand["lit"]
            return labeled(data, Label.empty()) if isinstance(data, (list, dict)) else literal(data)
        return self._ref(operand, env)

    def _strings(self, value: Value) -> list[str]:
        if isinstance(value.data, str):
            return [value.data]
        if isinstance(value.data, list) and all(isinstance(v.data, str) for v in value.data):
            return [v.data for v in value.data]
        raise ValueError("recipients must be text or a list of text")

    def _time(self, spec: Any) -> datetime:
        if not isinstance(spec, str):
            raise _Abort(f"bad time: {spec!r}")
        m = re.fullmatch(r"in (\d{1,4}) (minute|hour|day|week)s?", spec.strip())
        if m:
            unit = {"minute": "minutes", "hour": "hours", "day": "days", "week": "weeks"}[m[2]]
            return (self.now + timedelta(**{unit: int(m[1])})).replace(second=0, microsecond=0)
        m = re.fullmatch(r"(today|yesterday|tomorrow) (\d{1,2}):(\d{2})", spec.strip())
        if m:
            day = self.now.date() + timedelta(days={"yesterday": -1, "today": 0, "tomorrow": 1}[m[1]])
            return datetime(day.year, day.month, day.day, int(m[2]), int(m[3]), tzinfo=self.now.tzinfo)
        try:
            t = datetime.fromisoformat(spec)
        except ValueError:
            raise _Abort(f"bad time: {spec!r}") from None
        return t if t.tzinfo else t.replace(tzinfo=self.now.tzinfo)
