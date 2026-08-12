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

- `swarm_manager/` holds all the Docker Swarm and Traefik logic. It's a
  plain Python module with no CTFd dependency, so it can be built and
  tested completely on its own from the command line. `swarm_manager/interface.py`
  is the contract the CTFd plugin talks to.
- `ctfd_plugin/ctfd_docker_swarm/` is the actual CTFd plugin: the new
  challenge type, the routes for spawn/stop/status, the small database
  table that tracks running instances, and the cleanup job.
- `traefik/` has the Traefik stack file that deploys Traefik as a Swarm
  service, doing subdomain-based routing to challenge instances.
- `tests/` has unit tests, run with `pytest`.
- `docs/TASKS.md` breaks the work down into two phases, first the
  networking core, then the CTFd integration on top of it.

## Status

Phase 1 (networking core) in progress:

- Local Docker Swarm and a shared overlay network are working, with
  container-to-container DNS confirmed.
- Traefik runs as a Swarm service and routes to labeled services by
  subdomain, confirmed end to end with a test container.
- `traefik_labels.py` is implemented and unit tested: it builds the
  Traefik routing labels for a given service, subdomain, and port.
- Next up: per-instance network isolation (`network.py`), then the
  actual `spawn`/`stop`/`status` implementation (`manager.py`).

Phase 2 (CTFd plugin integration) hasn't started yet.
