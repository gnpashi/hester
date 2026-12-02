"""Rules split into a folder, and keeping them tidy: unused auto rules,
"approved 3 times" suggestions, merging, and unverified-sender warnings."""

from datetime import date
from pathlib import Path

import pytest

from agent.__main__ import main, unverified_note
from agent.approvals.telegram import question_text
from agent.interpreter import ApprovalRequest
from agent.labels import Label, Origin
from agent.log import read
from agent.router import ALLOW, ASK, DENY, Action, RuleError, decide, make_always_rule
from agent.rules_file import append_rule, load_policy, merge_rules, merge_suggestions
from agent.upkeep import always_suggestions, stale_rules
from test_stage5 import workdir  # noqa: F401  (pytest fixture)

ROOT = Path(__file__).parent.parent
TODAY = date(2026, 12, 1)


def label(*cats, sender="x@y.example", verified=False):
    return Label.of(Origin("email:1", sender, verified, frozenset(cats)))


def act(day, action, target, approval=None, rule_ids=(), cats=()):
    e = {"ts": f"{day}T09:00:00+02:00", "type": "act", "action": action, "targets": [target],
         "verdict": ASK if approval else ALLOW, "rule_ids": list(rule_ids), "label": {"categories": list(cats)}}
    if approval:
        e["approval"] = approval
    return e


# ------------------------------------------------------------ a folder of rule files


def test_folder_deny_in_one_file_beats_allow_in_another():
    policy = load_policy(ROOT / "rules")
    # anything-to-me (general.yaml) allows me; bank-never-out (finance.yaml) denies bank data.
    assert decide(policy, Action("send_email", ("me@example.com",)), label()).verdict == ALLOW
    assert decide(policy, Action("send_email", ("me@example.com",)), label("bank")).verdict == DENY


def test_folder_rejects_duplicate_ids_and_two_defaults(tmp_path):
    (tmp_path / "a.yaml").write_text("default: ask\nrules:\n  - id: r\n    allow: {action: send_email, to: [a@b.c]}\n")
    (tmp_path / "b.yaml").write_text("rules:\n  - id: r\n    allow: {action: send_email, to: [c@d.e]}\n")
    with pytest.raises(RuleError, match="in both a.yaml and b.yaml"):
        load_policy(tmp_path)
    (tmp_path / "b.yaml").write_text("default: deny\nrules: []\n")
    with pytest.raises(RuleError, match="already set in a.yaml"):
        load_policy(tmp_path)


def test_empty_folder_is_an_error(tmp_path):
    with pytest.raises(RuleError, match="no rule files"):
        load_policy(tmp_path)


# ------------------------------------------------------------ unused auto rules


def test_auto_rule_unused_30_days_is_suggested_for_removal():
    policy = load_policy(ROOT / "rules")
    old = make_always_rule(policy, "send_email", "old@x.example", label(), "2026-10-01")
    fresh = make_always_rule(policy.with_rule(old), "send_email", "fresh@x.example", label(), "2026-10-01")
    policy = policy.with_rule(old).with_rule(fresh)
    log = [act("2026-10-20", "send_email", "old@x.example", rule_ids=[old.id]),
           act("2026-11-15", "send_email", "fresh@x.example", rule_ids=[fresh.id])]
    stale = stale_rules(policy, log, TODAY)
    assert [(r.id, last) for r, last in stale] == [(old.id, "2026-10-20")]  # 42 days; fresh is 16


def test_new_unused_rule_counts_from_its_creation_and_handwritten_rules_never_expire():
    policy = load_policy(ROOT / "rules")
    new = make_always_rule(policy, "send_email", "new@x.example", label(), "2026-11-20")
    assert stale_rules(policy.with_rule(new), [], TODAY) == []  # 11 days old, never used: not yet
    assert stale_rules(policy.with_rule(new), [], date(2026, 12, 20))[0][0].id == new.id


# ------------------------------------------------------------ "approved 3 times"


def test_three_identical_approvals_suggest_a_rule():
    policy = load_policy(ROOT / "rules")
    log = [act(f"2026-11-0{d}", "send_email", "boss@corp.example", "once", cats=["work"]) for d in (1, 2, 3)]
    (s,) = always_suggestions(policy, log)
    assert (s.action, s.target, s.categories, s.times) == ("send_email", "boss@corp.example", {"work"}, 3)
    assert s.command() == "python -m agent rules allow send_email boss@corp.example --category work"
    assert always_suggestions(policy, log[:2]) == []  # twice is not a pattern yet


