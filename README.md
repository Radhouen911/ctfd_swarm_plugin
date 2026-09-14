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
  needs anything CTFd-specific. `swarm_manager/interface.py` is the
  contract the rest of the plugin talks to.
- `traefik/` has the Traefik stack file that deploys Traefik as a Swarm
  service, doing subdomain-based routing to challenge instances.
- `tests/` has unit and integration tests, run with `pytest` (from the
  repo root - `pyproject.toml` adds the nested `swarm_manager` to the
  path).
- `scripts/manual_test.py` is a CLI harness that drives `swarm_manager`
  directly (spawn/status/stop/list), no CTFd needed - useful for testing
  that layer in isolation.
- `scripts/deploy.sh` automates the Quickstart below end to end.
- `docs/TASKS.md` breaks the work down into two phases, first the
  networking core, then the CTFd integration on top of it, with detailed
  notes on real bugs found and fixed along the way.
- `.env.example` documents every deploy-time environment variable.

## Status

Both phases are functionally complete:

- Local Swarm + Traefik + per-team network isolation, with the full
  `spawn`/`stop`/`status`/`list_instances` implementation.
- CTFd plugin: a `swarm` challenge type with its own admin-configurable
  fields (`docker_image`, `container_port`, `ttl_seconds`, `cpu_limit`,
  `mem_limit_mb`), a real Alembic migration, and player-facing Spawn/Stop
  UI with a live countdown.
- TTL reaper stops expired instances automatically.
- Per-team and cluster-wide instance caps, plus rate limiting on
  spawn/stop keyed by team (not IP, so teams sharing a network/NAT don't
  share a rate limit).
- Traefik dashboard behind BasicAuth, access logging, and an in-CTFd
  admin page listing every live instance with a force-stop button.
- Docker access goes through `docker-socket-proxy`, scoped to only the
  API resources the plugin actually uses, not a raw socket mount.
- Challenges are served over plain HTTP. HTTPS was tried and removed
  after a real deployment behind Cloudflare showed HTTPS is only
  reachable on a handful of fixed ports (see the Cloudflare note in the
  Quickstart), and this project's own HTTPS port wasn't one of them -
  see `docs/TASKS.md` for the full story if picking this back up later.

Verified against a real local CTFd instance and Docker Swarm cluster,
and deployed to a real VPS behind Cloudflare. See `docs/TASKS.md` for
the full detailed history.

## Quickstart

### Requirements

- Docker Desktop, Swarm mode enabled.
- A running CTFd install (own `docker-compose.yml`), separate from this repo.

### Automated deploy

`scripts/deploy.sh` runs the steps below for you: Swarm init, the shared network, the Traefik stack, copying the plugin into CTFd, and patching CTFd's `requirements.txt` and `docker-compose.yml`. It backs up `docker-compose.yml` first and asks for confirmation before rebuilding/restarting CTFd. Requires `traefik/.env` to already exist first (see step 2 for what to put in it).

```
scripts/deploy.sh <path-to-ctfd-repo>
```

The manual steps below are exactly what it automates, useful if you want to do any of it by hand or something needs adjusting.

### 1. Init Swarm and the shared network

```
docker swarm init
docker network create --driver overlay --attachable ctf-public
```

### 2. Deploy Traefik

Create `traefik/.env`:

```
CTF_PUBLIC_PORT=8080
CTF_TRAEFIK_DASHBOARD_PORT=8082
CTF_TRAEFIK_DASHBOARD_AUTH='admin:$2y$05$REPLACE_WITH_YOUR_OWN_HTPASSWD_HASH'
```

**If you're behind Cloudflare's proxy (orange cloud DNS)**, pick `CTF_PUBLIC_PORT` from Cloudflare's supported HTTP ports: `80, 8080, 8880, 2052, 2082, 2086, 2095` - anything else times out through the proxy even though it works fine with a direct `--resolve` to your server's IP (confirmed by hand: `8081` timed out through Cloudflare, `8080` worked).

There is currently no HTTPS support for challenge traffic - no `websecure` entrypoint, no cert loading. It was removed after a real deployment behind Cloudflare showed HTTPS is only reachable on a handful of fixed ports (`443, 2053, 2083, 2087, 2096, 8443`), this project's own HTTPS port wasn't one of them, and real port 443 was already occupied by CTFd's own nginx on the same host - so a client attempting TLS just got `ERR_SSL_PROTOCOL_ERROR` no matter what certs were loaded. Challenges are HTTP-only for now.

`CTF_TRAEFIK_DASHBOARD_AUTH` is a bcrypt hash, generate your own with:

```
docker run --rm httpd:alpine htpasswd -nbB <user> <password>
```

Deploy (this file is not auto-loaded, source it first):

```
set -a; source traefik/.env; set +a
docker stack deploy -c traefik/docker-stack.yml ctf
```

Challenge traffic goes through `CTF_PUBLIC_PORT`. Traefik's own dashboard (not CTFd's admin panel) is on `CTF_TRAEFIK_DASHBOARD_PORT`, behind login.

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
    image: tecnativa/docker-socket-proxy:latest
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

Then point CTFd at it, add this to the `ctfd` service's `environment` (along with `CTF_BASE_DOMAIN` and `CTF_PUBLIC_PORT` - the plugin includes the port in the link it shows players, so this must match whatever you set in `traefik/.env`):

```yaml
- DOCKER_HOST=tcp://docker-proxy:2375
- CTF_BASE_DOMAIN=espark.tn
- CTF_PUBLIC_PORT=8080
```

Rebuild and restart CTFd:

```
docker compose up -d --build ctfd
```

### 4. Confirm it worked

Open CTFd's admin panel, create a challenge, pick type "swarm". You'll see fields for Docker image, container port, instance lifetime, CPU limit, memory limit.

As a player, open that challenge and click Spawn Instance. A link and countdown should appear.

### Environment variables

| Variable | What it does | Set on |
|---|---|---|
| `CTF_BASE_DOMAIN` | Domain challenge subdomains live under, e.g. `espark.tn`. | Traefik's `.env` **and** CTFd's `docker-compose.yml` |
| `CTF_PUBLIC_PORT` | Host port for challenge traffic (HTTP). Also shown to players as part of their instance link. | Traefik's `.env` **and** CTFd's `docker-compose.yml` |
| `CTF_TRAEFIK_DASHBOARD_PORT` | Host port for Traefik's own dashboard (not CTFd's admin panel). | Traefik's `.env` |
| `CTF_TRAEFIK_DASHBOARD_AUTH` | Traefik dashboard login, htpasswd/bcrypt format. | Traefik's `.env` |
| `CTF_MAX_CONCURRENT_INSTANCES` | Cap on total running instances across all teams. | CTFd's `docker-compose.yml` |
| `CTF_MAX_INSTANCES_PER_TEAM` | Cap on concurrent instances for a single team. | CTFd's `docker-compose.yml` |

`traefik/.env` and CTFd's own `docker-compose.yml` are two entirely separate files read by two entirely separate processes - nothing copies one into the other. A variable only listed under "Traefik's `.env`" has no effect if set anywhere else, and vice versa. The repo-root `.env.example`/`.env` is a reference template only; nothing reads it directly. See `.env.example` for details and defaults on each.

### Common gotchas

- A plain `docker restart` on CTFd's container does not pick up new env vars, mounts, or dependencies. Use `docker compose up -d --build ctfd`.
- `docker stack deploy` does not remember env vars from a previous deploy. Re-source `.env` every time before deploying Traefik.
- A `pip install` run by hand inside a running container disappears on the next rebuild. Add the package to `requirements.txt` instead.
