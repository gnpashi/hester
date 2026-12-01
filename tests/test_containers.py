"""One container per agent, through a fake Docker Engine API."""

import json
import struct

import pytest

from agent.admin.docker import DockerError, DockerRunner, demux
from agent.admin.manager import AgentManager, Settings
from agent.admin.web import JoinApp

SECRETS = {"OPENROUTER_API_KEY": "sk-or-TESTKEY", "AGENT_IMAP_PASSWORD": "abcdefghijklmnop",
           "TELEGRAM_BOT_TOKEN": "123:TESTTOKEN"}


class FakeDocker:
    """Just enough of the Engine API: networks, containers, logs."""

    def __init__(self):
        self.networks = {}
        self.containers = {}  # name -> {"spec", "running", "labels"}
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        assert path.startswith("/v1.45/")
        path = path[len("/v1.45"):]
        route, _, query = path.partition("?")
        parts = route.strip("/").split("/")
        if parts[0] == "networks":
            if method == "GET":
                return (200, b"{}") if parts[1] in self.networks else (404, b'{"message":"no"}')
            self.networks[body["Name"]] = body
            return 201, b"{}"
        if route == "/containers/create":
            name = query.split("name=")[1]
            self.containers[name] = {"spec": body, "running": False, "labels": body["Labels"]}
            return 201, b'{"Id":"x"}'
        name = parts[1]
        c = self.containers.get(name)
        if c is None:
            return 404, b'{"message":"No such container"}'
        action = parts[2] if len(parts) > 2 else ""
        if method == "GET" and action == "json":
            return 200, json.dumps({"Config": {"Labels": c["labels"]}, "RestartCount": c.get("restarts", 0),
                                    "State": {"Running": c["running"], "Restarting": c.get("restarting", False),
                                              "ExitCode": c.get("exit", 0)}}).encode()
        if action == "start":
            c["running"] = True
            return 204, b""
        if action == "stop":
            c["running"] = False
            return 204, b""
        if method == "DELETE":
            del self.containers[name]
            return 204, b""
        if action == "logs":
            text = b"Telegram poll failed; retrying\n"
            return 200, b"\x02\x00\x00\x00" + struct.pack(">I", len(text)) + text
        raise AssertionError((method, path))


@pytest.fixture
def docker():
    return FakeDocker()


@pytest.fixture
def m(tmp_path, docker):
    m = AgentManager(tmp_path / "home", runner=DockerRunner(docker))
    m.create("dana", Settings(email="dana@gmail.com"), dict(SECRETS))
    m.set_chat_id("dana", 42)
    return m


def test_the_container_is_locked_down(m, docker):
    m.start("dana")
    c = docker.containers["hester-agent-dana"]
    spec, host = c["spec"], c["spec"]["HostConfig"]
    assert c["running"] and spec["User"] == "10001" and spec["Cmd"][0] == "bot"
    assert host["CapDrop"] == ["ALL"] and host["SecurityOpt"] == ["no-new-privileges"] and host["ReadonlyRootfs"]
    assert host["Memory"] == 256 * 1024 * 1024 and host["PidsLimit"] == 128 and host["NanoCpus"] == 5 * 10 ** 8
    assert "PortBindings" not in host and "Privileged" not in host
    # It sees only its own folder of the shared volume.
    (mount,) = host["Mounts"]
    assert mount["Source"] == "hester-home" and mount["VolumeOptions"]["Subpath"] == "agents/dana"
    # No secrets in its environment: it reads its own /data/.env.
    assert not any(v in " ".join(spec["Env"]) for v in SECRETS.values())
    # Its network can't reach other agents.
    assert docker.networks["hester-agents"]["Options"]["com.docker.network.bridge.enable_icc"] == "false"
    assert m.info("dana").status == "running"


def test_stop_removes_the_container_and_start_makes_a_fresh_one(m, docker):
    m.start("dana")
    m.stop("dana")
    assert docker.containers == {} and m.info("dana").status == "stopped"
    m.start("dana")
    m.restart("dana")
    assert list(docker.containers) == ["hester-agent-dana"]


def test_a_restarting_container_shows_as_crashed(m, docker):
    m.start("dana")
    docker.containers["hester-agent-dana"].update(restarting=True, exit=1, restarts=4)
    info = m.info("dana")
    assert info.status == "crashed" and info.last_exit == 1 and info.restarts == 4


def test_the_supervisor_follows_the_enabled_flags(m, docker):
    (m.folder("dana") / "enabled").touch()  # e.g. the join container finished the invite
    assert m.info("dana").status == "starting"
    m.supervise()
    assert docker.containers["hester-agent-dana"]["running"]
    (m.folder("dana") / "enabled").unlink()
    m.supervise()
    assert docker.containers == {}


def test_a_container_hester_did_not_make_is_never_touched(m, docker):
    docker.containers["hester-agent-dana"] = {"spec": {}, "running": True, "labels": {"other": "app"}}
    with pytest.raises(DockerError, match="not made by Hester"):
        m.start("dana")
    assert docker.containers["hester-agent-dana"]["running"]


def test_logs_come_from_docker(m):
    m.start("dana")
    assert m.output_tail("dana") == "Telegram poll failed; retrying\n"


def test_demux_reads_framed_and_plain_logs():
    frame = lambda t: b"\x01\x00\x00\x00" + struct.pack(">I", len(t)) + t  # noqa: E731
    assert demux(frame(b"a\n") + frame(b"b\n")) == "a\nb\n"
    assert demux(b"plain text") == "plain text"


def test_docker_down_shows_unknown_instead_of_crashing(m):
    def broken(*a):
        raise ConnectionRefusedError("no docker")
    m.runner.call = broken
    assert m.info("dana").status == "unknown"


def test_the_join_side_only_flips_the_flag(tmp_path, docker):
    """The public join container has no Docker: finishing an invite marks the
    agent enabled and the admin side starts it."""
    home = tmp_path / "home"
    admin = AgentManager(home, runner=DockerRunner(docker))
    admin.create("dana", Settings(email="dana@gmail.com"),
                 {"OPENROUTER_API_KEY": "k", "TELEGRAM_BOT_TOKEN": "123:TESTTOKEN"})
    token, code = admin.create_invite("dana")

    public = AgentManager(home, launch=False)  # no runner at all

    def telegram(tok):
        def call(method, params):
            if method == "getMe":
                return {"username": "b"}
            return [{"message": {"chat": {"id": 7, "type": "private"}, "text": f"/start {code}"}}]
        return call

    join = JoinApp(public, telegram=telegram, gmail_check=lambda e, p: None)
    join.handle("POST", f"/join/{token}/gmail", {"password": "abcd efgh ijkl mnop", "consent": "on"}, None, "1.1.1.1")
    status, _, body = join.handle("POST", f"/join/{token}/telegram", {}, None, "1.1.1.1")
    assert "הכל מוכן" in body.decode()
    assert docker.calls == [] or all("containers/create" not in c[1] for c in docker.calls)
    assert (admin.folder("dana") / "enabled").exists()
    admin.supervise()
    assert docker.containers["hester-agent-dana"]["running"]


def test_admin_password_from_stdin(tmp_path, monkeypatch):
    import io

    from agent.__main__ import main
    from agent.admin.web import check_password
    monkeypatch.setattr("sys.stdin", io.StringIO("a long enough password\n"))
    assert main(["admin", "password", "--home", str(tmp_path), "--stdin"]) == 0
    assert check_password(tmp_path, "a long enough password")
