#!/usr/bin/env bash
#
# Deploys the plugin across two VPSs:
#   VPS 1 (this host): Swarm manager, CTFd, Redis/Postgres, and Traefik
#   VPS 2:            Swarm worker for challenge containers
#
# Run this script on VPS 1. It can join VPS 2 automatically over SSH when
# given a worker SSH target, or print the join command for manual execution.
#
# Usage:
#   scripts/deploy-two-vps.sh <path-to-ctfd-repo> <manager-private-ip> \
#       <worker-private-ip> [worker-ssh-target]
#
# Example:
#   scripts/deploy-two-vps.sh /opt/CTFd 10.0.0.10 10.0.0.11 root@vps2
#
# The private IPs must be reachable between the VPSs. Open TCP 2377, TCP/UDP
# 7946, and UDP 4789 only between these two private IPs before running.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TRAEFIK_ENV="$REPO_ROOT/traefik/.env"
TRAEFIK_STACK="$REPO_ROOT/traefik/docker-stack.yml"
TRAEFIK_STACK_SSL="$REPO_ROOT/traefik/docker-stack.ssl.yml"
TRAEFIK_STACK_CERTS="$REPO_ROOT/traefik/docker-stack.certs.yml"
DOCKER_SOCKET_PROXY_IMAGE="tecnativa/docker-socket-proxy:3.4@sha256:0467aabfeed03217eda01a041ac7b207d764370658c6f3e1d48a08cbe2d8204d"

CTFD_DIR="${1:-}"
MANAGER_IP="${2:-}"
WORKER_IP="${3:-}"
WORKER_SSH="${4:-}"
WORKER_CONSTRAINT="node.labels.ctf-role==challenge"

log()  { printf '\033[1;34m[deploy-2vps]\033[0m %s\n' "$1"; }
warn() { printf '\033[1;33m[deploy-2vps]\033[0m %s\n' "$1"; }
die()  { printf '\033[1;31m[deploy-2vps]\033[0m %s\n' "$1" >&2; exit 1; }

if [ -z "$CTFD_DIR" ] || [ -z "$MANAGER_IP" ] || [ -z "$WORKER_IP" ]; then
    die "Usage: $0 <path-to-ctfd-repo> <manager-private-ip> <worker-private-ip> [worker-ssh-target]"
fi
if [ ! -f "$CTFD_DIR/docker-compose.yml" ]; then
    die "No docker-compose.yml found at $CTFD_DIR."
fi
if ! command -v docker >/dev/null 2>&1; then
    die "docker is not installed or not on PATH."
fi
if [ "$MANAGER_IP" = "$WORKER_IP" ]; then
    die "Manager and worker private IPs must be different."
fi

if [ ! -f "$TRAEFIK_ENV" ]; then
    die "$TRAEFIK_ENV does not exist. Create it from traefik/.env.example first."
fi

if [ -n "$WORKER_SSH" ] && ! command -v ssh >/dev/null 2>&1; then
    die "ssh is required when a worker SSH target is supplied."
fi

log "Checking that Docker is using a Swarm manager on $MANAGER_IP..."
SWARM_STATE="$(docker info --format '{{.Swarm.LocalNodeState}}' 2>/dev/null || echo unknown)"
if [ "$SWARM_STATE" != "active" ]; then
    docker swarm init --advertise-addr "$MANAGER_IP"
else
    NODE_ROLE="$(docker info --format '{{.Swarm.ControlAvailable}}' 2>/dev/null || echo false)"
    if [ "$NODE_ROLE" != "true" ]; then
        die "This host is an active Swarm worker, not a manager."
    fi
fi

JOIN_TOKEN="$(docker swarm join-token -q worker)"
JOIN_COMMAND="docker swarm join --token $JOIN_TOKEN $MANAGER_IP:2377"

if [ -n "$WORKER_SSH" ]; then
    log "Preparing worker $WORKER_SSH..."
    ssh "$WORKER_SSH" "docker info >/dev/null 2>&1 || sudo systemctl start docker"
    ssh "$WORKER_SSH" "if [ \"\$(docker info --format '{{.Swarm.LocalNodeState}}' 2>/dev/null || true)\" != 'active' ]; then $JOIN_COMMAND; fi"
else
    warn "No worker SSH target supplied. Run this on VPS 2:"
    warn "  $JOIN_COMMAND"
    read -r -p "Press Enter after VPS 2 has joined the Swarm..." _
fi

WORKER_NODE_ID=""
for NODE_ID in $(docker node ls -q); do
    NODE_IP="$(docker node inspect "$NODE_ID" --format '{{.Status.Addr}}')"
    if [ "$NODE_IP" = "$WORKER_IP" ]; then
        WORKER_NODE_ID="$NODE_ID"
        break
    fi
