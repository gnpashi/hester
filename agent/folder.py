"""The data folder's settings and secrets, and the checks the website runs
before saving them (mail login, AI keys).

    config.yaml rules/ categories.yaml .env records.sqlite flows.jsonl

Secrets are written to .env and never read back for display.
"""

from __future__ import annotations

import imaplib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import dotenv

SECRET_KEYS = ("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AGENT_IMAP_PASSWORD",
               "HESTER_CALENDAR_URL")
MODELS = ("anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5", "anthropic/claude-haiku-5.5")
PROVIDERS = ("openrouter", "anthropic", "openai", "ollama")


class FolderError(ValueError):
    pass


@dataclass
class Settings:
    """What the owner chooses. Secrets are separate (never shown)."""
    email: str
    model: str = MODELS[0]
    provider: str = "openrouter"
    base_url: str | None = None  # ollama
    days: int = 7

    def check(self) -> None:
        if not re.fullmatch(r"[^@\s\"']+@[^@\s\"']+\.[A-Za-z]{2,}", self.email or ""):
            raise FolderError("That email address isn't valid")
        if self.provider not in PROVIDERS:
            raise FolderError("Unknown AI provider")
        if self.provider == "openrouter" and self.model not in MODELS:
            raise FolderError("Unknown model")
        if not re.fullmatch(r"[\w.:/@-]{1,120}", self.model or ""):
            raise FolderError("A model name has no spaces")
        if not 1 <= self.days <= 60:
            raise FolderError("Days: between 1 and 60")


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
            provider=cfg.get("models", {}).get("provider", "openrouter"),
            base_url=cfg.get("models", {}).get("base_url"),
            days=int(cfg.get("source", {}).get("days", 7)),
        )

    def save_settings(self, s: Settings) -> None:
        s.check()
        cfg = self.config()
        cfg.setdefault("source", {})["user"] = s.email
        cfg["source"]["days"] = s.days
        models = cfg.setdefault("models", {})
        models["model"] = s.model
        models["provider"] = s.provider
        if s.base_url:
            models["base_url"] = s.base_url
        else:
            models.pop("base_url", None)
        self.write_config(cfg)

    # ------------------------------------------------------------ secrets

    def _env(self) -> dict[str, str]:
        path = self.path / ".env"
        return dotenv.parse(path.read_text(encoding="utf-8-sig")) if path.exists() else {}

    def secrets_set(self) -> dict[str, bool]:
        env = self._env()
        return {k: bool(env.get(k)) for k in SECRET_KEYS}

    def set_secrets(self, secrets: dict[str, str], remove: tuple[str, ...] = ()) -> None:
        """Replace the secrets given; an empty value keeps the old one. `remove`: take these out."""
        env = self._env()
        for key in remove:
            env.pop(key, None)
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
        """For server-side calls only. Never show it."""
        return self._env().get(key, "")


def check_imap(host: str, email: str, password: str, *, connect=imaplib.IMAP4_SSL) -> str | None:
    """Try to log in. None if it worked, else a short reason."""
    try:
        conn = connect(host, 993, timeout=20)
    except OSError as e:
        return f"Can't connect to {host} ({type(e).__name__})"
    try:
        conn.login(email, password)
        return None
    except imaplib.IMAP4.error:
        return (f"{host} didn't accept the password. Make sure it's an app password for mail, "
                "not your regular password.")
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def check_gmail(email: str, password: str, *, connect=imaplib.IMAP4_SSL) -> str | None:
    problem = check_imap("imap.gmail.com", email, password, connect=connect)
    if problem and "didn't accept" in problem:
        return "Gmail didn't accept the password. Make sure it's an app password (16 letters), not your regular password."
    return problem


