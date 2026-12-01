"""Send one approved command to hostd.py on the server and get its output.

Config:
    host_commands:
      socket: /run/hester/host.sock
"""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass


@dataclass
class HostCommands:
    socket: str = "/run/hester/host.sock"
    timeout: float = 150  # a bit more than hostd's own limit

    def run(self, command: str) -> tuple[int, str]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(self.timeout)
            s.connect(self.socket)
            s.sendall(json.dumps({"command": command}).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        reply = json.loads(data)
        return int(reply["exit"]), str(reply["output"])
