#!/usr/bin/env python3
"""Hester's server-command runner. Runs ON THE SERVER (not in a container),
as a systemd service, so that commands you approve in Telegram reach the
whole server. Standard library only.

It listens on a unix socket that only Hester's container user (uid 10001) and
root can open. It knows nothing about email: by the time a command gets here,
Hester has already made sure it came from your own words (never from an
email) and you pressed Approve on the exact text.

Every command and its exit code are appended to the log file, so there is a
record on the server itself of everything that ran.

  python3 hostd.py --socket /run/hester/host.sock --uid 10001 --log /var/log/hester-commands.log
"""

from __future__ import annotations

import argparse
import json
import os
import socketserver
import subprocess
import time

MAX_COMMAND = 2000
MAX_OUTPUT = 3500
TIMEOUT = 120


def run(command: str, timeout: int = TIMEOUT) -> tuple[int, str]:
    try:
        p = subprocess.run(["/bin/bash", "-lc", command], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        out, code = (p.stdout + p.stderr), p.returncode
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or ""))
        out += f"\n(stopped after {timeout} seconds)"
        code = 124
    if len(out) > MAX_OUTPUT:
        out = "…(cut)\n" + out[-MAX_OUTPUT:]
    return code, out


def make_handler(log_path: str | None):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                req = json.loads(self.rfile.readline(MAX_COMMAND * 2 + 100))
                command = req["command"]
                if not isinstance(command, str) or not command.strip() or len(command) > MAX_COMMAND:
                    raise ValueError("bad command")
            except Exception:
                self.wfile.write(json.dumps({"exit": 2, "output": "bad request"}).encode() + b"\n")
                return
            started = time.strftime("%Y-%m-%d %H:%M:%S")
            code, out = run(command)
            if log_path:
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"at": started, "command": command, "exit": code}, ensure_ascii=False) + "\n")
            self.wfile.write(json.dumps({"exit": code, "output": out}).encode() + b"\n")
    return Handler


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default="/run/hester/host.sock")
    ap.add_argument("--uid", type=int, default=10001, help="the only non-root user allowed to connect")
    ap.add_argument("--log", default="/var/log/hester-commands.log")
    args = ap.parse_args()
    os.makedirs(os.path.dirname(args.socket), exist_ok=True)
    if os.path.exists(args.socket):
        os.unlink(args.socket)
    server = socketserver.ThreadingUnixStreamServer(args.socket, make_handler(args.log))
    os.chown(args.socket, args.uid, -1)
    os.chmod(args.socket, 0o600)  # owner (Hester's container user) only; root can always connect
    print(f"hester-hostd listening on {args.socket}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
