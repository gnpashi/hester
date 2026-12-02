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

It also runs approved skill scripts ({"sandbox": ...}) in a throwaway Docker
container: no network unless the skill declared hosts, read-only, no
capabilities, user nobody. The log gets a hash of the script, not its input.

  python3 hostd.py --socket /run/hester/host.sock --uid 10001 --log /var/log/hester-commands.log
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import socketserver
import subprocess
import time

MAX_COMMAND = 2000
MAX_OUTPUT = 3500
TIMEOUT = 120
MAX_REQUEST = 2_000_000  # a skill's script and its input
MAX_SCRIPT = 50_000
MAX_SANDBOX_OUTPUT = 200_000


def docker_args(code: str, network: bool, image: str, name: str) -> list:
    """Kept in step with agent/sandbox.py."""
    return ["docker", "run", "--rm", "-i", "--name", name, "--network", "bridge" if network else "none",
            "--read-only", "--tmpfs", "/tmp:size=16m", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--memory", "128m", "--pids-limit", "64",
            "--user", "65534:65534", "--env", "HOME=/tmp", "--workdir", "/tmp",
            image, "python", "-I", "-X", "utf8", "-c", code]


def sandbox(req: dict) -> dict:
    code, stdin = req["code"], req.get("input", "")
    timeout = int(req.get("timeout", 30))
    image = req.get("image") or "python:3.12-slim"
    if not (isinstance(code, str) and code.strip() and len(code) <= MAX_SCRIPT and isinstance(stdin, str)
            and 1 <= timeout <= TIMEOUT and isinstance(image, str) and image.replace("/", "").replace(":", "")
            .replace(".", "").replace("-", "").replace("_", "").isalnum()):
        raise ValueError("bad sandbox request")
    name = "hester-skill-" + secrets.token_hex(6)
    try:
        p = subprocess.run(docker_args(code, bool(req.get("network")), image, name), input=stdin,
                           capture_output=True, text=True, timeout=timeout + 15)
        return {"exit": p.returncode, "stdout": p.stdout[:MAX_SANDBOX_OUTPUT], "stderr": p.stderr[-5000:]}
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True)
        return {"exit": 124, "stdout": "", "stderr": f"stopped after {timeout} seconds"}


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
                req = json.loads(self.rfile.readline(MAX_REQUEST))
                if "sandbox" in req:
                    started = time.strftime("%Y-%m-%d %H:%M:%S")
                    reply = sandbox(req["sandbox"])
                    if log_path:
                        digest = hashlib.sha256(req["sandbox"]["code"].encode()).hexdigest()[:16]
                        with open(log_path, "a", encoding="utf-8") as fh:
                            fh.write(json.dumps({"at": started, "skill_script": digest,
                                                 "network": bool(req["sandbox"].get("network")),
                                                 "exit": reply["exit"]}) + "\n")
                    self.wfile.write(json.dumps(reply).encode() + b"\n")
                    return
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
