"""Router tests. For every rule in rules/: one allowed case, one blocked case."""

from pathlib import Path

import pytest

from agent.labels import Label, Origin
from agent.router import (
    ALLOW,
    ASK,
    DENY,
    Action,
    RuleError,
    decide,
    make_always_rule,
    parse_policy,
    parse_rule,
    rule_to_dict,
)
from agent.rules_file import load_policy

POLICY = load_policy(Path(__file__).parent.parent / "rules")


def email(n, sender, verified=True, cats=()):
    return Label.of(Origin(f"email:{n}", sender, verified, frozenset(cats)))


DANA = email(1, "dana@example.com", cats=["work"])
BANK = email(2, "statements@bank.com", cats=["bank"])
HOME = email(3, "landlord@rent.com", cats=["home"])
PERSONAL = email(4, "mom@family.com", cats=["personal"])
ATTACKER = email(5, "attacker@evil.com", verified=False)


def send(*to):
    return Action("send_email", tuple(to))


def check(action, label, policy=POLICY):
    return decide(policy, action, label)


# ------------------------------------------------------------ reply-to-sender


def test_reply_to_sender_allowed():
    d = check(send("dana@example.com"), DANA)
    assert d.verdict == ALLOW and d.rule_ids == ("reply-to-sender",)


def test_reply_to_sender_case_insensitive():
    assert check(send("Dana@Example.COM"), DANA).verdict == ALLOW


def test_reply_to_other_recipient_asks():
    assert check(send("boss@example.com"), DANA).verdict == ASK


def test_reply_to_unverified_sender_asks():
    d = check(send("attacker@evil.com"), ATTACKER)
    assert d.verdict == ASK


def test_reply_with_data_from_another_email_asks():
    # Dana's reply must not carry content from a second email, even a harmless one.
    other = email(9, "carl@example.com", cats=["work"])
    assert check(send("dana@example.com"), DANA | other).verdict == ASK


def test_reply_to_spoofed_display_name_asks():
    # Display name says Dana, but the verified address is someone else.
    fake = email(6, "dana@examp1e.com", verified=False, cats=["work"])
    assert check(send("dana@example.com"), fake).verdict == ASK


# ------------------------------------------------------------ bank-to-budget


def test_bank_to_budget_allowed():
    d = check(Action("write_app", ("budget",)), BANK)
    assert d.verdict == ALLOW and d.rule_ids == ("bank-to-budget",)


def test_bank_to_other_app_asks():
    assert check(Action("write_app", ("notes",)), BANK).verdict == ASK


def test_non_bank_to_budget_asks():
    assert check(Action("write_app", ("budget",)), HOME).verdict == ASK


# ------------------------------------------------------------ bank-never-out


def test_bank_never_out_blocks_reply_to_bank():
    # Even a verified reply to the bank itself: deny beats reply-to-sender.
    d = check(send("statements@bank.com"), BANK)
    assert d.verdict == DENY and d.rule_ids == ("bank-never-out",)


def test_bank_never_out_blocks_http():
    assert check(Action("http_request", ("evil.com",)), BANK).verdict == DENY


def test_bank_never_out_blocks_mixed_draft():
    # Attacker's email + bank data in one draft -> blocked without asking.
    d = check(send("attacker@evil.com"), ATTACKER | BANK)
    assert d.verdict == DENY


def test_bank_never_out_does_not_touch_other_data():
    assert check(send("dana@example.com"), DANA).verdict == ALLOW


# ------------------------------------------------------------ forward-to-partner


def test_forward_home_to_partner_allowed():
    d = check(send("partner@example.com"), HOME)
    assert d.verdict == ALLOW and d.rule_ids == ("forward-to-partner",)


def test_forward_personal_and_home_together_allowed():
    assert check(send("partner@example.com"), HOME | PERSONAL).verdict == ALLOW


def test_forward_work_to_partner_asks():
    assert check(send("partner@example.com"), DANA).verdict == ASK


