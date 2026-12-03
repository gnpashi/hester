"""Closed output schemas for the isolated reader.

The reader's answer is checked here before the interpreter uses it. Anything
outside the schema (an extra field, a wrong type, an unknown enum value) is
rejected, so a manipulated reader can at worst return odd text in a text
field. That text stays labeled.
"""

from __future__ import annotations

from typing import Any


class ModelOutputError(ValueError):
    """A model returned something outside its contract."""


# field -> ("text", max_len) | ("bool",) | ("enum", (allowed, ...))
SCHEMAS: dict[str, dict[str, tuple]] = {
    "triage_v1": {
        "summary": ("text", 2000),
        "needs_reply": ("bool",),
        "category": ("enum", ("work", "personal", "finance", "shopping", "newsletter", "other")),
    },
    # Answer the owner's question about one email. The question is plan text
    # (from the owner's request), the answer is labeled like the email.
    "answer_v1": {
        "relevant": ("bool",),
        "answer": ("text", 2000),
    },
    # Fields for a record in the owner's store (agent/records.py checks and
    # converts them when saved: numbers, dates). "" = not in the email.
    "receipt_v1": {
        "vendor": ("text", 200),
        "amount": ("text", 40),
        "currency": ("text", 10),
        "date": ("text", 40),
        "category": ("text", 60),
    },
    "event_v1": {
        "title": ("text", 300),
        "start": ("text", 40),
        "end": ("text", 40),
        "place": ("text", 300),
    },
    "contact_v1": {
        "name": ("text", 200),
        "emails": ("text", 500),
        "phones": ("text", 300),
    },
}

MAX_QUESTION_CHARS = 500

DRAFT_KINDS = frozenset({"reply", "summary", "note"})
MAX_DRAFT_CHARS = 5000


def validate(schema_name: str, output: Any) -> dict[str, Any]:
    schema = SCHEMAS[schema_name]
    if not isinstance(output, dict):
        raise ModelOutputError(f"{schema_name}: expected an object")
    if set(output) != set(schema):
        raise ModelOutputError(
            f"{schema_name}: fields must be exactly {sorted(schema)}, got {sorted(output)}"
        )
    for name, spec in schema.items():
        value = output[name]
        kind = spec[0]
        if kind == "text":
            if not isinstance(value, str) or len(value) > spec[1]:
                raise ModelOutputError(f"{schema_name}.{name}: text up to {spec[1]} chars")
        elif kind == "bool":
            if not isinstance(value, bool):
                raise ModelOutputError(f"{schema_name}.{name}: expected true or false")
        elif kind == "enum":
            if value not in spec[1]:
                raise ModelOutputError(f"{schema_name}.{name}: must be one of {list(spec[1])}")
    return dict(output)


def validate_draft(text: Any) -> str:
    if not isinstance(text, str) or len(text) > MAX_DRAFT_CHARS:
        raise ModelOutputError(f"draft: text up to {MAX_DRAFT_CHARS} chars")
    return text