done
if [ -z "$WORKER_NODE_ID" ]; then
    die "No Swarm node found with private IP $WORKER_IP. Check the join and advertise address."
fi
docker node update --label-add ctf-role=challenge "$WORKER_NODE_ID" >/dev/null
log "Labeled worker $WORKER_NODE_ID with ctf-role=challenge."

HTTPS_ENABLED=false
read -r -p "$(printf '\033[1;33m[deploy-2vps]\033[0m Deploy HTTPS with wildcard cert? [y/N] ')" HTTPS_CONFIRM
if [[ "$HTTPS_CONFIRM" =~ ^[Yy]$ ]]; then
    HTTPS_ENABLED=true
fi

if ! command -v yq >/dev/null 2>&1; then
    die "yq is required to patch CTFd's compose file. Install Mike Farah's yq and re-run."
fi
YQ="$(command -v yq)"
YQ_VERSION="$("$YQ" --version 2>&1 || true)"
if ! printf '%s' "$YQ_VERSION" | grep -qi "mikefarah"; then
    die "Unsupported yq at $YQ ($YQ_VERSION). Install Mike Farah's yq v4, not the Python yq package. See https://github.com/mikefarah/yq#install."
fi

set -a
# shellcheck disable=SC1090
source "$TRAEFIK_ENV"
set +a

# Every challenge joins ctf-public and uses 2 addresses on it, so the subnet
# caps how many instances can run at once: Docker's default /24 fits about 124,
# a /20 about 2,000. An existing network is never changed.
PUBLIC_SUBNET="${CTF_PUBLIC_SUBNET:-10.200.0.0/20}"
if docker network inspect ctf-public >/dev/null 2>&1; then
    CURRENT_SUBNET="$(docker network inspect ctf-public --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}')"
    if [ "$CURRENT_SUBNET" = "$PUBLIC_SUBNET" ]; then
        log "ctf-public already exists ($CURRENT_SUBNET)."
    else
        warn "ctf-public already exists with subnet $CURRENT_SUBNET, not $PUBLIC_SUBNET."
        warn "A /24 fits only about 124 instances. To recreate it, stop every instance, then run"
        warn "  docker stack rm ctf && sleep 15 && docker network rm ctf-public"
        warn "and re-run this script."
    fi
else
    log "Creating ctf-public ($PUBLIC_SUBNET)..."
    docker network create --driver overlay --attachable --subnet "$PUBLIC_SUBNET" ctf-public >/dev/null
fi

COMPOSE_FILE="$CTFD_DIR/docker-compose.yml"

# Value of KEY on the ctfd service in CTFd's compose file, or empty.
ctfd_env_value() {
    KEY="$1" "$YQ" e '(.services.ctfd.environment // [])[] | select(test("^" + strenv(KEY) + "=")) | sub("^" + strenv(KEY) + "="; "")' "$COMPOSE_FILE" | head -n 1
}

# Set KEY=VALUE on the ctfd service: added if missing, replaced in place if
# different, so an answer changed at a prompt takes effect on a redeploy.
set_ctfd_env() {
    local key="$1" value="$2" current
    current="$(ctfd_env_value "$key")"
    if [ -z "$current" ]; then
        add_ctfd_env "$key" "$value"
    elif [ "$current" != "$value" ]; then
        log "Changing $key on the ctfd service from $current to $value."
        KEY="$key" VALUE="$key=$value" "$YQ" -i '(.services.ctfd.environment[] | select(test("^" + strenv(KEY) + "="))) = strenv(VALUE)' "$COMPOSE_FILE"
    fi
}

# Ask until the answer is a whole number of at least 1; Enter keeps DEFAULT.
ask_count() {
    local question="$1" default="$2" answer
    while true; do
        read -r -p "$(printf '\033[1;33m[deploy-2vps]\033[0m %s [%s]: ' "$question" "$default")" answer
        answer="${answer:-$default}"
        [[ "$answer" =~ ^[1-9][0-9]*$ ]] && { printf '%s' "$answer"; return; }
        warn "'$answer' is not a whole number of at least 1. Try again." >&2
    done
}

# Players get <random>.<domain> links. The suggested answer is what CTFd already
# runs with, then traefik/.env, then espark.tn. Enter keeps it.
CURRENT_DOMAIN="$(ctfd_env_value CTF_BASE_DOMAIN)"
DEFAULT_DOMAIN="${CURRENT_DOMAIN:-${CTF_BASE_DOMAIN:-espark.tn}}"
while true; do
    read -r -p "$(printf '\033[1;33m[deploy-2vps]\033[0m Challenge domain, players get <random>.<domain> [%s]: ' "$DEFAULT_DOMAIN")" DOMAIN_INPUT
    CTF_BASE_DOMAIN="$(printf '%s' "${DOMAIN_INPUT:-$DEFAULT_DOMAIN}" | tr '[:upper:]' '[:lower:]')"
    [[ "$CTF_BASE_DOMAIN" =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$ ]] && break
    warn "'$CTF_BASE_DOMAIN' is not a domain name like espark.tn. Try again."
