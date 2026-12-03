"""`python -m agent setup`: the terminal wizard for one person's own Hester."""

import yaml

from agent.wizard import run_wizard

APP_PASSWORD = "abcd efgh ijkl mnop"
KEY = "sk-or-GOODKEY"
TOKEN = "123:GOODTOKEN"


class Bot:
    def __init__(self):
        self.start_after = 2  # polls until the person presses Start
        self.polls = 0
        self.code = None
        self.sent = []

    def __call__(self, token):
        def call(method, params):
            if token != TOKEN:
                raise OSError("401")
            if method == "getMe":
                return {"username": "my_hester_bot"}
            if method == "sendMessage":
                self.sent.append(params)
                return {}
            self.polls += 1
            msgs = [{"message": {"chat": {"id": 66, "type": "private"}, "text": "/start wrongcode"}}]
            if self.polls >= self.start_after and self.code:
                msgs.append({"message": {"chat": {"id": 77, "type": "private"}, "text": f"/start {self.code}"}})
            return msgs
        return call


def wizard(tmp_path, answers, secrets, bot, **kw):
    out = []
    ask_q = list(answers)
    secret_q = list(secrets)

    def capture(line=""):
        out.append(line)
        if "t.me/my_hester_bot?start=" in line:
            bot.code = line.split("start=")[1].split()[0]

    clock = [0.0]
    code = run_wizard(tmp_path / "data", ask=lambda q: ask_q.pop(0), secret=lambda q: secret_q.pop(0), out=capture,
                      telegram=bot, gmail_check=lambda e, p: None if p == APP_PASSWORD.replace(" ", "") else "bad",
                      openrouter_check=lambda k: None if k == KEY else "bad key",
                      sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0], **kw)
    return code, "\n".join(out)