def detect_authserv(host: str, email: str, password: str, *, connect=imaplib.IMAP4_SSL,
                    sample: int = 15) -> str | None:
    """Which servers of this provider write the Authentication-Results header
    (the one that says whether a sender is real). Read from the topmost such
    header of your recent mail: the provider's own receiving server adds it
    above anything a sender wrote. To trust it, at least 3 recent emails must
    agree; otherwise None, and no sender counts as verified (safe, just more
    warnings). Returns a name, or "*.domain" when the provider stamps
    different hosts of one domain."""
    try:
        conn = connect(host, 993, timeout=20)
        conn.login(email, password)
        conn.select("INBOX", readonly=True)
        status, data = conn.uid("SEARCH", None, "ALL")
        uids = (data[0].split() if status == "OK" and data and data[0] else [])[-sample:]
        ids = []
        for uid in uids:
            status, parts = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (AUTHENTICATION-RESULTS)])")
            raw = next((p[1] for p in parts or [] if isinstance(p, tuple) and len(p) > 1), b"")
            m = re.search(rb"(?im)^Authentication-Results:\s*([A-Za-z0-9.-]+)", raw or b"")
            if m:
                ids.append(m.group(1).decode().lower().rstrip("."))
    except (OSError, imaplib.IMAP4.error):
        return None
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    if len(ids) < 3:
        return None
    best = max(set(ids), key=ids.count)
    if ids.count(best) >= max(3, len(ids) * 2 // 3):
        return best
    # Several hosts (mx1.example.net, mx2.example.net): the domain they share.
    domains = [".".join(i.split(".")[-2:]) for i in ids if i.count(".") >= 2]
    common = max(set(domains), key=domains.count) if domains else None
    if common and domains.count(common) >= max(3, len(ids) * 2 // 3):
        return "*." + common
    return None


def set_mail_server(one: Folder, provider: str, host: str | None) -> None:
    """A new address may be at another provider: point the mailbox at its
    server. The sender check (authserv) is the provider's, or found again from
    the mail once the password is checked."""
    from .setup import MAIL_PROVIDERS
    preset = MAIL_PROVIDERS[provider]
    cfg = one.config()
    cfg["source"]["host"] = host or preset["host"]
    cfg["source"]["authserv_id"] = preset["authserv"] or "unknown.invalid"
    one.write_config(cfg)


def set_authserv(one: Folder, found: str | None) -> None:
    """Which server's word to trust on whether a sender is real (see
    agent/connectors/eml.py). If it can't be found, no sender counts as
    verified: safe, with more warnings."""
    cfg = one.config()
    cfg["source"]["authserv_id"] = found or "unknown.invalid"
    one.write_config(cfg)


# ------------------------------------------------------------------ AI keys (only for mail_read)

def _get(url: str, headers: dict) -> str | None:
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            json.loads(resp.read())
        return None
    except urllib.error.HTTPError as e:
        return "The key wasn't accepted." if e.code in (401, 403) else f"It answered {e.code}."
    except (OSError, ValueError) as e:
        return f"Couldn't reach it ({type(e).__name__})."


def check_anthropic(key: str) -> str | None:
    try:
        import anthropic
    except ImportError:
        return "The anthropic package is missing (pip install anthropic)."
    try:
        anthropic.Anthropic(api_key=key, timeout=20).models.list(limit=1)
        return None
    except anthropic.AuthenticationError:
        return "Anthropic didn't accept this key."
    except Exception as e:  # network errors and the like
        return f"Couldn't reach Anthropic ({type(e).__name__})."


def check_openai(key: str) -> str | None:
    return _get("https://api.openai.com/v1/models", {"Authorization": f"Bearer {key}"})


def check_openrouter(key: str) -> str | None:
    req = urllib.request.Request("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            json.loads(resp.read())
        return None
    except urllib.error.HTTPError as e:
        return "OpenRouter didn't accept this key." if e.code in (401, 403) else f"OpenRouter answered {e.code}."
    except (OSError, ValueError) as e:
        return f"Couldn't reach OpenRouter ({type(e).__name__})."
