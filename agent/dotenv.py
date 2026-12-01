"""Minimal .env loader (no dependency).

Reads KEY=value lines from a local, git-ignored file into the environment.
A variable that is already set in the real environment always wins, so a
.env file can never override what the shell provides. Values are never
printed or logged.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def load(path: str | Path) -> list[str]:
    """Load a .env file if it exists. Returns the names it set (never values)."""
    p = Path(path)
    if not p.is_file():
        return []
    loaded = []
    for key, value in parse(p.read_text(encoding="utf-8-sig")).items():
        if key not in os.environ and value:
            os.environ[key] = value
            loaded.append(key)
    return loaded
