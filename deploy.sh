#!/usr/bin/env bash
# deploy - build and (re)start the Wait-time watcher container
#
# Usage:
#   ./deploy.sh           — build the image and (re)start the container
#   ./deploy.sh status    — show whether the container is running
#   ./deploy.sh logs      — follow the container logs
#   ./deploy.sh stop      — stop and remove the container (data volume is kept)
#   ./deploy.sh help      — show this help
#
# Prerequisites:
#   - Docker
#   - curl (for the health check)
#
# Deploy to another machine by pointing Docker at it:
#   DOCKER_HOST=ssh://user@server WT_HOST=server ./deploy.sh
#
# In a git clone, a deploy first pulls the latest commits (fast-forward only; a failed pull stops the deploy).
# Deploy the files as they are instead:
#   WT_PULL=0 ./deploy.sh
#
# Configuration: change if needed:
WT_HOST="${WT_HOST:-127.0.0.1}"          # host used for the health check and printed URL
WT_PORT="${WT_PORT:-8050}"               # port published on the host
WT_IMAGE="${WT_IMAGE:-cbr-wait-times}"
WT_CONTAINER="${WT_CONTAINER:-cbr-wait-times}"
WT_VOLUME="${WT_VOLUME:-cbr-wait-times-data}"  # recorded history (SQLite) lives here
# timezone for the container (log timestamps; the app itself always works in Canberra time); defaults to this machine's timezone
WT_TZ="${WT_TZ:-$(cat /etc/timezone 2>/dev/null || readlink /etc/localtime 2>/dev/null | sed 's|.*zoneinfo/||')}"
WT_TZ="${WT_TZ:-UTC}"
WT_PULL="${WT_PULL:-1}"                  # 1 = git pull before building, 0 = deploy the files as they are
WT_NO_CACHE="${WT_NO_CACHE:-0}"          # 1 = rebuild every image layer from scratch (slower)
WT_URL="http://${WT_HOST}:${WT_PORT}"

set -euo pipefail
cd "$(dirname "$0")"

# ANSI color codes
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
MAGENTA='\033[0;35m'
CYAN='\033[0;36m'
WHITE='\033[1;37m'
NC='\033[0m'
BOLD='\033[1m'

show_help() {
    echo -e "${BOLD}Wait-time watcher deploy${NC} (${CYAN}${WT_CONTAINER} @ ${WT_URL}${NC})"
    echo ""
    echo -e "${WHITE}Commands:${NC}"
    echo -e "  ${GREEN}./deploy.sh${NC}          build the image and (re)start the container"
    echo -e "  ${GREEN}./deploy.sh status${NC}   show whether the container is running"
    echo -e "  ${GREEN}./deploy.sh logs${NC}     follow the container logs"
    echo -e "  ${GREEN}./deploy.sh stop${NC}     stop and remove the container (data is kept)"
    echo ""
    echo -e "${WHITE}Override settings:${NC}"
    echo -e "  ${CYAN}WT_PORT=9000 ./deploy.sh${NC}"
    echo -e "  ${CYAN}WT_PULL=0 ./deploy.sh${NC}   (skip git pull, deploy the files as they are)"
    echo -e "  ${CYAN}WT_NO_CACHE=1 ./deploy.sh${NC}   (rebuild the image from scratch)"
    echo -e "  ${CYAN}DOCKER_HOST=ssh://user@server WT_HOST=server ./deploy.sh${NC}"
}

if ! command -v docker &>/dev/null; then
    echo -e "${RED}✘ docker not found${NC} — install Docker first"
    exit 1
fi

case "${1:-deploy}" in
    deploy) ;;
    status)
        if [[ "$(docker inspect -f '{{.State.Running}}' "$WT_CONTAINER" 2>/dev/null)" == "true" ]]; then
            health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$WT_CONTAINER")
            echo -e "${GREEN}✔ ${WT_CONTAINER} is running${NC} ${CYAN}(${health:-no healthcheck})${NC} at ${BOLD}${WT_URL}${NC}"
            echo -e "  ${WHITE}Build tag:${NC} $(docker exec "$WT_CONTAINER" cat /app/BUILD_TAG 2>/dev/null || echo unknown)"
        else
            echo -e "${YELLOW}● ${WT_CONTAINER} is not running${NC}"
        fi
        exit 0 ;;
    logs) exec docker logs -f "$WT_CONTAINER" ;;
    stop)
        docker rm -f "$WT_CONTAINER" >/dev/null 2>&1 || true
        echo -e "${GREEN}✔ Stopped ${WT_CONTAINER}${NC} ${CYAN}(data kept in volume ${WT_VOLUME})${NC}"
        exit 0 ;;
    help|-h|--help) show_help; exit 0 ;;
    *)
        echo -e "${RED}Unknown command:${NC} $1"
        echo ""
        show_help
        exit 1 ;;
