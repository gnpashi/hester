"""The agents one Hester server runs, and their bot processes.

Layout under the admin home folder:
    admin.json                 the admin password hash (see web.py)
    agents/<name>/             one folder per agent, as `python -m agent init` makes it
        config.yaml rules/ categories.yaml .env state.sqlite flows.jsonl
        enabled                present = the bot should be running
        bot.out                the bot's own output (last part only)

Each agent's bot is a separate process that gets only a minimal environment:
it reads its own secrets from its own .env, never from the admin process.
Secrets are written to .env and never read back into a page.
"""

from __future__ import annotations

import hashlib
import hmac
import imaplib
import json
import os
import re
import secrets as _secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .. import dotenv
from ..setup import init_folder

NAME = re.compile(r"[a-z][a-z0-9-]{1,30}")
SECRET_KEYS = ("OPENROUTER_API_KEY", "AGENT_IMAP_PASSWORD", "TELEGRAM_BOT_TOKEN")
MODELS = ("anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5", "anthropic/claude-haiku-5.5")
OUT_MAX_BYTES = 200_000
INVITE_DAYS = 7
_ENV_PASS = ("PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TZ", "HOME", "USERPROFILE", "TEMP", "TMP")


class AgentError(ValueError):
    pass


@dataclass
class Settings:
    """What the admin chooses for an agent. Secrets are separate (never shown)."""
    email: str
    model: str = MODELS[0]
    days: int = 7
    timeout_seconds: int = 300
    max_per_hour: int = 10
    mailbox_actions: bool = True

    def check(self) -> None:
        if not re.fullmatch(r"[^@\s\"']+@[^@\s\"']+\.[A-Za-z]{2,}", self.email or ""):
            raise AgentError("That email address isn't valid")
        if self.model not in MODELS:
            raise AgentError("Unknown model")
        for name, value, lo, hi in (("Days", self.days, 1, 60), ("Approval timeout", self.timeout_seconds, 30, 3600),
                                    ("Questions per hour", self.max_per_hour, 1, 100)):
            if not lo <= value <= hi:
                raise AgentError(f"{name}: between {lo} and {hi}")


@dataclass
class AgentInfo:
    name: str
    settings: Settings
    secrets_set: dict[str, bool]
    chat_id: int
    enabled: bool
    status: str  # running | stopped | crashed | starting
    last_exit: int | None = None
    restarts: int = 0


@dataclass
class _Proc:
    popen: subprocess.Popen | None = None
    started: float = 0.0
    restarts: int = 0
    last_exit: int | None = None
    next_try: float = 0.0


