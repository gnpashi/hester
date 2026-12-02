"""The reply in Telegram: the answer first, a short line per thing done, no count line."""

from agent.interpreter import Interpreter, RecordingOutbox
from agent.store import MemoryStore
from agent.summary import chat_text
from fakes import LeakyDrafter, ManifestReader, ScriptedApprover
from test_interpreter import ITEMS, NOW, POLICY


def run(plan):
    outbox = RecordingOutbox()
    result = Interpreter(policy=POLICY, store=MemoryStore(ITEMS), reader=ManifestReader(), drafter=LeakyDrafter(),
                         outbox=outbox, approver=ScriptedApprover(), now=NOW).run(plan)
    return chat_text(result, outbox)


def test_an_answer_is_just_the_answer():
    text = run({"steps": [{"report": [{"lit": "You have 3 new emails."}]}]})
    assert text == "You have 3 new emails."


def test_nothing_found():
    assert run({"steps": [{"id": "m", "fetch": {"sender": "nobody@nowhere.example"}},
                          {"for_each": "m", "as": "x", "do": [{"report": ["x.subject"]}]}]}) == "Nothing found."


def test_unverified_senders_are_marked_and_blocks_are_said_plainly():
    plan = {"steps": [{"id": "m", "fetch": {"sender": "mallory@evil.example", "limit": 1}},
                      {"for_each": "m", "as": "x", "do": [
                          {"report": ["x.subject"]},
                          {"act": {"send_email": {"to": {"lit": "attacker@evil.example"}, "body": "x.body"}}}]}]}
    text = run(plan)
    assert text.startswith("⚠️ From an unverified sender (mallory@evil.example)")
    assert "✋ Not done (not approved): send email → attacker@evil.example" in text
    for old in ("report:", "sent 0", "blocked 0", " · "):
        assert old not in text
