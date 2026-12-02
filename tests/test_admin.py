"""The admin page and the agents it runs. Offline: fake Telegram, fake processes."""

import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
import yaml

from agent.admin import manager as manager_mod
from agent.admin.manager import AgentError, AgentManager, Settings
from agent.admin.web import MAX_FAILS, AdminApp, Sessions, check_password, make_handler, set_password

PASSWORD = "correct horse battery"
SECRETS = {"OPENROUTER_API_KEY": "sk-or-TESTKEY", "AGENT_IMAP_PASSWORD": "abcd efgh ijkl mnop",
           "TELEGRAM_BOT_TOKEN": "123:TESTTOKEN"}


@pytest.fixture
def m(tmp_path):
    return AgentManager(tmp_path / "home")


def make(m, name="dana", **kw):
    m.create(name, Settings(email=f"{name}@gmail.com", **kw), dict(SECRETS))


# ------------------------------------------------------------ manager


def test_create_makes_a_ready_folder(m):
    make(m, days=3, model="anthropic/claude-sonnet-5.5")
    folder = m.folder("dana")
    cfg = yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["source"]["user"] == "dana@gmail.com" and cfg["source"]["days"] == 3
    assert cfg["models"]["model"] == "anthropic/claude-sonnet-5.5"
    assert (folder / "rules").is_dir() and (folder / "categories.yaml").exists()
    env = (folder / ".env").read_text(encoding="utf-8")
    assert "AGENT_IMAP_PASSWORD=abcdefghijklmnop" in env  # Gmail's spaces removed
    assert m.secrets_set("dana") == {k: True for k in SECRETS}
    assert m.missing("dana") == ["TELEGRAM_CHAT"]


@pytest.mark.parametrize("name", ["Dana", "a", "../x", "dana/x", "1dana", "d" * 40])
def test_bad_names_are_refused(m, name):
    with pytest.raises(AgentError):
        make(m, name)


def test_bad_settings_and_duplicates_are_refused(m):
    make(m)
    with pytest.raises(AgentError):
        make(m)
    with pytest.raises(AgentError):
        m.create("bob", Settings(email="not-an-email"), dict(SECRETS))
    with pytest.raises(AgentError):
        m.create("bob", Settings(email="bob@gmail.com", days=999), dict(SECRETS))
    assert m.names() == ["dana"]  # nothing half-made is left behind


def test_empty_secret_keeps_the_old_one_and_newlines_are_refused(m):
    make(m)
    m.set_secrets("dana", {"OPENROUTER_API_KEY": "", "TELEGRAM_BOT_TOKEN": "456:NEW"})
    assert m.secret("dana", "OPENROUTER_API_KEY") == "sk-or-TESTKEY"
    assert m.secret("dana", "TELEGRAM_BOT_TOKEN") == "456:NEW"
    with pytest.raises(AgentError):
        m.set_secrets("dana", {"OPENROUTER_API_KEY": "x\nEVIL=1"})


