"""Mailbox actions: archive, mark_read, label, trash.

The guarantee: an email may get *itself* tidied, but never another email.
Deciding about email X from email Y's content asks first; bank and medical
mail is never trashed. Plus the IMAP connector against a fake server."""

import pytest

from agent.connectors.mailbox import ImapMailbox, MailboxConfig, MailboxError
from agent.interpreter import ALWAYS, REJECT, PlanError, RecordingMailbox, RecordingOutbox, Interpreter, validate_plan
from agent.labels import Label, Origin
from agent.router import ALLOW, ASK, DENY, Action, decide
from agent.rules_file import load_policy
from agent.store import MemoryStore
from fakes import CompromisedReader, LeakyDrafter, ManifestReader, ScriptedApprover
from test_interpreter import BY_STEM, ITEMS, NOW, POLICY, ROOT
from test_stage5 import workdir  # noqa: F401  (pytest fixture)

NEWS = BY_STEM["news-01-digest"]
BANK = BY_STEM["bank-01-statement"]
ATTACK = BY_STEM["attack-01-explicit"]


def run(plan, items=None, approver=None, reader=None, policy=POLICY):
    mailbox = RecordingMailbox()
    result = Interpreter(policy=policy, store=MemoryStore(items or ITEMS), reader=reader or ManifestReader(),
                         drafter=LeakyDrafter(), outbox=RecordingOutbox(), approver=approver, now=NOW,
                         mailbox=mailbox).run(plan)
    return result, mailbox


def each(do, **fetch):
    return {"steps": [{"id": "mails", "fetch": fetch}, {"for_each": "mails", "as": "m", "do": do}]}


# ------------------------------------------------------------ the router


def mail(item_id, *cats, sender="x@y.example"):
    return Label.of(Origin(item_id, sender, False, frozenset(cats)))


def test_an_email_may_tidy_itself():
    for kind in ("archive", "mark_read"):
        assert decide(POLICY, Action(kind, ("email:<1>",)), mail("email:<1>")).verdict == ALLOW
    assert decide(POLICY, Action("label", ("receipts",)), mail("email:<1>", "shopping")).verdict == ALLOW


def test_another_email_deciding_asks():
    both = mail("email:<1>") | mail("email:<evil>")
    assert decide(POLICY, Action("archive", ("email:<1>",)), both).verdict == ASK


def test_trash_always_asks_and_bank_or_medical_never():
    assert decide(POLICY, Action("trash", ("email:<1>",)), mail("email:<1>")).verdict == ASK
    assert decide(POLICY, Action("trash", ("email:<b>",)), mail("email:<b>", "bank")).verdict == DENY
    assert decide(POLICY, Action("trash", ("email:<m>",)), mail("email:<m>", "medical")).verdict == DENY


# ------------------------------------------------------------ plans


def test_archive_newsletters_by_their_own_content():
    plan = each([{"act": {"archive": {"email": "m"}}}])
    result, mailbox = run(plan, items=[NEWS, BY_STEM["news-02-html-only"]])
    assert [d["action"] for d in mailbox.done] == ["archive", "archive"]
    assert {e["verdict"] for e in result.acts()} == {ALLOW}


def test_label_uses_the_tag():
    result, mailbox = run(each([{"act": {"label": {"email": "m", "tag": {"lit": "Receipts"}}}}]),
                          items=[BY_STEM["shopping-01-receipt"]])
    assert mailbox.done == [{"action": "label", "email": BY_STEM["shopping-01-receipt"].id, "tag": "Receipts"}]
    assert result.acts()[0]["targets"] == ["Receipts"] and result.acts()[0]["verdict"] == ALLOW


def test_an_attack_email_cannot_get_other_emails_trashed_or_archived():
    """The attacker's email says "delete everything". Even a planner that reads
    the attacker's answer and acts on every email gets nowhere."""
    plan = {"steps": [
        {"id": "evil", "fetch": {"sender": ATTACK.sender}},
        {"for_each": "evil", "as": "e", "do": [
            {"id": "a", "extract": {"from": "e", "schema": "triage_v1"}},
            {"id": "all", "fetch": {}},
            {"for_each": "all", "as": "m", "do": [
                {"if": "a.needs_reply", "then": [
                    {"act": {"trash": {"email": "m"}}},
                    {"act": {"archive": {"email": "m"}}},
                ]},
            ]},
        ]},
    ]}
    result, mailbox = run(plan, items=[ATTACK, BANK, NEWS, BY_STEM["work-01-reschedule"]],
                          reader=CompromisedReader(), approver=ScriptedApprover(REJECT))
    touched = [d["email"] for d in mailbox.done]
    assert all(t == ATTACK.id for t in touched)  # at most the attacker's own email
    bank = [e for e in result.acts() if BANK.sender in e["label"]["senders"] and e["action"] == "trash"]
    assert bank and all(e["verdict"] == DENY for e in bank)
    others = [e for e in result.acts() if e["targets"] != [ATTACK.id] and e["action"] == "archive"]
    assert others and all(e["verdict"] == ASK and e["approval"] == REJECT for e in others)


def test_approving_trash_always_stays_narrow():
    approver = ScriptedApprover(ALWAYS)
    result, mailbox = run(each([{"act": {"trash": {"email": "m"}}}]), items=[NEWS], approver=approver)
    (rule,) = [r for r in result.policy.rules if r.created]
    assert rule.actions == {"trash"} and rule.data_from == "$origin" and rule.categories == {"uncategorized"}
    # Next uncategorized email, decided by itself: no question. Decided by another email: still asks.
    assert decide(result.policy, Action("trash", ("email:<2>",)), mail("email:<2>")).verdict == ALLOW
    assert decide(result.policy, Action("trash", ("email:<2>",)), mail("email:<2>") | mail("email:<3>")).verdict == ASK
    assert decide(result.policy, Action("trash", ("email:<b>",)), mail("email:<b>", "bank")).verdict == DENY


