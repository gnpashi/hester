"""`python -m agent init <folder> --email you@gmail.com`: a ready folder for
one person (config, rules, categories, .env template). Used for the Docker
image too, where every pilot user gets their own folder mounted at /data.

It never overwrites a file that already exists, so running it again is safe.
"""

from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # the repo, or /app in the Docker image
STARTER_RULES = Path(__file__).resolve().parent / "starter_rules"  # what a new install starts with
STARTER_CATEGORIES = Path(__file__).resolve().parent / "starter_categories.yaml"  # names only, no senders

# Mail providers that work with an app password over IMAP. authserv: the
# provider's own servers in the Authentication-Results header ("*." = any
# host under that domain); None = found from your mail by the setup wizard.
MAIL_PROVIDERS = {
    "gmail": {"name": "Gmail", "host": "imap.gmail.com", "authserv": "mx.google.com", "labels": "gmail",
              "domains": ("gmail.com", "googlemail.com")},
    "fastmail": {"name": "Fastmail", "host": "imap.fastmail.com", "authserv": "*.messagingengine.com",
                 "labels": "keywords", "domains": ("fastmail.com", "fastmail.fm")},
    "icloud": {"name": "iCloud Mail", "host": "imap.mail.me.com", "authserv": None, "labels": "keywords",
               "domains": ("icloud.com", "me.com", "mac.com")},
    "yahoo": {"name": "Yahoo Mail", "host": "imap.mail.yahoo.com", "authserv": None, "labels": "keywords",
              "domains": ("yahoo.com", "ymail.com")},
    "other": {"name": "Another provider (IMAP)", "host": None, "authserv": None, "labels": "keywords",
              "domains": ()},
}
# Microsoft turned off app passwords for IMAP: these need OAuth, not supported yet.
UNSUPPORTED_DOMAINS = ("outlook.com", "hotmail.com", "live.com", "msn.com")


def provider_for(email: str) -> str | None:
    domain = email.rsplit("@", 1)[-1].lower()
    for key, p in MAIL_PROVIDERS.items():
        if domain in p["domains"] or any(domain.startswith(d.split(".")[0] + ".") for d in p["domains"]
                                         if key == "yahoo"):
            return key
    return None


MAIL_CONFIG = """\
# Hester config for {email}. Made by `python -m agent init` / setup.
# Secrets are NOT here: they go in .env next to this file.

source:
  type: imap
  host: {host}
  user: {email}
  password_env: AGENT_IMAP_PASSWORD
  authserv_id: "{authserv}"
  mailbox: INBOX
  days: 7

# Replies are saved as drafts; the owner presses Send. Nothing is sent by itself.
# "auto" folders are found by the flag the server puts on them, in any language.
outbox:
  type: drafts
  host: {host}
  user: {email}
  password_env: AGENT_IMAP_PASSWORD
  sender: {email}
  mailbox: auto

mailbox_actions:
  type: imap
  host: {host}
  user: {email}
  password_env: AGENT_IMAP_PASSWORD
  mailbox: INBOX
  archive_to: auto
  trash_to: auto
  labels: {labels}

# Approvals and requests on Telegram. Fill chat_id after:
#   python -m agent telegram setup --config <this file>
approvals:
  type: telegram
  chat_id: 0
  timeout_seconds: 300
  max_per_hour: 10

rules: rules
categories: categories.yaml
state: state.sqlite
log: flows.jsonl

models:
  provider: openrouter
  model: anthropic/claude-opus-5.5
  reader_effort: low
  drafter_effort: low
  planner_effort: medium
  data_collection: deny
  zdr: false
"""

ENV_TEMPLATE = """\
# Secrets for this Hester folder. Never commit or paste these anywhere.
# The AI: the key for models.provider in config.yaml (Ollama needs none).
OPENROUTER_API_KEY=
# ANTHROPIC_API_KEY=
# OPENAI_API_KEY=
# Gmail app password (myaccount.google.com/apppasswords; needs 2-step verification):
AGENT_IMAP_PASSWORD=
# From @BotFather. One bot per person: a bot can serve only one running Hester.
TELEGRAM_BOT_TOKEN=
"""


def init_folder(folder: str | Path, email: str, provider: str = "gmail", host: str | None = None,
                authserv: str | None = None) -> list[str]:
    """Create what's missing. Returns the names of files and folders created.
    `provider` is a MAIL_PROVIDERS key; "other" needs `host`. `authserv`
    overrides the provider's (None and no preset: no sender is verified,
    which is safe: everything from mail is treated as unverified)."""
    preset = MAIL_PROVIDERS[provider]
    host = host or preset["host"]
    if not host or any(c in host for c in " \n\r\t\"'"):
        raise ValueError(f"not a mail server address: {host!r}")
    authserv = authserv or preset["authserv"] or "unknown.invalid"
    if "@" not in email or any(c in email for c in " \n\r\t\"'"):
        raise ValueError(f"not an email address: {email!r}")
    dest = Path(folder)
    dest.mkdir(parents=True, exist_ok=True)
    made = []
    if not (dest / "config.yaml").exists():
        (dest / "config.yaml").write_text(MAIL_CONFIG.format(email=email, host=host, authserv=authserv,
                                                             labels=preset["labels"]), encoding="utf-8")
        made.append("config.yaml")
    if not (dest / "rules").exists():
        # The starter rules: ask about everything (own words too) until the
        # owner adds rules or presses "Always approve"; never bank/medical out.
        shutil.copytree(STARTER_RULES, dest / "rules", ignore=shutil.ignore_patterns("auto.yaml"))
        made.append("rules/")
    if not (dest / "categories.yaml").exists():
        shutil.copy(STARTER_CATEGORIES, dest / "categories.yaml")
        made.append("categories.yaml")
    if not (dest / ".env").exists():
        (dest / ".env").write_text(ENV_TEMPLATE, encoding="utf-8")
        made.append(".env")
    return made