done
log "Challenge domain: $CTF_BASE_DOMAIN"

# How many instances may run at once, in total and per team. The suggested
# answers are what CTFd already runs with, then traefik/.env, then the plugin's
# defaults. Challenges run on the worker (VPS 2), so size the total cap to its
# memory: each instance may use up to its challenge's limit (256 MB unless set).
MEM_BYTES="$(docker node inspect "$WORKER_NODE_ID" --format '{{.Description.Resources.MemoryBytes}}')"
log "The worker has $((MEM_BYTES / 1073741824)) GB of memory. At 256 MB per instance, 80% of it fits about $((MEM_BYTES * 8 / 10 / 268435456)) instances."
CURRENT_MAX_TOTAL="$(ctfd_env_value CTF_MAX_CONCURRENT_INSTANCES)"
CURRENT_MAX_TEAM="$(ctfd_env_value CTF_MAX_INSTANCES_PER_TEAM)"
CTF_MAX_CONCURRENT_INSTANCES="$(ask_count "Most instances running at once, all teams together" "${CURRENT_MAX_TOTAL:-${CTF_MAX_CONCURRENT_INSTANCES:-150}}")"
CTF_MAX_INSTANCES_PER_TEAM="$(ask_count "Most instances per team" "${CURRENT_MAX_TEAM:-${CTF_MAX_INSTANCES_PER_TEAM:-3}}")"
log "Instance caps: $CTF_MAX_CONCURRENT_INSTANCES in total, $CTF_MAX_INSTANCES_PER_TEAM per team."
if [ "$CTF_MAX_INSTANCES_PER_TEAM" -gt "$CTF_MAX_CONCURRENT_INSTANCES" ]; then
    warn "The per-team cap is above the total cap, so the total cap is what limits a team."
fi
# Each instance uses 2 addresses on ctf-public, plus 1 per node and 2 for Traefik.
PUBLIC_PREFIX="$(docker network inspect ctf-public --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}' | cut -d/ -f2)"
NODE_COUNT="$(docker node ls -q | wc -l)"
PUBLIC_CAPACITY=$(( ((1 << (32 - PUBLIC_PREFIX)) - 3 - NODE_COUNT - 2) / 2 ))
if [ "$CTF_MAX_CONCURRENT_INSTANCES" -gt "$PUBLIC_CAPACITY" ]; then
    warn "ctf-public (a /$PUBLIC_PREFIX) fits only about $PUBLIC_CAPACITY instances, below the cap of $CTF_MAX_CONCURRENT_INSTANCES. Spawns past that will fail - recreate ctf-public (see above)."
fi

if [ "$HTTPS_ENABLED" = true ]; then
    [ -n "${CTF_CERTS_DIR:-}" ] || die "HTTPS requires CTF_CERTS_DIR in traefik/.env."
    [ -d "$CTF_CERTS_DIR" ] || die "Certificate directory does not exist: $CTF_CERTS_DIR"
    [ -f "$CTF_CERTS_DIR/wildcard.crt" ] || die "Missing $CTF_CERTS_DIR/wildcard.crt"
    [ -f "$CTF_CERTS_DIR/wildcard.key" ] || die "Missing $CTF_CERTS_DIR/wildcard.key"
    [ -n "${CTF_PUBLIC_HTTPS_PORT:-}" ] || die "HTTPS requires CTF_PUBLIC_HTTPS_PORT."
    [ -n "${CTF_TRAEFIK_DASHBOARD_HOST:-}" ] || die "HTTPS requires CTF_TRAEFIK_DASHBOARD_HOST in traefik/.env."
    # Warnings only: the deploy still works, but browsers will show cert errors.
    if ! openssl x509 -in "$CTF_CERTS_DIR/wildcard.crt" -noout -ext subjectAltName 2>/dev/null | grep -qF "DNS:*.$CTF_BASE_DOMAIN"; then
        warn "Could not confirm wildcard.crt covers *.$CTF_BASE_DOMAIN - challenge links may show a certificate error."
    fi
    case "$CTF_TRAEFIK_DASHBOARD_HOST" in
        *."$CTF_BASE_DOMAIN") ;;
        *) warn "CTF_TRAEFIK_DASHBOARD_HOST ($CTF_TRAEFIK_DASHBOARD_HOST) is not under $CTF_BASE_DOMAIN, so the wildcard cert may not cover it." ;;
    esac
    docker stack deploy -c "$TRAEFIK_STACK_SSL" -c "$TRAEFIK_STACK_CERTS" ctf