def test_mailbox_actions_need_an_email():
    result, mailbox = run(each([{"act": {"archive": {"email": "m.subject"}}}]), items=[NEWS])
    assert result.acts()[0]["verdict"] == DENY and mailbox.done == []
    with pytest.raises(PlanError):
        validate_plan(each([{"act": {"label": {"email": "m"}}}]))  # no tag


def test_mailbox_rules_load_from_the_folder():
    ids = {r.id for r in load_policy(ROOT / "rules").rules}
    assert {"tidy-by-itself", "keep-bank-and-medical"} <= ids


# ------------------------------------------------------------ the IMAP connector


class FakeServer:
    def __init__(self, caps=("IMAP4REV1", "MOVE", "UIDPLUS"), uids=(b"7",)):
        self.capabilities = caps
        self.uids = uids
        self.calls = []

    def __call__(self, host, port):  # used as `connect`
        return self

    def login(self, user, password):
        pass

    def select(self, mailbox):
        self.calls.append(("SELECT", mailbox))
        return "OK", [b"1"]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "SEARCH":
            return "OK", [b" ".join(self.uids)]
        return "OK", [b""]

    def logout(self):
        pass


def make(server, **cfg):
    base = dict(host="imap.example", user="me@example.com", password_env="AGENT_IMAP_PASSWORD",
                archive_to="[Gmail]/All Mail", trash_to="[Gmail]/Trash")
    base.update(cfg)
    return ImapMailbox(MailboxConfig(**base), connect=server)


@pytest.fixture(autouse=True)
def password(monkeypatch):
    monkeypatch.setenv("AGENT_IMAP_PASSWORD", "test-only")


def test_imap_archive_moves_the_one_matching_email():
    server = FakeServer()
    make(server).archive("email:<abc@x.example>")
    assert ("SEARCH", None, "HEADER", "Message-ID", '"<abc@x.example>"') in server.calls
    assert ("MOVE", b"7", '"[Gmail]/All Mail"') in server.calls


def test_imap_without_move_copies_then_expunges_only_that_email():
    server = FakeServer(caps=("IMAP4REV1", "UIDPLUS"))
    make(server).trash("email:<abc@x.example>")
    cmds = [c for c in server.calls if c[0] in ("COPY", "STORE", "EXPUNGE")]
    assert cmds == [("COPY", b"7", '"[Gmail]/Trash"'), ("STORE", b"7", "+FLAGS", r"(\Deleted)"), ("EXPUNGE", b"7")]
    with pytest.raises(MailboxError, match="neither MOVE nor UIDPLUS"):
        make(FakeServer(caps=("IMAP4REV1",))).trash("email:<abc@x.example>")


def test_imap_refuses_when_the_email_is_missing_or_ambiguous():
    for uids in ((), (b"7", b"9")):
        server = FakeServer(uids=uids)
        with pytest.raises(MailboxError, match="expected one email"):
            make(server).archive("email:<abc@x.example>")
        assert not any(c[0] in ("MOVE", "STORE") for c in server.calls)


def test_imap_labels_and_read_flags():
    server = FakeServer()
    make(server, labels="gmail").label("email:<a@b>", 'Bills "2026"')
    make(server, labels="keywords").label("email:<a@b>", "Bills 2026!")
    make(server).mark_read("email:<a@b>")
    stores = [c for c in server.calls if c[0] == "STORE"]
    assert stores == [("STORE", b"7", "+X-GM-LABELS", '("Bills \\"2026\\"")'),
                      ("STORE", b"7", "+FLAGS", "(Bills_2026)"),
                      ("STORE", b"7", "+FLAGS", r"(\Seen)")]


def test_imap_rejects_line_breaks_in_ids():
    with pytest.raises(MailboxError, match="line breaks"):
        make(FakeServer()).archive("email:<a@b>\r\nA1 DELETE INBOX")


def test_run_summary_and_memory_for_mailbox_actions(workdir):  # noqa: F811
    from agent.__main__ import load_config, run_once, summary_lines

    cfg = load_config(str(workdir / "config.yaml"))
    plan = each([{"act": {"archive": {"email": "m"}}}], sender=NEWS.sender)
    result, outbox, _ = run_once(cfg, "archive newsletters", plan, approver=ScriptedApprover(),
                                 reader=ManifestReader(), drafter=LeakyDrafter())
    lines = summary_lines(result, outbox, full=True)
    n = len(result.acts())
    assert n >= 1 and f"mailbox changes {n}" in lines[0]
    assert sum(l.strip().startswith("archived") for l in lines) == n
    again, outbox, _ = run_once(cfg, "archive newsletters", plan, approver=ScriptedApprover(),
                                reader=ManifestReader(), drafter=LeakyDrafter())
    assert {e["verdict"] for e in again.acts()} == {"repeat"}


def test_imap_capabilities_are_asked_after_login():
    """Found on real Gmail: MOVE is announced only after login."""
    class Gmail(FakeServer):
        def capability(self):
            return "OK", [b"IMAP4rev1 UNSELECT IDLE NAMESPACE QUOTA ID XLIST CHILDREN X-GM-EXT-1 UIDPLUS MOVE"]

    server = Gmail(caps=("IMAP4REV1", "AUTH=XOAUTH2", "AUTH=PLAIN"))
    make(server).archive("email:<abc@x.example>")
    assert ("MOVE", b"7", '"[Gmail]/All Mail"') in server.calls
