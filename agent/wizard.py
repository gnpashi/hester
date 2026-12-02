"""`python -m agent setup`: set up your own Hester in the terminal, step by step.

For one person on their own server (the one-command install runs it). Every
step explains what to do, and checks what was typed before saving it:
  1. your Gmail address and an app password (a real login to Gmail);
  2. an OpenRouter key (asked from OpenRouter);
  3. a Telegram bot token (asked from Telegram);
  4. connecting Telegram: you open the bot through a link with a one-time
     code, so only you become its owner.
Run it again any time: what's already done is kept (--reconfigure redoes all).
Secrets go to .env next to config.yaml and are never printed.
"""

from __future__ import annotations

import json
import secrets as _secrets
import sys
import time
import urllib.error
import urllib.request
from getpass import getpass
from pathlib import Path

import yaml

from .admin.manager import MODELS, AgentError, AgentManager, check_gmail, find_start_chat
from .approvals.telegram import http_call
from .setup import init_folder

CONNECT_MINUTES = 10


class _One(AgentManager):
    """The admin page's helpers (secrets, settings, chat id) for one folder."""

    def __post_init__(self) -> None:
        self.home = Path(self.home)

    def folder(self, name: str) -> Path:
        return self.home


def check_openrouter(key: str) -> str | None:
    req = urllib.request.Request("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            json.loads(resp.read())
        return None
    except urllib.error.HTTPError as e:
        return "OpenRouter didn't accept this key." if e.code in (401, 403) else f"OpenRouter answered {e.code}."
    except (OSError, ValueError) as e:
        return f"Couldn't reach OpenRouter ({type(e).__name__})."


GMAIL_GUIDE = """
Hester reads your Gmail with an app password: a separate password just for
mail, which you can cancel any time. Your normal password is never used.

  1. Turn on 2-Step Verification (needed for app passwords):
       https://myaccount.google.com/signinoptions/two-step-verification
  2. Open  https://myaccount.google.com/apppasswords
  3. Name it "Hester" and press Create.
  4. Copy the 16 letters Google shows (spaces are fine).
"""

OPENROUTER_GUIDE = """
Hester's AI runs through OpenRouter (you pay them per use, usually cents a day).

  1. Sign in at  https://openrouter.ai  and add a little credit (Credits page).
  2. Open  https://openrouter.ai/keys  , press Create Key, copy it (sk-or-...).
"""

TELEGRAM_GUIDE = """
You talk to Hester, and approve what she does, in Telegram, through your own bot.

  1. In Telegram, open  @BotFather  and send  /newbot
  2. Give it a name (e.g. "My Hester") and a username ending in "bot".
  3. BotFather replies with a token like  123456789:AA...  Copy it.
"""

WELCOME = ("Hi, I'm Hester ✓ You're connected.\n"
           "Send me a request about your mail, for example: what came in today? / answer the new emails.\n"
           "Anything your rules don't allow, I ask you about here first.")


def set_host_commands(folder: str | Path, on: bool) -> None:
    """Turn server commands on or off in config.yaml (the installer also has
    to run hostd.py on the server and give the container its socket)."""
    one = _One(Path(folder))
    cfg = one._config("me")
    if on:
        cfg["host_commands"] = {"socket": "/run/hester/host.sock"}
    else:
        cfg.pop("host_commands", None)
    one._write_config("me", cfg)


def run_wizard(folder: str | Path, *, reconfigure: bool = False, ask=input, secret=getpass, out=print,
               telegram=http_call, gmail_check=check_gmail, openrouter_check=check_openrouter,
               sleep=time.sleep, clock=time.monotonic) -> int:
    folder = Path(folder)
    one = _One(folder)
    out("\n=== Hester setup ===")

    # 0. Folder and Gmail address
    if (folder / "config.yaml").exists() and not reconfigure:
        email = one.settings("me").email
        out(f"Gmail address: {email}")
    else:
        while True:
            email = ask("Your Gmail address: ").strip()
            if "@" in email and "." in email.split("@")[-1] and " " not in email:
                break
            out("That doesn't look like an email address.")
        if (folder / "config.yaml").exists():
            s = one.settings("me")
            s.email = email
            one.save_settings("me", s)
        else:
            init_folder(folder, email)
            cfg = yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8"))
            one._write_config("me", cfg)  # same layout the admin page writes
    have = one.secrets_set("me")

    # 1. Gmail app password
    if reconfigure or not have["AGENT_IMAP_PASSWORD"]:
        out("\n--- 1. Gmail ---" + GMAIL_GUIDE)
        for _ in range(5):
            password = "".join(secret("App password: ").split())
            if len(password) != 16 or not password.isalpha():
                out("An app password is 16 letters. Copy it again from Google.")
                continue
            out("Checking with Gmail...")
            problem = gmail_check(email, password)
            if problem is None:
                one.set_secrets("me", {"AGENT_IMAP_PASSWORD": password})
                out("✓ Gmail works.")
                break
            out(problem)
        else:
            out("Stopping here. Run setup again when you have the app password.")
            return 1
    else:
        out("✓ Gmail: already set.")

    # 2. OpenRouter
    if reconfigure or not have["OPENROUTER_API_KEY"]:
        out("\n--- 2. OpenRouter ---" + OPENROUTER_GUIDE)
        for _ in range(5):
            key = secret("OpenRouter key: ").strip()
            problem = openrouter_check(key) if key.startswith("sk-or-") else "OpenRouter keys start with sk-or-"
            if problem is None:
                one.set_secrets("me", {"OPENROUTER_API_KEY": key})
                out("✓ OpenRouter works.")
                break
            out(problem)
        else:
            out("Stopping here. Run setup again when you have the key.")
            return 1
        out("\nWhich model? Better ones cost more per email.")
        for i, m in enumerate(MODELS, 1):
            out(f"  {i}. {m}" + ("  (best, recommended)" if i == 1 else "  (cheapest)" if i == len(MODELS) else ""))
        choice = ask("Model [1]: ").strip() or "1"
        s = one.settings("me")
        s.model = MODELS[int(choice) - 1] if choice.isdigit() and 1 <= int(choice) <= len(MODELS) else MODELS[0]
        one.save_settings("me", s)
    else:
        out("✓ OpenRouter: already set.")

    # 3. Telegram bot
    if reconfigure or not have["TELEGRAM_BOT_TOKEN"]:
        out("\n--- 3. Telegram bot ---" + TELEGRAM_GUIDE)
        for _ in range(5):
            token = secret("Bot token: ").strip()
            try:
                bot = telegram(token)("getMe", {}).get("username", "")
            except Exception:
                bot = ""
            if bot:
                one.set_secrets("me", {"TELEGRAM_BOT_TOKEN": token})
                out(f"✓ Found your bot: @{bot}")
                break
            out("Telegram didn't accept this token. Copy it again from @BotFather.")
        else:
            out("Stopping here. Run setup again when you have the token.")
            return 1
    else:
        out("✓ Telegram bot: already set.")

    # 4. Connect: only whoever opens the link with the code becomes the owner.
    if reconfigure or not one.chat_id("me"):
        call = telegram(one.secret("me", "TELEGRAM_BOT_TOKEN"))
        bot = call("getMe", {}).get("username", "")
        code = _secrets.token_hex(8)
        out(f"\n--- 4. Connect ---\nOn your phone, open this link and press Start:\n\n"
            f"    https://t.me/{bot}?start={code}\n\nWaiting for you (up to {CONNECT_MINUTES} minutes)...")
        deadline = clock() + CONNECT_MINUTES * 60
        found = None
        while clock() < deadline:
            try:
                found = find_start_chat(call, code)
            except Exception:
                found = None
            if found:
                break
            sleep(3)
        if not found:
            out("Didn't see the Start yet. Run setup again to get a new link.")
            return 1
        one.set_chat_id("me", found[0])
        try:
            call("sendMessage", {"chat_id": found[0], "text": WELCOME})
        except Exception:
            pass
        out("✓ Telegram connected. Check your phone.")
    else:
        out("✓ Telegram: already connected.")

    out("\nAll set. Hester answers you in Telegram.")
    return 0


def wizard_command(folder: str, reconfigure: bool, host_commands: str | None = None) -> int:
    if host_commands is not None:
        if not (Path(folder) / "config.yaml").exists():
            print("run setup first", file=sys.stderr)
            return 2
        set_host_commands(folder, host_commands == "on")
        print(f"server commands: {host_commands}")
        return 0
    if not sys.stdin.isatty():
        print("setup asks questions: run it in a terminal", file=sys.stderr)
        return 2
    try:
        return run_wizard(folder, reconfigure=reconfigure)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Run setup again to continue where you left off.")
        return 1
    except AgentError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
