# AGENTS.md

Context for anyone, human or AI agent, working in this repository.

## What this is

A CTFd plugin that gives each team its own instance of a challenge. A player clicks
**Spawn Instance**. The plugin creates a Docker Swarm service for that team, publishes it
through Traefik on a random subdomain, and removes it when its TTL expires.

## Current phase

A security and code review is **under discussion**. See "Phase 3" in
[docs/TASKS.md](docs/TASKS.md), which separates what the owner has validated from what is
still awaiting validation.

- Do not change code until the owner approves that change.
- Do not commit unless asked.
- Items under "Decisions" in `TASKS.md` are settled. Don't reopen them without new evidence.
- Per-team flags are a future project. Don't start them in this phase.

## Layout

| Path | Purpose |
|---|---|
| `ctfd_plugin/ctfd_docker_swarm/__init__.py` | Challenge type (`SwarmChallenge`) and `load(app)` |
| `.../routes.py` | Player routes (`/swarm/spawn`, `stop`, `status`), admin routes, rate limiter |
| `.../models.py`, `migrations/` | `SwarmChallengeModel`: image, port, TTL, CPU, memory |
| `.../reaper.py` | APScheduler job that stops expired instances every 60s |
| `.../swarm_manager/manager.py` | `spawn`, `stop`, `status`, `list_instances`, caps, startup wait |
| `.../swarm_manager/network.py` | Per-team overlay networks and `ROUTING_NETWORK` |
| `.../swarm_manager/traefik_labels.py` | Traefik router and service labels |
| `.../swarm_manager/interface.py` | Contract and shared types |
| `.../assets/`, `templates/` | Player panel, admin forms, admin instance page |
| `traefik/` | Traefik stack files: HTTP, SSL, cert overlay |
| `scripts/` | `deploy.sh`, `deploy-two-vps.sh`, `manual_test.py` |
| `tests/` | Unit and integration tests |
| `docs/TASKS.md` | Full history of decisions and bugs, plus the current review |

## How a spawn works

1. `POST /swarm/spawn/<challenge_id>` passes `@authed_only`, CTFd's own visibility,
   CTF-time and email decorators, and `ratelimit_by_team`. Then, for non-admins,
   `_abort_unless_player_may_spawn()` refuses hidden or locked challenges and unsolved
   prerequisites with CTFd's codes.
2. The team ID comes from `get_current_team()`, falling back to the user ID when there is
   no team. In users mode each player acts as a team of one.
3. `spawn()` returns the existing service if there is one (`chal-<challenge>-team-<team>`).
4. Otherwise it reserves a slot in Redis, checking the global and per-team caps in one
   Lua script, then creates the team network. A failed spawn releases its slot.
5. It generates a random subdomain, `<16 hex>.<CTF_BASE_DOMAIN>`, and creates the service
   on the team network and `ctf-public`.
6. It waits up to 30s for the task to reach `running` (an image `HEALTHCHECK` holds the
   task in `starting` until it passes). Then it waits up to 20s for Traefik to route the
   subdomain, probing `CTF_TRAEFIK_INTERNAL_URL`, and returns the URL. A probe timeout
   only logs a warning.

## Design facts to keep in mind

- **No instance table.** Instance state lives in `ctf.*` labels on Docker services, and
  `status`, `list_instances` and the reaper all read it from there.
- **Cap slots live in Redis, but Docker stays the truth.** `swarm_manager/reservations.py`
  keeps sorted sets `swarm:slots` and `swarm:team:<id>`, so concurrent spawns can't pass
  the caps. The reaper reconciles them with Docker every run, and a Redis that lost its
  data is rebuilt before the next reservation. Its tests need a real Redis
  (`SWARM_TEST_REDIS_URL`) and skip without one.
- **Traefik's service spec never changes at runtime.** Challenge containers join
  `ctf-public`, because attaching Traefik to each team network restarted it on every
  spawn. Any isolation redesign has to keep this property.
- **Containers can reach each other over `ctf-public`.** This is a known tradeoff, and
  whether to keep it is review item 4 in `TASKS.md`.
- **CTFd reaches Docker through `docker-socket-proxy`** (`DOCKER_HOST=tcp://docker-proxy:2375`).
- **Import from `manager.py`, not `interface.py`.** The functions in `interface.py`, also
  re-exported by `swarm_manager/__init__.py`, are stubs that raise `NotImplementedError`.
- **The rate limiter needs CTFd's Redis cache.** It uses the backend's raw Redis client and
  raises `RuntimeError` on any other cache backend.
- **`CTF_HTTPS_ENABLED` must match the deployed Traefik stack.** It needs
  `docker-stack.ssl.yml`, or routers will reference a missing entrypoint.
- **`traefik/.env` and CTFd's `docker-compose.yml` are separate.** Variables needed by both
  must be set in both. `docker stack deploy` doesn't load `.env`, so source it first.
- **`docker restart` doesn't apply new env vars or dependencies.** Use
  `docker compose up -d --build ctfd`.
- **`swarm_manager/` has no CTFd dependency.** Keep it that way so it stays testable from
  the command line.

## Running tests

Run from the repo root:

```
pytest tests/test_rate_limiter.py tests/test_manager_startup.py tests/test_traefik_labels.py
pytest
```

The first command needs no Docker. The integration tests hit a real Docker daemon in Swarm
mode and are skipped if it isn't reachable. Parts of Docker Desktop's behaviour differ from
Linux Swarm, so check deployment changes on a real Linux node.

## Working conventions

- Verify behaviour against a real deployment and record how it was confirmed. `TASKS.md`
  and the code comments distinguish "confirmed by hand" from assumptions.
- When behaviour depends on CTFd, Docker or Traefik, check their source rather than guessing.
- Match Docker errors on their specific text, so unrelated failures still surface.
- Add newly found bugs and decisions to `docs/TASKS.md`.
