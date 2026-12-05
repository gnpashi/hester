"""Sensitive categories (bank and medical to start): held back from every app,
except an app the owner lets have one, written into the deny rule itself."""

import shutil
from pathlib import Path

import pytest
import yaml

from agent.app_rules import (SENSITIVE_RULE, mark_sensitive, permissions, sensitive, sensitive_categories,
                             set_sensitive)
from agent.labels import Label, Origin
from agent.router import Action, RuleError, decide, parse_policy, parse_rule, rule_to_dict
from agent.rules_file import load_policy
from agent.setup import upgrade_folder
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


def test_the_owner_marks_categories_sensitive_and_lets_one_app_have_them(tmp_path):
    rules = tmp_path / "rules"
    shutil.copytree(STARTER, rules)
    assert sensitive_categories(rules) == ["bank", "medical"] and sensitive(rules) == {}
    set_sensitive(rules, "hermes", ["bank"])
    set_sensitive(rules, "claude", ["bank", "medical", "shopping"])  # shopping isn't sensitive: dropped
    assert sensitive(rules) == {"claude": ["bank", "medical"], "hermes": ["bank"]}
    mark_sensitive(rules, "lawyer", True)
    mark_sensitive(rules, "medical", False)  # nobody keeps a grant for what isn't sensitive any more
    assert sensitive_categories(rules) == ["bank", "lawyer"]
    assert sensitive(rules) == {"claude": ["bank"], "hermes": ["bank"]}
    ids = [r.id for r in load_policy(rules).rules]
    assert ids.count(SENSITIVE_RULE) == 1 and "unsorted-mail-not-to-apps" in ids


def test_nothing_sensitive_is_an_empty_file_not_a_missing_one(tmp_path):
    rules = tmp_path / "rules"
    shutil.copytree(STARTER, rules)
    mark_sensitive(rules, "bank", False)
    mark_sensitive(rules, "medical", False)
    assert sensitive_categories(rules) == [] and (rules / "sensitive.yaml").is_file()
    set_sensitive(rules, "hermes", ["bank"])  # nothing to let through: does nothing
    assert sensitive(rules) == {}
    assert upgrade_folder(tmp_path) == []  # and an update doesn't bring bank back
    assert sensitive_categories(rules) == []


def test_an_old_folder_keeps_the_apps_it_let_through(tmp_path):
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "mine.yaml").write_text(
        "rules:\n"
        "  # my comment\n"
        "  - id: bank-and-medical-not-to-apps\n"
        "    deny: {action: share, categories: [bank, medical]}\n"
        "    except: [{client: hermes, categories: [bank]}]\n"
        "  - id: keep-me\n"
        "    deny: {action: share, categories: [travel]}\n", encoding="utf-8")
    upgrade_folder(tmp_path)
    assert sensitive_categories(rules) == ["bank", "medical"] and sensitive(rules) == {"hermes": ["bank"]}
    ids = [r.id for r in load_policy(rules).rules]
    assert "bank-and-medical-not-to-apps" not in ids and "keep-me" in ids


def test_the_categories_page_marks_a_category_sensitive(home):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.get("/categories")
    assert body.count('value="not-sensitive"') == 2  # bank and medical, from the start
    b.post("/categories", {"do": "add", "name": "lawyer"})
    b.post("/categories", {"do": "sensitive", "category": "lawyer"})
    assert "lawyer" in sensitive_categories(home.rules_dir())
    _, body, _ = b.get("/categories")
    assert body.count('value="not-sensitive"') == 3
    b.post("/categories", {"do": "remove", "category": "lawyer"})
    assert "lawyer" not in sensitive_categories(home.rules_dir())
    b.post("/categories", {"do": "not-sensitive", "category": "bank"})
    assert sensitive_categories(home.rules_dir()) == ["medical"]


def test_the_app_page_lets_one_app_have_bank(home):  # noqa: F811
    b = set_up(home)
    b.post("/apps", {"name": "hermes"})
    b.post("/apps", {"name": "claude"})
    r = home.records()
    r.save("receipts", {"vendor": "Shop", "amount": 1}, Label.of(SHOP), NOW)
    r.save("receipts", {"vendor": "Bank fee", "amount": 1}, Label.of(BANK), NOW)
    r.save("receipts", {"vendor": "Lab", "amount": 1}, Label.of(MEDICAL), NOW)
    r.close()

    _, body, _ = b.get("/apps/hermes")
    assert "Sensitive</h2>" in body and "If hermes is ever tricked" in body
    assert 'name="s_bank" value="1" >' in body  # off by default
    assert 'name="m_bank"' not in body  # sensitive ones are only in their own row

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
    assert 'name="s_bank" value="1" checked' in body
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