@dataclass
class AgentManager:
    home: Path
    python: str = sys.executable
    clock: callable = time.monotonic
    # How bots run: None = a local process each (development, no Docker);
    # a DockerRunner = a container each (the server). launch=False only flips
    # the "enabled" flag and leaves the running to another process: used by the
    # public join container, which has no access to Docker.
    runner: object = None
    launch: bool = True
    _procs: dict[str, _Proc] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def __post_init__(self) -> None:
        self.home = Path(self.home)
        (self.home / "agents").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ folders

    def folder(self, name: str) -> Path:
        if not NAME.fullmatch(name or ""):
            raise AgentError("Name: lowercase letters, digits and -, 2-31 characters, starting with a letter")
        return self.home / "agents" / name

    def names(self) -> list[str]:
        return sorted(p.name for p in (self.home / "agents").iterdir()
                      if p.is_dir() and NAME.fullmatch(p.name) and (p / "config.yaml").exists())

    def create(self, name: str, settings: Settings, secrets: dict[str, str]) -> None:
        settings.check()
        dest = self.folder(name)
        if dest.exists():
            raise AgentError("There's already an agent with this name")
        try:
            init_folder(dest, settings.email)
            self.save_settings(name, settings)
            self.set_secrets(name, secrets)
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise

    def delete(self, name: str) -> None:
        self.stop(name)
        shutil.rmtree(self.folder(name))

    def _config(self, name: str) -> dict:
        return yaml.safe_load((self.folder(name) / "config.yaml").read_text(encoding="utf-8")) or {}

    def _write_config(self, name: str, cfg: dict) -> None:
        path = self.folder(name) / "config.yaml"
        tmp = path.with_suffix(".tmp")
        tmp.write_text("# Managed by the Hester admin page. Secrets are in .env.\n"
                       + yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
        tmp.replace(path)

    def settings(self, name: str) -> Settings:
        cfg = self._config(name)
        return Settings(
            email=cfg.get("source", {}).get("user", ""),
            model=cfg.get("models", {}).get("model", MODELS[0]),
            days=int(cfg.get("source", {}).get("days", 7)),
            timeout_seconds=int(cfg.get("approvals", {}).get("timeout_seconds", 300)),
            max_per_hour=int(cfg.get("approvals", {}).get("max_per_hour", 10)),
            mailbox_actions="mailbox_actions" in cfg,
        )

    def save_settings(self, name: str, s: Settings) -> None:
        s.check()
        cfg = self._config(name)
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
        self._write_config(name, cfg)

    def chat_id(self, name: str) -> int:
        return int(self._config(name).get("approvals", {}).get("chat_id") or 0)

    def set_chat_id(self, name: str, chat_id: int) -> None:
        cfg = self._config(name)
        cfg.setdefault("approvals", {})["chat_id"] = int(chat_id)
        self._write_config(name, cfg)

    # ------------------------------------------------------------ secrets

    def _env(self, name: str) -> dict[str, str]:
        path = self.folder(name) / ".env"
        return dotenv.parse(path.read_text(encoding="utf-8-sig")) if path.exists() else {}

    def secrets_set(self, name: str) -> dict[str, bool]:
        env = self._env(name)
        return {k: bool(env.get(k)) for k in SECRET_KEYS}

    def set_secrets(self, name: str, secrets: dict[str, str]) -> None:
        """Replace the secrets given; an empty value keeps the old one."""
        env = self._env(name)
        for key, value in secrets.items():
            if key not in SECRET_KEYS:
                raise AgentError(f"unknown secret {key}")
            value = (value or "").strip()
            if any(c in value for c in "\r\n\"'"):
                raise AgentError("Invalid secret value")
            if value:
                env[key] = value.replace(" ", "") if key == "AGENT_IMAP_PASSWORD" else value  # Gmail shows it in groups of 4
        path = self.folder(name) / ".env"
        tmp = path.with_suffix(".tmp")
        tmp.write_text("# Written by the Hester admin page. Never commit or paste these.\n"
                       + "".join(f"{k}={env[k]}\n" for k in SECRET_KEYS if env.get(k)), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)

    def secret(self, name: str, key: str) -> str:
        """For server-side calls only (Telegram setup). Never put this in a page."""
        return self._env(name).get(key, "")

    # ------------------------------------------------------------ invitations

    def create_invite(self, name: str) -> tuple[str, str]:
        """A link for the person to fill in their own Gmail app password and
        connect Telegram. Returns (link token, Telegram start code). Only a hash
        of the link token is stored; a new invite replaces the old one."""
        token, code = _secrets.token_urlsafe(32), _secrets.token_hex(8)
        data = {"hash": hashlib.sha256(token.encode()).hexdigest(), "code": code,
                "expires": time.time() + INVITE_DAYS * 86400}
        path = self.folder(name) / "invite.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return token, code

    def _invite(self, name: str) -> dict | None:
        path = self.folder(name) / "invite.json"
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if data.get("expires", 0) > time.time() else None

    def invite_for(self, token: str) -> str | None:
        """The agent this link belongs to, if it is valid and not used up."""
        digest = hashlib.sha256((token or "").encode()).hexdigest()
        for name in self.names():
            data = self._invite(name)
            if data and hmac.compare_digest(data["hash"], digest):
                return name
        return None

    def invite_code(self, name: str) -> str | None:
        data = self._invite(name)
        return data["code"] if data else None

    def invite_pending(self, name: str) -> bool:
        return self._invite(name) is not None

    def end_invite(self, name: str) -> None:
        (self.folder(name) / "invite.json").unlink(missing_ok=True)

    # ------------------------------------------------------------ processes

    def missing(self, name: str) -> list[str]:
        """What still has to be filled in before the bot can start."""
        need = [k for k, ok in self.secrets_set(name).items() if not ok]
        if not self.chat_id(name):
            need.append("TELEGRAM_CHAT")
        return need

    def start(self, name: str) -> None:
        if self.missing(name):
            raise AgentError("Some details are missing (see the agent's page)")
        (self.folder(name) / "enabled").touch()
        if not self.launch:
            return
        if self.runner is not None:
            self.runner.start(name)
            return
        with self._lock:
            self._procs.setdefault(name, _Proc()).next_try = 0
        self.supervise()

    def stop(self, name: str) -> None:
        (self.folder(name) / "enabled").unlink(missing_ok=True)
        if self.runner is not None and self.launch:
            self.runner.remove(name)
            return
        with self._lock:
            p = self._procs.pop(name, None)
        if p and p.popen and p.popen.poll() is None:
            p.popen.terminate()
            try:
                p.popen.wait(10)
            except subprocess.TimeoutExpired:
                p.popen.kill()

    def restart(self, name: str) -> None:
        self.stop(name)
        self.start(name)

    def _launch(self, name: str) -> subprocess.Popen:
        folder = self.folder(name)
        out = folder / "bot.out"
        if out.exists() and out.stat().st_size > OUT_MAX_BYTES:
            out.replace(folder / "bot.out.1")
        env = {k: v for k, v in os.environ.items() if k in _ENV_PASS}  # no secrets from the admin process
        env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        code_root = str(Path(__file__).resolve().parent.parent.parent)
        env["PYTHONPATH"] = code_root
        with open(out, "ab") as fh:
            fh.write(f"\n--- started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
            return subprocess.Popen([self.python, "-m", "agent", "bot", "--config", str(folder / "config.yaml")],
                                    cwd=code_root, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL)

    def supervise(self) -> None:
        """Start enabled bots that are not running; restart crashed ones with a
        growing wait (5 s, 10 s, ... up to 5 minutes). With containers, Docker
        restarts crashed ones itself; this only makes the containers match the
        "enabled" flags (e.g. after someone finished their invite)."""
        if not self.launch:
            return
        if self.runner is not None:
            for name in self.names():
                enabled = (self.folder(name) / "enabled").exists()
                state = self.runner.status(name)[0]
                if enabled and state == "stopped" and not self.missing(name):
                    self.runner.start(name)
                elif not enabled and state != "stopped":
                    self.runner.remove(name)
            return
        now = self.clock()
        with self._lock:
            for name in self.names():
                enabled = (self.folder(name) / "enabled").exists()
                p = self._procs.setdefault(name, _Proc())
                running = p.popen is not None and p.popen.poll() is None
                if p.popen is not None and not running and p.last_exit is None:
                    p.last_exit = p.popen.returncode
                    if now - p.started > 600:
                        p.restarts = 0  # it ran fine for a while: start the wait over
                    p.restarts += 1
                    p.next_try = now + min(300, 5 * 2 ** (p.restarts - 1))
                if enabled and not running and now >= p.next_try and not self.missing(name):
                    p.popen, p.started, p.last_exit = self._launch(name), now, None

    def run_supervisor(self, every: float = 5.0) -> threading.Thread:
        def loop():
            while True:
                try:
                    self.supervise()
                except Exception as e:  # never let the supervisor die
                    print(f"supervisor: {type(e).__name__}: {e}", file=sys.stderr)
                time.sleep(every)
        t = threading.Thread(target=loop, daemon=True, name="hester-supervisor")
        t.start()
        return t

    def stop_all(self) -> None:
        if self.runner is not None:
            return  # containers keep running when the admin page restarts
        with self._lock:
            names = list(self._procs)
        for name in names:
            p = self._procs.get(name)
            if p and p.popen and p.popen.poll() is None:
                p.popen.terminate()

    def info(self, name: str) -> AgentInfo:
        if self.runner is not None:
            enabled = (self.folder(name) / "enabled").exists()
            try:
                status, last_exit, restarts = self.runner.status(name)
            except Exception:
                status, last_exit, restarts = "unknown", None, 0
            if status == "stopped" and enabled:
                status = "starting"
            return AgentInfo(name, self.settings(name), self.secrets_set(name), self.chat_id(name), enabled, status,
                             last_exit, restarts)
        with self._lock:
            p = self._procs.get(name, _Proc())
            running = p.popen is not None and p.popen.poll() is None
        enabled = (self.folder(name) / "enabled").exists()
        if running:
            status = "running"
        elif enabled and p.last_exit not in (None,):
            status = "crashed"
        elif enabled:
            status = "starting"
        else:
            status = "stopped"
        return AgentInfo(name, self.settings(name), self.secrets_set(name), self.chat_id(name), enabled, status,
                         p.last_exit, p.restarts)

    def output_tail(self, name: str, lines: int = 40) -> str:
        if self.runner is not None:
            try:
                return self.runner.logs(name, lines)
            except Exception as e:
                return f"(no logs: {type(e).__name__})"
        path = self.folder(name) / "bot.out"
        if not path.exists():
            return ""
        data = path.read_bytes()[-20_000:].decode("utf-8", "replace")
        return "\n".join(data.splitlines()[-lines:])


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
