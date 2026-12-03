"""`python -m agent setup`: set up your own Hester in the terminal, step by step.

For one person on their own server (the one-command install runs it). Every
step explains what to do, and checks what was typed before saving it:
  1. your email address and an app password (a real login to your mail):
     Gmail, Fastmail, iCloud, Yahoo, or any other IMAP provider;
  2. the AI: OpenRouter (default), Anthropic, OpenAI, or a local Ollama,
     with its key checked by the provider;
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

from .folder import MODELS, Folder, FolderError, check_gmail, check_imap, detect_authserv, find_start_chat
from .approvals.telegram import http_call
from .setup import MAIL_PROVIDERS, UNSUPPORTED_DOMAINS, init_folder, provider_for

CONNECT_MINUTES = 10


def _get(url: str, headers: dict) -> str | None:
    """GET a provider's model list: None if the key works, else why not."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            json.loads(resp.read())
        return None
    except urllib.error.HTTPError as e:
        return "The key wasn't accepted." if e.code in (401, 403) else f"It answered {e.code}."
    except (OSError, ValueError) as e:
        return f"Couldn't reach it ({type(e).__name__})."


def check_anthropic(key: str) -> str | None:
    try:
        import anthropic
    except ImportError:
        return "The anthropic package is missing (pip install anthropic)."
    try:
        anthropic.Anthropic(api_key=key, timeout=20).models.list(limit=1)
        return None
    except anthropic.AuthenticationError:
        return "Anthropic didn't accept this key."
    except Exception as e:  # network errors and the like
        return f"Couldn't reach Anthropic ({type(e).__name__})."


def check_openai(key: str) -> str | None:
    return _get("https://api.openai.com/v1/models", {"Authorization": f"Bearer {key}"})


def check_ollama(base_url: str) -> str | None:
    return _get(base_url.rstrip("/") + "/models", {})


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

PROVIDER_MENU = """
Which AI should Hester use?
  1. OpenRouter: one key for many models (recommended)
  2. Anthropic: Claude directly, with your Anthropic API key
  3. OpenAI: with your OpenAI API key
  4. Ollama: a local model on this server (free, private, weaker)
"""

ANTHROPIC_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")

MAIL_GUIDES = {
    "fastmail": """
Hester reads your mail with an app password: a separate password just for
mail, which you can cancel any time. Your normal password is never used.

  1. In Fastmail: Settings > Privacy & Security > Manage app passwords.
  2. Make a new one with access to "Mail (IMAP/POP/SMTP)", named "Hester".
  3. Copy the password it shows.
""",
    "icloud": """
Hester reads your mail with an app-specific password, which you can cancel
any time. Your Apple ID password is never used.

  1. Open  https://account.apple.com  > Sign-In and Security.
  2. App-Specific Passwords > add one named "Hester".
  3. Copy the password it shows (xxxx-xxxx-xxxx-xxxx).
""",
    "yahoo": """
Hester reads your mail with an app password, which you can cancel any time.
Your normal password is never used.

  1. Open  https://login.yahoo.com/account/security
  2. Generate app password > name it "Hester".
  3. Copy the password it shows.
""",
    "other": """
Hester reads your mail over IMAP. Use an app password if your provider has
them (recommended: you can cancel it any time), otherwise your mail password.
""",
}

