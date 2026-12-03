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

Step forms (see SPEC.md, the plan language):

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

import re
from datetime import datetime, timedelta
from typing import Any

from .connectors.eml import Item
from .files import FileError, check_path, labeled, plain
from .records import RecordError
from .labels import Label
from .owner_actions import OwnerActions
from .plan import (  # noqa: F401  (re-exported: the plan language lives in agent/plan.py)
    _SERVER_ACTIONS, _SKILL_ACTIONS, Limits, PlanError, validate_plan,
)
from .ports import (  # noqa: F401  (re-exported: what the interpreter plugs into)
    ALWAYS, ONCE, REJECT, ApprovalRequest, Approver, Drafter, Mailbox, Outbox, Reader, RecordingMailbox,
    RecordingOutbox, RejectAll, RunResult, _Abort, reply_subject,
)
from .router import ALLOW, ASK, DENY, MAILBOX_ACTIONS, Action, Policy, decide, make_always_rule
from .schemas import ModelOutputError, validate, validate_draft
from .state import REJECTED, SENT, action_key
from .store import MemoryStore
from .values import Value, deep_label, item_value, literal, render

_MAILBOX_VERB = {"archive": "Archive", "mark_read": "Mark as read", "trash": "Move to trash", "label": "Label"}


class Interpreter(OwnerActions):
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
        records=None,  # agent.records.Records: the owner's store of records
        thread: int = 0,  # the chat thread a reminder goes back to
        skills=None,  # agent.skills.Skills: the owner's skills
        sandbox=None,  # agent.sandbox: where approved scripts run
        editable_rules: frozenset[str] = frozenset(),  # rule ids the chat may remove (auto.yaml)
    ) -> None:
        self.editable_rules = editable_rules
        self.files = files
        self.records = records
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
            elif "find" in step:
                env[step["id"]] = self._find(step["find"]).joined(pc)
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
            elif "suggest" in step:
                # A constant the planner wrote (it never sees mail): offered to the owner, never done.
                if not any(e["type"] == "suggest" for e in self._events):
                    self._events.append({"type": "suggest", "text": step["suggest"]["lit"].strip()})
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

    def _find(self, body: dict) -> Value:
        """Records from the store. Each one carries its own label, like fetched mail."""
        if self.records is None:
            raise _Abort("the store is not set up")
        lit = {k: (v["lit"] if isinstance(v, dict) else v) for k, v in body.items()}
        try:
            found = self.records.query(lit["collection"], text=lit.get("text"), where=lit.get("where"),
                                       since=lit.get("since"), until=lit.get("until"),
                                       limit=lit.get("limit", 50))
        except RecordError as e:
            raise _Abort(str(e)) from None
        return Value([r.value() for r in found], Label.empty())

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
        if action in ("remember", "forget", "cancel", "add_instruction", "remove_instruction"):
            self._memory(action, operands, label, event)
            return
        if action in ("add_rule", "remove_rule"):
            self._rule_change(action, args, label, event)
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
            elif action == "save":
                collection = render(operands["collection"])
                if self.records is None:
                    raise ValueError("the store is not set up")
                self.records.collection(collection).check(plain(operands["data"]))  # refuse bad data before asking
                targets = (collection,)
                preview = f"Save to {collection}:\n\n{render(operands['data'])}"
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
            elif action == "save":
                rec = self.records.save(collection, plain(operands["data"]), label, self.now)
                event["record"] = rec.id
                event["note"] = f"saved {rec.id} in {collection}"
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