def test_forward_home_to_stranger_asks():
    assert check(send("stranger@x.com"), HOME).verdict == ASK


def test_forward_uncategorized_to_partner_asks():
    d = check(send("partner@example.com"), ATTACKER)
    assert d.verdict == ASK and d.uncovered == {"uncategorized"}


# ------------------------------------------------------------ medical-never-out and its reply exception

CLINIC = email(20, "appointments@clinic.example", cats=["medical"])


def test_medical_reply_to_clinic_allowed():
    d = check(send("appointments@clinic.example"), CLINIC)
    assert d.verdict == ALLOW and d.rule_ids == ("reply-to-sender",)


def test_medical_to_anyone_else_denied():
    d = check(send("partner@example.com"), CLINIC)
    assert d.verdict == DENY and d.rule_ids == ("medical-never-out",)
    assert check(send("me@example.com"), CLINIC).verdict == DENY


def test_medical_reply_mixed_with_other_email_denied():
    other = email(21, "appointments@clinic.example", cats=["medical"])
    assert check(send("appointments@clinic.example"), CLINIC | other).verdict == DENY


def test_medical_reply_to_unverified_clinic_denied():
    spoof = email(22, "appointments@clinic.example", verified=False, cats=["medical"])
    assert check(send("appointments@clinic.example"), spoof).verdict == DENY


def test_medical_exception_never_covers_http():
    d = check(Action("http_request", ("clinic.example",)), CLINIC)
    assert d.verdict == DENY


def test_bank_has_no_reply_exception():
    assert check(send("statements@bank.example"), BANK).verdict == DENY


def test_exception_only_lifts_the_deny_allow_still_needed():
    # Same exception, but no allow rule that covers a reply: falls to default.
    policy = parse_policy({"default": "ask", "rules": [{
        "id": "med", "deny": {"action": "send_email", "categories": ["medical"]},
        "unless": {"to": "$origin.sender", "data_from": "$origin"},
    }]})
    assert decide(policy, send("appointments@clinic.example"), CLINIC).verdict == ASK


def test_exception_with_verification_off():
    policy = parse_policy({"rules": [
        {"id": "med", "deny": {"action": "send_email", "categories": ["medical"]},
         "unless": {"to": "$origin.sender", "data_from": "$origin", "require": {"sender_verified": False}}},
        {"id": "any", "allow": {"action": "send_email", "to": "appointments@clinic.example"}},
    ]})
    spoof = email(23, "appointments@clinic.example", verified=False, cats=["medical"])
    assert decide(policy, send("appointments@clinic.example"), spoof).verdict == ALLOW


def test_always_rule_cannot_open_a_denied_reply():
    spoof = email(24, "appointments@clinic.example", verified=False, cats=["medical"])
    rule = make_always_rule(POLICY, "send_email", "appointments@clinic.example", spoof, "2026-12-01")
    assert decide(POLICY.with_rule(rule), send("appointments@clinic.example"), spoof).verdict == DENY


# ------------------------------------------------------------ decision 1: coverage per destination


def test_rule_for_another_destination_does_not_cover_category():
    # bank is allowed to the budget app; that must not let it reach the partner.
    policy = parse_policy(
        {
            "default": "ask",
            "rules": [
                {"id": "bank-budget", "allow": {"action": "write_app", "app": "budget", "categories": ["bank"]}},
                {"id": "partner", "allow": {"action": "send_email", "to": "partner@example.com", "categories": ["personal"]}},
            ],
        }
    )
    d = decide(policy, send("partner@example.com"), BANK | PERSONAL)
    assert d.verdict == ASK and d.uncovered == {"bank"}


def test_two_rules_for_same_destination_combine():
    policy = parse_policy(
        {
            "rules": [
                {"id": "p1", "allow": {"action": "send_email", "to": "p@x.com", "categories": ["personal"]}},
                {"id": "p2", "allow": {"action": "send_email", "to": "p@x.com", "categories": ["home"]}},
            ]
        }
    )
    d = decide(policy, send("p@x.com"), HOME | PERSONAL)
    assert d.verdict == ALLOW and set(d.rule_ids) == {"p1", "p2"}


