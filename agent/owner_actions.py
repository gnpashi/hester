"""The actions that stay with the owner: reminders and scheduled tasks, the
owner's memory, and skills. Part of the interpreter (a mixin of
agent.interpreter.Interpreter), kept apart because each has its own rule
about where its data may come from, written next to the code."""

from __future__ import annotations

import json
from datetime import timedelta

from .files import labeled, plain
from .labels import Label, Origin
from .plan import MAX_REMINDER_DAYS, MAX_REQUEST_CHARS, MAX_SKILL_RUNS, _fact_id, _reminder_id
from .ports import ALWAYS, ONCE, REJECT, ApprovalRequest, _Abort
from .router import ALLOW, ASK, DENY, Action, decide, make_always_rule
from .skills import SkillError, make_skill
from .values import Value, deep_label, render


class OwnerActions:
    # Uses from the interpreter: self.memory, self.skills, self.sandbox, self.approver,
    # self.policy, self.now, self.thread, self._events, self._time, self._operand.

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
        event["targets"] = ["reminders" if action == "cancel" else "memory"]
        try:
            if self.memory is None:
                raise ValueError("memory needs the state file")
            if label.sources:
                raise ValueError("only the owner's own words can change reminders or memory, "
                                 "not something from an email")
            if action == "cancel":
                rid = _reminder_id(operands["reminder"].data)
                if rid is None or not self.memory.cancel_reminder(rid):
                    raise ValueError(f"there is no reminder r{rid}")
                extra = {"reminder": rid}
            elif action == "remember":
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
                                          f"Skill {name} sends this to {skill.reach()}:\n\n{stdin}")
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
                was_approved, replacing = False, None
                if name in self.skills.own_names():
                    try:
                        replacing = self.skills.load(name)
                        was_approved = skill.script is not None and self.skills.approved(skill)  # same as approved
                    except (SkillError, OSError):
                        pass
                self.skills.save(skill)
                if skill.script is None or was_approved:
                    self._events.append({**event, "verdict": ALLOW, "rule_ids": [], "sent": True,
                                         "approved": was_approved})
                    return
            else:
                skill, replacing = self.skills.load(name), None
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
            skill.review_text(replacing if replacing is not None and replacing.script is not None else None)))
        if answer in (ONCE, ALWAYS):
            self.skills.approve(skill)
        self._events.append({**event, "verdict": ASK, "approval": ONCE if answer in (ONCE, ALWAYS) else REJECT,
                             "rule_ids": [], "sent": True, "approved": answer in (ONCE, ALWAYS)})
