# Quickstart

## Requirements

- Docker Desktop, Swarm mode enabled.
- A running CTFd install (own `docker-compose.yml`), separate from this repo.

## 1. Init Swarm and the shared network

```
docker swarm init
docker network create --driver overlay --attachable ctf-public
```

## 2. Deploy Traefik

Create `traefik/.env`:

```
CTF_PUBLIC_PORT=8081
CTF_DASHBOARD_PORT=8082
CTF_DASHBOARD_AUTH='admin:$2y$05$jOI.b9VSE9XgMlA8pmiH5udveIX1WsJS1HMJGD4clH.LhBzyjK9cG'
```

`CTF_DASHBOARD_AUTH` is a bcrypt hash, generate your own with:

```
docker run --rm httpd:alpine htpasswd -nbB <user> <password>
```

Deploy (this file is not auto-loaded, source it first):

```
set -a; source traefik/.env; set +a
docker stack deploy -c traefik/docker-stack.yml ctf
```

Challenge traffic goes through `CTF_PUBLIC_PORT`. The dashboard is on `CTF_DASHBOARD_PORT`, behind login.

## 3. Wire the plugin into CTFd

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

Then point CTFd at it, add this to the `ctfd` service's `environment`:

```yaml
- DOCKER_HOST=tcp://docker-proxy:2375
```

Rebuild and restart CTFd:

```
docker compose up -d --build ctfd
```

## 4. Confirm it worked

Open CTFd's admin panel, create a challenge, pick type "swarm". You'll see fields for Docker image, container port, instance lifetime, CPU limit, memory limit.

As a player, open that challenge and click Spawn Instance. A link and countdown should appear.

## Environment variables

| Variable | What it does |
|---|---|
| `CTF_BASE_DOMAIN` | Domain challenge subdomains live under, e.g. `chal.ctf`. |
| `CTF_PUBLIC_PORT` | Host port for challenge traffic. |
| `CTF_DASHBOARD_PORT` | Host port for the Traefik dashboard. |
| `CTF_DASHBOARD_AUTH` | Dashboard login, htpasswd/bcrypt format. |
| `CTF_MAX_CONCURRENT_INSTANCES` | Cap on total running instances across all teams. |

See `.env.example` for details and defaults on each.

## Common gotchas

- A plain `docker restart` on CTFd's container does not pick up new env vars, mounts, or dependencies. Use `docker compose up -d --build ctfd`.
- `docker stack deploy` does not remember env vars from a previous deploy. Re-source `.env` every time before deploying Traefik.
- A `pip install` run by hand inside a running container disappears on the next rebuild. Add the package to `requirements.txt` instead.
