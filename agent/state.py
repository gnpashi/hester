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
"unverified sender" warning when it goes off).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

MAX_ATTEMPTS = 3
MAX_REMINDERS = 100  # pending at once: a loop over emails can't flood the owner
REPEATS = {"day": timedelta(days=1), "week": timedelta(weeks=1)}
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
        """)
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
                     thread: int = 0) -> int:
        if every is not None and every not in REPEATS:
            raise ValueError(f"every must be one of {sorted(REPEATS)}")
        if len(self.reminders()) >= MAX_REMINDERS:
            raise ValueError(f"there are already {MAX_REMINDERS} reminders waiting")
        cur = self.db.execute("INSERT INTO reminders (due, text, every, thread, label) VALUES (?, ?, ?, ?, ?)",
                              (due.isoformat(timespec="seconds"), text, every, thread,
                               json.dumps(label, ensure_ascii=False)))
        self.db.commit()
        return int(cur.lastrowid)

    def reminders(self) -> list[dict]:
        """Every waiting reminder, the soonest first."""
        rows = self.db.execute("SELECT id, due, text, every, thread, label FROM reminders ORDER BY due, id")
        return [{"id": r[0], "due": datetime.fromisoformat(r[1]), "text": r[2], "every": r[3], "thread": r[4],
                 "label": json.loads(r[5])} for r in rows]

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
