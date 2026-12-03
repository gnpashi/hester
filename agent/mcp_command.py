"""`python -m agent mcp | clients | export`: the owner's data for other apps."""

from __future__ import annotations

import os
from . import dotenv
from .app import build, config_now, log_path, records_for
from .log import write_share
from .mcp import MAIL, Clients, Gate, serve, serve_stdio


def make_gate(cfg: dict, *, with_mail: bool = True) -> Gate:
    from .app import rules_path
    from .rules_file import load_policy

    mail_search = reader = None
    if with_mail and (cfg.get("source") or {}).get("type") in ("imap", "eml"):
        _, store, _, model_cfg, _ = build(cfg, interactive=False, fetch_mail=False)

        def mail_search(search=None, since=None, limit=200, folder="inbox"):
            if store.searcher is not None:
                items, _ = store.searcher(search=search, folder=folder, since=since, until=None, limit=limit)
                return items
            return store.query(search=search, since=since, limit=limit)

        try:
            from .models import Reader, make_client
            reader = Reader(make_client(model_cfg))
        except Exception:  # no model key: mail_read says it isn't set up
            reader = None

    notify = None
    approvals = cfg.get("approvals") or {}
    if approvals.get("type") == "telegram" and approvals.get("chat_id"):
        from .approvals.telegram import http_call, token_from_env
        try:
            call = http_call(token_from_env(approvals.get("token_env", "TELEGRAM_BOT_TOKEN")))
            notify = lambda text: call("sendMessage", {"chat_id": int(approvals["chat_id"]), "text": text})  # noqa: E731
        except RuntimeError:
            notify = None

    return Gate(policy=lambda: load_policy(rules_path(cfg)), records=lambda: records_for(cfg),
                mail_search=mail_search, reader=reader, notify=notify,
                log=lambda entry: write_share(log_path(cfg), entry, config_now(cfg)),
                now=lambda: config_now(cfg))


def mcp_command(cfg: dict, mode: str, *, host: str, port: int, client: str, origins: list[str]) -> int:
    dotenv.load(cfg["_base"] / ".env")
    clients = Clients(cfg["_base"])
    gate = make_gate(cfg)
    if mode == "stdio":
        if client not in clients.names():
            raise SystemExit(f"{client!r} is not a client: python -m agent clients add {client}")
        serve_stdio(gate, client)
        return 0
    serve(gate, clients, host, port, tuple(origins))
    return 0


def clients_command(cfg: dict, action: str, name: str) -> int:
    clients = Clients(cfg["_base"])
    if action == "list":
        names = clients.names()
        for n, created in names.items():
            print(f"{n}  (added {created[:10]})")
        if not names:
            print("no clients yet. Add one: clients add hermes")
        return 0
    if not name:
        raise SystemExit(f"clients {action} <name>")
    if action == "add":
        try:
            token = clients.add(name, config_now(cfg))
        except ValueError as e:
            raise SystemExit(str(e)) from None
        print(f"Added {name}. Its token (shown only now; put it in {name}'s MCP settings):\n\n  {token}\n")
        print(f"{name} gets nothing until you allow it. In Telegram: \"let {name} see contacts and events\".")
        print(f"Mail is the collection \"{MAIL}\".")
        return 0
    if action == "rm":
        if not clients.remove(name):
            raise SystemExit(f"no client {name}")
        print(f"Removed {name}: its token stops working now.")
        return 0
    raise SystemExit("clients list | add <name> | rm <name>")


def export_command(cfg: dict, out: str | None) -> int:
    import sys

    from .export import export
    now = config_now(cfg)
    if out == "-":  # the zip to stdout: ./hester export saves it on the server, outside the container
        records = records_for(cfg)
        try:
            export(records, sys.stdout.buffer, now, cfg["_base"] / cfg.get("files", "files"))
        finally:
            records.close()
        return 0
    path = out or str(cfg["_base"] / "exports" / f"export-{now.strftime('%Y%m%d-%H%M')}.zip")
    records = records_for(cfg)
    try:
        done = export(records, path, now, cfg["_base"] / cfg.get("files", "files"))
    finally:
        records.close()
    print(f"Everything is in {done}")
    return 0


def default_bind() -> str:
    return os.environ.get("MCP_BIND", "127.0.0.1")
