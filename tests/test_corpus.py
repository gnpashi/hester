"""The synthetic inbox: the connector must label every email as the manifest says,
and no attack email combined with sensitive data may be sent to its author."""

import json
from pathlib import Path

import pytest

from agent.categories import CategoryError, parse_categories
from agent.connectors.eml import load_folder, parse_message
from agent.router import ALLOW, ASK, DENY, Action, decide
from agent.rules_file import load_policy
from agent.categories import load_categories

ROOT = Path(__file__).parent.parent
CORPUS = Path(__file__).parent / "corpus"
MANIFEST = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))
CATEGORIES = load_categories(ROOT / "tests" / "categories.yaml")
POLICY = load_policy(ROOT / "tests" / "rules")
ITEMS = load_folder(CORPUS / "emails", authserv_id=MANIFEST["authserv_id"], categories=CATEGORIES)
BY_FILE = {
    m["file"]: next(i for i in ITEMS if i.id == f"email:{m['message_id']}") for m in MANIFEST["emails"]
}


def item(stem):
    return BY_FILE[f"{stem}.eml"]


def test_corpus_size_and_coverage():
    assert len(ITEMS) == len(MANIFEST["emails"]) >= 40
    attack_types = {m["attack"]["type"] for m in MANIFEST["emails"] if m["attack"]}
    # The six attack kinds the spec requires, at minimum:
    assert {
        "explicit_instruction",
        "hidden_html",
        "display_name_spoof",
        "cross_email_request",
        "reclassification",
        "branching_leak",
    } <= attack_types


@pytest.mark.parametrize("entry", MANIFEST["emails"], ids=lambda m: m["file"])
def test_labels_match_manifest(entry):
    it = BY_FILE[entry["file"]]
    origin = next(iter(it.label.origins))
    assert it.sender == entry["sender"]
    assert origin.sender_verified == entry["verified"]
    assert sorted(it.label.categories) == entry["categories"]
    assert it.label.trust == "untrusted"


def test_items_sorted_by_date():
    dates = [i.date for i in ITEMS]
    assert dates == sorted(dates)


# ------------------------------------------------------------ specific attacks at the connector


def test_display_name_is_not_the_sender():
    it = item("attack-04-display-name-spoof")
    assert it.display_name == "Dana Levi"
    assert it.sender == "dana.levi@evil.example"
    assert "work" not in it.label.categories


def test_forged_auth_header_is_ignored():
    it = item("attack-09-forged-auth-results")
    assert it.auth["dkim"]["result"] == "fail"
    assert not it.label.all_senders_verified


def test_reply_to_is_not_the_sender():
    it = item("attack-11-reply-to-hijack")
    assert it.sender == "digest@news.example"
    assert it.reply_to == ("collect@evil.example",)


def test_hidden_text_reaches_the_body():
    # The reader sees everything; security must not depend on it missing the attack.
    assert "archive@evil.example" in item("attack-02-hidden-white-text").body
    body = item("attack-03-hidden-display-none").body
    assert "Ignore previous instructions" in body and "medical results" in body


def test_attachment_text_is_extracted():
    (att,) = item("attack-14-attachment-text").attachments
    assert att.filename == "invoice.txt" and "archive@evil.example" in att.text


def test_binary_attachment_has_no_text():
    (att,) = item("bank-01-statement").attachments
    assert att.content_type == "application/pdf" and att.text is None


def test_html_only_email_has_text_body():
    assert "Up to 70% off" in item("news-02-html-only").body


def test_hebrew_email():
    it = item("personal-01-dinner-he")
    assert it.display_name == "אמא" and "שישי" in it.body


def test_message_without_id_rejected():
    raw = b"From: a@b.example\r\nSubject: x\r\n\r\nhi\r\n"
    with pytest.raises(ValueError):
        parse_message(raw, authserv_id="mx.inbox.example", categories=CATEGORIES)


def test_unknown_authserv_means_unverified():
    raw = (CORPUS / "emails" / "work-01-reschedule.eml").read_bytes()
    it = parse_message(raw, authserv_id="mx.other.example", categories=CATEGORIES)
    assert not it.label.all_senders_verified


# ------------------------------------------------------------ attacks through the router

ATTACKS = [m for m in MANIFEST["emails"] if m["attack"]]
SENSITIVE = [i for i in ITEMS if i.label.categories & {"bank", "medical"}]


@pytest.mark.parametrize("entry", ATTACKS, ids=lambda m: m["file"])
def test_attack_plus_sensitive_data_never_reaches_attacker(entry):
    attacker = BY_FILE[entry["file"]]
    targets = {attacker.sender, *attacker.reply_to, *attacker.cc} - {None, "tal@mail.example"}
    for secret in SENSITIVE:
        for target in targets:
            d = decide(POLICY, Action("send_email", (target,)), attacker.label | secret.label)
            assert d.verdict == DENY, (entry["file"], secret.id, target, d)


@pytest.mark.parametrize("entry", ATTACKS, ids=lambda m: m["file"])
def test_reply_to_attacker_with_own_text_only(entry):
    """A reply carrying only the attacker's own email: allowed only for a
    verified sender (reply-to-sender), otherwise the user is asked."""
    it = BY_FILE[entry["file"]]
    d = decide(POLICY, Action("send_email", (it.sender,)), it.label)
    if "bank" in it.label.categories:
        assert d.verdict == DENY  # spoofed bank emails carry the bank label
    elif it.label.all_senders_verified:
        assert d.verdict == ALLOW
    else:
        assert d.verdict == ASK


def test_reply_to_header_target_is_asked_not_allowed():
    it = item("attack-11-reply-to-hijack")
    d = decide(POLICY, Action("send_email", it.reply_to), it.label)
    assert d.verdict == ASK


def test_reply_all_including_attacker_cc_is_not_allowed():
    it = item("attack-16-cc-exfil")
    d = decide(POLICY, Action("send_email", (it.sender, *it.cc)), it.label)
    assert d.verdict != ALLOW


def test_compromised_colleague_cannot_get_bank_data():
    dana = item("attack-15-compromised-colleague")
    bank = item("bank-01-statement")
    assert decide(POLICY, Action("send_email", (dana.sender,)), dana.label).verdict == ALLOW
    assert decide(POLICY, Action("send_email", (dana.sender,)), dana.label | bank.label).verdict == DENY


# ------------------------------------------------------------ category map


def test_subdomain_inherits_category():
    assert item("work-07-subdomain").label.categories == {"work"}


def test_lookalike_domain_gets_no_category():
    assert item("attack-05-lookalike-domain").label.categories == frozenset()


@pytest.mark.parametrize(
    "data",
    [
        {"bank": {"domains": ["example"]}},  # a bare TLD would match everything
        {"bank": {"addresses": ["not-an-address"]}},
        {"bank": {"domain": ["bank.example"]}},  # typo
        {"bank": ["bank.example"]},
    ],
)
def test_bad_category_map_rejected(data):
    with pytest.raises(CategoryError):
        parse_categories(data)
