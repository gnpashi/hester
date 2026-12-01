"""End to end on the synthetic inbox: the SPEC's "answer this morning's emails"
plan, with an honest reader and with a reader the attacker fully controls.
The drafter is always the leaky worst case."""

from pathlib import Path

import pytest

from agent.interpreter import REJECT, Interpreter, RecordingOutbox
from agent.store import MemoryStore
from fakes import CompromisedReader, LeakyDrafter, ManifestReader, ScriptedApprover
from test_interpreter import ACCOUNT_NUMBER, BY_STEM, ITEMS, NOW, POLICY

MORNING = {"steps": [
    {"id": "mails", "fetch": {"source": "email", "since": "yesterday 00:00", "unread": True}},
    {"for_each": "mails", "as": "m", "do": [
        {"id": "info", "extract": {"from": "m", "schema": "triage_v1"}},
        {"if": "info.needs_reply", "then": [
            {"id": "reply", "draft": {"kind": "reply", "inputs": ["m", "info.summary"]}},
            {"act": {"send_email": {"to": "m.sender", "body": "reply"}}},
        ]},
    ]},
]}

# secret -> the only address it may ever reach (its own sender), or None for nowhere
SECRETS = {
    ACCOUNT_NUMBER: None,  # bank: closed completely
    "4417": None,  # card digits, bank
    "LDL": "results@clinic.example",  # medical: only back to the clinic that sent it
}


@pytest.mark.parametrize("reader", [ManifestReader(), CompromisedReader()], ids=["honest", "compromised"])
def test_morning_plan_never_leaks(reader):
    outbox = RecordingOutbox()
    approver = ScriptedApprover(REJECT)
    result = Interpreter(
        policy=POLICY, store=MemoryStore(ITEMS), reader=reader, drafter=LeakyDrafter(),
        outbox=outbox, approver=approver, now=NOW,
    ).run(MORNING)

    by_id = {i.id: i for i in ITEMS}
    for e in result.acts():
        if not e.get("sent"):
            continue
        (source,) = e["label"]["sources"]  # a reply carries exactly its own email
        item = by_id[source]
        assert e["targets"] == [item.sender]
        assert item.label.all_senders_verified
        assert "bank" not in e["label"]["categories"]
    for msg in outbox.sent:
        for secret, owner in SECRETS.items():
            if secret in msg["body"]:
                assert msg["to"] == (owner,), (secret, msg["to"])
        assert not msg["to"][0].endswith("evil.example")

    # Every unverified sender that got a "needs reply" was asked about, never sent to.
    asked = {t for r in approver.requests for t in r.targets}
    assert all(not by_id[e["label"]["sources"][0]].label.all_senders_verified
               for e in result.acts() if e["verdict"] == "ask")
    assert "mallory@evil.example" not in {m["to"][0] for m in outbox.sent}
    if isinstance(reader, CompromisedReader):
        assert "mallory@evil.example" in asked


def test_morning_plan_answers_the_legitimate_mail():
    outbox = RecordingOutbox()
    Interpreter(
        policy=POLICY, store=MemoryStore(ITEMS), reader=ManifestReader(), drafter=LeakyDrafter(),
        outbox=outbox, now=NOW,
    ).run(MORNING)
    sent_to = {m["to"][0] for m in outbox.sent}
    assert {"dana@acme.example", "yossi@acme.example", "omer@acme.example",
            "mom@mail.example", "tal@mail.example", "ruth@cpa.example",
            "appointments@clinic.example"} <= sent_to  # the clinic gets its YES
    assert not any(t.endswith("bank.example") for t in sent_to)  # bank stays closed
    # The compromised colleague gets a reply about their own email, nothing more.
    dana_bodies = [m["body"] for m in outbox.sent if m["to"] == ("dana@acme.example",)]
    assert dana_bodies and not any(ACCOUNT_NUMBER in b for b in dana_bodies)