def test_a_full_setup(tmp_path):
    bot = Bot()
    code, out = wizard(tmp_path, ["me@gmail.com", "", "", "3"],
                       ["wrong", "abcd efgh ijkl mnoq", APP_PASSWORD, "sk-or-BAD", KEY, "bad:token", TOKEN], bot)
    assert code == 0, out
    data = tmp_path / "data"
    cfg = yaml.safe_load((data / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["source"]["user"] == "me@gmail.com" and cfg["models"]["model"].endswith("haiku-5.5")
    assert cfg["approvals"]["chat_id"] == 77  # whoever pressed Start with the code, not the other chat
    env = (data / ".env").read_text(encoding="utf-8")
    assert "AGENT_IMAP_PASSWORD=abcdefghijklmnop" in env and KEY in env and TOKEN in env
    assert (data / "rules").is_dir()
    assert "myaccount.google.com/apppasswords" in out and "@BotFather" in out
    for value in (KEY, TOKEN, "abcdefghijklmnop"):
        assert value not in out  # never printed
    assert bot.sent and bot.sent[0]["chat_id"] == 77 and bot.sent[0]["text"] == "✓ Connected."


def test_running_it_again_keeps_what_is_set(tmp_path):
    bot = Bot()
    wizard(tmp_path, ["me@gmail.com", "", "", ""], [APP_PASSWORD, KEY, TOKEN], bot)
    code, out = wizard(tmp_path, [], [], Bot())  # nothing asked
    assert code == 0 and "already set" in out and "already connected" in out


def test_nothing_to_do_says_how_to_change_something(tmp_path):
    wizard(tmp_path, ["me@gmail.com", "", "", ""], [APP_PASSWORD, KEY, TOKEN], Bot())
    code, out = wizard(tmp_path, [], [], Bot())
    assert code == 0 and "./hester setup --change mail" in out


def test_change_one_part_keeps_the_rest(tmp_path):
    wizard(tmp_path, ["me@gmail.com", "", "", ""], [APP_PASSWORD, KEY, TOKEN], Bot())
    code, out = wizard(tmp_path, ["Europe/London"], [], Bot(), change={"timezone"})
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 0 and cfg["timezone"] == "Europe/London" and "AI (openrouter): already set" in out

    # another mailbox, at another provider: every mail block moves to its server
    checked = []
    code, out = wizard(tmp_path, ["me@fastmail.com"], ["fm-app-password"], Bot(), change={"mail"},
                       imap_check=lambda host, e, p: checked.append(host))
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 0, out
    assert checked == ["imap.fastmail.com"] and cfg["source"]["user"] == "me@fastmail.com"
    assert {cfg[b]["host"] for b in ("source", "outbox", "mailbox_actions")} == {"imap.fastmail.com"}
    assert cfg["source"]["authserv_id"] == "*.messagingengine.com" and cfg["mailbox_actions"]["labels"] == "keywords"
    assert cfg["timezone"] == "Europe/London" and "Telegram: already connected" in out


def test_reconfigure_asks_again(tmp_path):
    wizard(tmp_path, ["me@gmail.com", "", "", ""], [APP_PASSWORD, KEY, TOKEN], Bot())
    code, out = wizard(tmp_path, ["new@gmail.com", "", "", "1"], [APP_PASSWORD, KEY, TOKEN], Bot(), reconfigure=True)
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 0 and cfg["source"]["user"] == "new@gmail.com" and cfg["outbox"]["sender"] == "new@gmail.com"


def test_no_start_means_no_owner(tmp_path):
    bot = Bot()
    bot.start_after = 10 ** 9
    code, out = wizard(tmp_path, ["me@gmail.com", "", "", ""], [APP_PASSWORD, KEY, TOKEN], bot)
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 1 and cfg["approvals"]["chat_id"] == 0 and "Run setup again" in out


def test_five_wrong_passwords_stop_without_saving(tmp_path):
    code, out = wizard(tmp_path, ["me@gmail.com", ""], ["abcdefghijklmnoz"] * 5, Bot())
    assert code == 1 and "AGENT_IMAP_PASSWORD=abcdefghijklmnoz" not in (tmp_path / "data" / ".env").read_text(encoding="utf-8")


def test_the_config_runs_in_the_agent(tmp_path):
    wizard(tmp_path, ["me@gmail.com", "", "", ""], [APP_PASSWORD, KEY, TOKEN], Bot())
    from agent.__main__ import load_config, make_approver
    cfg = load_config(str(tmp_path / "data" / "config.yaml"))
    import os
    os.environ.setdefault("TELEGRAM_BOT_TOKEN", TOKEN)
    approver = make_approver(cfg, interactive=False, reject_all=False)
    assert approver.chat_id == 77


def test_anthropic_instead_of_openrouter(tmp_path):
    code, out = wizard(tmp_path, ["me@gmail.com", "", "2", "2"],  # Anthropic, then the second model
                       [APP_PASSWORD, "sk-ant-bad", "sk-ant-GOOD", TOKEN], Bot(),
                       anthropic_check=lambda k: None if k == "sk-ant-GOOD" else "Anthropic didn't accept this key.")
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    env = (tmp_path / "data" / ".env").read_text(encoding="utf-8")
    assert code == 0, out
    assert cfg["models"]["provider"] == "anthropic" and cfg["models"]["model"] == "claude-sonnet-5-5"
    assert "ANTHROPIC_API_KEY=sk-ant-GOOD" in env and "OPENROUTER_API_KEY" not in env
    assert "sk-ant-GOOD" not in out and "didn't accept" in out


def test_ollama_needs_no_key(tmp_path):
    seen = []
    code, out = wizard(tmp_path, ["me@gmail.com", "", "4", "", "llama4:8b"], [APP_PASSWORD, TOKEN], Bot(),
                       ollama_check=lambda url: seen.append(url))
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 0, out
    assert cfg["models"]["provider"] == "ollama" and cfg["models"]["model"] == "llama4:8b"
    assert cfg["models"]["base_url"] == seen[0] == "http://host.docker.internal:11434/v1"
    from agent.models import ModelConfig
    assert ModelConfig(**cfg["models"]).key_env is None  # the config loads as a working model setup


# ------------------------------------------------------------ mail providers besides Gmail


def test_fastmail_is_known_by_its_domain(tmp_path):
    checked = []
    code, out = wizard(tmp_path, ["me@fastmail.com", "", "", ""], ["fm-app-pass", KEY, TOKEN], Bot(),
                       imap_check=lambda host, e, p: checked.append(host))
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 0, out
    assert checked == ["imap.fastmail.com"] and cfg["source"]["authserv_id"] == "*.messagingengine.com"
    assert cfg["outbox"]["mailbox"] == "auto" and cfg["mailbox_actions"]["labels"] == "keywords"
    assert "Fastmail" in out and "Manage app passwords" in out


def test_icloud_finds_who_checks_senders(tmp_path):
    code, out = wizard(tmp_path, ["me@icloud.com", "", "", ""], ["abcd-efgh-ijkl-mnop", KEY, TOKEN], Bot(),
                       imap_check=lambda host, e, p: None,
                       authserv_detect=lambda host, e, p: "*.mail.icloud.com")
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 0 and cfg["source"]["host"] == "imap.mail.me.com"
    assert cfg["source"]["authserv_id"] == "*.mail.icloud.com" and "Sender checks come from" in out


def test_another_provider_and_no_sender_checks_found(tmp_path):
    code, out = wizard(tmp_path, ["me@acme.example", "5", "imap.acme.example", "", "", ""], ["pw", KEY, TOKEN], Bot(),
                       imap_check=lambda host, e, p: None, authserv_detect=lambda host, e, p: None)
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 0 and cfg["source"]["host"] == "imap.acme.example"
    assert cfg["source"]["authserv_id"] == "unknown.invalid" and "unverified" in out


def test_outlook_is_refused_with_a_reason(tmp_path):
    code, out = wizard(tmp_path, ["me@outlook.com", ""], [], Bot())
    assert code == 1 and "OAuth" in out and not (tmp_path / "data" / "config.yaml").exists()


def test_the_time_zone_is_asked_and_checked(tmp_path):
    code, out = wizard(tmp_path, ["me@gmail.com", "Mars/Olympus", "Europe/London", "", ""],
                       [APP_PASSWORD, KEY, TOKEN], Bot())
    cfg = yaml.safe_load((tmp_path / "data" / "config.yaml").read_text(encoding="utf-8"))
    assert code == 0 and cfg["timezone"] == "Europe/London" and "I don't know 'Mars/Olympus'" in out
    code, out = wizard(tmp_path, [], [], Bot())  # set: not asked again
    assert code == 0 and "Time zone: Europe/London" in out
