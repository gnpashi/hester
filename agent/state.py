"""What earlier runs already did, in a local SQLite file.

Two things are remembered, never mail content:

  * seen items: email ids a run has already fetched, so `fetch {"new": true}`
    gives only mail that arrived since. An email the model failed on is not
    marked seen, so the next run tries it again, up to MAX_ATTEMPTS times.
  * done actions: (action, destinations, source emails) that was sent, or that
    the owner rejected. A later run does not send the same reply twice and
    does not ask again about something already rejected.

And the owner's reminders: when, the text, which chat thread, and the label
summary of the text (so a reminder built from an email still carries the
"unverified sender" warning when it goes off). A reminder with `request` set
is a scheduled task: when it is due, its text runs as a request, as if the
owner had typed it.

And the owner's memory: short facts the owner asked the agent to remember.
Only the owner's own words go in (agent/owner_actions.py refuses anything that
came from an email), because the planner reads them on every request. The
same goes for the owner's standing instructions (how to work and answer).

And a log of the owner's own typed requests, and the suggestions made to
them, for LOG_DAYS days, so the planner can notice habits.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

MAX_ATTEMPTS = 3
MAX_REMINDERS = 100  # pending at once: a loop over emails can't flood the owner
REPEATS = {"day": timedelta(days=1), "week": timedelta(weeks=1)}
MAX_FACTS = 200
MAX_FACT_CHARS = 300
MAX_INSTRUCTIONS = 50
MAX_INSTRUCTION_CHARS = 300
LOG_DAYS = 30
LOG_MAX = 300
LOG_CHARS = 200
REQUEST = "request"
SUGGESTION = "suggestion"
SENT = "sent"
REJECTED = "rejected"


def action_key(action: str, targets: tuple[str, ...] | list[str], sources: frozenset[str] | set[str]) -> str | None:
    """None when the data has no source email: a constant the plan wrote is
    not "about" any email, so there is nothing to remember it by."""
    if not sources:
        return None
    return json.dumps([action, sorted(targets), sorted(sources)], ensure_ascii=False)


class State:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self.db = sqlite3.connect(self.path, timeout=30)  # parallel sessions share the file
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS seen_items (item_id TEXT PRIMARY KEY, seen_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS failed_items (item_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS done_actions (
                key TEXT PRIMARY KEY, status TEXT NOT NULL, at TEXT NOT NULL, run TEXT
            );
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT, due TEXT NOT NULL, text TEXT NOT NULL,
                every TEXT, thread INTEGER NOT NULL DEFAULT 0, label TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS instructions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS request_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL
            );
        """)
        try:  # state files from before scheduled tasks
            self.db.execute("ALTER TABLE reminders ADD COLUMN request INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # already there
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------ items

    def seen_ids(self) -> set[str]:
        return {row[0] for row in self.db.execute("SELECT item_id FROM seen_items")}

    def finish_items(self, fetched: set[str], failed: set[str], now: datetime) -> None:
        """Mark this run's fetched items as seen, except ones the model failed on
        (retried next time, until they have failed MAX_ATTEMPTS times)."""
        at = now.isoformat(timespec="seconds")
        done = set(fetched) - set(failed)
        for item_id in failed:
            row = self.db.execute("SELECT attempts FROM failed_items WHERE item_id = ?", (item_id,)).fetchone()
            attempts = (row[0] if row else 0) + 1
            self.db.execute("INSERT OR REPLACE INTO failed_items VALUES (?, ?)", (item_id, attempts))
            if attempts >= MAX_ATTEMPTS:
                done.add(item_id)
        self.db.executemany("INSERT OR IGNORE INTO seen_items VALUES (?, ?)", [(i, at) for i in sorted(done)])
        self.db.commit()

    # ------------------------------------------------------------ actions

    def done(self, key: str) -> str | None:
        row = self.db.execute("SELECT status FROM done_actions WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def record(self, key: str, status: str, now: datetime, run: str | None = None) -> None:
        self.db.execute("INSERT OR REPLACE INTO done_actions VALUES (?, ?, ?, ?)",
                        (key, status, now.isoformat(timespec="seconds"), run))
        self.db.commit()

    def forget_rejections(self) -> int:
        """`--again`: ask once more about everything that was rejected."""
        n = self.db.execute("DELETE FROM done_actions WHERE status = ?", (REJECTED,)).rowcount
        self.db.commit()
        return n


    # ------------------------------------------------------------ reminders

    def add_reminder(self, due: datetime, text: str, label: dict, every: str | None = None,
                     thread: int = 0, request: bool = False) -> int:
        if every is not None and every not in REPEATS:
            raise ValueError(f"every must be one of {sorted(REPEATS)}")
        if len(self.reminders()) >= MAX_REMINDERS:
            raise ValueError(f"there are already {MAX_REMINDERS} reminders waiting")
        cur = self.db.execute("INSERT INTO reminders (due, text, every, thread, label, request) "
                              "VALUES (?, ?, ?, ?, ?, ?)",
                              (due.isoformat(timespec="seconds"), text, every, thread,
                               json.dumps(label, ensure_ascii=False), int(request)))
        self.db.commit()
        return int(cur.lastrowid)

    def reminders(self) -> list[dict]:
        """Every waiting reminder, the soonest first."""
        rows = self.db.execute("SELECT id, due, text, every, thread, label, request FROM reminders "
                               "ORDER BY due, id")
        return [{"id": r[0], "due": datetime.fromisoformat(r[1]), "text": r[2], "every": r[3], "thread": r[4],
                 "label": json.loads(r[5]), "request": bool(r[6])} for r in rows]

    def due_reminders(self, now: datetime) -> list[dict]:
        return [r for r in self.reminders() if r["due"] <= now]

    def reminder_done(self, reminder: dict, now: datetime) -> None:
        """After it went off: gone, or moved to its next time if it repeats."""
        if reminder["every"] in REPEATS:
            due = reminder["due"]
            while due <= now:
                due += REPEATS[reminder["every"]]
            self.db.execute("UPDATE reminders SET due = ? WHERE id = ?", (due.isoformat(timespec="seconds"),
                                                                         reminder["id"]))
        else:
            self.db.execute("DELETE FROM reminders WHERE id = ?", (reminder["id"],))
        self.db.commit()

    def cancel_reminder(self, reminder_id: int) -> bool:
        n = self.db.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,)).rowcount
        self.db.commit()
        return n > 0

    # ------------------------------------------------------------ memory

    def add_fact(self, text: str, now: datetime) -> int:
        text = " ".join(text.split())
        if not text:
            raise ValueError("there is nothing to remember")
        if len(text) > MAX_FACT_CHARS:
            raise ValueError(f"a fact can be at most {MAX_FACT_CHARS} characters")
        if len(self.facts()) >= MAX_FACTS:
            raise ValueError(f"memory is full ({MAX_FACTS} facts): forget some first")
        for f in self.facts():
            if f["text"] == text:
                return f["id"]  # already remembered
        cur = self.db.execute("INSERT INTO memory (text, at) VALUES (?, ?)", (text, now.isoformat(timespec="seconds")))
        self.db.commit()
        return int(cur.lastrowid)

    def facts(self) -> list[dict]:
        """Every fact, the oldest first."""
        return [{"id": r[0], "text": r[1], "at": r[2]}
                for r in self.db.execute("SELECT id, text, at FROM memory ORDER BY id")]

    def forget_fact(self, fact_id: int) -> bool:
        n = self.db.execute("DELETE FROM memory WHERE id = ?", (fact_id,)).rowcount
        self.db.commit()
        return n > 0

    # ------------------------------------------------------------ standing instructions
    #
    # How the owner wants Hester to work and answer ("summaries: one line per
    # email"). Like memory, only from the owner's own words; every model that
    # writes for the owner sees them.

    def add_instruction(self, text: str, now: datetime) -> int:
        text = " ".join(text.split())
        if not text:
            raise ValueError("the instruction is empty")
        if len(text) > MAX_INSTRUCTION_CHARS:
            raise ValueError(f"an instruction can be at most {MAX_INSTRUCTION_CHARS} characters")
        current = self.instructions()
        for i in current:
            if i["text"] == text:
                return i["id"]
        if len(current) >= MAX_INSTRUCTIONS:
            raise ValueError(f"there are already {MAX_INSTRUCTIONS} instructions: remove some first")
        cur = self.db.execute("INSERT INTO instructions (text, at) VALUES (?, ?)",
                              (text, now.isoformat(timespec="seconds")))
        self.db.commit()
        return int(cur.lastrowid)

    def instructions(self) -> list[dict]:
        return [{"id": r[0], "text": r[1], "at": r[2]}
                for r in self.db.execute("SELECT id, text, at FROM instructions ORDER BY id")]

    def remove_instruction(self, instruction_id: int) -> bool:
        n = self.db.execute("DELETE FROM instructions WHERE id = ?", (instruction_id,)).rowcount
        self.db.commit()
        return n > 0

    # ------------------------------------------------------------ what the owner asks
    #
    # The owner's own typed requests (and the suggestions made to them), so
    # the planner can notice habits ("you ask this every morning"). Never mail
    # content: a request is the owner's words. Kept LOG_DAYS days.

    def log(self, kind: str, text: str, now: datetime) -> None:
        text = " ".join(text.split())[:LOG_CHARS]
        if not text:
            return
        self.db.execute("INSERT INTO request_log (at, kind, text) VALUES (?, ?, ?)",
                        (now.isoformat(timespec="minutes"), kind, text))
        self.db.execute("DELETE FROM request_log WHERE at < ?",
                        ((now - timedelta(days=LOG_DAYS)).isoformat(timespec="minutes"),))
        self.db.execute("DELETE FROM request_log WHERE id NOT IN "
                        "(SELECT id FROM request_log ORDER BY id DESC LIMIT ?)", (LOG_MAX,))
        self.db.commit()

    def recent_log(self, limit: int = 40) -> list[dict]:
        """The newest `limit` entries, oldest first."""
        rows = self.db.execute("SELECT at, kind, text FROM request_log ORDER BY id DESC LIMIT ?", (limit,))
        return [{"at": r[0], "kind": r[1], "text": r[2]} for r in rows][::-1]
