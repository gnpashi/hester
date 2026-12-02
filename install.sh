#!/usr/bin/env bash
# Hester: install on a fresh Linux server (Ubuntu/Debian) with one command:
#
#   curl -fsSL https://raw.githubusercontent.com/gnpashi/hester/main/install.sh | bash
#
# What it does, and nothing else:
#   1. installs Docker if it's missing (Docker's official script, asks sudo);
#   2. downloads Hester to ~/hester (or updates it if it's already there);
#   3. runs a setup wizard right here (Gmail, OpenRouter, Telegram), then
#      your Hester runs in one locked-down container. Nothing is public.
# Running it again updates Hester and keeps everything (keys, rules, memory).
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

# 3. Setup and start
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
