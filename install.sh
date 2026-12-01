#!/usr/bin/env bash
# Hester: install on a fresh Linux server (Ubuntu/Debian) with one command:
#
#   curl -fsSL https://raw.githubusercontent.com/gnpashi/hester/main/install.sh | bash
#
# What it does, and nothing else:
#   1. installs Docker if it's missing (Docker's official script, asks sudo);
#   2. downloads Hester to ~/hester (or updates it if it's already there);
#   3. asks which kind of install:
#      - just me: a setup wizard right here (Gmail, OpenRouter, Telegram),
#        then your Hester runs in one locked-down container, nothing public;
#      - a server for several people: an admin page where you create agents
#        and send invite links (asks an address, your name, an admin password).
# Running it again updates Hester and keeps everything (keys, rules, memory).
# Skip the question with HESTER_MODE=single or HESTER_MODE=multi.
set -euo pipefail

REPO="${HESTER_REPO:-https://github.com/gnpashi/hester.git}"
DIR="${HESTER_DIR:-$HOME/hester}"
TTY=/dev/tty   # read answers from the terminal even under `curl | bash`

say()  { printf '\n\033[1;35m▸ %s\033[0m\n' "$*"; }
fail() { printf '\n\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
ask()  { local q="$1" def="${2:-}" a; read -r -p "$q${def:+ [$def]}: " a <"$TTY" || true; echo "${a:-$def}"; }

[ "$(uname -s)" = Linux ] || fail "This installer is for a Linux server."
[ -r "$TTY" ] || fail "Run it from an interactive terminal (it asks a few questions)."
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"

# 1. Docker
if ! command -v docker >/dev/null 2>&1; then
  say "Installing Docker"
  curl -fsSL https://get.docker.com | $SUDO sh
  [ -z "$SUDO" ] || $SUDO usermod -aG docker "$USER" || true
fi
DOCKER=(docker); docker info >/dev/null 2>&1 || DOCKER=($SUDO docker)
"${DOCKER[@]}" compose version >/dev/null 2>&1 || fail "Docker Compose is missing (it comes with current Docker)."
command -v git >/dev/null 2>&1 || { say "Installing git"; $SUDO apt-get update -qq && $SUDO apt-get install -y -qq git; }

# 2. Code
if [ -d "$DIR/.git" ]; then
  say "Updating Hester in $DIR"
  git -C "$DIR" pull --ff-only
else
  say "Downloading Hester to $DIR"
  git clone --depth 1 "$REPO" "$DIR"
fi
cd "$DIR"
COMPOSE=("${DOCKER[@]}" compose)

# 3. Which kind (remembered in .mode)
MODE="${HESTER_MODE:-$(cat .mode 2>/dev/null || true)}"
if [ -z "$MODE" ]; then
  say "Who is this Hester for?"
  echo "  1. Just me: my own Gmail, set up right here in the terminal"
  echo "  2. A server for several people: an admin page and invite links"
  case "$(ask "Choose" 1)" in 2) MODE=multi ;; *) MODE=single ;; esac
fi
echo "$MODE" > .mode

if [ "$MODE" = single ]; then
  S=("${COMPOSE[@]}" -f docker-compose.single.yml)
  say "Building (a minute or two the first time)"
  "${S[@]}" build -q
  "${S[@]}" stop hester >/dev/null 2>&1 || true   # setup and the bot can't both read Telegram
  "${S[@]}" run --rm hester setup --home /data <"$TTY" || fail "Setup didn't finish. Run it again with: cd $DIR && ./hester setup"
  chmod +x hester
  if [ ! -f .host-commands ]; then
    echo
    echo "Hester can also run commands on this server for you (\"how much disk is free?\", \"restart nginx\")."
    echo "Each command comes only from your own Telegram message and runs only after you press Approve;"
    echo "an email can never trigger one. You can turn this on later with: ./hester commands on"
    yn=$(ask "Turn it on now? [y/N]" n)
    if [ "$yn" = y ] || [ "$yn" = Y ]; then HESTER_YES=1 ./hester commands on </dev/null || true; fi
  fi
  "${S[@]}" $( [ -f .host-commands ] && echo -f docker-compose.host.yml ) up -d
  say "Hester is running"
  echo
  echo "  Talk to her in Telegram. On this server:"
  echo "      cd $DIR"
  echo "      ./hester status      ./hester logs      ./hester rules list"
  echo "      ./hester setup       (change Gmail, keys or Telegram)"
  echo "      ./hester update      (latest version)"
  echo "      ./hester commands on|off|log   (commands on this server)"
  echo
  exit 0
