"""`python -m agent serve | link | mcp stdio | clients | export`."""

from __future__ import annotations

from .config import config_now, records_for
from .mcp import Clients, serve_stdio
from .web import Home, login_link, serve


def serve_command(home: str, host: str, port: int) -> int:
    """The site and /mcp, in one process. Works before setup: the site does it."""
    _upgrade(home)
    serve(Home(home), host, port)
    return 0


def _upgrade(home: str, quiet: bool = False) -> None:
    from .setup import upgrade_folder
    for line in upgrade_folder(home):
        if not quiet:
            print(f"updated: {line}", flush=True)


def link_command(home: str, url: str) -> int:
    print(f"Open this within 15 minutes (it works once):\n\n  {login_link(Home(home), url)}\n")
    return 0


def mcp_command(home: str, client: str) -> int:
    """MCP over stdio, for an app on this machine that starts Hester as a process."""
    _upgrade(home, quiet=True)  # stdout is the MCP channel here
    h = Home(home)
    if client not in h.clients.names():
        raise SystemExit(f"{client!r} is not an app here: add it on the website first")
    serve_stdio(h.gate, client)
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
        print(f"{name} sees nothing until you choose what it may see, on Hester's website.")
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