esac

if ! docker info &>/dev/null; then
    echo -e "${RED}✘ Cannot reach the Docker daemon${NC} — is Docker running?"
    exit 1
fi

echo -e "${BOLD}Deploying${NC} ${MAGENTA}${BOLD}Wait-time watcher${NC} → ${CYAN}${WT_CONTAINER} @ ${WT_URL}${NC}"
echo ""

# Pull the latest commits first. Fast-forward only, so local commits or conflicting edits stop the deploy
# before anything is built or replaced.
if [[ "$WT_PULL" == "1" ]] && git rev-parse --is-inside-work-tree &>/dev/null; then
    echo -e "${BLUE}▸ Pulling latest changes for ${BOLD}$(git rev-parse --abbrev-ref HEAD)${NC}"
    before=$(git rev-parse HEAD)
    if ! git pull --ff-only; then
        echo -e "${RED}✘ git pull failed${NC} — nothing was deployed."
        echo -e "  Fix the repository, or deploy the files as they are with ${BOLD}WT_PULL=0 ./deploy.sh${NC}"
        exit 1
    fi
    if [[ "$(git rev-parse HEAD)" == "$before" ]]; then
        echo -e "  ${GREEN}✔ Already up to date${NC}"
    else
        echo -e "  ${GREEN}✔ Pulled:${NC}"
        git log --oneline "${before}..HEAD" | sed 's/^/    /'
        if ! git diff --quiet "$before" HEAD -- "$(basename "$0")"; then
            echo -e "  ${CYAN}This script changed — restarting with the new version${NC}"
            echo ""
            exec env WT_PULL=0 bash "./$(basename "$0")" "$@"
        fi
    fi
elif [[ "$WT_PULL" == "1" ]]; then
    echo -e "${YELLOW}● Not a git checkout — deploying the files as they are${NC}"
fi

# The build tag (a git tag such as v0.2.0 when there is one, otherwise the commit, plus -dirty for uncommitted edits)
# is baked into the image. It changes with every commit, so Docker always rebuilds the app code layers instead of
# reusing a cached copy of old code.
tag=$(git describe --tags --always --dirty 2>/dev/null || date '+build-%Y%m%d-%H%M%S')
build_flags=""
if [[ "$WT_NO_CACHE" == "1" ]]; then build_flags="--no-cache"; fi

# Build first so a failed build leaves the running container untouched
echo -e "${BLUE}▸ Building image ${BOLD}${WT_IMAGE}${NC} (build tag ${BOLD}${tag}${NC})"
docker build $build_flags --build-arg BUILD_TAG="$tag" -t "$WT_IMAGE" .

echo -e "${BLUE}▸ Replacing container ${BOLD}${WT_CONTAINER}${NC}"
docker rm -f "$WT_CONTAINER" >/dev/null 2>&1 || true
docker run -d \
    --name "$WT_CONTAINER" \
    --restart unless-stopped \
    -p "${WT_PORT}:8050" \
    -v "${WT_VOLUME}:/data" \
    -e TZ="${WT_TZ}" \
    "$WT_IMAGE" >/dev/null

echo -ne "${BLUE}▸ Waiting for the app${NC} "
for _ in $(seq 30); do
    if curl -sf -o /dev/null "${WT_URL}/api/latest"; then
        echo ""
        echo ""
        echo -e "${GREEN}✔ Wait-time watcher is running${NC} at ${BOLD}${WT_URL}${NC}"
        running=$(docker exec "$WT_CONTAINER" cat /app/BUILD_TAG 2>/dev/null || echo unknown)
        echo -e "  ${WHITE}Build tag:${NC}   ${running}"
        if [[ "$running" != "$tag" ]]; then
            echo -e "  ${YELLOW}● The container reports build ${running}, but ${tag} was just built${NC}"
        fi
        echo -e "  ${WHITE}Data volume:${NC} ${WT_VOLUME}"
        echo -e "  ${WHITE}Timezone:${NC}    ${WT_TZ} ($(docker exec "$WT_CONTAINER" date '+%H:%M %Z'))"
        echo -e "  ${WHITE}Logs:${NC}        ./deploy.sh logs"
        exit 0
    fi
    echo -n "."
    sleep 1
done

echo ""
echo -e "${RED}✘ No response from ${WT_URL} after 30s${NC} — last log lines:"
docker logs --tail 30 "$WT_CONTAINER"
exit 1
