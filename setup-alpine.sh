#!/bin/sh
# setup-alpine - prepare a fresh Alpine Linux machine (VM or container) and deploy the wait-time watcher
#
# Installs Docker, sets the timezone, enables time sync, then runs ./deploy.sh for the first time.
# Safe to re-run. Written for Alpine's default sh (bash isn't installed until this runs).
# In a system container (e.g. LXC), Docker needs nesting enabled on the container.
#
# Usage (as root on the Alpine machine):
#   Copy the repo to the machine, then:     sh setup-alpine.sh
#   Or let it clone the repo for you:       WT_REPO=https://github.com/you/cbr-health-centre-wait-times.git sh setup-alpine.sh
#   Different timezone:                     WT_TZ=Australia/Perth sh setup-alpine.sh
#
# Configuration: change if needed:
WT_TZ="${WT_TZ:-Australia/Sydney}"   # IANA timezone name, see /usr/share/zoneinfo
WT_REPO="${WT_REPO:-}"               # git URL to clone when this script isn't inside the repo
WT_DIR="${WT_DIR:-/opt/cbr-wait-times}"  # where WT_REPO is cloned to
WT_PORT="${WT_PORT:-8050}"           # port the app is published on

set -eu

# ANSI color codes
RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
MAGENTA='\033[0;35m'
CYAN='\033[0;36m'
WHITE='\033[1;37m'
NC='\033[0m'
BOLD='\033[1m'

step() { printf '%b\n' "${BLUE}▸ $1${NC}"; }
ok() { printf '%b\n' "${GREEN}✔ $1${NC}"; }
fail() { printf '%b\n' "${RED}✘ $1${NC}" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "Run this as root"
[ -f /etc/alpine-release ] || fail "This script is for Alpine Linux"

printf '%b\n\n' "${BOLD}Setting up${NC} ${MAGENTA}${BOLD}the wait-time watcher${NC} on ${CYAN}Alpine $(cat /etc/alpine-release)${NC} (timezone ${CYAN}${WT_TZ}${NC})"

# --- packages ------------------------------------------------------------------
step "Enabling the community repository (Docker lives there)"
sed -i '/edge/!s|^#[[:space:]]*\(.*/community\)[[:space:]]*$|\1|' /etc/apk/repositories
grep -q '^[^#].*/community' /etc/apk/repositories || fail "Could not enable the community repository in /etc/apk/repositories"

step "Installing Docker, bash, curl, git and tzdata"
apk update
apk add docker bash curl git tzdata

# --- time ----------------------------------------------------------------------
step "Setting timezone to ${WT_TZ}"
[ -f "/usr/share/zoneinfo/${WT_TZ}" ] || fail "Unknown timezone '${WT_TZ}' (see /usr/share/zoneinfo)"
ln -sf "/usr/share/zoneinfo/${WT_TZ}" /etc/localtime
echo "${WT_TZ}" > /etc/timezone
ok "Local time is $(date '+%a %d %b %Y %H:%M %Z')"

step "Checking time sync"
if rc-update show default | grep -Eq '^[[:space:]]*(chronyd|openntpd|ntpd)[[:space:]]'; then
    ok "Time sync already enabled"
else
    apk add chrony
    rc-update add chronyd default
    rc-service chronyd start
    ok "chrony installed and started"
fi

# --- docker --------------------------------------------------------------------
step "Starting Docker and enabling it at boot"
rc-update add docker default
rc-service docker status >/dev/null 2>&1 || rc-service docker start
i=0
until docker info >/dev/null 2>&1; do
    i=$((i + 1))
    [ "$i" -le 30 ] || fail "Docker did not start within 30s (check: rc-service docker status)"
    sleep 1
done
ok "Docker $(docker version --format '{{.Server.Version}}') is running"

# --- app -----------------------------------------------------------------------
step "Locating the app"
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
if [ -f "${SCRIPT_DIR}/deploy.sh" ]; then
    APP_DIR="$SCRIPT_DIR"
elif [ -n "$WT_REPO" ]; then
    if [ -d "${WT_DIR}/.git" ]; then
        git -C "$WT_DIR" pull --ff-only
    else
        git clone "$WT_REPO" "$WT_DIR"
    fi
    APP_DIR="$WT_DIR"
else
    fail "deploy.sh not found next to this script. Copy the repo to the machine, or set WT_REPO=<git url>"
fi
ok "Using ${APP_DIR}"

step "Running the first deploy"
cd "$APP_DIR"
WT_TZ="$WT_TZ" WT_PORT="$WT_PORT" bash ./deploy.sh

IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')
printf '\n%b\n' "${GREEN}${BOLD}✔ Setup complete${NC}"
printf '%b\n' "  ${WHITE}Open:${NC}      ${BOLD}http://${IP:-<ip>}:${WT_PORT}${NC}"
printf '%b\n' "  ${WHITE}Redeploy:${NC}  cd ${APP_DIR} && ./deploy.sh"
printf '%b\n' "  Docker and the container start automatically when the machine boots."
