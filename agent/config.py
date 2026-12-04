"""One data folder's config: where things are, what time it is for the owner,
the store of records, and the mailbox to search when an app asks."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import yaml

from .categories import load_categories
from .connectors.eml import load_folder
from .connectors.imap import ImapConfig, search_items
from .store import MemoryStore


def load_config(path: str) -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    base = Path(path).resolve().parent
    cfg["_base"] = base
    cfg["_file"] = Path(path).name
    return cfg


def rules_path(cfg: dict) -> Path:
    return cfg["_base"] / cfg.get("rules", "rules")


def log_path(cfg: dict) -> Path:
    return cfg["_base"] / cfg.get("log", "flows.jsonl")


def owner_zone(cfg: dict):
    """The owner's time zone (`timezone: Asia/Jerusalem`). Without it, the
    machine's: on a server in Docker that is usually UTC."""
    name = cfg.get("timezone")
    if not name:
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        raise SystemExit(f"config: unknown timezone {name!r} (use a name like Asia/Jerusalem or Europe/London)")


def config_now(cfg: dict) -> datetime:
    zone = owner_zone(cfg)
    if not cfg.get("now"):
        return datetime.now(zone) if zone else datetime.now().astimezone()
    t = datetime.fromisoformat(str(cfg["now"]))
    if t.tzinfo:
        return t
    return t.replace(tzinfo=zone) if zone else t.astimezone()  # always with a zone, like every email date


def records_for(cfg: dict):
    """The owner's store of records (agent/records.py), with their own collections."""
    from .records import Records, load_collections
    base = cfg["_base"]
    return Records(base / cfg.get("records", "records.sqlite"), load_collections(base / "collections"))


def mail_store(cfg: dict, headers_only: bool = False) -> MemoryStore:
    """The mailbox, searched on demand (IMAP), or a folder of .eml files (tests, demo).
    `headers_only`: who wrote and when, without bodies (much faster)."""
    base: Path = cfg["_base"]
    categories = load_categories(base / cfg.get("categories", "categories.yaml"))
    src = cfg.get("source", {})
    if src.get("type") == "imap":
        imap_cfg = ImapConfig(**{k: v for k, v in src.items() if k != "type"})
        return MemoryStore([], searcher=lambda **q: search_items(imap_cfg, categories, headers_only=headers_only, **q))
    if src.get("type") == "eml":
        return MemoryStore(load_folder(base / src["path"], authserv_id=src["authserv_id"], categories=categories))
    raise SystemExit("config: source.type must be 'eml' or 'imap'")


def owner_address(cfg: dict) -> str | None:
    return (cfg.get("source") or {}).get("user")


def save_draft(cfg: dict, msg) -> str:
    """Put an EmailMessage in the owner's Drafts folder, from the owner's address."""
    from email.policy import SMTP
    if "From" not in msg and owner_address(cfg):
        msg["From"] = owner_address(cfg)
    src = cfg.get("source", {})
    if src.get("type") == "imap":
        from .connectors.imap import save_draft as imap_draft
        return imap_draft(ImapConfig(**{k: v for k, v in src.items() if k != "type"}), msg.as_bytes(policy=SMTP))
    folder = cfg["_base"] / "drafts"  # a folder of .eml files (tests, demo): drafts go next to it
    folder.mkdir(exist_ok=True)
    n = len(list(folder.glob("*.eml"))) + 1
    (folder / f"draft-{n:04d}.eml").write_bytes(msg.as_bytes(policy=SMTP))
    return "drafts"


CALENDAR_ENV = "HESTER_CALENDAR_URL"


def calendar_url(cfg: dict) -> str | None:
    import os
    if not cfg.get("calendar"):
        return None
    return os.environ.get((cfg["calendar"] or {}).get("url_env", CALENDAR_ENV)) or None
