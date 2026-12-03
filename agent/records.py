"""The owner's personal data store: records in collections, each with its label.

A collection is a kind of record with known fields (contacts, receipts,
events...). A record is one row of data plus the label of where it came from:
the owner's own words (no origin), one or more emails, or a client app
("client:hermes"). The label is stored with the record and comes back with
every read, the same way agent/files.py keeps a file's label, so saving email
data and reading it back can never turn it into "the owner's own words".

Updating a record joins the new label to the old one: a label only grows.
Deleting is soft (the row stays, marked deleted) so the flow log still makes
sense afterwards.

Search is SQLite FTS5 (in the standard library). No model is called here.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .labels import Label, Origin
from .values import Value


def _origin_to_dict(o: Origin) -> dict:
    return {"source": o.source, "sender": o.sender, "sender_verified": o.sender_verified,
            "categories": sorted(o.categories), "trust": o.trust}


def _origin_from_dict(d: dict) -> Origin:
    return Origin(d["source"], d.get("sender"), bool(d.get("sender_verified")),
                  frozenset(d.get("categories") or ()), d.get("trust", "untrusted"))


TYPES = ("text", "number", "bool", "date", "datetime", "list")
MAX_TEXT = 5000
MAX_LIST = 50
MAX_FIELDS = 30
MAX_RECORDS_PER_QUERY = 200
_NAME = re.compile(r"[a-z][a-z0-9_]{0,40}")
_lock = threading.Lock()


class RecordError(ValueError):
    pass


@dataclass(frozen=True)
class Collection:
    name: str
    fields: dict[str, str]  # field -> type
    required: tuple[str, ...] = ()
    date_field: str | None = None  # what since/until look at; None = when it was saved
    description: str = ""

    def check(self, data: Any, *, partial: bool = False) -> dict:
        """The record's data, checked against the fields. Unknown fields are refused."""
        if not isinstance(data, dict):
            raise RecordError(f"{self.name}: a record is an object with fields {sorted(self.fields)}")
        unknown = set(data) - set(self.fields)
        if unknown:
            raise RecordError(f"{self.name}: unknown fields {sorted(unknown)}; known: {sorted(self.fields)}")
        if not partial:
            missing = [f for f in self.required if data.get(f) in (None, "", [])]
            if missing:
                raise RecordError(f"{self.name}: missing {missing}")
        return {k: _check_value(self.name, k, self.fields[k], v) for k, v in data.items()}


def _check_value(coll: str, name: str, kind: str, v: Any) -> Any:
    where = f"{coll}.{name}"
    if v is None or (kind != "text" and isinstance(v, str) and not v.strip()):
        return None
    if kind == "text":
        if not isinstance(v, str):
            v = str(v)
        if len(v) > MAX_TEXT:
            raise RecordError(f"{where}: longer than {MAX_TEXT} characters")
        return v
    if kind == "number":
        if isinstance(v, bool):
            raise RecordError(f"{where}: a number, not yes/no")
        if isinstance(v, (int, float)):
            return v
        try:
            n = float(re.sub(r"[^\d.\-]", "", str(v).replace(",", "")))
            return int(n) if n.is_integer() else n
        except ValueError:
            raise RecordError(f"{where}: not a number: {v!r}") from None
    if kind == "bool":
        if isinstance(v, bool):
            return v
        raise RecordError(f"{where}: yes/no (true or false)")
    if kind == "date":
        try:
            return date.fromisoformat(str(v)[:10]).isoformat()
        except ValueError:
            raise RecordError(f"{where}: a date like 2027-03-01") from None
    if kind == "datetime":
        try:
            return datetime.fromisoformat(str(v)).isoformat()
        except ValueError:
            raise RecordError(f"{where}: a time like 2027-03-01T09:30") from None
    if kind == "list":
        if isinstance(v, str):
            v = [x.strip() for x in re.split(r"[,;\n]", v) if x.strip()]
        if not isinstance(v, list) or len(v) > MAX_LIST:
            raise RecordError(f"{where}: a list of up to {MAX_LIST} texts")
        return [_check_value(coll, name, "text", x) for x in v if x is not None]
    raise RecordError(f"{where}: unknown type {kind}")


BUILTIN: dict[str, Collection] = {c.name: c for c in (
    Collection("contacts", {"name": "text", "emails": "list", "phones": "list", "address": "text",
                            "birthday": "date", "notes": "text"},
               required=("name",), description="people: name, emails, phones"),
    Collection("events", {"title": "text", "start": "datetime", "end": "datetime", "place": "text",
                          "notes": "text"},
               required=("title", "start"), date_field="start", description="things on a date and time"),
    Collection("receipts", {"vendor": "text", "amount": "number", "currency": "text", "date": "date",
                            "category": "text", "email_id": "text", "notes": "text"},
               required=("vendor", "amount"), date_field="date", description="money spent"),
    Collection("notes", {"text": "text", "tags": "list"},
               required=("text",), description="free text the owner wants kept"),
    Collection("health", {"kind": "text", "value": "number", "unit": "text", "at": "datetime", "notes": "text"},
               required=("kind", "value"), date_field="at", description="measurements: weight, sleep, steps..."),
    Collection("tasks", {"text": "text", "due": "date", "done": "bool"},
               required=("text",), date_field="due", description="things to do"),
)}


