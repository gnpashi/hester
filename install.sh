#!/usr/bin/env bash
# Hester: install on a Linux server (Ubuntu/Debian) with one command. It asks
# nothing, so an agent (like Hermes) can run it for you:
#
#   curl -fsSL https://raw.githubusercontent.com/gnpashi/personal-api/main/install.sh | bash
#
# What it does, and nothing else:
#   1. installs Docker and git if they're missing;
#   2. downloads Hester to ~/hester (or updates it if it's already there);
#   3. starts her in one locked-down container, reachable on your Tailscale
#      address if this server has one, otherwise on this server only
#      (change it any time: ./hester open, e.g. a Cloudflare Tunnel or HTTPS);
#   4. prints a one-time link to her website. Open it and set up the rest there:
#      the mailbox, the apps that may connect, and what each one may see.
#
# Running it again updates Hester and keeps everything, including how she's opened.
# HESTER_OPEN="https auto" (or any ./hester open arguments) picks that instead.
set -euo pipefail

REPO="${HESTER_REPO:-https://github.com/gnpashi/personal-api.git}"
# Run from a clone (./install.sh, e.g. cloned over SSH with a deploy key)? Use that
# clone and its own remote. Under `curl | bash` there is no file: ~/hester.
HERE=""
if [ -f "${BASH_SOURCE[0]:-}" ]; then HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; fi
if [ -n "$HERE" ] && [ -d "$HERE/.git" ] && [ -f "$HERE/hester" ]; then DEFAULT_DIR="$HERE"; else DEFAULT_DIR="$HOME/hester"; fi
DIR="${HESTER_DIR:-$DEFAULT_DIR}"

say()  { printf '\n\033[1;35m▸ %s\033[0m\n' "$*"; }
fail() { printf '\n\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = Linux ] || fail "This installer is for a Linux server."
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"

# 1. Docker and git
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
chmod +x hester

# 3. Start, reachable as before (or Tailscale / this server only on a fresh install)
say "Building (a minute or two the first time)"
"${DOCKER[@]}" compose -f docker-compose.single.yml build -q
if [ -n "${HESTER_OPEN:-}" ]; then ./hester open $HESTER_OPEN; else ./hester start; fi

# 4. The link
say "Hester is running"
./hester link
echo "  On this server:  cd $DIR && ./hester      (link, open, status, logs, update...)"
echo "  Open it another way: ./hester open tailscale | cloudflare | https  (see README)"
echo
