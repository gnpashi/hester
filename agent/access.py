"""Who may use the website, and what apps asked for but didn't get.

  * login codes: one-time, from `./hester link` on the server, 15 minutes.
    Being able to run a command on the server is what makes you the owner.
  * sessions: a random cookie, 30 days; only its hash is stored.
  * requests: an app asked for a collection and no rule let it have it. The
    website shows them with an "Allow" button. Nothing waits on them.

Its own SQLite file (access.sqlite), next to the config.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

CODE_MINUTES = 15
SESSION_DAYS = 30


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Access:
    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS login_codes (hash TEXT PRIMARY KEY, expires TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (hash TEXT PRIMARY KEY, created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests (client TEXT NOT NULL, collection TEXT NOT NULL,
                    n INTEGER NOT NULL, first TEXT NOT NULL, last TEXT NOT NULL,
                    PRIMARY KEY (client, collection));
            """)
            self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---------------------------------------------------------- login

    def new_code(self, now: datetime) -> str:
        code = secrets.token_urlsafe(18)
        with self.lock:
            self.db.execute("DELETE FROM login_codes WHERE expires < ?", (now.isoformat(),))
            self.db.execute("INSERT INTO login_codes VALUES (?, ?)",
                            (_h(code), (now + timedelta(minutes=CODE_MINUTES)).isoformat()))
            self.db.commit()
        return code

    def use_code(self, code: str, now: datetime) -> str | None:
        """A good code is spent and becomes a session token; None otherwise."""
        if not code:
            return None
        with self.lock:
            row = self.db.execute("SELECT expires FROM login_codes WHERE hash=?", (_h(code),)).fetchone()
            self.db.execute("DELETE FROM login_codes WHERE hash=?", (_h(code),))
            if row is None or row[0] < now.isoformat():
                self.db.commit()
                return None
            token = secrets.token_urlsafe(32)
            self.db.execute("INSERT INTO sessions VALUES (?, ?)", (_h(token), now.isoformat()))
            self.db.commit()
        return token

    def session_ok(self, token: str | None, now: datetime) -> bool:
        if not token:
            return False
        with self.lock:
            row = self.db.execute("SELECT created FROM sessions WHERE hash=?", (_h(token),)).fetchone()
        return row is not None and row[0] >= (now - timedelta(days=SESSION_DAYS)).isoformat()

    def end_session(self, token: str | None) -> None:
        if token:
            with self.lock:
                self.db.execute("DELETE FROM sessions WHERE hash=?", (_h(token),))
                self.db.commit()

    def end_all_sessions(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM sessions")
            self.db.commit()

    # ---------------------------------------------------------- requests

    def asked(self, client: str, collection: str, n: int, now: datetime) -> None:
        stamp = now.isoformat(timespec="seconds")
        with self.lock:
            self.db.execute("""INSERT INTO requests VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(client, collection) DO UPDATE SET n = n + excluded.n, last = excluded.last""",
                            (client, collection, n, stamp, stamp))
            self.db.commit()

    def requests(self, client: str | None = None) -> list[dict]:
        sql, args = "SELECT client, collection, n, first, last FROM requests", ()
        if client:
            sql, args = sql + " WHERE client=?", (client,)
        with self.lock:
            rows = self.db.execute(sql + " ORDER BY last DESC", args).fetchall()
        return [dict(zip(("client", "collection", "n", "first", "last"), r)) for r in rows]

    def clear_request(self, client: str, collection: str | None = None) -> None:
        with self.lock:
            if collection is None:
                self.db.execute("DELETE FROM requests WHERE client=?", (client,))
            else:
                self.db.execute("DELETE FROM requests WHERE client=? AND collection=?", (client, collection))
            self.db.commit()
