"""Who may use the website, and what apps asked for but didn't get.

  * login codes: one-time, from `./hester link` on the server, 15 minutes.
    Being able to run a command on the server is what makes you the owner.
  * a password (optional): scrypt, set on the website. After 10 wrong tries in
    15 minutes password sign-in stops for 15 minutes (a link still works).
  * passkeys (optional, HTTPS only): public keys; see passkeys.py.
  * `./hester reset-login` on the server clears the password, the passkeys and
    every session, for when a password or a device is lost.
  * sessions: a random cookie, 30 days; only its hash is stored.
  * requests: an app asked for a collection and no rule let it have it. The
    website shows them with an "Allow" button. Nothing waits on them.

Its own SQLite file (access.sqlite), next to the config.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

CODE_MINUTES = 15
SESSION_DAYS = 30
MIN_PASSWORD = 12
MAX_TRIES, LOCK_MINUTES = 10, 15
CHALLENGE_MINUTES, MAX_CHALLENGES = 5, 50
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}
_DUMMY_SALT = b"hester-no-password"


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
                CREATE TABLE IF NOT EXISTS owner (k TEXT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS failed_logins (at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS passkeys (id TEXT PRIMARY KEY, name TEXT NOT NULL, cose BLOB NOT NULL,
                    sign_count INTEGER NOT NULL, created TEXT NOT NULL, used TEXT);
                CREATE TABLE IF NOT EXISTS challenges (value TEXT PRIMARY KEY, purpose TEXT NOT NULL,
                    expires TEXT NOT NULL);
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
            self.db.commit()
        return self.new_session(now)

    def new_session(self, now: datetime) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.db.execute("INSERT INTO sessions VALUES (?, ?)", (_h(token), now.isoformat()))
            self.db.commit()
        return token

    # ---------------------------------------------------------- password

    def has_password(self) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM owner WHERE k='password'").fetchone() is not None

    def set_password(self, password: str) -> None:
        if not MIN_PASSWORD <= len(password) <= 200:
            raise ValueError(f"Use at least {MIN_PASSWORD} characters.")
        salt = secrets.token_bytes(16)
        digest = hashlib.scrypt(password.encode(), salt=salt, maxmem=64 * 1024 * 1024, **SCRYPT)
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO owner VALUES ('password', ?)",
                            (f"scrypt${salt.hex()}${digest.hex()}",))
            self.db.commit()

    def remove_password(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM owner WHERE k='password'")
            self.db.commit()

    def locked(self, now: datetime) -> bool:
        since = (now - timedelta(minutes=LOCK_MINUTES)).isoformat()
        with self.lock:
            self.db.execute("DELETE FROM failed_logins WHERE at < ?", (since,))
            n = self.db.execute("SELECT COUNT(*) FROM failed_logins").fetchone()[0]
        return n >= MAX_TRIES

    def password_ok(self, password: str, now: datetime, *, count_failure: bool = True) -> bool:
        """Right password? Wrong ones count toward the lock; while locked, every answer is no."""
        if self.locked(now):
            return False
        with self.lock:
            row = self.db.execute("SELECT v FROM owner WHERE k='password'").fetchone()
        if row:
            _, salt, want = row[0].split("$")
            salt, want = bytes.fromhex(salt), bytes.fromhex(want)
        else:
            salt, want = _DUMMY_SALT, b""  # same work, so the time doesn't tell whether one is set
        got = hashlib.scrypt(password[:200].encode(), salt=salt, maxmem=64 * 1024 * 1024, **SCRYPT)
        ok = bool(row) and hmac.compare_digest(got, want)
        with self.lock:
            if ok:
                self.db.execute("DELETE FROM failed_logins")
            elif count_failure:
                self.db.execute("INSERT INTO failed_logins VALUES (?)", (now.isoformat(),))
            self.db.commit()
        return ok

    # ---------------------------------------------------------- passkeys

    def new_challenge(self, purpose: str, now: datetime) -> str:
        value = secrets.token_urlsafe(32)
        with self.lock:
            self.db.execute("DELETE FROM challenges WHERE expires < ?", (now.isoformat(),))
            # Anyone can ask for a sign-in challenge: keep only the newest few.
            self.db.execute("""DELETE FROM challenges WHERE value NOT IN
                (SELECT value FROM challenges ORDER BY expires DESC LIMIT ?)""", (MAX_CHALLENGES - 1,))
            self.db.execute("INSERT INTO challenges VALUES (?, ?, ?)",
                            (value, purpose, (now + timedelta(minutes=CHALLENGE_MINUTES)).isoformat()))
            self.db.commit()
        return value

    def use_challenge(self, value: str, purpose: str, now: datetime) -> bool:
        with self.lock:
            row = self.db.execute("SELECT purpose, expires FROM challenges WHERE value=?", (value,)).fetchone()
            self.db.execute("DELETE FROM challenges WHERE value=?", (value,))
            self.db.commit()
        return row is not None and row[0] == purpose and row[1] >= now.isoformat()

    def passkeys(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT id, name, created, used FROM passkeys ORDER BY created").fetchall()
        return [dict(zip(("id", "name", "created", "used"), r)) for r in rows]

    def passkey(self, cred_id: str) -> tuple[bytes, int] | None:
        with self.lock:
            row = self.db.execute("SELECT cose, sign_count FROM passkeys WHERE id=?", (cred_id,)).fetchone()
        return (bytes(row[0]), row[1]) if row else None

    def add_passkey(self, cred_id: str, name: str, cose: bytes, sign_count: int, now: datetime) -> None:
        with self.lock:
            if self.db.execute("SELECT COUNT(*) FROM passkeys").fetchone()[0] >= 20:
                raise ValueError("Twenty passkeys is the most. Remove one first.")
            self.db.execute("INSERT OR REPLACE INTO passkeys VALUES (?, ?, ?, ?, ?, NULL)",
                            (cred_id, name[:60] or "Passkey", cose, sign_count, now.isoformat(timespec="seconds")))
            self.db.commit()

    def passkey_used(self, cred_id: str, sign_count: int, now: datetime) -> None:
        with self.lock:
            self.db.execute("UPDATE passkeys SET sign_count=?, used=? WHERE id=?",
                            (sign_count, now.isoformat(timespec="seconds"), cred_id))
            self.db.commit()

    def remove_passkey(self, cred_id: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM passkeys WHERE id=?", (cred_id,))
            self.db.commit()

    def reset_login(self) -> None:
        """From the server: no password, no passkeys, no sessions, no codes."""
        with self.lock:
            for table in ("owner", "failed_logins", "passkeys", "challenges", "sessions", "login_codes"):
                self.db.execute(f"DELETE FROM {table}")
            self.db.commit()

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
