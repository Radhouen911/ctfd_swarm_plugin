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
  networking core, then the CTFd integration on top of it.

## Status

Phase 1 (networking core): done. Local Swarm + Traefik + per-team network
isolation + the full `spawn`/`stop`/`status`/`list_instances` implementation,
all verified against a real cluster and covered by integration tests.

Phase 2 (CTFd plugin) in progress:

- Plugin loads in CTFd, registers a `swarm` challenge type with its own
  config fields (`docker_image`, `container_port`, `ttl_seconds`,
  `cpu_limit`, `mem_limit_mb`), backed by a real Alembic migration.
- Admin create/update forms render and save these fields correctly,
  verified through the browser against a real local CTFd instance.
- Player-facing Spawn/Stop UI and routes are wired up, calling
  `swarm_manager` directly.
- Still missing: the `SwarmInstance` table for tracking which team has
  which challenge running (separate from the challenge config table
  above), and the TTL reaper job.