MAIL_MENU = """
Which email provider is this?
  1. Gmail or Google Workspace
  2. Fastmail
  3. iCloud Mail
  4. Yahoo Mail
  5. Another provider (IMAP)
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

WELCOME = "✓ Connected."


def set_host_commands(folder: str | Path, on: bool) -> None:
    """Turn server commands on or off in config.yaml (the installer also has
    to run hostd.py on the server and give the container its socket)."""
    one = Folder(Path(folder))
    cfg = one.config()
    if on:
        cfg["host_commands"] = {"socket": "/run/hester/host.sock"}
    else:
        cfg.pop("host_commands", None)
    one.write_config(cfg)


def run_wizard(folder: str | Path, *, reconfigure: bool = False, change=frozenset(), ask=input, secret=getpass, out=print,
               telegram=http_call, gmail_check=check_gmail, imap_check=check_imap, authserv_detect=detect_authserv,
               openrouter_check=check_openrouter,
               anthropic_check=check_anthropic, openai_check=check_openai, ollama_check=check_ollama,
               sleep=time.sleep, clock=time.monotonic) -> int:
    folder = Path(folder)
    one = Folder(folder)
    out("\n=== Hester setup ===")

    def redo(part: str) -> bool:  # ask this part again, even though it is set
        return reconfigure or part in change

    # 0. Folder and email address
    if (folder / "config.yaml").exists() and not redo("mail"):
        email = one.settings().email
        out(f"Email address: {email}")
    else:
        while True:
            email = ask("Your email address: ").strip()
            if "@" in email and "." in email.split("@")[-1] and " " not in email:
                break
            out("That doesn't look like an email address.")
        if email.rsplit("@", 1)[-1].lower() in UNSUPPORTED_DOMAINS:
            out("Outlook and Hotmail no longer allow app passwords for IMAP (they need OAuth), "
                "so Hester can't connect to them yet. Use another mailbox, or forward your mail to one.")
            return 1
        provider = provider_for(email)
        host = None
        if provider is None:
            out(MAIL_MENU)
            provider = {"2": "fastmail", "3": "icloud", "4": "yahoo", "5": "other"}.get(
                ask("Provider [1]: ").strip(), "gmail")
            if provider == "other":
                while not (host := ask("Its IMAP server (e.g. imap.example.com): ").strip()):
                    pass
        if (folder / "config.yaml").exists():
            s = one.settings()
            s.email = email
            one.save_settings(s)
            _set_mail_server(one, provider, host)
        else:
            init_folder(folder, email, provider, host)
            cfg = yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8"))
            one.write_config(cfg)
    _ask_timezone(one, ask, out, redo("timezone"))
    have = one.secrets_set()
    cfg = one.config()
    host = cfg["source"]["host"]
    provider = next((k for k, v in MAIL_PROVIDERS.items() if v["host"] == host), "other")
    name = MAIL_PROVIDERS[provider]["name"] if provider != "other" else host

    # 1. Mail app password
    if redo("mail") or not have["AGENT_IMAP_PASSWORD"]:
        out(f"\n--- 1. {name} ---" + (GMAIL_GUIDE if provider == "gmail" else MAIL_GUIDES[provider]))
        for _ in range(5):
            password = "".join(secret("App password: ").split())
            if provider == "gmail" and (len(password) != 16 or not password.isalpha()):
                out("An app password is 16 letters. Copy it again from Google.")
                continue
            if not password:
                continue
            out(f"Checking with {name}...")
            problem = gmail_check(email, password) if provider == "gmail" else imap_check(host, email, password)
            if problem is None:
                one.set_secrets({"AGENT_IMAP_PASSWORD": password})
                out(f"✓ {name} works.")
                if not MAIL_PROVIDERS[provider]["authserv"]:
                    _set_authserv(one, authserv_detect(host, email, password), out)
                break
            out(problem)
        else:
            out("Stopping here. Run setup again when you have the app password.")
            return 1
    else:
        out(f"✓ {name}: already set.")

    # 2. The AI
    s = one.settings()
    key_name = {"openrouter": "OPENROUTER_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
    ready = s.provider == "ollama" or have.get(key_name.get(s.provider, ""), False)
    if ready and not redo("ai"):
        out(f"✓ AI ({s.provider}): already set.")
    elif (choice := _choose_provider(ask, out)) != "openrouter":
        if not _other_provider(choice, one, ask, secret, out, anthropic_check, openai_check, ollama_check):
            out("Stopping here. Run setup again when you have it.")
            return 1
    else:
        out("\n--- 2. OpenRouter ---" + OPENROUTER_GUIDE)
        for _ in range(5):
            key = secret("OpenRouter key: ").strip()
            problem = openrouter_check(key) if key.startswith("sk-or-") else "OpenRouter keys start with sk-or-"
            if problem is None:
                one.set_secrets({"OPENROUTER_API_KEY": key})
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
        s = one.settings()
        s.model = MODELS[int(choice) - 1] if choice.isdigit() and 1 <= int(choice) <= len(MODELS) else MODELS[0]
        s.provider, s.base_url = "openrouter", None
        one.save_settings(s)

    # 3. Telegram bot
    if redo("telegram") or not have["TELEGRAM_BOT_TOKEN"]:
        out("\n--- 3. Telegram bot ---" + TELEGRAM_GUIDE)
        for _ in range(5):
            token = secret("Bot token: ").strip()
            try:
                bot = telegram(token)("getMe", {}).get("username", "")
            except Exception:
                bot = ""
            if bot:
                one.set_secrets({"TELEGRAM_BOT_TOKEN": token})
                out(f"✓ Found your bot: @{bot}")
                break
            out("Telegram didn't accept this token. Copy it again from @BotFather.")
        else:
            out("Stopping here. Run setup again when you have the token.")
            return 1
    else:
        out("✓ Telegram bot: already set.")

    # 4. Connect: only whoever opens the link with the code becomes the owner.
    if redo("telegram") or not one.chat_id():
        call = telegram(one.secret("TELEGRAM_BOT_TOKEN"))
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
        one.set_chat_id(found[0])
        try:
            call("sendMessage", {"chat_id": found[0], "text": WELCOME})
        except Exception:
            pass
        out("✓ Telegram connected. Check your phone.")
    else:
        out("✓ Telegram: already connected.")

    out("\nAll set. Hester answers you in Telegram.")
    if not reconfigure and not change:
        out("To change something: ./hester setup --change mail   (or ai, telegram, timezone; "
            "--reconfigure asks everything again)")
    return 0


def _set_mail_server(one, provider: str, host: str | None) -> None:
    """A new address may be at another provider: point every mail block at
    its server. The sender check (authserv) is the provider's, or found again
    from the mail once the password is checked."""
    preset = MAIL_PROVIDERS[provider]
    host = host or preset["host"]
    cfg = one.config()
    for block in ("source", "outbox", "mailbox_actions", "_mailbox_actions_off"):
        if block in cfg:
            cfg[block]["host"] = host
    cfg["source"]["authserv_id"] = preset["authserv"] or "unknown.invalid"
    for block in ("mailbox_actions", "_mailbox_actions_off"):
        if block in cfg:
            cfg[block]["labels"] = preset["labels"]
    one.write_config(cfg)


def _ask_timezone(one, ask, out, reconfigure: bool) -> None:
    """Reminders and "today" use the owner's clock, not the server's (a server
    in Docker usually runs on UTC)."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    cfg = one.config()
    if cfg.get("timezone") and not reconfigure:
        out(f"Time zone: {cfg['timezone']}")
        return
    out("\nYour time zone, so reminders go off at your time (e.g. Asia/Jerusalem, Europe/London, "
        "America/New_York).")
    for _ in range(5):
        name = ask(f"Time zone [{cfg.get('timezone') or 'Asia/Jerusalem'}]: ").strip() \
            or cfg.get("timezone") or "Asia/Jerusalem"
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            out(f"I don't know {name!r}. Use a name like Europe/London.")
            continue
        cfg["timezone"] = name
        one.write_config(cfg)
        out(f"✓ Time zone: {name}")
        return
    out("Keeping the server's clock for now. Run setup again to set a time zone.")


