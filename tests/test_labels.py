import pytest

from agent.labels import TRUSTED, UNTRUSTED, Label, Origin

BANK = Origin("email:1", "Statements@Bank.com", True, frozenset({"bank"}), UNTRUSTED)
DANA = Origin("email:2", "dana@example.com", True, frozenset({"work"}), UNTRUSTED)
USER = Origin("user:request", None, False, frozenset(), TRUSTED)


def test_sender_is_normalized():
    assert BANK.sender == "statements@bank.com"


def test_union_keeps_every_source_and_category():
    label = Label.of(BANK) | Label.of(DANA)
    assert label.sources == {"email:1", "email:2"}
    assert label.categories == {"bank", "work"}


def test_union_takes_lowest_trust():
    assert Label.of(USER).trust == TRUSTED
    assert (Label.of(USER) | Label.of(DANA)).trust == UNTRUSTED


def test_verified_only_if_every_origin_verified():
    unverified = Origin("email:3", "x@y.com", False)
    assert Label.of(BANK, DANA).all_senders_verified
    assert not Label.of(BANK, unverified).all_senders_verified


def test_union_never_shrinks():
    a = Label.of(BANK)
    b = Label.union(a, Label.empty(), Label.of(DANA))
    assert a.origins <= b.origins
    assert Label.union(b, a) == b  # idempotent


def test_empty_label():
    assert Label.empty().is_empty
    assert Label.empty().trust == TRUSTED
    assert (Label.empty() | Label.of(BANK)) == Label.of(BANK)


def test_labels_are_immutable():
    with pytest.raises(Exception):
        BANK.categories = frozenset()  # type: ignore[misc]


def test_unknown_trust_rejected():
    with pytest.raises(ValueError):
        Origin("email:9", trust="sort-of")


def test_to_dict():
    d = Label.of(BANK, DANA).to_dict()
    assert d == {
        "sources": ["email:1", "email:2"],
        "senders": ["dana@example.com", "statements@bank.com"],
        "sender_verified": True,
        "unverified_senders": [],
        "categories": ["bank", "work"],
        "trust": UNTRUSTED,
    }
