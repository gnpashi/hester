"""A new data folder (config, rules, categories, .env), made when the owner
first saves their mailbox on the website. It never overwrites a file that
already exists, so running it again is safe.
"""

from __future__ import annotations

import shutil
from pathlib import Path

STARTER_RULES = Path(__file__).resolve().parent / "starter_rules"  # what a new install starts with
STARTER_CATEGORIES = Path(__file__).resolve().parent / "starter_categories.yaml"  # names only, no senders

# Mail providers that work with an app password over IMAP. authserv: the
# provider's own servers in the Authentication-Results header ("*." = any
# host under that domain); None = found from your mail when it's saved.
MAIL_PROVIDERS = {
    "gmail": {"name": "Gmail", "host": "imap.gmail.com", "authserv": "mx.google.com",
              "domains": ("gmail.com", "googlemail.com")},
    "fastmail": {"name": "Fastmail", "host": "imap.fastmail.com", "authserv": "*.messagingengine.com",
                 "domains": ("fastmail.com", "fastmail.fm")},
    "icloud": {"name": "iCloud Mail", "host": "imap.mail.me.com", "authserv": None,
               "domains": ("icloud.com", "me.com", "mac.com")},
    "yahoo": {"name": "Yahoo Mail", "host": "imap.mail.yahoo.com", "authserv": None,
              "domains": ("yahoo.com", "ymail.com")},
    "other": {"name": "Another provider (IMAP)", "host": None, "authserv": None,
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
# Hester's config for {email}, written by the website.
# Secrets are NOT here: they go in .env next to this file.

source:
  type: imap
  host: {host}
  user: {email}
  password_env: AGENT_IMAP_PASSWORD
  authserv_id: "{authserv}"
  mailbox: INBOX
  days: 7

rules: rules
categories: categories.yaml
log: flows.jsonl

# Only for mail_read: the model that reads one email and answers an app's question.
models:
  provider: openrouter
  model: anthropic/claude-haiku-5.5
  reader_effort: low
  data_collection: deny
  zdr: false
"""

ENV_TEMPLATE = """\
# Secrets for this Hester folder. Never commit or paste these anywhere.
# Optional, only for mail_read: the key for models.provider in config.yaml.
OPENROUTER_API_KEY=
# ANTHROPIC_API_KEY=
# OPENAI_API_KEY=
# Gmail app password (myaccount.google.com/apppasswords; needs 2-step verification):
AGENT_IMAP_PASSWORD=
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
        (dest / "config.yaml").write_text(MAIL_CONFIG.format(email=email, host=host, authserv=authserv), encoding="utf-8")
        made.append("config.yaml")
    if not (dest / "rules").exists():
        # The starter rules: apps get nothing until the owner allows it on the
        # website; bank, medical and unsorted mail go to no app.
        shutil.copytree(STARTER_RULES, dest / "rules", ignore=shutil.ignore_patterns("auto.yaml"))
        made.append("rules/")
    if not (dest / "categories.yaml").exists():
        shutil.copy(STARTER_CATEGORIES, dest / "categories.yaml")
        made.append("categories.yaml")
    if not (dest / ".env").exists():
        (dest / ".env").write_text(ENV_TEMPLATE, encoding="utf-8")
        made.append(".env")
    return made


# ------------------------------------------------------------------ older folders

# Folders made before these rules existed lack them. Without the second, mail
# from a sender in no category could reach an app allowed to read mail.
APP_PROTECTIONS = ("unsorted-mail-not-to-apps", "unsorted-calendar-not-to-apps")
ADDED_RULES_FILE = "protect-apps.yaml"


def _sensitive_file(rules: Path) -> list[str]:
    """Sensitive categories live in sensitive.yaml, which the website writes.
    Older folders had bank and medical as a rule in their own files: move it
    there, with any app it let through. A folder with neither gets the start."""
    from .app_rules import DEFAULT_SENSITIVE, LEGACY_RULE, SENSITIVE_FILE, write_sensitive
    from .rules_file import load_policy, remove_rule
    if (rules / SENSITIVE_FILE).exists():
        return []
    old = next((r for r in load_policy(rules).rules if r.id == LEGACY_RULE), None)
    if old is None:
        write_sensitive(rules, DEFAULT_SENSITIVE, {})
        return [f"added {SENSITIVE_FILE}: bank and medical go to no app"]
    if old.effect != "deny" or not old.categories or old.collection is not None:
        return []  # the owner changed it by hand: leave it as it is
    write_sensitive(rules, old.categories, {c: cats for c, cats in old.exceptions})
    try:
        remove_rule(rules, LEGACY_RULE)
    except Exception:
        (rules / SENSITIVE_FILE).unlink()  # couldn't take the old one out: keep it, and only it
        return []
    return [f"moved {LEGACY_RULE} to {SENSITIVE_FILE}"]


def upgrade_folder(folder: str | Path) -> list[str]:
    """Bring a folder made by an older Hester up to date. Safe to run every
    start: it changes only what is missing or left over. Returns what it did."""
    import yaml

    from .categories import PROTECTED, read_raw, write_raw
    from .rules_file import load_policy

    dest = Path(folder)
    done = []

    rules = dest / "rules"
    if rules.is_dir():
        done += _sensitive_file(rules)
        have = {r.id for r in load_policy(rules).rules}
        missing = [i for i in APP_PROTECTIONS if i not in have]
        if missing:
            starter = yaml.safe_load((STARTER_RULES / "protect.yaml").read_text(encoding="utf-8"))
            add = [r for r in starter["rules"] if r["id"] in missing]
            target = rules / ADDED_RULES_FILE
            if target.exists():  # ours from before, and still short of a rule: add to it
                old = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
                add = (old.get("rules") or []) + add
            text = ("# Added by Hester when she was updated: rules every folder must have.\n"
                    "# Deny wins over every allow rule.\n" + yaml.safe_dump({"rules": add}, sort_keys=False))
            before = target.read_text(encoding="utf-8") if target.exists() else None
            target.write_text(text, encoding="utf-8")
            try:
                load_policy(rules)  # with it, the rules must still load, or it is taken back
            except Exception:
                if before is None:
                    target.unlink()
                else:
                    target.write_text(before, encoding="utf-8")
                raise
            done.append(f"added the rules {', '.join(missing)} ({ADDED_RULES_FILE})")

    cats = dest / "categories.yaml"
    if cats.is_file():
        data = read_raw(cats)
        # Older installs copied the test inbox's categories: senders at
        # ".example" domains, which are reserved and never send real mail.
        dropped = 0
        for body in data.values():
            for kind in ("domains", "addresses"):
                keep = [v for v in body.get(kind, []) if not (v == "example" or v.endswith(".example"))]
                dropped += len(body.get(kind, [])) - len(keep)
                body[kind] = keep
        for name in PROTECTED:
            if name not in data:
                data[name] = {"domains": [], "addresses": []}
                dropped += 1
        if dropped:
            write_raw(cats, data)
            done.append("removed the example senders from categories.yaml (sort yours on the website)")

    # Apps from before the first call was noted: find it in the log, once.
    from .mcp import CLIENTS_FILE
    clients = dest / CLIENTS_FILE
    if clients.is_file():
        import json
        data = json.loads(clients.read_text(encoding="utf-8") or "{}")
        unknown = {n for n, v in data.items() if "first_used" not in v}
        if unknown:
            from . import log as flowlog
            cfg = yaml.safe_load((dest / "config.yaml").read_text(encoding="utf-8")) if (dest / "config.yaml").is_file() else {}
            first = {}
            for x in flowlog.read(dest / ((cfg or {}).get("log") or "flows.jsonl")):
                if x.get("type") == "share" and x.get("client") in unknown:
                    first.setdefault(x["client"], x.get("ts"))
            for n in unknown:
                data[n]["first_used"] = first.get(n)  # None: not yet, and the log needn't be read again
            tmp = clients.with_name(clients.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            tmp.replace(clients)
    return done