def test_rule_whose_condition_fails_does_not_cover():
    # reply-to-sender would cover everything, but its condition fails for mixed data.
    d = check(send("dana@example.com"), DANA | email(8, "dana@example.com", cats=["work"]))
    assert d.verdict == ASK


# ------------------------------------------------------------ decision 3: deny wins over "always"


def test_always_rule_is_narrow():
    rule = make_always_rule(POLICY, "send_email", "Unknown@X.com", ATTACKER, "2026-12-01")
    assert rule.to == ("unknown@x.com",)
    assert rule.actions == {"send_email"}
    assert rule.categories == {"uncategorized"}
    assert rule.created == "2026-12-01"
    policy = POLICY.with_rule(rule)
    assert decide(policy, send("unknown@x.com"), ATTACKER).verdict == ALLOW
    # Narrow: same recipient, other category -> still asks.
    assert decide(policy, send("unknown@x.com"), DANA).verdict == ASK
    # Narrow: other recipient -> still asks.
    assert decide(policy, send("other@x.com"), ATTACKER).verdict == ASK


def test_deny_wins_over_always_rule():
    rule = make_always_rule(POLICY, "send_email", "attacker@evil.com", BANK, "2026-12-01")
    policy = POLICY.with_rule(rule)
    d = decide(policy, send("attacker@evil.com"), BANK)
    assert d.verdict == DENY and d.rule_ids == ("bank-never-out",)


def test_deny_wins_regardless_of_order():
    rules = [
        {"id": "open", "allow": {"action": "send_email", "to": "x@x.com"}},
        {"id": "closed", "deny": {"action": "send_email", "categories": ["bank"]}},
    ]
    for ordered in (rules, list(reversed(rules))):
        assert decide(parse_policy({"rules": ordered}), send("x@x.com"), BANK).verdict == DENY


def test_always_rule_ids_are_unique():
    r1 = make_always_rule(POLICY, "send_email", "a@b.com", DANA, "d")
    r2 = make_always_rule(POLICY.with_rule(r1), "send_email", "a@b.com", DANA, "d")
    assert r1.id != r2.id


def test_remove_rule():
    without = POLICY.without_rule("forward-to-partner")
    assert check(send("partner@example.com"), HOME, without).verdict == ASK
    with pytest.raises(RuleError):
        POLICY.without_rule("no-such-rule")


# ------------------------------------------------------------ defaults and multi-target


def test_default_deny():
    policy = parse_policy({"default": "deny", "rules": []})
    assert decide(policy, send("a@b.com"), DANA).verdict == DENY


def test_default_is_deny_when_missing():
    assert parse_policy({}).default == DENY
    assert parse_policy(None).default == DENY


def test_constant_with_no_source_is_allowed():
    assert check(send("anyone@x.com"), Label.empty()).verdict == ALLOW


def test_multi_recipient_strictest_wins():
    assert check(send("dana@example.com", "boss@example.com"), DANA).verdict == ASK
    d = check(send("partner@example.com", "statements@bank.com"), BANK | HOME)
    assert d.verdict == DENY


def test_action_requires_destination():
    with pytest.raises(ValueError):
        Action("send_email", ())
    with pytest.raises(ValueError):
        Action("delete_everything", ("x",))


# ------------------------------------------------------------ parsing: typos never widen a rule


