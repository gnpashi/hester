"""Chat with Hester on Telegram, without breaking the split between the model
that reads mail and the model that plans actions.

What the planner gets from earlier in the conversation:
  - the owner's own earlier messages (the owner is trusted), and
  - a numbered list of the emails those requests were about, by sender address
    and date only (e1, e2, ...), plus which actions ran on each.
It never gets a subject, a body, a summary or a report: those are written by
whoever sent the email. The owner refers back ("reply to the second one") and
the planner writes {"fetch": {"refs": ["e2"]}}, which is swapped here for the
email's real id before the plan is checked and run.

The conversation lives only in the bot's memory: it is not written to disk,
it ends after IDLE_MINUTES of quiet, and "/new" starts over.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field

from .interpreter import PlanError

MAX_TURNS = 5
MAX_REFS_PER_TURN = 30  # a day's mail summary can name many; the one asked about next must be there
IDLE_MINUTES = 30
# Shown to the planner only if it looks like a plain address: anything else in
# a From header (quotes, spaces, words) could be text aimed at the model.
_PLAIN_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}")
_PLAIN_DATE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


@dataclass
class Turn:
    request: str
    refs: list[tuple[str, str]]  # (ref, email id)
    actions: dict[str, list[str]]  # email id -> actions that ran on it
    suggestion: str = ""  # what Hester offered in her answer (planner text, never mail): "yes" refers to it


@dataclass
class Conversation:
    clock: callable = time.monotonic
    turns: list[Turn] = field(default_factory=list)
    _meta: dict[str, tuple] = field(default_factory=dict)  # email id -> (sender, date)
    _next: int = 1
    _last: float = 0.0
    # Requests in one conversation may run at the same time (agent/bot.py).
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def reset(self) -> None:
        with self._lock:
            self.turns, self._meta, self._next = [], {}, 1

    def _expire(self) -> None:
        if self.turns and self.clock() - self._last > IDLE_MINUTES * 60:
            self.reset()

    # ------------------------------------------------------------ for the planner

    def context(self) -> str:
        """Earlier turns, as the planner may see them. Empty when there are none."""
        with self._lock:
            return self._context()

    def _context(self) -> str:
        self._expire()
        if not self.turns:
            return ""
        lines = ["Earlier in this conversation (the owner's own words; you still never see any email):"]
        for t in self.turns:
            lines.append(f"- Owner: {t.request}")
            for ref, eid in t.refs:
                sender, date = self._meta.get(eid, (None, None))
                who = sender if sender and _PLAIN_ADDRESS.fullmatch(sender) else "(address not shown)"
                when = date[:16] if date and _PLAIN_DATE.match(date) else "(no date)"
                done = t.actions.get(eid)
                lines.append(f"    {ref}: from {who}, {when}" + (f", then: {', '.join(done)}" if done else ""))
            if t.suggestion:
                lines.append(f"    You suggested: {t.suggestion}")
        lines.append('To work on those emails again, fetch them with {"refs": ["e1", ...]}. '
                     '"The second one" means the second email listed for the request it refers to.')
        return "\n".join(lines)

    def resolve(self, plan: dict) -> dict:
        """Swap every fetch's "refs" for the real email ids. The planner may not
        write "ids" itself: it can only point at emails this conversation named."""
        with self._lock:
            known = {ref: eid for t in self.turns for ref, eid in t.refs}

        def walk(steps):
            for step in steps if isinstance(steps, list) else []:
                if not isinstance(step, dict):
                    continue
                body = step.get("fetch")
                if isinstance(body, dict):
                    if "ids" in body:
                        raise PlanError('fetch takes "refs", not "ids"')
                    if "refs" in body:
                        refs = body.pop("refs")
                        if not isinstance(refs, list) or not refs or not all(isinstance(r, str) for r in refs):
                            raise PlanError('fetch "refs" must be a list like ["e1"]')
                        unknown = [r for r in refs if r not in known]
                        if unknown:
                            raise PlanError(f"unknown refs {unknown}; known: {sorted(known) or 'none'}")
                        body["ids"] = [known[r] for r in refs]
                for key in ("then", "else", "do"):
                    walk(step.get(key))
        walk(plan.get("steps") if isinstance(plan, dict) else None)
        return plan

    # ------------------------------------------------------------ after a run

    def record(self, request: str, result) -> None:
        """Remember this request and the emails it was about: the ones that
        reached a report or an action. If none did, every email fetched."""
        with self._lock:
            self._record(request, result)

    def _record(self, request: str, result) -> None:
        self._expire()
        seen = getattr(result, "seen", {}) or {}
        mentioned: set[str] = set()
        actions: dict[str, list[str]] = {}
        for r in result.reports:
            mentioned |= set(r["label"].get("sources", []))
        for e in result.acts():
            for src in e["label"].get("sources", []):
                mentioned.add(src)
                if e.get("sent"):
                    actions.setdefault(src, []).append(e["action"])
        ids = [i for i in seen if i in mentioned] or list(seen)
        refs = []
        for eid in ids[:MAX_REFS_PER_TURN]:
            self._meta[eid] = seen[eid]
            refs.append((f"e{self._next}", eid))
            self._next += 1
        suggestion = next((e["text"] for e in getattr(result, "events", []) if e.get("type") == "suggest"), "")
        self.turns.append(Turn(request, refs, actions, suggestion))
        self.turns = self.turns[-MAX_TURNS:]
        self._last = self.clock()


# ------------------------------------------------------------ small talk

SMALL_TALK = {
    "thanks": "You're welcome 🙂",
    "hello": "Hi 🙂",
    "help": None,  # the help text
    "new": "New conversation. I've forgotten what we talked about before.",
}
_WORDS = {
    "thanks": {"תודה", "תודה רבה", "תודה!", "thanks", "thank you", "thx", "סבבה", "מעולה", "אחלה", "👍", "🙏"},
    "hello": {"היי", "הי", "שלום", "hi", "hello", "hey", "/start"},
    "help": {"/help", "עזרה", "help", "מה אתה יודע לעשות", "מה את יודעת לעשות", "מה אפשר לעשות"},
    "new": {"/new", "שיחה חדשה", "חדש"},
}


def small_talk(text: str) -> str | None:
    """Which kind of small talk this is, or None if it is a real request.
    Small talk is answered with a fixed text: no model is called."""
    norm = re.sub(r"[\s?!.,]+$", "", text.strip().lower())
    for kind, words in _WORDS.items():
        if norm in words or text.strip().lower() in words:
            return kind
    return None