def parse_collection(raw: Any) -> Collection:
    """A collection the owner defined (YAML): name, fields, optional required and date_field."""
    if not isinstance(raw, dict) or set(raw) - {"name", "fields", "required", "date_field", "description"}:
        raise RecordError("a collection has name, fields, and optional required, date_field, description")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise RecordError(f"bad collection name: {name!r} (lowercase letters, digits, _)")
    fields = raw.get("fields")
    if not isinstance(fields, dict) or not fields or len(fields) > MAX_FIELDS:
        raise RecordError(f"{name}: fields is a map of field -> type, up to {MAX_FIELDS}")
    for f, t in fields.items():
        if not isinstance(f, str) or not _NAME.fullmatch(f) or t not in TYPES:
            raise RecordError(f"{name}: field {f!r} needs a simple name and a type among {TYPES}")
    required = tuple(raw.get("required") or ())
    if set(required) - set(fields):
        raise RecordError(f"{name}: required fields must be among the fields")
    date_field = raw.get("date_field")
    if date_field is not None and fields.get(date_field) not in ("date", "datetime"):
        raise RecordError(f"{name}: date_field must be a date or datetime field")
    return Collection(name, dict(fields), required, date_field, str(raw.get("description") or ""))


def client_origin(client: str) -> Origin:
    """Where data a client app wrote comes from. Never the owner's own words."""
    return Origin(f"client:{client}", None, False, frozenset({f"client:{client}"}))


@dataclass
class Record:
    id: str
    collection: str
    data: dict
    label: Label
    writer: str
    created: str
    updated: str
    extra: dict = field(default_factory=dict)

    def value(self) -> Value:
        """For plans: every field carries the record's label."""
        lab = self.label
        fields = {k: Value([Value(x, lab) for x in v] if isinstance(v, list) else v, lab)
                  for k, v in self.data.items()}
        fields["id"] = Value(self.id, lab)
        return Value(fields, lab)


def _label_json(label: Label) -> str:
    return json.dumps(sorted((_origin_to_dict(o) for o in label.origins), key=lambda d: d["source"]),
                      ensure_ascii=False)


def _label_from(text: str) -> Label:
    return Label(frozenset(_origin_from_dict(d) for d in json.loads(text or "[]")))


def writer_for(label: Label) -> str:
    clients = sorted(o.source.removeprefix("client:") for o in label.origins if o.source.startswith("client:"))
    if clients:
        return clients[0]
    return "owner" if label.is_empty else "hester"


def _fts_query(text: str) -> str | None:
    words = re.findall(r"\w+", text, flags=re.UNICODE)[:10]
    return " ".join(f'"{w}"*' for w in words) or None


