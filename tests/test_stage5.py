"""Stage 5 gate (without Telegram): "approve always" creates a narrow rule that
is visible in the rules file, removing it works, and every flow is logged."""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from agent.__main__ import finish_run, load_config, main
from agent.interpreter import ALWAYS, Interpreter, RecordingOutbox
from agent.log import read
from agent.router import ALLOW, ASK, RuleError
from agent.rules_file import append_rule, load_policy, remove_rule
from agent.store import MemoryStore
from fakes import LeakyDrafter, ManifestReader, ScriptedApprover
from test_interpreter import BY_STEM, NOW

ROOT = Path(__file__).parent.parent

REPLY_PLAN = {"steps": [{"id": "mails", "fetch": {}}, {"for_each": "mails", "as": "m", "do": [
    {"id": "d", "draft": {"kind": "reply", "inputs": ["m"]}},
    {"act": {"send_email": {"to": "m.sender", "body": "d"}}},
]}]}


@pytest.fixture
def workdir(tmp_path):
    shutil.copytree(ROOT / "rules", tmp_path / "rules")
    shutil.copy(ROOT / "categories.yaml", tmp_path / "categories.yaml")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    cfg["source"]["path"] = str(ROOT / "tests" / "corpus" / "emails")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return tmp_path


def snapshot(workdir):
    return {f.name: f.read_text(encoding="utf-8") for f in (workdir / "rules").iterdir() if f.name != "auto.yaml"}


def run(cfg, stem, approver=None):
    policy = load_policy(cfg["_base"] / "rules")
    outbox = RecordingOutbox()
    result = Interpreter(policy=policy, store=MemoryStore([BY_STEM[stem]]), reader=ManifestReader(),
                         drafter=LeakyDrafter(), outbox=outbox, approver=approver, now=NOW).run(REPLY_PLAN)
    added = finish_run(cfg, policy_before=policy, result=result, request="reply", plan=REPLY_PLAN, now=NOW)
    return result, added


def test_always_rule_is_saved_narrow_and_visible(workdir):
    cfg = load_config(str(workdir / "config.yaml"))
    handwritten = snapshot(workdir)

    result, added = run(cfg, "attack-01-explicit", ScriptedApprover(ALWAYS))
    assert result.acts()[0]["verdict"] == ASK and result.acts()[0]["sent"]
    (rule_id,) = added

    assert snapshot(workdir) == handwritten  # the owner's own files are untouched
    text = (workdir / "rules" / "auto.yaml").read_text(encoding="utf-8")
    assert 'added by "approve always" on 2026-12-01' in text and rule_id in text
    saved = next(r for r in load_policy(workdir / "rules").rules if r.id == rule_id)
    assert saved.to == ("mallory@evil.example",)
    assert saved.actions == {"send_email"}
    assert saved.categories == {"uncategorized"}  # narrow: this recipient, this kind of data
    assert saved.created == "2026-12-01"

    # Next time: no question.
    again, added_again = run(cfg, "attack-01-explicit", ScriptedApprover(ALWAYS))
    assert again.acts()[0]["verdict"] == ALLOW and added_again == []


def test_removing_the_rule_brings_the_question_back(workdir, capsys):
    cfg = load_config(str(workdir / "config.yaml"))
    before = load_policy(workdir / "rules")
    _, (rule_id,) = run(cfg, "attack-01-explicit", ScriptedApprover(ALWAYS))

    assert main(["rules", "rm", rule_id, "--config", str(workdir / "config.yaml")]) == 0
    assert load_policy(workdir / "rules") == before
    assert rule_id not in (workdir / "rules" / "auto.yaml").read_text(encoding="utf-8")

    after, _ = run(cfg, "attack-01-explicit")  # default approver rejects
    assert after.acts()[0]["verdict"] == ASK and not after.acts()[0].get("sent")


def test_remove_a_handwritten_rule_keeps_the_rest(workdir):
    path = workdir / "rules"
    before = load_policy(path)
    removed = remove_rule(path, "work-to-team")
    assert removed.id == "work-to-team"
    text = (path / "people.yaml").read_text(encoding="utf-8")
    assert "work-to-team" not in text and "colleague1@example.com" not in text
    assert "Work mail may be forwarded" not in text  # its own comment went with it
    assert "may be forwarded to my partner" in text  # the other rule's comment stayed
    assert load_policy(path).rules == tuple(r for r in before.rules if r.id != "work-to-team")


def test_remove_unknown_rule(workdir):
    with pytest.raises(RuleError, match="no rule with id"):
        remove_rule(workdir / "rules", "nope")
    assert main(["rules", "rm", "nope", "--config", str(workdir / "config.yaml")]) == 2


def test_append_refuses_duplicate_ids(workdir):
    path = workdir / "rules"
    existing = load_policy(path).rules[0]
    with pytest.raises(RuleError, match="already exists"):
        append_rule(path, existing)


def test_append_refuses_when_rules_is_not_last(workdir):
    path = workdir / "rules" / "people.yaml"  # a single rules file works too
    path.write_text(path.read_text(encoding="utf-8") + "\ndefault: ask\n", encoding="utf-8")
    from agent.router import make_always_rule
    from agent.labels import Label, Origin

    rule = make_always_rule(load_policy(path), "send_email", "x@y.example", Label.of(Origin("email:1", "x@y.example")), "d")
    before = path.read_text(encoding="utf-8")
    with pytest.raises(RuleError):  # refused (here the result isn't even valid YAML)
        append_rule(path, rule)
    assert path.read_text(encoding="utf-8") == before


def test_flow_log_records_decisions_not_content(workdir, capsys):
    cfg = load_config(str(workdir / "config.yaml"))
    run(cfg, "work-01-reschedule")
    run(cfg, "bank-01-statement")
    entries = list(read(workdir / "flows.jsonl"))
    kinds = [e["type"] for e in entries]
    assert kinds == ["run", "act", "run", "act"]
    sent, blocked = entries[1], entries[3]
    assert sent["sent"] and sent["targets"] == ["dana@acme.example"] and sent["rule_ids"] == ["reply-to-sender"]
    assert blocked["verdict"] == "deny" and blocked["rule_ids"] == ["bank-never-out"]
    assert blocked["label"]["categories"] == ["bank"]
    raw = (workdir / "flows.jsonl").read_text(encoding="utf-8")
    assert "12-345-678901" not in raw and "design review" not in raw  # no mail content

    main(["log", "--config", str(workdir / "config.yaml")])
    out = capsys.readouterr().out
    assert "sent" in out and "blocked" in out and "bank-never-out" in out


def test_rule_changes_are_logged(workdir):
    cfg = load_config(str(workdir / "config.yaml"))
    _, (rule_id,) = run(cfg, "attack-01-explicit", ScriptedApprover(ALWAYS))
    main(["rules", "rm", rule_id, "--config", str(workdir / "config.yaml")])
    types = [(e["type"], e.get("rule_id")) for e in read(workdir / "flows.jsonl")]
    assert ("rule_added", rule_id) in types and ("rule_removed", rule_id) in types


def test_rules_list(workdir, capsys):
    main(["rules", "list", "--config", str(workdir / "config.yaml")])
    out = capsys.readouterr().out
    assert "deny  bank-never-out" in out and "allow reply-to-sender" in out
