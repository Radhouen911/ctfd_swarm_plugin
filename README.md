# CTFd Docker Swarm Plugin

This is a CTFd plugin that gives players a "Spawn Instance" button on
challenges that need their own container, like a web app or a service they
need to poke at. Click it and the plugin spins up a Docker Swarm service
just for that team, wires it up behind Traefik on its own subdomain, and
tears it down automatically after a while so things don't pile up.

The bigger point of the project is to actually learn how this stuff works
under the hood: Docker Swarm services and networking, reverse proxying,
and how to structure something like this instead of just running one big
docker-compose file by hand.

## Layout

- `ctfd_plugin/ctfd_docker_swarm/` is the actual CTFd plugin: the challenge
  type, the routes for spawn/stop/status, the challenge config table, and
  the cleanup job.
- `ctfd_plugin/ctfd_docker_swarm/swarm_manager/` holds all the Docker Swarm
  and Traefik logic. It's a plain Python package with no CTFd dependency
  of its own - it's nested inside the plugin only because that's where
  CTFd's plugin loader expects deployable code to live, not because it
  needs anything CTFd-specific. `swarm_manager/manager.py` has the real
  `spawn`/`stop`/`status`/`list_instances`; `swarm_manager/interface.py`
  holds the shared types and errors.
- `traefik/` has the Traefik stack file that deploys Traefik as a Swarm
  service, doing subdomain-based routing to challenge instances.
- `tests/` has unit and integration tests, run with `pytest` (from the
  repo root - `pyproject.toml` adds the nested `swarm_manager` to the
  path).
- `scripts/manual_test.py` is a CLI harness that drives `swarm_manager`
  directly (spawn/status/stop/list), no CTFd needed - useful for testing
  that layer in isolation.