class Records:
    def __init__(self, path: str | Path, extra: dict[str, Collection] | None = None) -> None:
        self.path = str(path)
        self.collections: dict[str, Collection] = {**BUILTIN, **(extra or {})}
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS records (
            n INTEGER PRIMARY KEY AUTOINCREMENT, collection TEXT NOT NULL, data TEXT NOT NULL,
            label TEXT NOT NULL, writer TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
            sort TEXT, deleted INTEGER NOT NULL DEFAULT 0)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS records_coll ON records(collection, deleted, sort)")
        try:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(text)")
            self.fts = True
        except sqlite3.OperationalError:  # an SQLite built without FTS5: plain LIKE instead
            self.fts = False
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---------------------------------------------------------- collections

    def collection(self, name: str) -> Collection:
        c = self.collections.get(name)
        if c is None:
            raise RecordError(f"no collection {name!r}; there are: {', '.join(sorted(self.collections))}")
        return c

    def counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT collection, COUNT(*) FROM records WHERE deleted=0 GROUP BY collection")
        found = dict(rows.fetchall())
        return {name: found.get(name, 0) for name in sorted(self.collections)}

    # ---------------------------------------------------------- writing

    def save(self, collection: str, data: Any, label: Label, now: datetime, writer: str | None = None) -> Record:
        coll = self.collection(collection)
        clean = {k: v for k, v in coll.check(data).items() if v is not None}
        stamp = now.isoformat(timespec="seconds")
        with _lock:
            cur = self.db.execute(
                "INSERT INTO records (collection, data, label, writer, created, updated, sort) VALUES (?,?,?,?,?,?,?)",
                (collection, json.dumps(clean, ensure_ascii=False), _label_json(label),
                 writer or writer_for(label), stamp, stamp, self._sort(coll, clean, stamp)))
            n = cur.lastrowid
            self._index(n, clean)
            self.db.commit()
        return self.get(f"r{n}")

    def update(self, rid: str, data: Any, label: Label, now: datetime) -> Record:
        """Change some fields. The record's label becomes old | new."""
        rec = self.get(rid)
        coll = self.collection(rec.collection)
        merged = {**rec.data, **coll.check(data, partial=True)}
        merged = {k: v for k, v in merged.items() if v is not None}
        coll.check(merged)
        stamp = now.isoformat(timespec="seconds")
        with _lock:
            self.db.execute("UPDATE records SET data=?, label=?, updated=?, sort=? WHERE n=?",
                            (json.dumps(merged, ensure_ascii=False), _label_json(rec.label | label), stamp,
                             self._sort(coll, merged, rec.created), _num(rid)))
            self._index(_num(rid), merged)
            self.db.commit()
        return self.get(rid)

    def delete(self, rid: str) -> None:
        self.get(rid)
        with _lock:
            self.db.execute("UPDATE records SET deleted=1 WHERE n=?", (_num(rid),))
            if self.fts:
                self.db.execute("DELETE FROM records_fts WHERE rowid=?", (_num(rid),))
            self.db.commit()

    def _sort(self, coll: Collection, data: dict, created: str) -> str:
        return str(data.get(coll.date_field) or created) if coll.date_field else created

    def _index(self, n: int, data: dict) -> None:
        if not self.fts:
            return
        text = " ".join(" ".join(v) if isinstance(v, list) else str(v) for v in data.values())
        self.db.execute("DELETE FROM records_fts WHERE rowid=?", (n,))
        self.db.execute("INSERT INTO records_fts (rowid, text) VALUES (?, ?)", (n, text))

    # ---------------------------------------------------------- reading

    def get(self, rid: str) -> Record:
        row = self.db.execute("SELECT n, collection, data, label, writer, created, updated FROM records "
                              "WHERE n=? AND deleted=0", (_num(rid),)).fetchone()
        if row is None:
            raise RecordError(f"no record {rid}")
        return _record(row)

    def query(self, collection: str, *, text: str | None = None, where: dict | None = None,
              since: str | None = None, until: str | None = None, limit: int = 50) -> list[Record]:
        """Newest first (by the collection's date field, or when saved)."""
        coll = self.collection(collection)
        sql = ["SELECT n, collection, data, label, writer, created, updated FROM records WHERE deleted=0 "
               "AND collection=?"]
        args: list[Any] = [collection]
        if text and text.strip():
            q = _fts_query(text)
            if q and self.fts:
                sql.append("AND n IN (SELECT rowid FROM records_fts WHERE records_fts MATCH ?)")
                args.append(q)
            else:
                sql.append("AND data LIKE ?")
                args.append(f"%{text.strip()}%")
        if since:
            sql.append("AND sort >= ?")
            args.append(since)
        if until:
            sql.append("AND sort < ?")
            args.append(until)
        sql.append("ORDER BY sort DESC, n DESC")
        rows = [_record(r) for r in self.db.execute(" ".join(sql), args).fetchall()]
        for key, want in (where or {}).items():
            if key not in coll.fields:
                raise RecordError(f"{collection}: unknown field {key!r}")
            rows = [r for r in rows if _matches(r.data.get(key), want)]
        return rows[:max(1, min(int(limit), MAX_RECORDS_PER_QUERY))]

    def all(self) -> list[Record]:
        rows = self.db.execute("SELECT n, collection, data, label, writer, created, updated FROM records "
                               "WHERE deleted=0 ORDER BY n").fetchall()
        return [_record(r) for r in rows]


def _matches(have: Any, want: Any) -> bool:
    if isinstance(have, list):
        return any(str(x).lower() == str(want).lower() for x in have)
    if isinstance(have, str) and isinstance(want, str):
        return have.lower() == want.lower()
    return have == want


def _num(rid: str) -> int:
    if not isinstance(rid, str) or not re.fullmatch(r"r\d{1,12}", rid):
        raise RecordError(f"a record id looks like r12, not {rid!r}")
    return int(rid[1:])


def _record(row) -> Record:
    n, collection, data, label, writer, created, updated = row
    return Record(f"r{n}", collection, json.loads(data), _label_from(label), writer, created, updated)


def load_collections(folder: str | Path) -> dict[str, Collection]:
    """The owner's own collections: one YAML file each in `collections/`."""
    import yaml
    out: dict[str, Collection] = {}
    p = Path(folder)
    if not p.is_dir():
        return out
    for f in sorted(p.glob("*.yaml")):
        c = parse_collection(yaml.safe_load(f.read_text(encoding="utf-8")))
        if c.name in BUILTIN:
            raise RecordError(f"{f.name}: {c.name} is a built-in collection")
        out[c.name] = c
    return out