def test_mailbox_actions_can_be_switched_off_and_back(m):
    make(m)
    s = m.settings("dana")
    s.mailbox_actions = False
    m.save_settings("dana", s)
    assert m.settings("dana").mailbox_actions is False
    s.mailbox_actions = True
    m.save_settings("dana", s)
    cfg = yaml.safe_load((m.folder("dana") / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["mailbox_actions"]["trash_to"] == "[Gmail]/Trash" and "_mailbox_actions_off" not in cfg


def test_the_saved_config_still_loads_in_the_agent(m):
    from agent.__main__ import load_config
    make(m)
    m.set_chat_id("dana", 42)
    cfg = load_config(str(m.folder("dana") / "config.yaml"))
    assert cfg["approvals"]["chat_id"] == 42
    from agent.__main__ import rules_path
    from agent.connectors.drafts import DraftsConfig
    from agent.connectors.imap import ImapConfig
    from agent.connectors.mailbox import MailboxConfig
    from agent.models import ModelConfig
    from agent.rules_file import load_policy
    strip = lambda d: {k: v for k, v in d.items() if k != "type"}  # noqa: E731
    ImapConfig(**strip(cfg["source"]))
    DraftsConfig(**strip(cfg["outbox"]))
    MailboxConfig(**strip(cfg["mailbox_actions"]))
    ModelConfig(**cfg["models"])
    assert load_policy(rules_path(cfg)).rules


class FakePopen:
    launched = []

    def __init__(self, args, **kw):
        self.args, self.kw, self.returncode = args, kw, None
        FakePopen.launched.append(self)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_bots_get_no_secrets_from_the_admin_process(m, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-ADMINS-OWN")
    FakePopen.launched = []
    make(m)
    with pytest.raises(AgentError):  # no Telegram chat yet
        m.start("dana")
    m.set_chat_id("dana", 42)
    m.start("dana")
    (p,) = FakePopen.launched
    assert p.args[-4:] == ["bot", "--config", str(m.folder("dana") / "config.yaml")][-4:] or "bot" in p.args
    assert "OPENROUTER_API_KEY" not in p.kw["env"] and "TELEGRAM_BOT_TOKEN" not in p.kw["env"]
    assert m.info("dana").status == "running"
    m.stop("dana")
    assert p.returncode == -15 and m.info("dana").status == "stopped"


def test_a_crashed_bot_is_restarted_with_a_growing_wait(m, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    now = [1000.0]
    m.clock = lambda: now[0]
    FakePopen.launched = []
    make(m)
    m.set_chat_id("dana", 42)
    m.start("dana")
    FakePopen.launched[-1].returncode = 1  # crashed
    m.supervise()
    assert m.info("dana").status == "crashed" and len(FakePopen.launched) == 1
    now[0] += 6
    m.supervise()
    assert len(FakePopen.launched) == 2  # restarted after 5 s
    FakePopen.launched[-1].returncode = 1
    m.supervise()
    now[0] += 6
    m.supervise()
    assert len(FakePopen.launched) == 2  # second wait is 10 s
    now[0] += 5
    m.supervise()
    assert len(FakePopen.launched) == 3


def test_enabled_bots_come_back_after_the_server_restarts(m, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    FakePopen.launched = []
    make(m)
    m.set_chat_id("dana", 42)
    m.start("dana")
    fresh = AgentManager(m.home)  # a new admin process
    fresh.supervise()
    assert len(FakePopen.launched) == 2


# ------------------------------------------------------------ the page


class FakeTelegram:
    def __init__(self, chats):
        self.chats = chats

    def __call__(self, token):
        assert token == "123:TESTTOKEN"

        def call(method, params):
            if method == "getMe":
                return {"username": "dana_hester_bot"}
            return [{"message": {"chat": {"id": cid, "first_name": n}}} for cid, n in self.chats]
        return call


@pytest.fixture
def app(m):
    set_password(m.home, PASSWORD)
    return AdminApp(m, telegram=FakeTelegram([(777, "Dana")]))


def login(app, ip="1.2.3.4"):
    status, headers, _ = app.handle("POST", "/login", {"password": PASSWORD}, None, ip)
    assert status == 303
    token = re.search(r"hester_admin=([^;]+)", headers["Set-Cookie"]).group(1)
    return token, app.sessions.csrf(token)


def test_password_is_hashed_and_checked(tmp_path):
    with pytest.raises(ValueError):
        set_password(tmp_path, "short")
    set_password(tmp_path, PASSWORD)
    assert PASSWORD not in (tmp_path / "admin.json").read_text()
    assert check_password(tmp_path, PASSWORD) and not check_password(tmp_path, PASSWORD + "x")


def test_without_login_everything_goes_to_the_login_page(app):
    for method, path in (("GET", "/"), ("GET", "/new"), ("POST", "/new"), ("GET", "/agent/dana")):
        status, headers, _ = app.handle(method, path, {}, None, "1.2.3.4")
        assert status == 303 and headers["Location"] == "/login"
    status, _, _ = app.handle("GET", "/", {}, "made-up-token", "1.2.3.4")
    assert status == 303


def test_no_password_yet_means_no_way_in(m):
    app = AdminApp(m)
    status, _, body = app.handle("POST", "/login", {"password": "anything at all"}, None, "1.2.3.4")
    assert status == 200 and "admin password" in body.decode()


def test_wrong_passwords_lock_the_address(app):
    for _ in range(MAX_FAILS):
        assert app.handle("POST", "/login", {"password": "wrong"}, None, "6.6.6.6")[0] == 401
    status, _, body = app.handle("POST", "/login", {"password": PASSWORD}, None, "6.6.6.6")
    assert status == 401 and "Too many" in body.decode()
    assert login(app, ip="1.2.3.4")  # other addresses are not locked out


def test_cookie_flags(app):
    _, headers, _ = app.handle("POST", "/login", {"password": PASSWORD}, None, "1.2.3.4")
    c = headers["Set-Cookie"]
    assert "HttpOnly" in c and "SameSite=Strict" in c and "Secure" not in c
    app.https = True
    _, headers, _ = app.handle("POST", "/login", {"password": PASSWORD}, None, "1.2.3.4")
    assert "Secure" in headers["Set-Cookie"]


def test_a_form_without_the_csrf_token_is_refused(app):
    token, _ = login(app)
    status, _, _ = app.handle("POST", "/new", {"name": "dana", "email": "dana@gmail.com", **SECRETS}, token, "1.2.3.4")
    assert status == 403 and app.m.names() == []


def new_agent(app, token, csrf, name="dana"):
    form = {"csrf": csrf, "name": name, "email": f"{name}@gmail.com", "model": "anthropic/claude-opus-5.5",
            "days": "7", "timeout_seconds": "300", "max_per_hour": "10", "mailbox_actions": "on", **SECRETS}
    return app.handle("POST", "/new", form, token, "1.2.3.4")


def test_create_connect_and_the_secrets_never_come_back(app):
    token, csrf = login(app)
    status, headers, _ = new_agent(app, token, csrf)
    assert status == 303 and headers["Location"].startswith("/agent/dana")
    status, _, body = app.handle("POST", "/agent/dana/telegram", {"csrf": csrf}, token, "1.2.3.4")
    page = body.decode()
    assert "Telegram connected" in page and app.m.chat_id("dana") == 777
    for value in SECRETS.values():
        assert value not in page and value.replace(" ", "") not in page
    _, _, home = app.handle("GET", "/", {}, token, "1.2.3.4")
    assert "dana@gmail.com" in home.decode() and "ready" in home.decode()


def test_several_chats_ask_who_the_owner_is(app):
    app.telegram = FakeTelegram([(777, "Dana"), (888, "Stranger")])
    token, csrf = login(app)
    new_agent(app, token, csrf)
    _, _, body = app.handle("POST", "/agent/dana/telegram", {"csrf": csrf}, token, "1.2.3.4")
    assert "Who is the owner" in body.decode() and app.m.chat_id("dana") == 0
    app.handle("POST", "/agent/dana/telegram", {"csrf": csrf, "chat_id": "888"}, token, "1.2.3.4")
    assert app.m.chat_id("dana") == 888
    status, _, _ = app.handle("POST", "/agent/dana/telegram", {"csrf": csrf, "chat_id": "999"}, token, "1.2.3.4")
    assert status == 400 and app.m.chat_id("dana") == 888  # only a chat that really wrote to the bot


def test_rules_are_checked_before_they_are_saved(app):
    token, csrf = login(app)
    new_agent(app, token, csrf)
    path = app.m.folder("dana") / "rules" / "protect.yaml"
    before = path.read_text(encoding="utf-8")
    status, _, body = app.handle("POST", "/agent/dana/rules",
                                 {"csrf": csrf, "file": "protect.yaml", "text": "rules: [ {id: x, broken"},
                                 token, "1.2.3.4")
    assert status == 400 and "was not saved" in body.decode() and path.read_text(encoding="utf-8") == before
    status, _, _ = app.handle("POST", "/agent/dana/rules",
                              {"csrf": csrf, "file": "../config.yaml", "text": "x"}, token, "1.2.3.4")
    assert status == 400
    status, _, _ = app.handle("POST", "/agent/dana/rules",
                              {"csrf": csrf, "file": "protect.yaml", "text": before + "\n# ok\n"}, token, "1.2.3.4")
    assert status == 200 and path.read_text(encoding="utf-8").endswith("# ok\n")


def test_delete_needs_the_name_typed(app):
    token, csrf = login(app)
    new_agent(app, token, csrf)
    status, _, _ = app.handle("POST", "/agent/dana/delete", {"csrf": csrf, "confirm": "yes"}, token, "1.2.3.4")
    assert status == 400 and app.m.names() == ["dana"]
    status, _, _ = app.handle("POST", "/agent/dana/delete", {"csrf": csrf, "confirm": "dana"}, token, "1.2.3.4")
    assert status == 303 and app.m.names() == []


def test_what_people_asked_is_not_shown(app):
    from agent import log as flowlog
    token, csrf = login(app)
    new_agent(app, token, csrf)
    logfile = app.m.folder("dana") / "flows.jsonl"
    flowlog.write_error(logfile, request="private question about my divorce", error=OSError("boom"), stage="running")
    _, _, body = app.handle("GET", "/agent/dana", {}, token, "1.2.3.4")
    assert "OSError: boom" in body.decode()
    assert "divorce" not in body.decode()


def test_text_is_escaped(app, m):
    token, csrf = login(app)
    status, _, body = app.handle("POST", "/new", {"csrf": csrf, "name": "<script>", "email": "<b>@x"}, token, "1.2.3.4")
    assert status == 400 and "<script>" not in body.decode() and "<b>" not in body.decode()


# ------------------------------------------------------------ real http


def test_real_http_headers_and_login(app):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(base + "/login") as r:
            assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
            assert r.headers["Cache-Control"] == "no-store" and "<script" not in r.read().decode()
        with pytest.raises(urllib.error.HTTPError) as err:
            opener.open(base + "/login", data=b"password=" + PASSWORD.replace(" ", "+").encode())
        assert err.value.code == 303 and "HttpOnly" in err.value.headers["Set-Cookie"]
    finally:
        server.shutdown()


# ------------------------------------------------------------ invites and the join page

from agent.admin.manager import find_start_chat  # noqa: E402
from agent.admin.web import JoinApp  # noqa: E402

GOOD_APP_PASSWORD = "abcd efgh ijkl mnop"


class StartTelegram:
    """A bot whose updates are whatever the test puts in `messages`."""

    def __init__(self):
        self.messages = []

    def __call__(self, token):
        assert token == "123:TESTTOKEN"

        def call(method, params):
            if method == "getMe":
                return {"username": "dana_hester_bot"}
            return [{"message": {"chat": {"id": cid, "type": "private", "first_name": "x"}, "text": text}}
                    for cid, text in self.messages]
        return call


@pytest.fixture
def invited(m, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    m.create("dana", Settings(email="dana@gmail.com"),
             {"OPENROUTER_API_KEY": "sk-or-TESTKEY", "TELEGRAM_BOT_TOKEN": "123:TESTTOKEN"})
    token, code = m.create_invite("dana")
    checked = []

    def gmail_check(email, password):
        checked.append((email, password))
        return None if password == GOOD_APP_PASSWORD.replace(" ", "") else "Gmail didn't accept the password"

    tg = StartTelegram()
    join = JoinApp(m, telegram=tg, gmail_check=gmail_check, admin_name="Guy")
    return join, token, code, tg, checked


def test_the_admin_can_create_an_agent_without_the_gmail_password(m):
    m.create("dana", Settings(email="dana@gmail.com"), {"OPENROUTER_API_KEY": "k", "TELEGRAM_BOT_TOKEN": "t"})
    assert m.missing("dana") == ["AGENT_IMAP_PASSWORD", "TELEGRAM_CHAT"]


def test_only_a_hash_of_the_link_is_stored(invited, m):
    _, token, _, _, _ = invited
    assert token not in (m.folder("dana") / "invite.json").read_text()
    assert m.invite_for(token) == "dana" and m.invite_for(token + "x") is None and m.invite_for("") is None


def test_the_whole_join_flow(invited, m):
    join, token, code, tg, checked = invited
    base = f"/join/{token}"
    status, _, body = join.handle("GET", base, {}, None, "9.9.9.9")
    assert status == 200 and "myaccount.google.com/apppasswords" in body.decode() and "Guy" in body.decode()

    # Gmail: consent is required, the password is checked before it is saved.
    status, _, body = join.handle("POST", base + "/gmail", {"password": GOOD_APP_PASSWORD}, None, "9.9.9.9")
    assert status == 400 and checked == []
    status, _, _ = join.handle("POST", base + "/gmail", {"password": "wrongwrongwrongw", "consent": "on"}, None, "9.9.9.9")
    assert status == 400 and not m.secrets_set("dana")["AGENT_IMAP_PASSWORD"]
    status, _, _ = join.handle("POST", base + "/gmail", {"password": GOOD_APP_PASSWORD, "consent": "on"}, None, "9.9.9.9")
    assert status == 303 and m.secrets_set("dana")["AGENT_IMAP_PASSWORD"]

    # Telegram: the page links to the bot with the start code.
    _, _, body = join.handle("GET", base, {}, None, "9.9.9.9")
    assert f"https://t.me/dana_hester_bot?start={code}" in body.decode()
    status, _, body = join.handle("POST", base + "/telegram", {}, None, "9.9.9.9")
    assert status == 400 and "seen your message" in body.decode()

    FakePopen.launched = []
    tg.messages = [(666, "hi bot"), (777, f"/start {code}")]  # a stranger wrote too: only the code counts
    status, _, body = join.handle("POST", base + "/telegram", {}, None, "9.9.9.9")
    assert status == 200 and "All set" in body.decode()
    assert m.chat_id("dana") == 777 and len(FakePopen.launched) == 1  # the bot started
    # The link is used up.
    assert join.handle("GET", base, {}, None, "9.9.9.9")[0] == 404


def test_someone_without_the_code_cannot_become_the_owner(invited, m):
    join, token, code, tg, _ = invited
    m.set_secrets("dana", {"AGENT_IMAP_PASSWORD": "abcdefghijklmnop"})
    tg.messages = [(666, "/start"), (666, "/start 0000"), (666, f"/start {code}x")]
    status, _, _ = join.handle("POST", f"/join/{token}/telegram", {}, None, "9.9.9.9")
    assert status == 400 and m.chat_id("dana") == 0


def test_group_chats_do_not_count():
    def call(method, params):
        return [{"message": {"chat": {"id": -5, "type": "group"}, "text": "/start abc"}}]
    assert find_start_chat(call, "abc") is None


def test_bad_links_lock_the_address(invited):
    join, token, _, _, _ = invited
    for _ in range(MAX_FAILS):
        assert join.handle("GET", "/join/nope", {}, None, "6.6.6.6")[0] == 404
    assert join.handle("GET", f"/join/{token}", {}, None, "6.6.6.6")[0] == 429
    assert join.handle("GET", f"/join/{token}", {}, None, "1.1.1.1")[0] == 200


def test_the_join_page_offers_nothing_but_join(invited):
    join, token, _, _, _ = invited
    for path in ("/", "/login", "/new", "/agent/dana", f"/join/{token}/delete"):
        method = "POST" if path.endswith("delete") else "GET"
        assert join.handle(method, path, {}, None, "9.9.9.9")[0] == 404


def test_the_password_is_never_shown(invited, m):
    join, token, _, _, _ = invited
    join.handle("POST", f"/join/{token}/gmail", {"password": GOOD_APP_PASSWORD, "consent": "on"}, None, "9.9.9.9")
    _, _, body = join.handle("GET", f"/join/{token}", {}, None, "9.9.9.9")
    assert "abcdefghijklmnop" not in body.decode() and GOOD_APP_PASSWORD not in body.decode()


def test_an_expired_invite_does_not_open(invited, m, monkeypatch):
    join, token, _, _, _ = invited
    import time as _time
    later = _time.time() + 8 * 86400
    monkeypatch.setattr(manager_mod.time, "time", lambda: later)
    assert join.handle("GET", f"/join/{token}", {}, None, "9.9.9.9")[0] == 404


def test_admin_makes_the_link_only_with_a_public_address(app):
    token, csrf = login(app)
    app.m.create("dana", Settings(email="dana@gmail.com"), {})
    status, _, body = app.handle("POST", "/agent/dana/invite", {"csrf": csrf}, token, "1.2.3.4")
    assert status == 400 and "--public-url" in body.decode()
    app.public_url = "https://hester.example.com/"
    status, _, body = app.handle("POST", "/agent/dana/invite", {"csrf": csrf}, token, "1.2.3.4")
    link = re.search(r"https://hester\.example\.com/join/[\w-]+", body.decode()).group(0)
    assert app.m.invite_for(link.rsplit("/", 1)[1]) == "dana"
