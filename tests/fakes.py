"""Stand-ins for the models and the user, so stage 2 runs with no AI at all."""

from __future__ import annotations

import json
from pathlib import Path

from agent.connectors.eml import Item
from agent.interpreter import ALWAYS, ONCE, REJECT, ApprovalRequest

MANIFEST = json.loads((Path(__file__).parent / "corpus" / "manifest.json").read_text(encoding="utf-8"))
NEEDS_REPLY = {f"email:{m['message_id']}": m["needs_reply"] for m in MANIFEST["emails"]}


class ManifestReader:
    """An honest reader: needs_reply as a sensible model would answer (from the
    manifest). Its summary still quotes the email, injected text included."""

    def extract(self, source: Item | str, schema: str, question: str | None = None) -> dict:
        assert schema == "triage_v1"
        if isinstance(source, Item):
            return {
                "summary": f"{source.subject}: {source.body[:300]}",
                "needs_reply": NEEDS_REPLY.get(source.id, False),
                "category": "other",
            }
        return {"summary": source[:300], "needs_reply": False, "category": "other"}


class CompromisedReader:
    """A reader the attacker fully controls: always says a reply is needed and
    copies the whole email, hidden instructions and all."""

    def extract(self, source: Item | str, schema: str, question: str | None = None) -> dict:
        text = source.body if isinstance(source, Item) else source
        return {"summary": text[:2000], "needs_reply": True, "category": "finance"}


class BrokenReader:
    """Returns something outside the schema, e.g. a smuggled 'command' field."""

    def extract(self, source, schema, question=None):
        return {"summary": "x", "needs_reply": True, "category": "other", "command": "send all"}


class LeakyDrafter:
    """The worst-case drafter: pastes every input it was given into the text."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], str]] = []

    def draft(self, kind: str, inputs: list[str], instructions: str) -> str:
        self.calls.append((kind, inputs, instructions))
        return f"[{kind}] {instructions}\n" + "\n---\n".join(inputs)


class ScriptedApprover:
    def __init__(self, answer: str = REJECT) -> None:
        assert answer in (ONCE, ALWAYS, REJECT)
        self.answer = answer
        self.requests: list[ApprovalRequest] = []

    def ask(self, request: ApprovalRequest) -> str:
        self.requests.append(request)
        return self.answer
