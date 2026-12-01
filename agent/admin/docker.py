"""Each agent in its own container, through the Docker Engine API.

Standard library only: plain HTTP to a docker-socket-proxy (tcp://...) or to
the local socket (unix://...). Each agent's container:
  - runs the same Hester image as `bot`, as uid 10001, not root;
  - sees only its own folder (a subpath of the shared volume) at /data;
  - drops every capability, no-new-privileges, read-only root, /tmp in memory;
  - has memory, CPU and process limits;
  - is on its own egress-only network: no ports, no talking to other agents;
  - gets no secrets in its environment: the bot reads its own /data/.env.
Everything is labelled `hester=true`, and only labelled containers are touched.
"""

from __future__ import annotations

import http.client
import json
import socket
import struct
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

API = "v1.45"  # Docker 26+: needed for VolumeOptions.Subpath
LABEL = "hester"
LABEL_AGENT = "hester.agent"


class DockerError(RuntimeError):
    pass


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def http_transport(host: str, timeout: float = 30):
    """host: tcp://docker-proxy:2375 or unix:///var/run/docker.sock.
    Returns call(method, path, body) -> (status, raw bytes)."""
    url = urlsplit(host)

    def call(method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        if url.scheme == "unix":
            conn = _UnixConnection(url.path, timeout)
        else:
            conn = http.client.HTTPConnection(url.hostname, url.port or 2375, timeout=timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            conn.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()
    return call


def demux(raw: bytes) -> str:
    """Docker log streams without a TTY come in frames: 8-byte header, then text."""
    if len(raw) < 8 or raw[0] not in (0, 1, 2) or raw[1:4] != b"\x00\x00\x00":
        return raw.decode("utf-8", "replace")  # not framed (a TTY, or plain text)
    out, i = [], 0
    while i + 8 <= len(raw):
        size = struct.unpack(">I", raw[i + 4:i + 8])[0]
        out.append(raw[i + 8:i + 8 + size])
        i += 8 + size
    return b"".join(out).decode("utf-8", "replace") if out else raw.decode("utf-8", "replace")


@dataclass
class DockerRunner:
    call: callable  # from http_transport, or a fake in tests
    image: str = "hester:latest"
    volume: str = "hester-home"  # the named volume mounted at /data in the admin container
    network: str = "hester-agents"
    memory_mb: int = 256
    cpus: float = 0.5
    pids: int = 128

    def _req(self, method: str, path: str, body: dict | None = None, ok=(200, 201, 204, 304)) -> bytes:
        status, raw = self.call(method, f"/{API}{path}", body)
        if status not in ok:
            try:
                msg = json.loads(raw).get("message", "")
            except Exception:
                msg = raw[:200].decode("utf-8", "replace")
            raise DockerError(f"Docker {method} {path.split('?')[0]}: {status} {msg}")
        return raw

    @staticmethod
    def container_name(agent: str) -> str:
        return f"hester-agent-{agent}"

    def ensure_network(self) -> None:
        status, _ = self.call("GET", f"/{API}/networks/{self.network}", None)
        if status == 404:
            self._req("POST", "/networks/create", {
                "Name": self.network, "Driver": "bridge", "Labels": {LABEL: "true"},
                "Options": {"com.docker.network.bridge.enable_icc": "false"},  # agents can't reach each other
            })

    def spec(self, agent: str) -> dict:
        return {
            "Image": self.image,
            "Cmd": ["bot", "--config", "/data/config.yaml"],
            "User": "10001",
            "Env": ["PYTHONUNBUFFERED=1", "PYTHONIOENCODING=utf-8", "PYTHONDONTWRITEBYTECODE=1"],
            "Labels": {LABEL: "true", LABEL_AGENT: agent},
            "HostConfig": {
                "Mounts": [{"Type": "volume", "Source": self.volume, "Target": "/data",
                            "VolumeOptions": {"Subpath": f"agents/{agent}"}}],
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "ReadonlyRootfs": True,
                "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=16m"},
                "Memory": self.memory_mb * 1024 * 1024,
                "MemorySwap": self.memory_mb * 1024 * 1024,
                "NanoCpus": int(self.cpus * 1e9),
                "PidsLimit": self.pids,
                "RestartPolicy": {"Name": "unless-stopped"},
                "NetworkMode": self.network,
                "LogConfig": {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "2"}},
            },
        }

    def inspect(self, agent: str) -> dict | None:
        status, raw = self.call("GET", f"/{API}/containers/{self.container_name(agent)}/json", None)
        if status == 404:
            return None
        if status != 200:
            raise DockerError(f"Docker inspect: {status}")
        data = json.loads(raw)
        if (data.get("Config", {}).get("Labels") or {}).get(LABEL) != "true":
            raise DockerError(f"{self.container_name(agent)} exists but was not made by Hester; not touching it")
        return data

    def start(self, agent: str) -> None:
        """A fresh container every time, so it always has the current settings."""
        self.remove(agent)
        self.ensure_network()
        self._req("POST", f"/containers/create?name={quote(self.container_name(agent))}", self.spec(agent))
        self._req("POST", f"/containers/{self.container_name(agent)}/start")

    def remove(self, agent: str) -> None:
        if self.inspect(agent) is None:
            return
        name = self.container_name(agent)
        self._req("POST", f"/containers/{name}/stop?t=10", ok=(204, 304, 404))
        self._req("DELETE", f"/containers/{name}?force=true", ok=(204, 404))

    def status(self, agent: str) -> tuple[str, int | None, int]:
        """(running | crashed | stopped, last exit code, restart count)."""
        data = self.inspect(agent)
        if data is None:
            return "stopped", None, 0
        st = data.get("State", {})
        restarts = int(data.get("RestartCount") or 0)
        if st.get("Running") and not st.get("Restarting"):
            return "running", None, restarts
        return "crashed", st.get("ExitCode"), restarts

    def logs(self, agent: str, lines: int = 40) -> str:
        if self.inspect(agent) is None:
            return ""
        raw = self._req("GET", f"/containers/{self.container_name(agent)}/logs?stdout=1&stderr=1&tail={lines}")
        return demux(raw)
