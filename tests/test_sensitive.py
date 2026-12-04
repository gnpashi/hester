"""Letting one app have bank or medical data: an exception written into the
deny rule itself, for that app and that category only. Off by default."""

import shutil
from pathlib import Path

import pytest
import yaml

from agent.app_rules import SENSITIVE_RULE, permissions, sensitive, set_sensitive
from agent.labels import Label, Origin
from agent.router import Action, RuleError, decide, parse_policy, parse_rule, rule_to_dict
from agent.rules_file import load_policy
from tests.test_web import BANK, NOW, SHOP, home, set_up  # noqa: F401  (home is a fixture)

MEDICAL = Origin("email:<m1@clinic.example>", "lab@clinic.example", True, frozenset({"medical"}))
STARTER = Path(__file__).parent.parent / "agent" / "starter_rules"


def policy(exceptions=None):
    deny = {"id": "bm", "deny": {"action": "share", "categories": ["bank", "medical"]}}
    if exceptions is not None:
        deny["except"] = exceptions
    return parse_policy({"default": "deny", "rules": [
        deny, {"id": "all", "allow": {"action": "share", "client": ["hermes", "claude"]}}]})


def verdict(p, client, *origins):
    return decide(p, Action("share", (f"{client}/mail",)), Label.of(*origins)).verdict


def test_without_an_exception_bank_and_medical_go_to_no_app():
    p = policy()
    assert verdict(p, "hermes", BANK) == verdict(p, "hermes", MEDICAL) == "deny"
    assert verdict(p, "hermes", SHOP) == "allow"


def test_an_exception_lets_only_that_app_and_that_category_through():
    p = policy([{"client": "hermes", "categories": ["bank"]}])
    assert verdict(p, "hermes", BANK) == "allow"
    assert verdict(p, "claude", BANK) == "deny"  # another app: still held back
    assert verdict(p, "hermes", MEDICAL) == "deny"  # another category: still held back
    assert verdict(p, "hermes", BANK, MEDICAL) == "deny"  # mixed with medical: still held back


def test_an_exception_never_stands_in_for_an_allow_rule():
    p = parse_policy({"default": "deny", "rules": [
        {"id": "bm", "deny": {"action": "share", "categories": ["bank", "medical"]},
         "except": [{"client": "hermes", "categories": ["bank"]}]}]})
    assert verdict(p, "hermes", BANK) == "deny"  # past the deny, but nothing allows it


@pytest.mark.parametrize("raw, msg", [
    ({"id": "a", "allow": {"action": "share", "client": "x"}, "except": []}, "only applies to deny"),
    ({"id": "a", "deny": {"action": "share"}, "except": []}, "names its categories"),
    ({"id": "a", "deny": {"action": ["share", "send_email"], "categories": ["bank"]}, "except": []}, "share or app_write"),
    ({"id": "a", "deny": {"action": "share", "categories": ["bank"]},
      "except": [{"client": "hermes", "categories": ["medical"]}]}, "only name this rule"),
    ({"id": "a", "deny": {"action": "share", "categories": ["bank"]},
      "except": [{"client": "hermes"}]}, "exactly 'client' and 'categories'"),
    ({"id": "a", "deny": {"action": "share", "categories": ["bank"]},
      "except": [{"client": "a/b", "categories": ["bank"]}]}, "one app name"),
    ({"id": "a", "deny": {"action": "share", "categories": ["bank"]},
      "except": [{"client": "x", "categories": ["bank"]}, {"client": "X", "categories": ["bank"]}]}, "twice"),
])
def test_a_bad_exception_is_refused(raw, msg):
    with pytest.raises(RuleError, match=msg):
        parse_rule(raw)


def test_an_exception_survives_writing_and_reading():
    raw = {"id": "bm", "deny": {"action": "share", "categories": ["bank", "medical"]},
           "except": [{"client": "hermes", "categories": ["bank", "medical"]}]}
    rule = parse_rule(raw)
    assert parse_rule(rule_to_dict(rule)) == rule


