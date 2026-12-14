#!/usr/bin/env bash
#
# Deploys this plugin end to end: Swarm init, the shared overlay network,
# the Traefik stack, and wiring the plugin into an existing CTFd install
# (plugin files, requirements.txt, docker-compose.yml's docker-proxy +
# DOCKER_HOST). Meant to automate the exact steps in README.md's
# Quickstart, in order, idempotently - safe to re-run.
#
# Usage: scripts/deploy.sh <path-to-ctfd-repo>
#
# Requires traefik/.env to already exist (see traefik/.env.example) - the script
# refuses to guess deploy-time settings like Traefik's dashboard credential.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TRAEFIK_ENV="$REPO_ROOT/traefik/.env"
TRAEFIK_STACK="$REPO_ROOT/traefik/docker-stack.yml"
TRAEFIK_STACK_SSL="$REPO_ROOT/traefik/docker-stack.ssl.yml"
TRAEFIK_STACK_CERTS="$REPO_ROOT/traefik/docker-stack.certs.yml"
DOCKER_SOCKET_PROXY_IMAGE="tecnativa/docker-socket-proxy:3.4@sha256:0467aabfeed03217eda01a041ac7b207d764370658c6f3e1d48a08cbe2d8204d"

CTFD_DIR="${1:-}"

log()  { printf '\033[1;34m[deploy]\033[0m %s\n' "$1"; }
warn() { printf '\033[1;33m[deploy]\033[0m %s\n' "$1"; }
die()  { printf '\033[1;31m[deploy]\033[0m %s\n' "$1" >&2; exit 1; }

# --- 0. Basic argument/prereq checks -----------------------------------

if [ -z "$CTFD_DIR" ]; then
    die "Usage: $0 <path-to-ctfd-repo>  (the directory containing CTFd's own docker-compose.yml)"
fi
if [ ! -f "$CTFD_DIR/docker-compose.yml" ]; then
    die "No docker-compose.yml found at $CTFD_DIR - is this really the CTFd repo root?"
fi
if ! command -v docker >/dev/null 2>&1; then
    die "docker is not installed or not on PATH."
fi

# --- 1. Swarm mode --------------------------------------------------------

log "Checking Docker Swarm mode..."
SWARM_STATE="$(docker info --format '{{.Swarm.LocalNodeState}}' 2>/dev/null || echo "unknown")"
if [ "$SWARM_STATE" != "active" ]; then
    log "Swarm mode is not active (state: $SWARM_STATE). Running 'docker swarm init'..."
    docker swarm init
else
    log "Swarm mode already active."
fi

# --- 3. Require a real traefik/.env ----------------------------------------

if [ ! -f "$TRAEFIK_ENV" ]; then
    die "$TRAEFIK_ENV does not exist. Copy traefik/.env.example to traefik/.env and set a real CTF_TRAEFIK_DASHBOARD_AUTH before deploying - see README.md's Quickstart."
fi

# --- 3b. HTTPS or HTTP only? -------------------------------------------------

HTTPS_ENABLED=false
read -r -p "$(printf '\033[1;33m[deploy]\033[0m Do you have a working HTTPS port and a real wildcard cert ready? [y/N] ')" HTTPS_CONFIRM
if [[ "$HTTPS_CONFIRM" =~ ^[Yy]$ ]]; then
    HTTPS_ENABLED=true
    log "Will deploy docker-stack.ssl.yml. This needs, in traefik/.env:"
    log "  CTF_PUBLIC_HTTPS_PORT - a port open in your firewall/security group,"
    log "    and (if behind Cloudflare) one of its supported HTTPS proxy ports"
    log "    (443, 2053, 2083, 2087, 2096, 8443) - real 443 is often already"
    log "    taken by something else on the host."
    log "  CTF_CERTS_DIR - a directory that already contains wildcard.crt and"
    log "    wildcard.key for your base domain."
    log "  CTF_TRAEFIK_DASHBOARD_HOST - the hostname Traefik's dashboard answers"
    log "    on, under your base domain so the wildcard cert covers it."
else
    log "Will deploy docker-stack.yml (HTTP only). You can switch to HTTPS later -"
    log "see docker-stack.ssl.yml and CTF_HTTPS_ENABLED in traefik/.env.example."
fi

# --- 4. Ensure yq is available (needed to safely patch CTFd's compose file) -

