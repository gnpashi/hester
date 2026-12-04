"""Hester's commands. Everything else is on her website.

    python -m agent serve --home ./data        # the website and /mcp for apps
    python -m agent link --home ./data         # a one-time sign-in link
    python -m agent reset-login --home ./data  # lost the password or a device
    python -m agent mcp stdio --home ./data --client <app>   # MCP for an app on this machine
    python -m agent clients list|add|rm <app> --config ./data/config.yaml
    python -m agent export --config ./data/config.yaml
    python -m agent rules list|rm <id> --config ./data/config.yaml
    python -m agent log --last 20 --config ./data/config.yaml
"""

from __future__ import annotations

import argparse
import sys

from . import log as flowlog
from .config import load_config, log_path, rules_path
from .router import RuleError
from .rules_file import load_policy, remove_rule


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    srv = sub.add_parser("serve", help="Hester's website and /mcp for apps, in one server")
    srv.add_argument("--home", default=".", help="the data folder (config, rules, keys, store)")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8765)
    lk = sub.add_parser("link", help="a one-time link to sign in to the website")
    lk.add_argument("--home", default=".")
    lk.add_argument("--url", default="http://127.0.0.1:8765", help="the address you open the site at")
    rl = sub.add_parser("reset-login", help="remove the website password, passkeys and sessions; print a link")
    rl.add_argument("--home", default=".")
    rl.add_argument("--url", default="http://127.0.0.1:8765")
    mcp = sub.add_parser("mcp", help="MCP over stdio, for an app on this machine")
    mcp.add_argument("mode", choices=["stdio"])
    mcp.add_argument("--home", default=".")
    mcp.add_argument("--client", required=True, help="the app this process speaks for")
    cl = sub.add_parser("clients", help="apps that may connect over MCP")
    cl.add_argument("action", choices=["list", "add", "rm"])
    cl.add_argument("name", nargs="?", default="")
    cl.add_argument("--config", default="config.yaml")
    ex = sub.add_parser("export", help="everything in your store, in one zip (JSON, vCard, iCal, files)")
    ex.add_argument("--out", default=None)
    ex.add_argument("--config", default="config.yaml")
    rules = sub.add_parser("rules", help="list the rules, or remove one")
    rules.add_argument("action", choices=["list", "rm"])
    rules.add_argument("args", nargs="*", help="rm: <id>")
    rules.add_argument("--config", default="config.yaml")
    logp = sub.add_parser("log", help="what apps asked for, what they got, and what was held back")
    logp.add_argument("--last", type=int, default=50, help="how many entries to show")
    logp.add_argument("--config", default="config.yaml")
    args = parser.parse_args(argv)

    if args.cmd in ("serve", "link", "reset-login", "mcp"):  # these work before setup: the website does it
        from .mcp_command import link_command, mcp_command, serve_command
        if args.cmd == "serve":
            return serve_command(args.home, args.host, args.port)
        if args.cmd == "link":
            return link_command(args.home, args.url)
        if args.cmd == "reset-login":
            from .web import Home
            Home(args.home).access.reset_login()
            print("The password, the passkeys and every session are removed.")
            return link_command(args.home, args.url)
        return mcp_command(args.home, args.client)

    from pathlib import Path
    if not Path(args.config).is_file():  # the mailbox isn't set up yet: nothing to show
        print("Hester isn't set up yet. Open her website and connect the mailbox first (./hester link).",
              file=sys.stderr)
        return 1
    cfg = load_config(args.config)
    if args.cmd in ("clients", "export"):
        from .mcp_command import clients_command, export_command
        if args.cmd == "clients":
            return clients_command(cfg, args.action, args.name)
        return export_command(cfg, args.out)
    if args.cmd == "rules":
        return rules_command(cfg, args.action, args.args)
    entries = list(flowlog.read(log_path(cfg)))[-args.last:]
    for e in entries:
        print(flowlog.format_entry(e))
    if not entries:
        print("the flow log is empty")
    return 0


def rules_command(cfg: dict, action: str, args: list[str]) -> int:
    path = rules_path(cfg)
    try:
        if action == "list":
            policy = load_policy(path)
            print(f"default: {policy.default}")
            for r in policy.rules:
                created = f"  (added {r.created})" if r.created else ""
                print(f"  {r.effect:5} {r.id}{created}")
            return 0
        if len(args) != 1:
            raise SystemExit("usage: rules rm <id>")
        removed = remove_rule(path, args[0])
        flowlog.write_rule_removed(log_path(cfg), removed.id)
        print(f"removed {removed.effect} rule {removed.id}")
        return 0
    except (RuleError, ValueError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