def test_turning_it_on_and_off_keeps_the_rule_file_as_it_was(tmp_path):
    rules = tmp_path / "rules"
    shutil.copytree(STARTER, rules)
    before = (rules / "protect.yaml").read_bytes()
    assert sensitive(rules) == {}
    set_sensitive(rules, "hermes", ["bank"])
    set_sensitive(rules, "claude", ["bank", "medical", "shopping"])  # only bank and medical count
    assert sensitive(rules) == {"claude": ["bank", "medical"], "hermes": ["bank"]}
    text = (rules / "protect.yaml").read_text(encoding="utf-8")
    assert "# Apps connected over MCP" in text and "# Mail from a sender you haven't put" in text
    ids = [r.id for r in load_policy(rules).rules]
    assert ids.count(SENSITIVE_RULE) == 1 and "unsorted-mail-not-to-apps" in ids
    set_sensitive(rules, "hermes", [])
    set_sensitive(rules, "claude", [])
    assert sensitive(rules) == {}
    after = (rules / "protect.yaml").read_bytes()
    assert parse_policy(yaml.safe_load(after)) == parse_policy(yaml.safe_load(before))


def test_without_the_rule_there_is_nothing_to_turn_on(tmp_path):
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "a.yaml").write_text("rules: []\n", encoding="utf-8")
    assert sensitive(rules) is None
    set_sensitive(rules, "hermes", ["bank"])  # does nothing, raises nothing
    assert sensitive(rules) is None


def test_the_app_page_turns_bank_on_for_one_app(home):  # noqa: F811
    b = set_up(home)
    b.post("/apps", {"name": "hermes"})
    b.post("/apps", {"name": "claude"})
    r = home.records()
    r.save("receipts", {"vendor": "Shop", "amount": 1}, Label.of(SHOP), NOW)
    r.save("receipts", {"vendor": "Bank fee", "amount": 1}, Label.of(BANK), NOW)
    r.save("receipts", {"vendor": "Lab", "amount": 1}, Label.of(MEDICAL), NOW)
    r.close()

    _, body, _ = b.get("/apps/hermes")
    assert "Bank and medical" in body and "If hermes is ever" in body
    assert 'name="s_bank" value="1" >' in body or 'name="s_bank" value="1" ' in body
    assert 'name="s_bank" value="1" checked' not in body  # off by default

    for app in ("hermes", "claude"):
        b.post(f"/apps/{app}", {"c_receipts": "read", "mail": "some", "m_shopping": "1",
                                **({"s_bank": "1"} if app == "hermes" else {})})
    assert sensitive(home.rules_dir()) == {"hermes": ["bank"]}
    assert permissions(home.rules_dir())["hermes"]["mail"] == ["bank", "shopping"]
    assert permissions(home.rules_dir())["claude"]["mail"] == ["shopping"]

    got = home.gate.call("hermes", "find", {"collection": "receipts"})
    assert sorted(i["vendor"] for i in got["items"]) == ["Bank fee", "Shop"] and got["withheld"] == 1
    got = home.gate.call("claude", "find", {"collection": "receipts"})
    assert [i["vendor"] for i in got["items"]] == ["Shop"] and got["withheld"] == 2

    _, body, _ = b.get("/apps/hermes")
    assert 'name="s_bank" value="1" checked' in body and "not medical" in body and "not bank" not in body
    _, body, _ = b.get("/")
    assert "bank · allowed" in body

    b.post("/apps/hermes", {"c_receipts": "read", "mail": "some", "m_shopping": "1"})  # unticked
    assert sensitive(home.rules_dir()) == {}
    assert home.gate.call("hermes", "find", {"collection": "receipts"})["withheld"] == 2


def test_removing_an_app_takes_its_exception_away(home):  # noqa: F811
    b = set_up(home)
    b.post("/apps", {"name": "hermes"})
    b.post("/apps/hermes", {"mail": "all", "s_medical": "1"})
    assert sensitive(home.rules_dir()) == {"hermes": ["medical"]}
    b.post("/apps/hermes/remove", {})
    assert sensitive(home.rules_dir()) == {}