if ! command -v yq >/dev/null 2>&1; then
    log "yq not found, downloading a local static binary to $SCRIPT_DIR/yq..."
    YQ_BIN="$SCRIPT_DIR/yq"
    UNAME_S="$(uname -s | tr '[:upper:]' '[:lower:]')"
    UNAME_M="$(uname -m)"
    YQ_VERSION="v4.55.1"
    # These are the published GitHub asset digests for yq v4.55.1.
    case "$UNAME_S:$UNAME_M" in
        linux:x86_64)
            YQ_ARCH="amd64"
            YQ_SHA256="6e92be74575f4a03255b0aff9f7fcba37071a26c955387d4f62ca21ed4e190e9"
            ;;
        linux:aarch64|linux:arm64)
            YQ_ARCH="arm64"
            YQ_SHA256="69d0349df0e6b6bcedc7261d4672c09169505fbbbce277e4a20dcec8ee7580e9"
            ;;
        darwin:x86_64)
            YQ_ARCH="amd64"
            YQ_SHA256="112156510d0b78a31ed1a6dc7277bf6c7e7b8914a5792e6df3864614e2947a4d"
            ;;
        darwin:arm64)
            YQ_ARCH="arm64"
            YQ_SHA256="62907c8dd0e5b1679716271c7f9b1e21f09678f0a2d3b02cbad27d86b3189c13"
            ;;
        *)
            die "Unsupported platform for auto-downloading yq: $UNAME_S/$UNAME_M. Install yq manually and re-run."
            ;;
    esac
    if ! curl -fsSL --retry 3 -o "$YQ_BIN" "https://github.com/mikefarah/yq/releases/download/${YQ_VERSION}/yq_${UNAME_S}_${YQ_ARCH}"; then
        rm -f -- "$YQ_BIN"
        die "Could not download yq ${YQ_VERSION} for ${UNAME_S}/${YQ_ARCH}."
    fi
    if command -v sha256sum >/dev/null 2>&1; then
        YQ_ACTUAL_SHA256="$(sha256sum "$YQ_BIN" | awk '{print $1}')"
    elif command -v shasum >/dev/null 2>&1; then
        YQ_ACTUAL_SHA256="$(shasum -a 256 "$YQ_BIN" | awk '{print $1}')"
    else
        rm -f -- "$YQ_BIN"
        die "sha256sum or shasum is required to verify the downloaded yq binary."
    fi
    if [ "$YQ_ACTUAL_SHA256" != "$YQ_SHA256" ]; then
        rm -f -- "$YQ_BIN"
        die "yq ${YQ_VERSION} checksum mismatch: expected $YQ_SHA256, got $YQ_ACTUAL_SHA256."
    fi
    chmod +x "$YQ_BIN"
    YQ="$YQ_BIN"
else
    YQ="$(command -v yq)"
fi

# --- 5. Deploy the Traefik stack --------------------------------------------

set -a
# shellcheck disable=SC1090
source "$TRAEFIK_ENV"
set +a

# --- 5b. Shared overlay network ---------------------------------------------

# Every challenge joins ctf-public and uses 2 addresses on it (its service VIP
# and its container), so the subnet caps how many instances can run at once:
# Docker's default /24 fits about 124, a /20 about 2,000. An existing network
# is never changed - recreating it needs every instance stopped first.
PUBLIC_SUBNET="${CTF_PUBLIC_SUBNET:-10.200.0.0/20}"
log "Checking for the ctf-public overlay network..."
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
    docker network create --driver overlay --attachable --subnet "$PUBLIC_SUBNET" ctf-public
fi

# --- 5a. Challenge domain ---------------------------------------------------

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
        add_ctfd_env_if_missing "$key" "$value"
    elif [ "$current" != "$value" ]; then
        log "Changing $key on the ctfd service from $current to $value..."
        KEY="$key" VALUE="$key=$value" "$YQ" -i '(.services.ctfd.environment[] | select(test("^" + strenv(KEY) + "="))) = strenv(VALUE)' "$COMPOSE_FILE"
    else
        log "$key already set to $value on the ctfd service, leaving it as-is."
    fi
}