def _set_authserv(one, found: str | None, out) -> None:
    """Which server's word to trust on whether a sender is real (see
    agent/connectors/eml.py). Found from your recent mail; if it can't be
    found, no sender counts as verified: safe, with more warnings."""
    cfg = one.config()
    cfg["source"]["authserv_id"] = found or "unknown.invalid"
    one.write_config(cfg)
    if found:
        out(f"✓ Sender checks come from {found}.")
    else:
        out("Couldn't tell which server checks senders here, so every sender will count as unverified "
            "(safe: you just see more warnings). You can set source.authserv_id in config.yaml later.")


def _choose_provider(ask, out) -> str:
    out(PROVIDER_MENU)
    choice = ask("AI [1]: ").strip() or "1"
    return {"2": "anthropic", "3": "openai", "4": "ollama"}.get(choice, "openrouter")


def _other_provider(provider, one, ask, secret, out, anthropic_check, openai_check, ollama_check) -> bool:
    """Anthropic, OpenAI or Ollama: the key (or address), checked, and the model."""
    s = one.settings()
    if provider == "ollama":
        out("\n--- 2. Ollama ---\nInstall Ollama on this server (https://ollama.com), pull a model, e.g.\n"
            "    ollama pull qwen3:14b\nA local model keeps your mail on this server, but plans and "
            "summaries are weaker.\nThe safety doesn't depend on the model.")
        base = ask("Ollama address [http://host.docker.internal:11434/v1]: ").strip() or \
            "http://host.docker.internal:11434/v1"
        problem = ollama_check(base)
        if problem:
            out(f"Ollama: {problem}")
            return False
        s.model = ask("Model [qwen3:14b]: ").strip() or "qwen3:14b"
        s.provider, s.base_url = "ollama", base
        one.save_settings(s)
        out("✓ Ollama works.")
        return True
    name, key_name, check, prefix = {
        "anthropic": ("Anthropic", "ANTHROPIC_API_KEY", anthropic_check, "sk-ant-"),
        "openai": ("OpenAI", "OPENAI_API_KEY", openai_check, "sk-"),
    }[provider]
    out(f"\n--- 2. {name} ---\nCreate an API key in your {name} console and paste it here.")
    for _ in range(5):
        key = secret(f"{name} key: ").strip()
        problem = check(key) if key.startswith(prefix) else f"{name} keys start with {prefix}"
        if problem is None:
            one.set_secrets({key_name: key})
            out(f"✓ {name} works.")
            break
        out(problem)
    else:
        return False
    if provider == "anthropic":
        out("\nWhich model? Better ones cost more per email.")
        for i, m in enumerate(ANTHROPIC_MODELS, 1):
            out(f"  {i}. {m}" + ("  (best, recommended)" if i == 1 else "  (cheapest)" if i == 3 else ""))
        c = ask("Model [1]: ").strip() or "1"
        s.model = ANTHROPIC_MODELS[int(c) - 1] if c in ("1", "2", "3") else ANTHROPIC_MODELS[0]
    else:
        while not (model := ask("Model name, as in your OpenAI account (e.g. gpt-5): ").strip()):
            pass
        s.model = model
    s.provider, s.base_url = provider, None
    one.save_settings(s)
    return True


def wizard_command(folder: str, reconfigure: bool, host_commands: str | None = None, change=()) -> int:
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
        return run_wizard(folder, reconfigure=reconfigure, change=frozenset(change or ()))
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Run setup again to continue where you left off.")
        return 1
    except FolderError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
