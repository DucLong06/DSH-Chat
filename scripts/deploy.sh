#!/usr/bin/env bash
# Bring ChatDSH up on this machine, refusing to start when something is set up
# in a way that fails later in a confusing manner.
#
#   ./scripts/deploy.sh              # check, build, start
#   ./scripts/deploy.sh --check      # check only, change nothing
#
# Safe to re-run: it is the upgrade path too.

set -euo pipefail

CHECK_ONLY=0
[ "${1:-}" = "--check" ] && CHECK_ONLY=1

cd "$(dirname "$0")/.."

red()   { printf '\033[31m%s\033[0m\n' "$1"; }
green() { printf '\033[32m%s\033[0m\n' "$1"; }
warn()  { printf '\033[33m%s\033[0m\n' "$1"; }
step()  { printf '\n\033[1m%s\033[0m\n' "$1"; }

fatal() { red "  ✗ $1"; shift; for l in "$@"; do printf '    %s\n' "$l"; done; exit 1; }
okay()  { green "  ✓ $1"; }

step "Checking the host"

command -v docker >/dev/null || fatal "docker is not installed" \
    "curl -fsSL https://get.docker.com | sh"
docker compose version >/dev/null 2>&1 || fatal "the docker compose plugin is missing" \
    "Install Docker Engine from get.docker.com rather than the distro's docker.io package."
docker info >/dev/null 2>&1 || fatal "cannot talk to the Docker daemon" \
    "Either the daemon is down, or this user is not in the docker group:" \
    "  sudo usermod -aG docker \$USER   # then log out and back in"
okay "docker $(docker version --format '{{.Server.Version}}') is usable"

# inotify: the one host setting that is genuinely required. dsh watches its
# profile directory, workspaces run as uid 1000 with no user-namespace
# remapping, so they all draw on the same per-uid budget. Running out kills a
# workspace at startup with ENOSPC, which reads as a disk error and is not one.
inst=$(cat /proc/sys/fs/inotify/max_user_instances 2>/dev/null || echo 0)
watch=$(cat /proc/sys/fs/inotify/max_user_watches 2>/dev/null || echo 0)
if [ "$inst" -lt 512 ] || [ "$watch" -lt 262144 ]; then
    fatal "inotify limits are too low for more than a workspace or two" \
        "instances: $inst (want >= 512), watches: $watch (want >= 262144)" \
        "" \
        "sudo tee /etc/sysctl.d/60-chatdsh.conf >/dev/null <<'EOF'" \
        "fs.inotify.max_user_instances = 1024" \
        "fs.inotify.max_user_watches   = 524288" \
        "EOF" \
        "sudo sysctl --system"
fi
okay "inotify limits are sufficient (instances $inst, watches $watch)"

step "Checking .env"

[ -f .env ] || fatal "there is no .env" \
    "cp .env.server.example .env   # then fill in the four <...> slots"

# Before sourcing, not after: an unfilled `FOO=<bar>` is a redirect to bash and
# kills the script with a syntax error that explains nothing.
if grep -qE '^[A-Z_]+=.*<.*>' .env; then
    fatal "some .env values are still placeholders" \
        "$(grep -nE '^[A-Z_]+=.*<.*>' .env | sed 's/^/      /')"
fi

# shellcheck disable=SC1091
set -a; . ./.env; set +a

: "${SITE_ADDRESS:?SITE_ADDRESS is not set in .env}"
okay "SITE_ADDRESS = $SITE_ADDRESS"

is_local=0
case "$SITE_ADDRESS" in
    :*) is_local=1 ;;
esac

if [ "$is_local" = 0 ]; then
    [ -n "${SESSION_SECRET:-}" ] || fatal "SESSION_SECRET is empty" \
        "Without it every restart signs all users out. Generate one:" \
        "  openssl rand -hex 32"
    [ "${#SESSION_SECRET}" -ge 32 ] || fatal "SESSION_SECRET is too short" \
        "Use: openssl rand -hex 32"
    okay "SESSION_SECRET is set"

    [ "${ADMIN_PASSWORD:-changeme}" != "changeme" ] || fatal "ADMIN_PASSWORD is still the default" \
        "An admin account can create containers on this host. Use a real password."
    okay "ADMIN_PASSWORD has been changed"

    case "$SITE_ADDRESS" in
        https://*|http://*)
            host=${SITE_ADDRESS#*://}
            [ -n "${CADDY_TLS:-}" ] || warn "  ! SITE_ADDRESS is a bare address but CADDY_TLS is empty."
            warn "  ! Serving on an IP: set CADDY_TLS=\"tls internal\" (users accept one browser warning)."
            ;;
        *)
            host=$SITE_ADDRESS
            # A domain that does not resolve yet makes Caddy fail the ACME
            # challenge and back off for a long time.
            if command -v getent >/dev/null && ! getent hosts "$host" >/dev/null 2>&1; then
                fatal "$host does not resolve from this machine" \
                    "Point an A record at this server and wait for it before starting," \
                    "otherwise Caddy's certificate request fails and backs off."
            fi
            okay "$host resolves"
            ;;
    esac
    [ "${SESSION_DURATION:-}" = "2m" ] && warn "  ! SESSION_DURATION=2m is a testing value; 30m suits production."
else
    warn "  ! SITE_ADDRESS is a bare port, so this is a local run, not a server one."
fi

if [ "$CHECK_ONLY" = 1 ]; then
    step "Checks passed. Nothing was changed."
    exit 0
fi

step "Building the workspace image"
IMAGE=${DSH_IMAGE:-chatdsh/dsh:0.1.1-rc.2}
VERSION=${IMAGE##*:}
if docker image inspect "$IMAGE" >/dev/null 2>&1; then
    okay "$IMAGE already exists (delete it to force a rebuild)"
else
    docker build --build-arg "DSH_VERSION=$VERSION" -t "$IMAGE" dsh/
    okay "built $IMAGE"
fi

step "Starting the stack"
docker compose up -d --build

step "Waiting for it to come up"
for i in $(seq 1 60); do
    health=$(docker inspect -f '{{.State.Health.Status}}' chatdsh-caddy 2>/dev/null || echo none)
    hub=$(docker inspect -f '{{.State.Status}}' chatdsh-hub 2>/dev/null || echo none)
    [ "$health" = healthy ] && [ "$hub" = running ] && break
    sleep 2
done
[ "${health:-}" = healthy ] || fatal "Caddy did not become healthy" "docker compose logs caddy"
[ "${hub:-}" = running ] || fatal "the hub did not start" "docker compose logs hub"
okay "caddy is healthy, hub is running"

step "Done"
case "$SITE_ADDRESS" in
    :*)      printf '  Open http://localhost%s and sign in as %s\n' "$SITE_ADDRESS" "${ADMIN_USER:-admin}" ;;
    http*)   printf '  Open %s and sign in as %s\n' "$SITE_ADDRESS" "${ADMIN_USER:-admin}" ;;
    *)       printf '  Open https://%s and sign in as %s\n' "$SITE_ADDRESS" "${ADMIN_USER:-admin}" ;;
esac
cat <<'EOF'

  Next:
    1. /admin -> Model provider keys -> paste the API key (shared by everyone)
    2. /admin -> Add an account, one per person
    3. ./scripts/smoke-test.sh    to verify the whole path end to end

  Watch the certificate being issued:  docker compose logs -f caddy
EOF
