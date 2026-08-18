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
- `docs/TASKS.md` breaks the work down into two phases, first the
  networking core, then the CTFd integration on top of it, with detailed
  notes on real bugs found and fixed along the way.
- `QUICKSTART.md` is the actual step-by-step setup guide.
- `.env.example` documents every deploy-time environment variable.

## Status

Both phases are functionally complete and verified against a real local
CTFd instance and Docker Swarm cluster:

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

Not done: HTTPS (Traefik + Let's Encrypt), and this has only been run on
a single local dev machine - no real multi-server or production
deployment yet. See `docs/TASKS.md` for the full detailed history.