else
    docker stack deploy -c "$TRAEFIK_STACK" ctf
fi

PLUGIN_SRC="$REPO_ROOT/ctfd_plugin/ctfd_docker_swarm"
PLUGIN_DEST="$CTFD_DIR/CTFd/plugins/ctfd_docker_swarm"
if [ -e "$PLUGIN_DEST" ]; then
    warn "$PLUGIN_DEST already exists; leaving it unchanged."
else
    cp -r "$PLUGIN_SRC" "$PLUGIN_DEST"
fi

REQ_FILE="$CTFD_DIR/requirements.txt"
if [ -f "$REQ_FILE" ]; then
    grep -qiE '^docker(\b|=)' "$REQ_FILE" || echo "docker" >> "$REQ_FILE"
    grep -qiE '^apscheduler(\b|=)' "$REQ_FILE" || echo "APScheduler==3.10.4" >> "$REQ_FILE"
else
    warn "No requirements.txt found; add docker and APScheduler==3.10.4 manually."
fi

COMPOSE_FILE="$CTFD_DIR/docker-compose.yml"
cp "$COMPOSE_FILE" "$COMPOSE_FILE.bak"
export DOCKER_SOCKET_PROXY_IMAGE
"$YQ" -i '
  .services.docker-proxy.image = strenv(DOCKER_SOCKET_PROXY_IMAGE) |
  .services.docker-proxy.environment = ["SERVICES=1","TASKS=1","NETWORKS=1","SWARM=0","CONTAINERS=0","IMAGES=0","VOLUMES=0","EXEC=0","POST=1"] |
  .services.docker-proxy.volumes = ["/var/run/docker.sock:/var/run/docker.sock:ro"] |
  .services.docker-proxy.networks.internal = {} |
  .services.ctfd.networks.internal = {}
' "$COMPOSE_FILE"

add_ctfd_env() {
    local key="$1" value="$2"
    if ! "$YQ" e '.services.ctfd.environment' "$COMPOSE_FILE" | grep -qE -- "- ${key}="; then
        "$YQ" -i ".services.ctfd.environment += [\"${key}=${value}\"]" "$COMPOSE_FILE"
    fi
}

add_ctfd_env "DOCKER_HOST" "tcp://docker-proxy:2375"
# Replaced, not only added, so answers changed at the prompts take effect.
set_ctfd_env "CTF_BASE_DOMAIN" "$CTF_BASE_DOMAIN"
add_ctfd_env "CTF_SWARM_WORKER_CONSTRAINT" "$WORKER_CONSTRAINT"
set_ctfd_env "CTF_MAX_CONCURRENT_INSTANCES" "$CTF_MAX_CONCURRENT_INSTANCES"
set_ctfd_env "CTF_MAX_INSTANCES_PER_TEAM" "$CTF_MAX_INSTANCES_PER_TEAM"
if [ "$HTTPS_ENABLED" = true ]; then
    add_ctfd_env "CTF_HTTPS_ENABLED" "true"
    add_ctfd_env "CTF_PUBLIC_HTTPS_PORT" "$CTF_PUBLIC_HTTPS_PORT"
else
    add_ctfd_env "CTF_PUBLIC_PORT" "${CTF_PUBLIC_PORT:-80}"
fi

# Before returning a challenge link, the plugin checks Traefik routes it, through
# Traefik's HTTP port on this host (VPS 1). host-gateway makes
# host.docker.internal resolve to the host from inside the ctfd container.
add_ctfd_env "CTF_TRAEFIK_INTERNAL_URL" "http://host.docker.internal:${CTF_PUBLIC_PORT:-80}"
if ! "$YQ" e '(.services.ctfd.extra_hosts // [])[]' "$COMPOSE_FILE" | grep -q '^host.docker.internal:'; then
    "$YQ" -i '.services.ctfd.extra_hosts += ["host.docker.internal:host-gateway"]' "$COMPOSE_FILE"
fi

warn "CTFd compose changes are in $COMPOSE_FILE (backup: $COMPOSE_FILE.bak)."
read -r -p "Rebuild and restart CTFd now? [y/N] " CONFIRM
if [[ "$CONFIRM" =~ ^[Yy]$ ]]; then
    (cd "$CTFD_DIR" && docker compose up -d docker-proxy && docker compose up -d --build ctfd)
else
    warn "Skipped. Run: (cd '$CTFD_DIR' && docker compose up -d docker-proxy && docker compose up -d --build ctfd)"
fi

log "Two-VPS deployment complete."
log "Verify challenge placement with: docker service ps <challenge-service>"
log "Expected placement: the node labeled ctf-role=challenge (VPS 2)."