- `scripts/deploy.sh` automates the Quickstart below end to end.
- `docs/architecture.md` explains how it works, with diagrams (the main
  ones are also under [How it works](#how-it-works) below).
- `traefik/.env.example` documents every deploy-time environment variable.

## Status

Both phases are functionally complete:

- Local Swarm + Traefik + per-team network isolation, with the full
  `spawn`/`stop`/`status`/`list_instances` implementation.
- CTFd plugin: a `swarm` challenge type with its own admin-configurable
  fields (`docker_image`, `container_port`, `ttl_seconds`, `cpu_limit`,
  `mem_limit_mb`) and CTFd-compatible dynamic scoring (including
  logarithmic decay), a real Alembic migration, and player-facing
  Spawn/Stop UI with a live countdown.
- TTL reaper stops expired instances automatically.
- Per-team and cluster-wide instance caps, enforced atomically in Redis so
  a burst of concurrent spawns can't overshoot them.
- Rate limiting on spawn, stop and status, keyed by player (not IP, so
  players sharing a network/NAT don't share a rate limit).
- The player only gets the link once the container is running and Traefik
  routes its subdomain.
- Traefik dashboard behind BasicAuth, access logging, and an in-CTFd
  admin page listing every live instance with a force-stop button.
- Docker access goes through `docker-socket-proxy`, scoped to only the
  API resources the plugin actually uses, not a raw socket mount.
- Challenges are served over plain HTTP by default, with optional HTTPS
  (a separate stack file, your own wildcard cert, no ACME automation) -
  see the Quickstart's HTTPS section.

Verified against a real local CTFd instance and Docker Swarm cluster,
and deployed to a real VPS behind Cloudflare.

## How it works

A player clicks **Spawn Instance**. CTFd's plugin asks Docker Swarm, through
a locked-down socket proxy, for a service named after the challenge and the
team. Traefik picks the new service up from its labels and routes a random
subdomain to it. Nothing is stored in CTFd's database about running
instances: Docker's service labels are the record, and a reaper removes
instances whose time is up.

```mermaid
flowchart LR
    player([Player browser])

    subgraph ctfd_host["CTFd (docker compose)"]
        ctfd["CTFd + swarm plugin<br/>routes, reaper"]
        redis[("Redis<br/>CTFd cache, rate limits,<br/>instance slots")]
        db[("MariaDB<br/>challenge settings")]
        proxy["docker-socket-proxy<br/>services, tasks, networks only"]
    end

    subgraph swarm["Docker Swarm"]
        manager["Swarm manager<br/>Docker API"]
        traefik["Traefik<br/>Swarm provider"]
        chal1["chal-1-team-7"]
        chal2["chal-2-team-9"]
    end

    player -- "challenge page,<br/>spawn, stop, status" --> ctfd
    player -- "http(s)://{random}.{CTF_BASE_DOMAIN}" --> traefik
    ctfd --> redis
    ctfd --> db
    ctfd -- "Docker API over TCP" --> proxy
    proxy -- "docker.sock, read-only" --> manager
    manager -- "runs" --> chal1
    manager -- "runs" --> chal2
    traefik -. "reads labels every 2s" .-> manager
    traefik --> chal1
    traefik --> chal2
    ctfd -. "readiness probe" .-> traefik
```

### Spawning an instance

```mermaid
sequenceDiagram
    autonumber
    actor P as Player
    participant C as CTFd plugin
    participant R as Redis
    participant D as Docker (via proxy)
    participant T as Traefik

    P->>C: POST /swarm/spawn/{challenge}
    Note over C: login, challenge visible, CTF running,<br/>email verified, rate limit,<br/>not locked, prerequisites solved
    C->>D: service chal-{challenge}-team-{team} exists?
    alt already running
        D-->>C: existing service
        C-->>P: same link and expiry
    else new instance
        C->>R: reserve a slot (Lua: global cap + team cap)
        R-->>C: ok, or cap reached (503)
        C->>D: create network net-team-{team} if missing
        C->>D: create service: image, labels, CPU/memory limits,<br/>networks net-team-{team} + ctf-public
        loop up to 30s
            C->>D: task state?
        end
        Note over C,D: an image HEALTHCHECK keeps the task<br/>"starting" until it passes
        loop up to 20s
            C->>T: GET / with Host: {subdomain}
        end
        Note over C,T: Traefik's 404 means not routed yet.<br/>A timeout only logs a warning.
        C-->>P: link http(s)://{subdomain}:{port}/ and expiry
    end
    P->>T: open the link
    T->>D: forward to the task on ctf-public
```

### Networks

Every challenge container joins its team's own overlay network, shared only
with that team's other instances, and `ctf-public`, the one network Traefik
sits on. Traefik's own service never changes when instances come and go, so
it never restarts.

[docs/architecture.md](docs/architecture.md) covers the rest: how the
instance caps hold under concurrent spawns, the instance lifecycle and
reaper, the two-server layout, and where each piece of state lives.

## Quickstart

### Requirements

- Docker with Swarm mode enabled. Use Linux for a real event; Docker
  Desktop works for trying it out locally.
- A running CTFd install (own `docker-compose.yml`), separate from this
  repo, using Redis as its cache (`REDIS_URL`, the default in CTFd's
  compose file). The rate limiter and instance caps need it.

### Automated deploy

`scripts/deploy.sh` runs the steps below for you: Swarm init, the shared network, the Traefik stack, copying the plugin into CTFd, and patching CTFd's `requirements.txt` and `docker-compose.yml`. It asks whether you have a working HTTPS port and cert ready and deploys the matching stack file, backs up `docker-compose.yml` first, and asks for confirmation before rebuilding/restarting CTFd. Requires `traefik/.env` to already exist first (see step 2 for what to put in it).

```
scripts/deploy.sh <path-to-ctfd-repo>
```

For a two-VPS deployment, run `scripts/deploy-two-vps.sh` on VPS 1. It keeps
CTFd, Traefik, and the Swarm manager on VPS 1 and labels VPS 2 as the
challenge worker. Challenge services are constrained to nodes with the
`ctf-role=challenge` label.

```bash
scripts/deploy-two-vps.sh <path-to-ctfd-repo> <manager-private-ip> \
  <worker-private-ip> [worker-ssh-target]
```

For example:

```bash
scripts/deploy-two-vps.sh /opt/CTFd 10.0.0.10 10.0.0.11 root@vps2
```

Before running it, allow TCP 2377, TCP/UDP 7946, and UDP 4789 between the
private addresses. If the optional SSH target is omitted, the script prints
the worker join command and waits for VPS 2 to join manually. The script
requires Mike Farah's `yq` v4 on VPS 1 (not the Python package named `yq`) and
backs up CTFd's compose file to
`docker-compose.yml.bak`.

The manual steps below are exactly what it automates, useful if you want to do any of it by hand or something needs adjusting.

### 1. Init Swarm and the shared network

```
docker swarm init
docker network create --driver overlay --attachable --subnet 10.200.0.0/20 ctf-public
```

Every challenge uses 2 addresses on `ctf-public`, so the subnet caps how many instances can run at once: Docker's default /24 fits only about 124, and a /20 about 2,000. See `CTF_PUBLIC_SUBNET` in `traefik/.env.example`.

### 2. Deploy Traefik

Create `traefik/.env` from [`traefik/.env.example`](traefik/.env.example):

```
cp traefik/.env.example traefik/.env

CTF_PUBLIC_PORT=8080
CTF_TRAEFIK_DASHBOARD_PORT=8082
CTF_TRAEFIK_DASHBOARD_AUTH='admin:$2y$05$REPLACE_WITH_YOUR_OWN_HTPASSWD_HASH'
```

**If you're behind Cloudflare's proxy (orange cloud DNS)**, pick `CTF_PUBLIC_PORT` from Cloudflare's supported HTTP ports: `80, 8080, 8880, 2052, 2082, 2086, 2095` - anything else times out through the proxy even though it works fine with a direct `--resolve` to your server's IP (confirmed by hand: `8081` timed out through Cloudflare, `8080` worked).

`CTF_TRAEFIK_DASHBOARD_AUTH` is a bcrypt hash, generate your own with:

```
docker run --rm httpd:alpine htpasswd -nbB <user> <password>
```

Deploy (this file is not auto-loaded, source it first):

```
set -a; source traefik/.env; set +a
docker stack deploy -c traefik/docker-stack.yml ctf
```

Challenge traffic goes through `CTF_PUBLIC_PORT`. Traefik's own dashboard (not CTFd's admin panel) is on `CTF_TRAEFIK_DASHBOARD_PORT`, behind login. With `docker-stack.ssl.yml` it moves to `https://<CTF_TRAEFIK_DASHBOARD_HOST>:<CTF_TRAEFIK_DASHBOARD_HTTPS_PORT>/dashboard/` instead.

#### Optional: HTTPS for challenge traffic

By default there's no `websecure` entrypoint or cert loading - just plain HTTP. To enable HTTPS, deploy `traefik/docker-stack.ssl.yml` **instead of** `docker-stack.yml` (never both, they define the same service). You need:

- A port that's open in your firewall/security group **and**, if you're behind Cloudflare, one of its supported HTTPS proxy ports: `443, 2053, 2083, 2087, 2096, 8443`. Real `443` is commonly already taken by something else on the host (e.g. CTFd's own nginx) - confirmed by hand, a client attempting TLS against an unsupported/blocked port gets `ERR_SSL_PROTOCOL_ERROR`, not a cert warning, so a valid cert alone does not fix a wrong port. `8443` is the usual pick.
- A real wildcard cert (`wildcard.crt`/`wildcard.key`) for `*.<CTF_BASE_DOMAIN>`, in a directory on the server, e.g. `/etc/ctf-certs`. Traefik does not request or renew this itself (no ACME/Let's Encrypt automation) - it just loads whatever is there.

Add to `traefik/.env`:

```
CTF_PUBLIC_HTTPS_PORT=8443
CTF_CERTS_DIR=/etc/ctf-certs
```

Do not set `CTF_CERTS_DIR` unless that directory already exists - Docker Swarm refuses to start the container at all if a bind-mount source path is missing (confirmed the hard way: it fails every single restart attempt with `bind source path does not exist`, not a one-off warning).

Deploy both files together:

```
set -a; source traefik/.env; set +a
docker stack deploy -c traefik/docker-stack.ssl.yml -c traefik/docker-stack.certs.yml ctf
```

If you replace the cert files later (renewal), Traefik's file watcher does not always pick up the change reliably - force it to reload:

```
docker service update --force ctf_traefik
```

To switch back to HTTP-only later, redeploy `docker-stack.yml` - Swarm replaces the running service definition. Also set `CTF_HTTPS_ENABLED=false` (or remove it) on CTFd's `docker-compose.yml` and rebuild, or challenge links will still point at the now-gone `websecure` entrypoint.

### 3. Wire the plugin into CTFd

Copy the plugin folder into CTFd's plugins directory:

```
cp -r ctfd_plugin/ctfd_docker_swarm <path-to-ctfd>/CTFd/plugins/ctfd_docker_swarm
```

Add two Python packages to CTFd's `requirements.txt`:

```
docker
APScheduler==3.10.4
```

CTFd needs to reach the Docker API. Do not mount `docker.sock` straight into CTFd's container, that gives it full root-equivalent access to the whole host. Add a small proxy service instead, add this to CTFd's `docker-compose.yml`:

```yaml
services:
  docker-proxy:
    image: tecnativa/docker-socket-proxy:3.4@sha256:0467aabfeed03217eda01a041ac7b207d764370658c6f3e1d48a08cbe2d8204d
    environment:
      - SERVICES=1
      - TASKS=1
      - NETWORKS=1
      - SWARM=0
      - CONTAINERS=0
      - IMAGES=0
      - VOLUMES=0
      - EXEC=0
      - POST=1
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks:
      internal:
```

Then point CTFd at it, add this to the `ctfd` service's `environment` (along with `CTF_BASE_DOMAIN` - the plugin uses these to build the link it shows players, so they must match whatever you set in `traefik/.env`):

```yaml
- DOCKER_HOST=tcp://docker-proxy:2375
- CTF_BASE_DOMAIN=espark.tn
- CTF_PUBLIC_PORT=8080
```

**If you deployed `docker-stack.ssl.yml`** (HTTPS enabled), use these two instead of `CTF_PUBLIC_PORT`:

```yaml
- CTF_HTTPS_ENABLED=true
- CTF_PUBLIC_HTTPS_PORT=8443
```

Rebuild and restart CTFd:

```
docker compose up -d --build ctfd
```

### 4. Confirm it worked

Open CTFd's admin panel, create a challenge, pick type "swarm". You'll see fields for Docker image, container port, instance lifetime, CPU limit, memory limit.

As a player, open that challenge and click Spawn Instance. A link and countdown should appear.

### Environment variables

| Variable                             | What it does                                                                                                                                                                                                                                         | Set on                                                                                           |
| ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `CTF_BASE_DOMAIN`                  | Domain challenge subdomains live under, e.g. `espark.tn`.                                                                                                                                                                                          | Traefik's `.env` **and** CTFd's `docker-compose.yml`                                   |
| `CTF_PUBLIC_PORT`                  | Host port for challenge traffic (HTTP). Used to build the player-facing link when `CTF_HTTPS_ENABLED` is false.                                                                                                                                    | Traefik's `.env` **and** CTFd's `docker-compose.yml`                                   |
| `CTF_HTTPS_ENABLED`                | `true` only when Traefik is deployed with `docker-stack.ssl.yml`. Switches challenge links to `https://` and adds a TLS router per challenge.                                                                                                  | CTFd's `docker-compose.yml`                                                                    |
| `CTF_PUBLIC_HTTPS_PORT`            | Host port for challenge traffic (HTTPS), only used with `docker-stack.ssl.yml`.                                                                                                                                                                    | Traefik's `.env` **and** CTFd's `docker-compose.yml` (when `CTF_HTTPS_ENABLED=true`) |
| `CTF_CERTS_DIR`                    | Host directory holding `wildcard.crt`/`wildcard.key`, only used with `docker-stack.ssl.yml` + `docker-stack.certs.yml`.                                                                                                                      | Traefik's `.env`                                                                               |
| `CTF_TRAEFIK_DASHBOARD_PORT`       | Host port for Traefik's own dashboard (not CTFd's admin panel) on the HTTP-only stack, plain HTTP.                                                                                                                                                   | Traefik's `.env`                                                                               |
| `CTF_TRAEFIK_DASHBOARD_HTTPS_PORT` | Host port for the dashboard over HTTPS, only used with `docker-stack.ssl.yml`. Default `2053`, a Cloudflare-proxied port.                                                                                                                        | Traefik's `.env`                                                                               |
| `CTF_TRAEFIK_DASHBOARD_HOST`       | Hostname the dashboard answers on with `docker-stack.ssl.yml`, e.g. a hard-to-guess name under your base domain. Required there: the deploy stops without it.                                                                                      | Traefik's `.env`                                                                               |
| `CTF_TRAEFIK_DASHBOARD_AUTH`       | Traefik dashboard login, htpasswd/bcrypt format.                                                                                                                                                                                                     | Traefik's `.env`                                                                               |
| `CTF_TRAEFIK_INTERNAL_URL`         | Where CTFd reaches Traefik's HTTP port to check a new challenge is routed before showing its link. The scripts set `http://host.docker.internal:<CTF_PUBLIC_PORT>` and add `extra_hosts: host.docker.internal:host-gateway` to the ctfd service. | CTFd's `docker-compose.yml`                                                                    |
| `CTF_MAX_CONCURRENT_INSTANCES`     | Cap on total running instances across all teams. Both deploy scripts ask for it (showing the challenge node's memory) and write it here; default 150.                                                                                                | CTFd's `docker-compose.yml`                                                                    |
| `CTF_MAX_INSTANCES_PER_TEAM`       | Cap on concurrent instances for a single team. Asked for the same way; default 3.                                                                                                                                                                    | CTFd's `docker-compose.yml`                                                                    |
| `CTF_PUBLIC_SUBNET`                | Subnet the deploy scripts give `ctf-public` when they create it; default `10.200.0.0/20`. It limits how many instances can run at once.                                                                                                          | Traefik's `.env`                                                                               |
| `CTF_SWARM_WORKER_CONSTRAINT`      | Swarm placement constraint for challenge services, e.g. `node.labels.ctf-role==challenge`. Set by `deploy-two-vps.sh`; empty means any node.                                                                                                     | CTFd's `docker-compose.yml`                                                                    |

`traefik/.env` and CTFd's own `docker-compose.yml` are two entirely separate files read by two entirely separate processes - nothing copies one into the other. A variable only listed under "Traefik's `.env`" has no effect if set anywhere else, and vice versa. See `traefik/.env.example`, the only env template in this repo, for details and defaults on each.

### Common gotchas

- A plain `docker restart` on CTFd's container does not pick up new env vars, mounts, or dependencies. Use `docker compose up -d --build ctfd`.
- `docker stack deploy` does not remember env vars from a previous deploy. Re-source `.env` every time before deploying Traefik.
- A `pip install` run by hand inside a running container disappears on the next rebuild. Add the package to `requirements.txt` instead.