# Ask until the answer is a whole number of at least 1; Enter keeps DEFAULT.
ask_count() {
    local question="$1" default="$2" answer
    while true; do
        read -r -p "$(printf '\033[1;33m[deploy]\033[0m %s [%s]: ' "$question" "$default")" answer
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
    read -r -p "$(printf '\033[1;33m[deploy]\033[0m Challenge domain, players get <random>.<domain> [%s]: ' "$DEFAULT_DOMAIN")" DOMAIN_INPUT
    CTF_BASE_DOMAIN="$(printf '%s' "${DOMAIN_INPUT:-$DEFAULT_DOMAIN}" | tr '[:upper:]' '[:lower:]')"
    [[ "$CTF_BASE_DOMAIN" =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$ ]] && break
    warn "'$CTF_BASE_DOMAIN' is not a domain name like espark.tn. Try again."
done
log "Challenge domain: $CTF_BASE_DOMAIN"

# --- 5c. Instance caps ------------------------------------------------------

# How many instances may run at once, in total and per team. The suggested
# answers are what CTFd already runs with, then traefik/.env, then the plugin's
# defaults. Each instance may use up to its challenge's memory limit (256 MB
# unless set per challenge), and here challenges share this host with CTFd.
MEM_BYTES="$(docker info --format '{{.MemTotal}}')"
log "This host has $((MEM_BYTES / 1073741824)) GB of memory. At 256 MB per instance, 80% of it fits about $((MEM_BYTES * 8 / 10 / 268435456)) instances."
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
    warn "ctf-public (a /$PUBLIC_PREFIX) fits only about $PUBLIC_CAPACITY instances, below the cap of $CTF_MAX_CONCURRENT_INSTANCES. Spawns past that will fail - see step 5b to recreate it."
fi

if [ "$HTTPS_ENABLED" = true ]; then
    if [ -z "${CTF_CERTS_DIR:-}" ]; then
        die "HTTPS was requested but CTF_CERTS_DIR is not set in traefik/.env."
    fi
    if [ ! -d "$CTF_CERTS_DIR" ]; then
        die "CTF_CERTS_DIR is set to '$CTF_CERTS_DIR' but that directory does not exist. Create it (with wildcard.crt/wildcard.key inside) before deploying."
    fi
    if [ -z "${CTF_PUBLIC_HTTPS_PORT:-}" ]; then
        die "HTTPS was requested but CTF_PUBLIC_HTTPS_PORT is not set in traefik/.env."
    fi
    if [ -z "${CTF_TRAEFIK_DASHBOARD_HOST:-}" ]; then
        die "HTTPS was requested but CTF_TRAEFIK_DASHBOARD_HOST is not set in traefik/.env."
    fi
    # Warnings only: the deploy still works, but browsers will show cert errors.
    if ! openssl x509 -in "$CTF_CERTS_DIR/wildcard.crt" -noout -ext subjectAltName 2>/dev/null | grep -qF "DNS:*.$CTF_BASE_DOMAIN"; then
        warn "Could not confirm wildcard.crt covers *.$CTF_BASE_DOMAIN - challenge links may show a certificate error."
    fi
    case "$CTF_TRAEFIK_DASHBOARD_HOST" in
        *."$CTF_BASE_DOMAIN") ;;
        *) warn "CTF_TRAEFIK_DASHBOARD_HOST ($CTF_TRAEFIK_DASHBOARD_HOST) is not under $CTF_BASE_DOMAIN, so the wildcard cert may not cover it." ;;
    esac
    log "Deploying the Traefik stack with HTTPS (docker-stack.ssl.yml + docker-stack.certs.yml)..."
    docker stack deploy -c "$TRAEFIK_STACK_SSL" -c "$TRAEFIK_STACK_CERTS" ctf
else
    log "Deploying the Traefik stack (HTTP only)..."
    docker stack deploy -c "$TRAEFIK_STACK" ctf
fi

log "Waiting for Traefik to converge..."
DEADLINE=$((SECONDS + 60))
while [ $SECONDS -lt $DEADLINE ]; do
    REPLICAS="$(docker service ls --filter name=ctf_traefik --format '{{.Replicas}}' 2>/dev/null || echo "")"
    if [ "$REPLICAS" = "1/1" ]; then
        log "Traefik is up (1/1 replicas)."
        break
    fi
    sleep 2
done
if [ "$REPLICAS" != "1/1" ]; then
    warn "Traefik did not report 1/1 replicas within 60s (last seen: '$REPLICAS'). Check 'docker service ps ctf_traefik' and 'docker service logs ctf_traefik'."
fi

# --- 6. Copy the plugin into CTFd -------------------------------------------

PLUGIN_SRC="$REPO_ROOT/ctfd_plugin/ctfd_docker_swarm"
PLUGIN_DEST="$CTFD_DIR/CTFd/plugins/ctfd_docker_swarm"

if [ -d "$PLUGIN_DEST" ]; then
    warn "$PLUGIN_DEST already exists - not overwriting automatically."
    warn "If you're redeploying an update, remove it first: rm -rf '$PLUGIN_DEST'"
else
    log "Copying plugin into $PLUGIN_DEST..."
    cp -r "$PLUGIN_SRC" "$PLUGIN_DEST"