fi

major=$("${DOCKER[@]}" version --format '{{.Server.Version}}' | cut -d. -f1)
[ "${major:-0}" -ge 26 ] || fail "A server for several people needs Docker 26 or newer (found $("${DOCKER[@]}" version --format '{{.Server.Version}}'))."

# 4. Settings (kept on reruns)
if [ ! -f .env ]; then
  say "A few questions"
  echo "Invite links let each person fill in their own Gmail app password and connect Telegram."
  echo "For that you need an address (e.g. hester.example.com) whose DNS points at this server,"
  echo "and ports 80 and 443 open. Leave it empty to skip invites for now."
  domain=$(ask "Address for invite links (optional)" | tr -cd 'A-Za-z0-9.-')
  name=$(ask "Your name, shown to invited people" | tr -d '"\$`')
  {
    echo "HESTER_DOMAIN=$domain"
    echo "HESTER_PUBLIC_URL=${domain:+https://$domain}"
    echo "HESTER_ADMIN_NAME=\"$name\""
  } > .env
fi
HESTER_DOMAIN=$(sed -n 's/^HESTER_DOMAIN=//p' .env | tr -cd 'A-Za-z0-9.-')

# 5. Build and start
say "Building (a minute or two the first time)"
"${COMPOSE[@]}" build -q

if ! "${COMPOSE[@]}" run --rm -T hester-admin python -c "import pathlib,sys; sys.exit(0 if pathlib.Path('/data/admin.json').exists() else 1)" 2>/dev/null; then
  say "Admin password (12+ characters)"
  while :; do
    read -r -s -p "Password: " pw <"$TTY"; echo
    read -r -s -p "Again: " pw2 <"$TTY"; echo
    if [ "$pw" != "$pw2" ]; then echo "They differ, try again."; continue; fi
    if printf '%s\n' "$pw" | "${COMPOSE[@]}" run --rm -T hester-admin admin password --home /data --stdin; then break; fi
  done
  unset pw pw2
fi

PROFILE=(); [ -n "${HESTER_DOMAIN:-}" ] && PROFILE=(--profile public)
"${COMPOSE[@]}" "${PROFILE[@]}" up -d --remove-orphans

# Agents' containers were made from the old image: remove them, and the admin
# page starts each enabled agent again on the new code within a few seconds.
old=$("${DOCKER[@]}" ps -aq --filter label=hester.agent)
[ -z "$old" ] || "${DOCKER[@]}" rm -f $old >/dev/null

ip=$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')
say "Hester is running"
cat <<EOF

  Admin page (private, only through an SSH tunnel). On your own computer run:
      ssh -L 8080:127.0.0.1:8080 $USER@$ip
  then open  http://localhost:8080

EOF
if [ -n "${HESTER_DOMAIN:-}" ]; then
  echo "  Invite links:  https://$HESTER_DOMAIN/join/...   (made on the admin page)"
else
  echo "  Invite links are off. To turn them on: edit $DIR/.env (HESTER_DOMAIN, HESTER_PUBLIC_URL) and run this again."
fi
cat <<EOF

  Update later:  run the same install command again.
  Logs:          cd $DIR && docker compose logs -f hester-admin

EOF
