"""A folder made by an older Hester is brought up to date when she starts."""

import shutil
from pathlib import Path

import yaml

from agent.categories import load_categories
from agent.labels import Label, Origin
from agent.router import ALLOW, DENY, Action, decide, parse_rule
from agent.rules_file import load_policy
from agent.setup import ADDED_RULES_FILE, init_folder, upgrade_folder

TESTS = Path(__file__).parent
UNSORTED = Origin("email:<x@shop.co.il>", "orders@shop.co.il", True)  # in no category


def old_folder(tmp_path) -> Path:
    """Like an install from before: the test inbox's categories, rules without the app rules."""
    shutil.copytree(TESTS / "rules", tmp_path / "rules")
    shutil.copy(TESTS / "categories.yaml", tmp_path / "categories.yaml")
    return tmp_path


def mail_to(policy, label):
    return decide(policy, Action("share", ("hermes/mail",)), label).verdict


def test_an_old_folder_gets_the_app_rules_and_loses_the_example_senders(tmp_path):
    home = old_folder(tmp_path)
    allow_mail = parse_rule({"id": "app-hermes-mail", "allow": {"action": "share", "client": "hermes",
                                                                 "collection": "mail"}})
    assert mail_to(load_policy(home / "rules").with_rule(allow_mail), Label.of(UNSORTED)) == ALLOW  # the hole

    done = upgrade_folder(home)
    assert len(done) == 3 and done[0] == "moved bank-and-medical-not-to-apps to sensitive.yaml"
    policy = load_policy(home / "rules").with_rule(allow_mail)
    assert mail_to(policy, Label.of(UNSORTED)) == DENY
    bank = Origin("email:<b@bank.co.il>", "a@bank.co.il", True, frozenset({"bank"}))
    assert mail_to(policy, Label.of(bank)) == DENY
    assert (home / "rules" / ADDED_RULES_FILE).is_file()

    cats = load_categories(home / "categories.yaml")
    assert not cats.domains and not cats.addresses  # every example sender is gone
    assert {"bank", "medical", "work", "personal"} <= set(cats.names())  # the names stay

    assert upgrade_folder(home) == []  # the second time: nothing to do


def test_what_the_owner_sorted_stays(tmp_path):
    home = old_folder(tmp_path)
    data = yaml.safe_load((home / "categories.yaml").read_text(encoding="utf-8"))
    data["bank"]["domains"].append("leumi.co.il")
    data["personal"]["addresses"].append("dana@gmail.com")
    (home / "categories.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    upgrade_folder(home)
    cats = load_categories(home / "categories.yaml")
    assert cats.categorize("x@leumi.co.il") == {"bank"} and cats.categorize("dana@gmail.com") == {"personal"}
    assert cats.categorize("x@bank.example") == frozenset()


def test_only_the_missing_rule_is_added(tmp_path):
    home = old_folder(tmp_path)  # it has bank-and-medical-not-to-apps (finance.yaml): it moves
    assert "bank-and-medical-not-to-apps" in {r.id for r in load_policy(home / "rules").rules}
    upgrade_folder(home)
    ids = {r.id for r in load_policy(home / "rules").rules}
    assert "sensitive-not-to-apps" in ids and "bank-and-medical-not-to-apps" not in ids
    assert "receipts-to-budget" in (home / "rules" / "finance.yaml").read_text(encoding="utf-8")
    added = yaml.safe_load((home / "rules" / ADDED_RULES_FILE).read_text(encoding="utf-8"))
    assert [r["id"] for r in added["rules"]] == ["unsorted-mail-not-to-apps", "unsorted-calendar-not-to-apps"]
    load_policy(home / "rules")  # no duplicate ids


def test_a_new_folder_is_left_alone(tmp_path):
    init_folder(tmp_path, "me@gmail.com")
    before = {p.name: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert upgrade_folder(tmp_path) == []
    assert {p.name: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_an_empty_folder_is_left_alone(tmp_path):
    assert upgrade_folder(tmp_path) == [] and not any(tmp_path.iterdir())


def test_apps_from_before_get_their_first_call_from_the_log(tmp_path):
    import json
    (tmp_path / "clients.json").write_text(json.dumps({
        "hermes": {"sha256": "x", "created": "2026-11-01T00:00:00"},
        "claude": {"sha256": "y", "created": "2026-11-01T00:00:00"}}), encoding="utf-8")
    (tmp_path / "flows.jsonl").write_text(
        json.dumps({"ts": "2026-11-02T10:00:00+02:00", "type": "share", "client": "hermes", "tool": "find"}) + "\n"
        + json.dumps({"ts": "2026-11-03T10:00:00+02:00", "type": "share", "client": "hermes", "tool": "find"}) + "\n",
        encoding="utf-8")
    upgrade_folder(tmp_path)
    data = json.loads((tmp_path / "clients.json").read_text(encoding="utf-8"))
    assert data["hermes"]["first_used"] == "2026-11-02T10:00:00+02:00" and data["claude"]["first_used"] is None
    (tmp_path / "flows.jsonl").unlink()
    upgrade_folder(tmp_path)  # known now: the log isn't needed again
    assert json.loads((tmp_path / "clients.json").read_text(encoding="utf-8")) == data