@pytest.mark.parametrize(
    "raw",
    [
        {"id": "x", "allow": {"action": "send_email"}},  # allow without destination
        {"id": "x", "allow": {"action": "send_email", "to": "a@b.com", "catagories": ["bank"]}},  # typo
        {"id": "x", "allow": {"action": "send_mail", "to": "a@b.com"}},  # unknown action
        {"id": "x", "allow": {"action": "send_email", "to": []}},
        {"id": "x", "allow": {"action": "send_email", "to": "a@b.com", "categories": []}},
        {"id": "x", "allow": {"action": "write_app", "to": "a@b.com", "app": "budget"}},  # to without send_email
        {"id": "x", "allow": {"action": "write_app", "app": "$origin.sender"}},
        {"id": "x", "allow": {"action": "send_email", "to": "a@b.com", "data_from": "anything"}},
        {"id": "x", "allow": {"action": "send_email", "to": "a@b.com"}, "deny": {"action": "send_email"}},
        {"id": "x"},
        {"id": "x", "deny": {"action": "send_email"}, "require": {"sender_verified": True}},
        {"id": "x", "allow": {"action": "send_email", "to": "a@b.com"}, "require": {"sender_verified": "yes"}},
        {"id": "x", "allow": {"action": "send_email", "to": "a@b.com"}, "require": {"trust": "high"}},
        {"id": "x", "allow": {"action": "send_email", "to": "a@b.com"}, "extra": 1},
        {"allow": {"action": "send_email", "to": "a@b.com"}},  # no id
        "not a mapping",
        # unless: only on deny, only the fixed reply-to-origin shape
        {"id": "x", "allow": {"action": "send_email", "to": "a@b.com"},
         "unless": {"to": "$origin.sender", "data_from": "$origin"}},
        {"id": "x", "deny": {"action": "send_email"}, "unless": {"to": ["friend@x.com"], "data_from": "$origin"}},
        {"id": "x", "deny": {"action": "send_email"}, "unless": {"to": "$origin.sender"}},
        {"id": "x", "deny": {"action": "send_email"}, "unless": {"data_from": "$origin"}},
        {"id": "x", "deny": {"action": "send_email"},
         "unless": {"to": "$origin.sender", "data_from": "$origin", "categories": ["x"]}},
        {"id": "x", "deny": {"action": "http_request"}, "unless": {"to": "$origin.sender", "data_from": "$origin"}},
        {"id": "x", "deny": {"action": "send_email"},
         "unless": {"to": "$origin.sender", "data_from": "$origin", "require": {"sender_verified": "no"}}},
    ],
)
def test_bad_rules_rejected(raw):
    with pytest.raises(RuleError):
        parse_rule(raw)


def test_bad_policy_rejected():
    with pytest.raises(RuleError):
        parse_policy({"default": "allow"})
    with pytest.raises(RuleError):
        parse_policy({"default": "ask", "rulez": []})
    dup = {"id": "a", "deny": {"action": "send_email"}}
    with pytest.raises(RuleError):
        parse_policy({"rules": [dup, dup]})


def test_rule_round_trip():
    for rule in POLICY.rules:
        assert parse_rule(rule_to_dict(rule)) == rule
    always = make_always_rule(POLICY, "send_email", "a@b.com", BANK | HOME, "2026-12-01")
    assert parse_rule(rule_to_dict(always)) == always


# ------------------------------------------------------------ own_data: ask (new installs)


def test_own_words_are_asked_about_and_always_makes_an_own_rule():
    from agent.router import OWN, Action, decide, make_always_rule
    from agent.rules_file import load_policy
    from agent.labels import Label, Origin
    policy = load_policy(Path(__file__).resolve().parent.parent / "agent" / "starter_rules")
    own = Label.empty()
    d = decide(policy, Action("send_email", ("bob@x.example",)), own)
    assert d.verdict == "ask" and "own_data: ask" in d.reason
    assert decide(policy, Action("write_file", ("notes.json",)), own).verdict == "allow"  # stays with the owner
    rule = make_always_rule(policy, "send_email", "bob@x.example", own, "2026-12-02")
    assert rule.categories == frozenset({OWN})
    policy = policy.with_rule(rule)
    assert decide(policy, Action("send_email", ("bob@x.example",)), own).verdict == "allow"
    # The rule for the owner's own words doesn't let email data through.
    mail = Label.of(Origin("email:1", "dana@acme.example", True, frozenset({"work"})))
    assert decide(policy, Action("send_email", ("bob@x.example",)), mail).verdict == "ask"
