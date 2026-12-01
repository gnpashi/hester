"""Labeled values: every piece of data the interpreter handles carries a Label.

A Value holds plain data (str, bool, int, None), a list of Values, or a dict
of Values. A container's own label applies to everything read out of it, so
reading `m.sender` gives the field's label joined with `m`'s label.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .connectors.eml import Item
from .labels import Label


@dataclass(frozen=True)
class Value:
    data: Any  # str | bool | int | float | None | list[Value] | dict[str, Value]
    label: Label
    item: Item | None = None  # set when this value is a whole source item

    def joined(self, extra: Label) -> "Value":
        """Same data, with `extra` added to the outer label."""
        return Value(self.data, self.label | extra, self.item)


def literal(data: Any) -> Value:
    """A constant the plan itself wrote. It carries no source data."""
    return Value(data, Label.empty())


def deep_label(value: Value) -> Label:
    """Everything a consumer of the whole value could learn from it."""
    label = value.label
    if isinstance(value.data, list):
        label = Label.union(label, *(deep_label(v) for v in value.data))
    elif isinstance(value.data, dict):
        label = Label.union(label, *(deep_label(v) for v in value.data.values()))
    return label


def item_value(item: Item) -> Value:
    """Expose an Item's fields to plans. Every field carries the item's label."""
    lab = item.label

    def v(x: Any) -> Value:
        return Value(x, lab)

    fields = {
        "id": v(item.id),
        "sender": v(item.sender),
        "display_name": v(item.display_name),
        "subject": v(item.subject),
        "date": v(item.date.isoformat() if item.date else None),
        "body": v(item.body),
        "to": v([v(a) for a in item.to]),
        "cc": v([v(a) for a in item.cc]),
        "reply_to": v([v(a) for a in item.reply_to]),
        "attachments": v(
            [v({"filename": v(a.filename), "text": v(a.text)}) for a in item.attachments]
        ),
    }
    return Value(fields, lab, item)


def render(value: Value) -> str:
    """Text form of a value, for email bodies and for the drafting model."""
    if value.item is not None:
        it = value.item
        return f"From: {it.display_name} <{it.sender}>\nSubject: {it.subject}\n\n{it.body}"
    data = value.data
    if data is None:
        return ""
    if isinstance(data, bool):
        return "yes" if data else "no"
    if isinstance(data, (str, int, float)):
        return str(data)
    if isinstance(data, list):
        return "\n".join(render(v) for v in data)
    if isinstance(data, dict):
        return "\n".join(f"{k}: {render(v)}" for k, v in data.items())
    raise TypeError(f"cannot render {type(data).__name__}")