def test_no_suggestion_for_different_data_or_once_a_rule_exists():
    policy = load_policy(ROOT / "rules")
    mixed = [act("2026-11-01", "send_email", "boss@corp.example", "once", cats=["work"]),
             act("2026-11-02", "send_email", "boss@corp.example", "once", cats=["shopping"]),
             act("2026-11-03", "send_email", "boss@corp.example", "once", cats=["work"])]
    assert always_suggestions(policy, mixed) == []
    same = [act(f"2026-11-0{d}", "send_email", "boss@corp.example", "once", cats=["work"]) for d in (1, 2, 3)]
    rule = make_always_rule(policy, "send_email", "boss@corp.example", label("work"), "2026-11-04")
    assert always_suggestions(policy.with_rule(rule), same) == []


def test_rules_allow_command_adds_the_narrow_rule(workdir, capsys):  # noqa: F811
    cfg = str(workdir / "config.yaml")
    assert main(["rules", "allow", "send_email", "Boss@Corp.example", "--category", "work", "--config", cfg]) == 0
    policy = load_policy(workdir / "rules")
    rule = next(r for r in policy.rules if r.created)
    assert rule.to == ("boss@corp.example",) and rule.categories == {"work"}
    assert decide(policy, Action("send_email", ("boss@corp.example",)), label("work")).verdict == ALLOW
    assert decide(policy, Action("send_email", ("boss@corp.example",)), label("home")).verdict == ASK
    assert decide(policy, Action("send_email", ("boss@corp.example",)), label("bank")).verdict == DENY
    assert ("rule_added", rule.id) in [(e["type"], e.get("rule_id")) for e in read(workdir / "flows.jsonl")]


# ------------------------------------------------------------ merging


def add_always(workdir, target, *cats):  # noqa: F811
    rule = make_always_rule(load_policy(workdir / "rules"), "send_email", target, label(*cats), "2026-11-01")
    append_rule(workdir / "rules", rule)
    return rule.id


def test_merge_same_rule_different_recipients(workdir):  # noqa: F811
    a = add_always(workdir, "a@corp.example", "work")
    b = add_always(workdir, "b@corp.example", "work")
    c = add_always(workdir, "c@corp.example", "work", "home")  # covers more categories: not the same rule
    assert merge_suggestions(workdir / "rules") == [[a, b]]

    before = load_policy(workdir / "rules")
    merged = merge_rules(workdir / "rules", [a, b], "2026-12-01")
    after = load_policy(workdir / "rules")
    assert merged.id == a and merged.to == ("a@corp.example", "b@corp.example") and merged.created == "2026-12-01"
    assert {r.id for r in after.rules} == {r.id for r in before.rules} - {b}
    # Exactly the same decisions as before, never wider.
    for target in ("a@corp.example", "b@corp.example", "z@corp.example"):
        for cats in (("work",), ("home",), ("work", "home"), ("bank",)):
            act_ = Action("send_email", (target,))
            assert decide(after, act_, label(*cats)).verdict == decide(before, act_, label(*cats)).verdict
    with pytest.raises(RuleError, match="more than their destinations"):
        merge_rules(workdir / "rules", [a, c], "2026-12-01")


def test_merge_refuses_rules_from_different_files(workdir):  # noqa: F811
    with pytest.raises(RuleError, match="different files"):
        merge_rules(workdir / "rules", ["work-to-team", "anything-to-me"], "2026-12-01")


def test_rules_list_shows_suggestions(workdir, capsys):  # noqa: F811
    a = add_always(workdir, "a@corp.example", "work")
    b = add_always(workdir, "b@corp.example", "work")
    main(["rules", "list", "--config", str(workdir / "config.yaml")])
    out = capsys.readouterr().out
    assert f"python -m agent rules merge {a} {b}" in out
    assert main(["rules", "merge", a, b, "--config", str(workdir / "config.yaml")]) == 0


# ------------------------------------------------------------ unverified senders


def test_unverified_sender_is_flagged():
    assert "UNVERIFIED" in unverified_note(label().to_dict())
    assert unverified_note(label(verified=True).to_dict()) == ""
    assert unverified_note(Label.empty().to_dict()) == ""  # a constant: no sender to warn about
    req = ApprovalRequest("send_email", ("a@b.example",), label(), "why", "hi")
    assert question_text(req).startswith("⚠️ Unverified sender")
    ok = ApprovalRequest("send_email", ("a@b.example",), label(verified=True), "why", "hi")
    assert "⚠️" not in question_text(ok)