fi

# --- 7. Patch CTFd's requirements.txt ---------------------------------------

REQ_FILE="$CTFD_DIR/requirements.txt"
if [ ! -f "$REQ_FILE" ]; then
    warn "No requirements.txt found at $REQ_FILE - skipping dependency check. Add 'docker' and 'APScheduler==3.10.4' manually."
else
    log "Checking CTFd's requirements.txt for 'docker' and 'APScheduler'..."
    CHANGED=0
    if ! grep -qiE '^docker(\b|=)' "$REQ_FILE"; then
        echo "docker" >> "$REQ_FILE"
        log "  added: docker"
        CHANGED=1
    fi
    if ! grep -qiE '^apscheduler(\b|=)' "$REQ_FILE"; then
        echo "APScheduler==3.10.4" >> "$REQ_FILE"
        log "  added: APScheduler==3.10.4"
        CHANGED=1
    fi
    [ "$CHANGED" -eq 0 ] && log "  both already present."
fi

# --- 8. Patch CTFd's docker-compose.yml -------------------------------------

COMPOSE_FILE="$CTFD_DIR/docker-compose.yml"
log "Backing up $COMPOSE_FILE to docker-compose.yml.bak..."
cp "$COMPOSE_FILE" "$COMPOSE_FILE.bak"

if [ "$("$YQ" e '.services.docker-proxy // "MISSING"' "$COMPOSE_FILE")" = "MISSING" ]; then
    log "Adding docker-proxy service to docker-compose.yml..."
    "$YQ" -i '
      .services.docker-proxy.environment = ["SERVICES=1","TASKS=1","NETWORKS=1","SWARM=0","CONTAINERS=0","IMAGES=0","VOLUMES=0","EXEC=0","POST=1"] |
      .services.docker-proxy.volumes = ["/var/run/docker.sock:/var/run/docker.sock:ro"] |
      .services.docker-proxy.networks.internal = {}
    ' "$COMPOSE_FILE"
else
    log "docker-proxy service already present; pinning its image and leaving other settings as-is."
fi
"$YQ" -i ".services.docker-proxy.image = \"$DOCKER_SOCKET_PROXY_IMAGE\"" "$COMPOSE_FILE"

add_ctfd_env_if_missing() {
    local key="$1" value="$2"
    if "$YQ" e '.services.ctfd.environment' "$COMPOSE_FILE" | grep -q "^- ${key}="; then
        log "${key} already set on the ctfd service, leaving it as-is."
    else
        log "Adding ${key} to the ctfd service's environment..."
        "$YQ" -i ".services.ctfd.environment += [\"${key}=${value}\"]" "$COMPOSE_FILE"
    fi
}

add_ctfd_env_if_missing "DOCKER_HOST" "tcp://docker-proxy:2375"
# Replaced, not only added, so answers changed at the prompts take effect.
set_ctfd_env "CTF_BASE_DOMAIN" "$CTF_BASE_DOMAIN"
set_ctfd_env "CTF_MAX_CONCURRENT_INSTANCES" "$CTF_MAX_CONCURRENT_INSTANCES"
set_ctfd_env "CTF_MAX_INSTANCES_PER_TEAM" "$CTF_MAX_INSTANCES_PER_TEAM"
if [ "$HTTPS_ENABLED" = true ]; then
    add_ctfd_env_if_missing "CTF_HTTPS_ENABLED" "true"
    add_ctfd_env_if_missing "CTF_PUBLIC_HTTPS_PORT" "${CTF_PUBLIC_HTTPS_PORT}"
else
    add_ctfd_env_if_missing "CTF_PUBLIC_PORT" "${CTF_PUBLIC_PORT:-80}"
fi

# Before returning a challenge link, the plugin checks Traefik routes it, through
# Traefik's HTTP port on this host. host-gateway makes host.docker.internal
# resolve to the host from inside the ctfd container.
add_ctfd_env_if_missing "CTF_TRAEFIK_INTERNAL_URL" "http://host.docker.internal:${CTF_PUBLIC_PORT:-80}"
if "$YQ" e '(.services.ctfd.extra_hosts // [])[]' "$COMPOSE_FILE" | grep -q '^host.docker.internal:'; then
    log "host.docker.internal already mapped on the ctfd service, leaving it as-is."
else
    log "Mapping host.docker.internal to the host on the ctfd service..."
    "$YQ" -i '.services.ctfd.extra_hosts += ["host.docker.internal:host-gateway"]' "$COMPOSE_FILE"
fi

