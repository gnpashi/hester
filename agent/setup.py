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

GMAIL_CONFIG = """\
# Hester config for {email}. Made by `python -m agent init`.
# Secrets are NOT here: they go in .env next to this file.

source:
  type: imap
  host: imap.gmail.com
  user: {email}
  password_env: AGENT_IMAP_PASSWORD
  authserv_id: mx.google.com
  mailbox: INBOX
  days: 7

# Replies are saved as drafts; the owner presses Send. Nothing is sent by itself.
outbox:
  type: drafts
  host: imap.gmail.com
  user: {email}
  password_env: AGENT_IMAP_PASSWORD
  sender: {email}
  mailbox: "[Gmail]/Drafts"

mailbox_actions:
  type: imap
  host: imap.gmail.com
  user: {email}
  password_env: AGENT_IMAP_PASSWORD
  mailbox: INBOX
  archive_to: "[Gmail]/All Mail"
  trash_to: "[Gmail]/Trash"
  labels: gmail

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
  model: anthropic/claude-opus-5.5
  reader_effort: low
  drafter_effort: low
  planner_effort: medium
  data_collection: deny
  zdr: false
"""

ENV_TEMPLATE = """\
# Secrets for this Hester folder. Never commit or paste these anywhere.
OPENROUTER_API_KEY=
# Gmail app password (myaccount.google.com/apppasswords; needs 2-step verification):
AGENT_IMAP_PASSWORD=
# From @BotFather. One bot per person: a bot can serve only one running Hester.
TELEGRAM_BOT_TOKEN=
"""


def init_folder(folder: str | Path, email: str) -> list[str]:
    """Create what's missing. Returns the names of files and folders created."""
    if "@" not in email or any(c in email for c in " \n\r\t\"'"):
        raise ValueError(f"not an email address: {email!r}")
    dest = Path(folder)
    dest.mkdir(parents=True, exist_ok=True)
    made = []
    if not (dest / "config.yaml").exists():
        (dest / "config.yaml").write_text(GMAIL_CONFIG.format(email=email), encoding="utf-8")
        made.append("config.yaml")
    if not (dest / "rules").exists():
        # The starter rules: ask about everything (own words too) until the
        # owner adds rules or presses "Always approve"; never bank/medical out.
        shutil.copytree(STARTER_RULES, dest / "rules", ignore=shutil.ignore_patterns("auto.yaml"))
        made.append("rules/")
    if not (dest / "categories.yaml").exists():
        shutil.copy(ROOT / "categories.yaml", dest / "categories.yaml")
        made.append("categories.yaml")
    if not (dest / ".env").exists():
        (dest / ".env").write_text(ENV_TEMPLATE, encoding="utf-8")
        made.append(".env")
    return made
