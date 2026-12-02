"""One person's Hester folder: its settings, its secrets and its Telegram chat.

    config.yaml rules/ categories.yaml .env state.sqlite flows.jsonl

Used by the setup wizard (agent/wizard.py). Secrets are written to .env and
never read back for display.
"""

from __future__ import annotations

import imaplib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import dotenv

SECRET_KEYS = ("OPENROUTER_API_KEY", "AGENT_IMAP_PASSWORD", "TELEGRAM_BOT_TOKEN")
MODELS = ("anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5", "anthropic/claude-haiku-5.5")


class FolderError(ValueError):
    pass


@dataclass
class Settings:
    """What the owner chooses. Secrets are separate (never shown)."""
    email: str
    model: str = MODELS[0]
    days: int = 7
    timeout_seconds: int = 300
    max_per_hour: int = 10
    mailbox_actions: bool = True

    def check(self) -> None:
        if not re.fullmatch(r"[^@\s\"']+@[^@\s\"']+\.[A-Za-z]{2,}", self.email or ""):
            raise FolderError("That email address isn't valid")
        if self.model not in MODELS:
            raise FolderError("Unknown model")
        for name, value, lo, hi in (("Days", self.days, 1, 60), ("Approval timeout", self.timeout_seconds, 30, 3600),
                                    ("Questions per hour", self.max_per_hour, 1, 100)):
            if not lo <= value <= hi:
                raise FolderError(f"{name}: between {lo} and {hi}")


@dataclass
class Folder:
    path: Path

    def __post_init__(self) -> None:
        self.path = Path(self.path)

    # ------------------------------------------------------------ config

    def config(self) -> dict:
        return yaml.safe_load((self.path / "config.yaml").read_text(encoding="utf-8")) or {}

    def write_config(self, cfg: dict) -> None:
        path = self.path / "config.yaml"
        tmp = path.with_suffix(".tmp")
        tmp.write_text("# Written by Hester setup. Secrets are in .env.\n"
                       + yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
        tmp.replace(path)

    def settings(self) -> Settings:
        cfg = self.config()
        return Settings(
            email=cfg.get("source", {}).get("user", ""),
            model=cfg.get("models", {}).get("model", MODELS[0]),
            days=int(cfg.get("source", {}).get("days", 7)),
            timeout_seconds=int(cfg.get("approvals", {}).get("timeout_seconds", 300)),
            max_per_hour=int(cfg.get("approvals", {}).get("max_per_hour", 10)),
            mailbox_actions="mailbox_actions" in cfg,
        )

    def save_settings(self, s: Settings) -> None:
        s.check()
        cfg = self.config()
        # The mailbox-actions block is kept aside when switched off, so it comes back as it was.
        if s.mailbox_actions and "mailbox_actions" not in cfg:
            cfg["mailbox_actions"] = cfg.pop("_mailbox_actions_off", None) or {
                "type": "imap", "host": "imap.gmail.com", "password_env": "AGENT_IMAP_PASSWORD",
                "mailbox": "INBOX", "archive_to": "[Gmail]/All Mail", "trash_to": "[Gmail]/Trash", "labels": "gmail"}
        elif not s.mailbox_actions and "mailbox_actions" in cfg:
            cfg["_mailbox_actions_off"] = cfg.pop("mailbox_actions")
        for block in ("source", "outbox", "mailbox_actions"):
            if block in cfg:
                cfg[block]["user"] = s.email
        cfg["outbox"]["sender"] = s.email
        cfg["source"]["days"] = s.days
        cfg.setdefault("approvals", {}).update(timeout_seconds=s.timeout_seconds, max_per_hour=s.max_per_hour)
        cfg.setdefault("models", {})["model"] = s.model
        self.write_config(cfg)

    def chat_id(self) -> int:
        return int(self.config().get("approvals", {}).get("chat_id") or 0)

    def set_chat_id(self, chat_id: int) -> None:
        cfg = self.config()
        cfg.setdefault("approvals", {})["chat_id"] = int(chat_id)
        self.write_config(cfg)

    # ------------------------------------------------------------ secrets

    def _env(self) -> dict[str, str]:
        path = self.path / ".env"
        return dotenv.parse(path.read_text(encoding="utf-8-sig")) if path.exists() else {}

    def secrets_set(self) -> dict[str, bool]:
        env = self._env()
        return {k: bool(env.get(k)) for k in SECRET_KEYS}

    def set_secrets(self, secrets: dict[str, str]) -> None:
        """Replace the secrets given; an empty value keeps the old one."""
        env = self._env()
        for key, value in secrets.items():
            if key not in SECRET_KEYS:
                raise FolderError(f"unknown secret {key}")
            value = (value or "").strip()
            if any(c in value for c in "\r\n\"'"):
                raise FolderError("Invalid secret value")
            if value:
                env[key] = value.replace(" ", "") if key == "AGENT_IMAP_PASSWORD" else value  # Gmail shows it in groups of 4
        path = self.path / ".env"
        tmp = path.with_suffix(".tmp")
        tmp.write_text("# Written by Hester setup. Never commit or paste these.\n"
                       + "".join(f"{k}={env[k]}\n" for k in SECRET_KEYS if env.get(k)), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)

    def secret(self, key: str) -> str:
        """For server-side calls only (Telegram setup). Never show it."""
        return self._env().get(key, "")


def check_gmail(email: str, password: str, *, connect=imaplib.IMAP4_SSL) -> str | None:
    """Try to log in to Gmail. None if it worked, else a short reason."""
    try:
        conn = connect("imap.gmail.com", 993, timeout=20)
    except OSError as e:
        return f"Can't connect to Gmail ({type(e).__name__})"
    try:
        conn.login(email, password)
        return None
    except imaplib.IMAP4.error:
        return "Gmail didn't accept the password. Make sure it's an app password (16 letters), not your regular password."
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def find_start_chat(call, code: str) -> tuple[int, str] | None:
    """The chat that sent "/start <code>" to the bot (from the t.me link with
    the code). Only that person can be the owner: someone else who just wrote
    to the bot does not have the code."""
    found = None
    for update in call("getUpdates", {"timeout": 0, "allowed_updates": ["message"]}):
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type", "private") == "private" and (msg.get("text") or "").strip() == f"/start {code}":
            found = (chat["id"], chat.get("first_name") or chat.get("username") or "")
    return found