# ctfd must actually share a network with docker-proxy or "docker-proxy"
# won't resolve as a hostname at all (DOCKER_HOST alone is not enough) -
# same "internal" network docker-proxy was just put on above.
if [ "$("$YQ" e '.services.ctfd.networks.internal // "MISSING"' "$COMPOSE_FILE")" = "MISSING" ]; then
    log "Adding the ctfd service to the internal network..."
    "$YQ" -i '.services.ctfd.networks.internal = {}' "$COMPOSE_FILE"
else
    log "ctfd service already on the internal network, leaving it as-is."
fi

warn "docker-compose.yml was patched. Review the diff before continuing:"
diff -u "$COMPOSE_FILE.bak" "$COMPOSE_FILE" || true

# --- 9. Rebuild and restart CTFd --------------------------------------------

read -r -p "$(printf '\033[1;33m[deploy]\033[0m Rebuild and restart CTFd now with these changes? [y/N] ')" CONFIRM
if [[ "$CONFIRM" =~ ^[Yy]$ ]]; then
    # docker-proxy is a newly added service the first time this runs -
    # 'docker compose up -d --build ctfd' only touches the named service,
    # it will not start docker-proxy on its own even though it's now in
    # the compose file. Bring it up explicitly first (no --build needed,
    # it's a plain upstream image), then rebuild ctfd so it can actually
    # resolve "docker-proxy" as a hostname.
    log "Starting docker-proxy in $CTFD_DIR..."
    (cd "$CTFD_DIR" && docker compose up -d docker-proxy)
    log "Running 'docker compose up -d --build ctfd' in $CTFD_DIR..."
    (cd "$CTFD_DIR" && docker compose up -d --build ctfd)
else
    warn "Skipped. Run this yourself when ready:"
    warn "  (cd '$CTFD_DIR' && docker compose up -d docker-proxy && docker compose up -d --build ctfd)"
fi

# --- 10. Smoke test + summary -----------------------------------------------

PUBLIC_PORT="${CTF_PUBLIC_PORT:-80}"
if [ "$HTTPS_ENABLED" = true ]; then
    DASHBOARD_PORT="${CTF_TRAEFIK_DASHBOARD_HTTPS_PORT:-2053}"
    DASHBOARD_URL="https://$CTF_TRAEFIK_DASHBOARD_HOST:$DASHBOARD_PORT/dashboard/"
    # Send the dashboard hostname to this machine, so the Host rule and SNI
    # match without depending on DNS. -k because the origin cert may be a
    # Cloudflare Origin CA cert curl doesn't trust; this checks routing only.
    DASHBOARD_CURL=(-k --resolve "$CTF_TRAEFIK_DASHBOARD_HOST:$DASHBOARD_PORT:127.0.0.1" "$DASHBOARD_URL")
else
    DASHBOARD_PORT="${CTF_TRAEFIK_DASHBOARD_PORT:-8080}"
    DASHBOARD_URL="http://localhost:$DASHBOARD_PORT/dashboard/"
    DASHBOARD_CURL=("$DASHBOARD_URL")
fi

log "Smoke-testing Traefik on port $PUBLIC_PORT..."
if curl -s -o /dev/null -m 5 "http://localhost:$PUBLIC_PORT/"; then
    log "Traefik responded."
else
    warn "Traefik did not respond on port $PUBLIC_PORT within 5s - check 'docker service logs ctf_traefik'."
fi

# 401 means the dashboard router matched and is asking for the login. Traefik
# reads the Swarm labels every 15s, so give it up to about 30s.
log "Smoke-testing Traefik's dashboard on port $DASHBOARD_PORT..."
DASHBOARD_CODE=000
for _ in $(seq 1 10); do
    DASHBOARD_CODE="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "${DASHBOARD_CURL[@]}" || true)"
    [ "$DASHBOARD_CODE" = 401 ] && break
    sleep 3
done
if [ "$DASHBOARD_CODE" = 401 ]; then
    log "Dashboard answered with its login prompt."
else
    warn "Dashboard returned $DASHBOARD_CODE instead of 401 - check 'docker service logs ctf_traefik'."
fi

echo
log "Done."
log "Traefik's dashboard: $DASHBOARD_URL  (login required)"
log "Challenge traffic (HTTP): http://localhost:$PUBLIC_PORT/"
if [ "$HTTPS_ENABLED" = true ]; then
    log "Challenge traffic (HTTPS): https://localhost:${CTF_PUBLIC_HTTPS_PORT}/"
fi
log "Next: create a challenge in CTFd's admin panel with type 'swarm'."
