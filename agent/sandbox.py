"""Where approved skill scripts run.

Three ways, chosen by `skills.sandbox` in the config:

  docker      a throwaway container per run: no network unless the skill
              declared hosts, read-only, no capabilities, 128 MB, 64
              processes, user nobody. Needs the `docker` command.
  host        the same container, started by hostd.py on the server (for
              Hester in Docker on a server, where her own container has no
              Docker access). Needs server commands on.
  subprocess  a plain Python process with an empty environment (no keys),
              in an empty temporary folder, with a time limit. It does NOT
              block the network or files: it relies on the script being the
              exact code the owner approved. For a personal computer.

The default is `host` when server commands are on, otherwise `subprocess`.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass

MAX_OUTPUT = 200_000
IMAGE = "python:3.12-slim"


@dataclass
class Result:
    exit: int
    stdout: str
    stderr: str


def _cut(text: str) -> str:
    return text if len(text) <= MAX_OUTPUT else text[:MAX_OUTPUT] + "\n…(cut)"


def docker_args(code: str, network: bool, image: str = IMAGE, name: str = "") -> list[str]:
    """The container a script runs in. Kept in step with hostd.py."""
    return ["docker", "run", "--rm", "-i", *(["--name", name] if name else []),
            "--network", "bridge" if network else "none",
            "--read-only", "--tmpfs", "/tmp:size=16m", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--memory", "128m", "--pids-limit", "64",
            "--user", "65534:65534", "--env", "HOME=/tmp", "--workdir", "/tmp",
            image, "python", "-I", "-X", "utf8", "-c", code]


@dataclass
class SubprocessSandbox:
    python: str = sys.executable

    def run(self, code: str, stdin: str, *, network: bool, timeout: int) -> Result:
        with tempfile.TemporaryDirectory(prefix="hester-skill-") as tmp:
            env = {"HOME": tmp, "PYTHONIOENCODING": "utf-8", "PATH": os.defpath}
            for keep in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):  # Windows can't start Python (or sockets) without them
                if keep in os.environ:
                    env[keep] = os.environ[keep] if keep not in ("TEMP", "TMP") else tmp
            path = os.path.join(tmp, "script.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(code)
            try:
                p = subprocess.run([self.python, "-I", "-X", "utf8", path], input=stdin, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=timeout, cwd=tmp, env=env)
            except subprocess.TimeoutExpired:
                return Result(124, "", f"stopped after {timeout} seconds")
            return Result(p.returncode, _cut(p.stdout), _cut(p.stderr))


@dataclass
class DockerSandbox:
    image: str = IMAGE

    def run(self, code: str, stdin: str, *, network: bool, timeout: int) -> Result:
        name = "hester-skill-" + secrets.token_hex(6)
        try:
            p = subprocess.run(docker_args(code, network, self.image, name), input=stdin, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=timeout + 15)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "kill", name], capture_output=True)
            return Result(124, "", f"stopped after {timeout} seconds")
        return Result(p.returncode, _cut(p.stdout), _cut(p.stderr))


@dataclass
class HostSandbox:
    """Asks hostd.py on the server to run the script in a container."""
    socket: str = "/run/hester/host.sock"
    image: str = IMAGE

    def run(self, code: str, stdin: str, *, network: bool, timeout: int) -> Result:
        request = {"sandbox": {"code": code, "input": stdin, "network": network, "timeout": timeout,
                               "image": self.image}}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout + 30)
            s.connect(self.socket)
            s.sendall(json.dumps(request).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        reply = json.loads(data)
        return Result(int(reply["exit"]), str(reply.get("stdout", "")), str(reply.get("stderr", "")))


def make_sandbox(cfg: dict):
    conf = cfg.get("skills") or {}
    kind = conf.get("sandbox") or ("host" if cfg.get("host_commands") else "subprocess")
    image = conf.get("image", IMAGE)
    if kind == "docker":
        return DockerSandbox(image)
    if kind == "host":
        sock = (cfg.get("host_commands") or {}).get("socket", "/run/hester/host.sock")
        return HostSandbox(sock, image)
    if kind == "subprocess":
        return SubprocessSandbox()
    raise SystemExit(f"config: skills.sandbox is docker, host or subprocess, not {kind!r}")
