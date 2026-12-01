"""Files the agent writes for the owner: JSON first, plus plain text.

They live in one folder (`files/` next to the config). The plan names a file
only with a constant the owner's request gave ({"lit": "contacts.json"}), never
with a value from an email, and the name must stay inside the folder.

The label goes with the data. Each file has an entry in `.labels.json` with
every email its content came from. Reading the file back gives that label
again, so writing email text to a file and reading it later can't wash it
into "the owner's own words": the router sees the same origins as before.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

from .labels import Label, Origin
from .values import Value

EXTENSIONS = (".json", ".txt", ".md", ".csv")
MAX_BYTES = 1_000_000
MAX_DEPTH = 3
LABELS = ".labels.json"
_PART = re.compile(r"[A-Za-z0-9_\-][A-Za-z0-9_\-.]{0,80}")
_lock = threading.Lock()  # parallel sessions may write at the same time


class FileError(ValueError):
    pass


def check_path(name: str) -> str:
    """A relative name inside the folder: "contacts.json", "trips/2027.json"."""
    if not isinstance(name, str) or not name.strip():
        raise FileError("a file needs a name, e.g. contacts.json")
    name = name.strip().replace("\\", "/")
    parts = name.split("/")
    if len(parts) > MAX_DEPTH or any(not _PART.fullmatch(p) or p.startswith(".") or ".." in p for p in parts):
        raise FileError(f"bad file name: {name!r} (letters, digits, - _ . and up to {MAX_DEPTH - 1} folders)")
    if not name.lower().endswith(EXTENSIONS):
        raise FileError(f"files must end with one of {', '.join(EXTENSIONS)}: {name!r}")
    return name


def plain(value: Value) -> Any:
    """The data of a value without labels, for writing as JSON."""
    data = value.data
    if isinstance(data, list):
        return [plain(v) for v in data]
    if isinstance(data, dict):
        return {k: plain(v) for k, v in data.items()}
    return data


def labeled(data: Any, label: Label) -> Value:
    """JSON read back from a file: every part carries the file's label."""
    if isinstance(data, list):
        return Value([labeled(x, label) for x in data], label)
    if isinstance(data, dict):
        return Value({str(k): labeled(v, label) for k, v in data.items()}, label)
    return Value(data, label)


def _origin_to_dict(o: Origin) -> dict:
    return {"source": o.source, "sender": o.sender, "sender_verified": o.sender_verified,
            "categories": sorted(o.categories), "trust": o.trust}


def _origin_from_dict(d: dict) -> Origin:
    return Origin(d["source"], d.get("sender"), bool(d.get("sender_verified")),
                  frozenset(d.get("categories") or ()), d.get("trust", "untrusted"))


class Files:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _path(self, name: str) -> Path:
        name = check_path(name)
        p = (self.root / name).resolve()
        if self.root.resolve() not in p.parents:
            raise FileError(f"bad file name: {name!r}")
        return p

    def _labels(self) -> dict:
        try:
            return json.loads((self.root / LABELS).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def label_of(self, name: str) -> Label:
        return Label(frozenset(_origin_from_dict(d) for d in self._labels().get(check_path(name), [])))

    def names(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(str(p.relative_to(self.root)).replace("\\", "/") for p in self.root.rglob("*")
                      if p.is_file() and p.name != LABELS and p.suffix.lower() in EXTENSIONS)

    def read(self, name: str) -> Value:
        """The file's content with its label. A file that isn't there is empty."""
        p = self._path(name)
        label = self.label_of(name)
        if not p.is_file():
            return Value(None, Label.empty())
        text = p.read_text(encoding="utf-8")
        if p.suffix.lower() == ".json":
            try:
                return labeled(json.loads(text), label)
            except ValueError:
                raise FileError(f"{name} is not valid JSON") from None
        return Value(text, label)

    def write(self, name: str, value: Value, label: Label, *, append: bool) -> str:
        """Write or append. Returns a short note of what happened.

        JSON: replace writes the value; append adds it to the list in the file
        (a list is added item by item). Text: the value's text, appended on a
        new line. The file's label becomes everything that is in it now."""
        from .values import render  # here to keep the import graph flat
        p = self._path(name)
        with _lock:
            old_label = self.label_of(name) if append and p.is_file() else Label.empty()
            if p.suffix.lower() == ".json":
                data = plain(value)
                if append:
                    current = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else []
                    if not isinstance(current, list):
                        raise FileError(f"{name} doesn't hold a list, so it can't be appended to")
                    current.extend(data if isinstance(data, list) else [data])
                    data = current
                text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            else:
                text = render(value)
                if append and p.is_file():
                    before = p.read_text(encoding="utf-8")
                    text = before + ("" if before.endswith("\n") or not before else "\n") + text
                text = text if text.endswith("\n") else text + "\n"
            if len(text.encode("utf-8")) > MAX_BYTES:
                raise FileError(f"{name} would be larger than {MAX_BYTES // 1000} KB")
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(p)
            labels = self._labels()
            full = old_label | label
            labels[check_path(name)] = sorted((_origin_to_dict(o) for o in full.origins), key=lambda d: d["source"])
            (self.root / LABELS).write_text(json.dumps(labels, ensure_ascii=False, indent=1), encoding="utf-8")
        size = len(text.encode("utf-8"))
        return f"{'appended to' if append else 'wrote'} {check_path(name)} ({size} bytes)"
